"""
Ghost Webhook Receiver - Flask Application.

This module implements a Flask-based webhook receiver that accepts POST requests
containing Ghost blog post data, validates them against a JSON schema, logs them,
and queues them for syndication to social media platforms.

Architecture:
    The webhook receiver follows a request-validation-logging-queuing pattern:
    1. Receive JSON payload via POST request
    2. Validate Content-Type header (must be application/json)
    3. Parse JSON body
    4. Validate against Ghost post schema (JSON Schema Draft 7)
    5. Log successful reception at INFO level
    6. Log full payload at DEBUG level
    7. Push validated post to events queue for syndication
    8. Return appropriate HTTP status code

Schema Validation:
    Uses jsonschema library with Draft7Validator to validate incoming posts
    against the Ghost post schema. The schema defines:
    - Required fields: id, title, slug, content, url, created_at, updated_at
    - Optional fields: tags, authors, featured, meta fields, etc.
    - Type constraints and format validation (e.g., date-time, URIs)

Events Queue:
    Valid posts are pushed to an events_queue instance passed via the app factory.
    This queue will be consumed by Mastodon and Bluesky agents (to be implemented)
    for cross-posting to social media platforms.

    The queue is injected through create_app(events_queue) and stored in app.config.

Logging Strategy:
    - Handler: FileHandler (ghost_posts.log) + StreamHandler (console)
    - Format: timestamp - logger_name - level - message
    - Levels:
        * INFO: Post reception notifications (id, title, timestamp)
        * DEBUG: Full JSON payload dumps (can be large)
        * ERROR: Validation failures, malformed requests, exceptions

Error Handling:
    Returns appropriate HTTP status codes:
    - 200: Success (post validated, logged, and queued)
    - 400: Bad request (non-JSON, schema validation failure)
    - 500: Internal server error (unexpected exceptions)

    All errors include JSON response with:
    - status: "error" or "success"
    - message: Human-readable description
    - details: Specific error information (for validation errors)

Security Considerations:
    - Input validation: Ghost post IDs are validated against strict format
    - Path traversal protection: File paths are validated to prevent directory escape
    - Discovery rate limiting: Cooldown mechanism prevents resource exhaustion
    - No authentication implemented (add API key validation in production)
    - All inputs validated against strict schema
    - No direct database writes (only logging)
    - Consider rate limiting for production deployments

Example Webhook Payload:
    POST /webhook/ghost HTTP/1.1
    Host: localhost:5000
    Content-Type: application/json
    
    {
      "id": "507f1f77bcf86cd799439011",
      "title": "Welcome to Ghost",
      "slug": "welcome-to-ghost",
      "content": "<p>Post content...</p>",
      "url": "https://blog.example.com/welcome/",
      "created_at": "2024-01-15T10:00:00.000Z",
      "updated_at": "2024-01-15T10:00:00.000Z"
    }

Functions:
    validate_ghost_post(payload): Validates post against schema
    receive_ghost_post(): Flask endpoint handler for POST /webhook/ghost
    health_check(): Flask endpoint handler for GET /health
    main(): Starts the Flask development server

Classes:
    GhostPostValidationError: Custom exception for schema validation failures
"""
import hmac
import ipaddress
import html
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional
from queue import Queue
from urllib.parse import urlparse, unquote

from flask import Flask, request, jsonify, current_app, after_this_request
from flask_cors import CORS
from jsonschema import validate, ValidationError, Draft7Validator

from schema import GHOST_POST_SCHEMA
from notifications.pushover import PushoverNotifier
from config import load_config, get_timezone_name

# Logging is configured in posse.py main() - this module uses the configured logger
logger = logging.getLogger(__name__)

# =============================================================================
# Security: Input Validation and Rate Limiting
# =============================================================================

# Ghost post ID validation pattern (24 hex characters - MongoDB ObjectID format)
GHOST_POST_ID_PATTERN = re.compile(r'^[a-f0-9]{24}$')

# Discovery cooldown cache to prevent resource exhaustion attacks
# Structure: {post_id: timestamp_of_last_discovery_attempt}
# Uses OrderedDict for LRU-style eviction
from collections import OrderedDict
_discovery_cooldown_cache: OrderedDict[str, float] = OrderedDict()
DISCOVERY_COOLDOWN_SECONDS = 300  # 5 minutes between discovery attempts for same ID
MAX_COOLDOWN_CACHE_SIZE = 1000  # Reduced from 10000 for better memory management

# Global discovery rate limiting to prevent resource exhaustion
# Limits total discovery attempts across all post IDs
_global_discovery_timestamps: list = []
GLOBAL_DISCOVERY_LIMIT = 50  # Max discovery attempts per window
GLOBAL_DISCOVERY_WINDOW_SECONDS = 60  # 1 minute window

# Request rate limiting per IP (in-memory, consider Redis for production)
from collections import defaultdict
_request_rate_cache: Dict[str, list] = defaultdict(list)
REQUEST_RATE_LIMIT = 60  # Max requests per IP per window
REQUEST_RATE_WINDOW_SECONDS = 60  # 1 minute window

# Allowed referrers for interactions endpoint (populated from config)
_allowed_referrers: list = []


def validate_ghost_post_id(post_id: str) -> bool:
    """
    Validate that a Ghost post ID matches the expected format.

    Ghost uses MongoDB ObjectIDs which are 24-character hexadecimal strings.
    This validation prevents path traversal attacks and other injection attempts.

    Args:
        post_id: The post ID string to validate

    Returns:
        True if valid, False otherwise

    Examples:
        >>> validate_ghost_post_id("507f1f77bcf86cd799439011")
        True
        >>> validate_ghost_post_id("../../../etc/passwd")
        False
        >>> validate_ghost_post_id("abc")
        False
    """
    if not post_id or not isinstance(post_id, str):
        return False
    return bool(GHOST_POST_ID_PATTERN.match(post_id))


def is_safe_path(base_path: str, file_path: str) -> bool:
    """
    Verify that a file path is safely contained within a base directory.

    This prevents path traversal attacks by ensuring the resolved path
    is still within the expected base directory.

    Args:
        base_path: The base directory that should contain the file
        file_path: The full file path to validate

    Returns:
        True if the path is safe, False if it escapes the base directory
    """
    try:
        base = Path(base_path).resolve()
        target = Path(file_path).resolve()
        return target.is_relative_to(base)
    except (ValueError, RuntimeError):
        return False


def normalize_url_for_comparison(url: str) -> str:
    """Normalize URL for equality checks (ignore query/fragment/trailing slash)."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return f"{scheme}://{netloc}{path}"


def validate_reply_target_post(
    target_url: str,
    allowed_origins: list,
    ghost_api_client: Optional[Any],
) -> Optional[str]:
    """Validate target URL points to an allowed, existing canonical Ghost post."""
    target_url = (target_url or "").strip()
    if not target_url:
        return "Target URL is required."

    try:
        parsed = urlparse(target_url)
    except Exception:
        return "Invalid target URL."

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "Invalid target URL."

    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in allowed_origins:
        return "Target URL is not from an allowed site."

    path_parts = [part for part in parsed.path.split("/") if part]
    if not path_parts:
        return "Target URL must point to a post."

    if not ghost_api_client or not getattr(ghost_api_client, "enabled", False):
        logger.error("Reply target verification unavailable: Ghost Content API client is not configured")
        return "Reply target verification is unavailable. Please try again later."

    slug = unquote(path_parts[-1]).strip()
    if not slug:
        return "Target URL must point to a post."

    post = ghost_api_client.get_post_by_slug(slug)
    if not post:
        return "Target post does not exist."

    post_url = (post.get("url") or "").strip()
    if not post_url:
        return "Target post does not exist."

    if normalize_url_for_comparison(post_url) != normalize_url_for_comparison(target_url):
        return "Target URL must match the canonical post URL."

    return None


def is_webmention_refusal(result: Any) -> bool:
    """Return True when a webmention failed with a 4xx client-error response.

    A 4xx status indicates the receiving endpoint actively rejected the
    webmention (e.g. invalid source, unknown target domain). In that case
    the reply should be cleaned up because re-sending would not succeed.
    """
    if not result or getattr(result, "success", False):
        return False

    status_code = getattr(result, "status_code", 0) or 0
    return 400 <= status_code < 500


def check_discovery_cooldown(post_id: str) -> bool:
    """
    Check if a post ID is in discovery cooldown period.

    This prevents resource exhaustion attacks where an attacker floods
    the endpoint with requests for non-existent posts, triggering
    expensive discovery operations (external API calls).

    Args:
        post_id: The Ghost post ID to check

    Returns:
        True if cooldown is active (should skip discovery), False otherwise
    """
    if post_id not in _discovery_cooldown_cache:
        return False

    last_attempt = _discovery_cooldown_cache[post_id]
    return (time.time() - last_attempt) < DISCOVERY_COOLDOWN_SECONDS


def record_discovery_attempt(post_id: str) -> None:
    """
    Record a discovery attempt for rate limiting purposes.

    Uses LRU-style eviction when cache is full - removes oldest entries first.
    This provides bounded memory growth while maintaining rate limiting effectiveness.

    Args:
        post_id: The Ghost post ID that was attempted
    """
    current_time = time.time()

    # If post_id already exists, move it to the end (most recently used)
    if post_id in _discovery_cooldown_cache:
        _discovery_cooldown_cache.move_to_end(post_id)
        _discovery_cooldown_cache[post_id] = current_time
        return

    # If cache is at max size, evict oldest entries (LRU eviction)
    while len(_discovery_cooldown_cache) >= MAX_COOLDOWN_CACHE_SIZE:
        # Remove the oldest entry (first item in OrderedDict)
        _discovery_cooldown_cache.popitem(last=False)

    _discovery_cooldown_cache[post_id] = current_time


def check_global_discovery_limit(limit: int = GLOBAL_DISCOVERY_LIMIT, window: int = GLOBAL_DISCOVERY_WINDOW_SECONDS) -> bool:
    """
    Check if global discovery rate limit has been exceeded.

    This prevents resource exhaustion attacks where an attacker floods
    the endpoint with many different post IDs, each triggering expensive
    discovery operations (external API calls to Ghost, Mastodon, Bluesky).

    Args:
        limit: Maximum discovery attempts per window (default: GLOBAL_DISCOVERY_LIMIT)
        window: Time window in seconds (default: GLOBAL_DISCOVERY_WINDOW_SECONDS)

    Returns:
        True if limit exceeded (should reject), False if allowed
    """
    current_time = time.time()
    cutoff_time = current_time - window

    # Remove old timestamps outside the window (modify in-place to preserve references)
    _global_discovery_timestamps[:] = [
        ts for ts in _global_discovery_timestamps if ts > cutoff_time
    ]

    return len(_global_discovery_timestamps) >= limit


def record_global_discovery() -> None:
    """Record a global discovery attempt for rate limiting."""
    _global_discovery_timestamps.append(time.time())


def clear_rate_limit_caches() -> None:
    """
    Clear all rate limiting caches.

    This is primarily useful for testing to ensure clean state between tests.
    Should not be called in production code.
    """
    _discovery_cooldown_cache.clear()
    _global_discovery_timestamps.clear()
    _request_rate_cache.clear()


def check_request_rate_limit(client_ip: str, limit: int = REQUEST_RATE_LIMIT, window: int = REQUEST_RATE_WINDOW_SECONDS) -> bool:
    """
    Check if request rate limit has been exceeded for a client IP.

    Args:
        client_ip: The client's IP address
        limit: Maximum requests per window (default: REQUEST_RATE_LIMIT)
        window: Time window in seconds (default: REQUEST_RATE_WINDOW_SECONDS)

    Returns:
        True if limit exceeded (should reject), False if allowed
    """
    current_time = time.time()
    cutoff_time = current_time - window

    # Clean up old timestamps
    _request_rate_cache[client_ip] = [
        ts for ts in _request_rate_cache[client_ip] if ts > cutoff_time
    ]

    return len(_request_rate_cache[client_ip]) >= limit


def record_request(client_ip: str) -> None:
    """Record a request for rate limiting."""
    _request_rate_cache[client_ip].append(time.time())

    # Periodic cleanup of stale IPs to prevent memory growth
    if len(_request_rate_cache) > 10000:
        current_time = time.time()
        cutoff_time = current_time - REQUEST_RATE_WINDOW_SECONDS
        stale_ips = [
            ip for ip, timestamps in _request_rate_cache.items()
            if not timestamps or max(timestamps) < cutoff_time
        ]
        for ip in stale_ips:
            del _request_rate_cache[ip]


# Peers whose X-Forwarded-For / X-Real-IP headers are believed when no
# security.trusted_proxies is configured: loopback and private ranges, which is
# where a reverse proxy on the same host or Docker network connects from.
DEFAULT_TRUSTED_PROXIES = (
    "127.0.0.0/8",
    "::1/128",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "fc00::/7",
)


def parse_trusted_proxies(entries: Any) -> list:
    """Parse trusted proxy IPs/CIDRs into networks, skipping invalid entries."""
    if isinstance(entries, str):
        entries = [entries]
    networks = []
    for index, entry in enumerate(entries or []):
        try:
            networks.append(ipaddress.ip_network(str(entry).strip(), strict=False))
        except ValueError:
            # Log the position, not the value: this sits in the security config
            # next to secrets, and a misplaced one must not end up in the logs.
            logger.warning(
                f"Ignoring invalid security.trusted_proxies entry at index {index}: "
                "expected an IP address or CIDR"
            )
    return networks


def _parse_ip(value: Optional[str]):
    """Parse an IP address, unwrapping IPv4-mapped IPv6. Returns None if invalid."""
    if not value:
        return None
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr


def get_client_ip_from_request() -> str:
    """Resolve the client IP, believing forwarding headers only from trusted proxies.

    A direct client can put anything in X-Forwarded-For or X-Real-IP, so those
    headers are only used when the TCP peer (remote_addr) is a trusted proxy.
    X-Forwarded-For is read from the right: each proxy appends the address it
    received the request from, so the rightmost entry that is not itself a
    trusted proxy is the real client, while entries to its left are whatever
    the client sent. X-Real-IP is used only when there is no X-Forwarded-For.
    """
    remote = _parse_ip(request.remote_addr)
    if remote is None:
        return "unknown"

    trusted = current_app.config.get("TRUSTED_PROXIES")
    if trusted is None:
        trusted = parse_trusted_proxies(DEFAULT_TRUSTED_PROXIES)

    def is_trusted(addr) -> bool:
        return any(addr in network for network in trusted)

    if not is_trusted(remote):
        return str(remote)

    forwarded = request.headers.get("X-Forwarded-For", "")
    hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
    if hops:
        client = remote
        for hop in reversed(hops):
            addr = _parse_ip(hop)
            if addr is None:
                # Can't attribute anything left of a malformed entry.
                break
            client = addr
            if not is_trusted(addr):
                break
        return str(client)

    real_ip = _parse_ip(request.headers.get("X-Real-IP"))
    if real_ip is not None:
        return str(real_ip)

    return str(remote)


def validate_referrer(referrer: Optional[str], allowed_referrers: list) -> bool:
    """
    Validate that the request referrer is from an allowed domain.

    Args:
        referrer: The Referer header value (may be None)
        allowed_referrers: List of allowed referrer patterns/domains

    Returns:
        True if referrer is valid or validation is disabled, False otherwise
    """
    # If no allowed referrers configured, skip validation (disabled)
    if not allowed_referrers:
        return True

    # If no referrer provided, reject (when validation is enabled)
    if not referrer:
        return False

    # Check if referrer matches any allowed pattern
    from urllib.parse import urlparse
    try:
        parsed = urlparse(referrer)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False

        referrer_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        referrer_host = (parsed.hostname or "").lower()

        for allowed in allowed_referrers:
            allowed_lower = (allowed or "").strip().lower()
            if not allowed_lower:
                continue

            # Wildcard host match (subdomains only): "*.example.com"
            if allowed_lower.startswith("*."):
                suffix = allowed_lower[2:]
                if referrer_host and referrer_host.endswith(f".{suffix}"):
                    return True
                continue

            # Full origin pattern: "https://example.com"
            if "://" in allowed_lower:
                allowed_parsed = urlparse(allowed_lower)
                if (
                    allowed_parsed.scheme in ("http", "https")
                    and allowed_parsed.netloc
                    and referrer_origin
                    == f"{allowed_parsed.scheme.lower()}://{allowed_parsed.netloc.lower()}"
                ):
                    return True
                continue

            # Bare host pattern: "example.com"
            if referrer_host == allowed_lower:
                return True
    except Exception:
        return False

    return False


GHOST_WEBHOOK_SIGNATURE_HEADER = "X-Ghost-Signature"
GHOST_WEBHOOK_REPLAY_WINDOW_SECONDS = 300  # Reject requests older than 5 minutes


def verify_ghost_webhook_signature(
    raw_body: bytes,
    signature_header: Optional[str],
    secret: str,
) -> bool:
    """Verify a Ghost webhook request using HMAC-SHA256.

    Ghost signs each webhook delivery with HMAC-SHA256 over the string
    ``raw_body + str(timestamp_ms)`` (body first) and sends the result as:

        X-Ghost-Signature: sha256=<hex>, t=<unix_ms>

    This function also rejects requests whose timestamp is more than
    ``GHOST_WEBHOOK_REPLAY_WINDOW_SECONDS`` seconds old to prevent replay
    attacks.

    Args:
        raw_body: The raw (un-decoded) request body bytes.
        signature_header: Value of the X-Ghost-Signature header.
        secret: The shared webhook secret configured in Ghost admin.

    Returns:
        True if the signature is valid and the request is recent, False otherwise.
    """
    if not signature_header:
        return False

    # Parse "sha256=<hex>, t=<timestamp>" — allow optional spaces around comma
    sha256_value: Optional[str] = None
    timestamp_str: Optional[str] = None
    for part in signature_header.split(","):
        part = part.strip()
        if part.startswith("sha256="):
            sha256_value = part[len("sha256="):]
        elif part.startswith("t="):
            timestamp_str = part[len("t="):]

    if not sha256_value or not timestamp_str:
        return False

    # Reject obviously malformed timestamps before doing any crypto
    if not re.fullmatch(r"\d{1,20}", timestamp_str):
        return False

    # Replay-attack guard: reject if timestamp is outside the allowed window
    try:
        now_ms = int(time.time() * 1000)
        request_ms = int(timestamp_str)
        age_seconds = abs(now_ms - request_ms) / 1000
        if age_seconds > GHOST_WEBHOOK_REPLAY_WINDOW_SECONDS:
            return False
    except ValueError:
        return False

    # Ghost signs as HMAC-SHA256(secret, body + timestamp) per webhook-trigger.js
    mac = hmac.new(
        secret.encode("utf-8"),
        raw_body + timestamp_str.encode("utf-8"),
        digestmod="sha256",
    )
    expected = mac.hexdigest()

    return hmac.compare_digest(expected, sha256_value)


def sanitize_error_message(error: Exception) -> str:
    """
    Sanitize an error message to prevent information leakage.

    Removes potentially sensitive information like file paths, credentials,
    tokens, and internal implementation details.

    Args:
        error: The exception to sanitize

    Returns:
        A safe, generic error message
    """
    error_str = str(error).lower()

    # Map known error patterns to safe messages
    if "token" in error_str or "credential" in error_str or "auth" in error_str:
        return "Authentication failed"
    if "timeout" in error_str:
        return "Request timed out"
    if "connection" in error_str or "network" in error_str:
        return "Connection error"
    if "rate limit" in error_str or "too many" in error_str:
        return "Rate limit exceeded"
    if "not found" in error_str or "404" in error_str:
        return "Resource not found"
    if "permission" in error_str or "forbidden" in error_str or "403" in error_str:
        return "Permission denied"

    # Default generic message
    return "Service temporarily unavailable"

# Create validator for better error messages
# Draft7Validator provides detailed validation error context including
# the path to the failing field and the specific constraint violated
validator = Draft7Validator(GHOST_POST_SCHEMA)


def create_app(events_queue: Queue, notifier: Optional[PushoverNotifier] = None, config: Optional[Dict[str, Any]] = None,
               mastodon_clients: Optional[list] = None, bluesky_clients: Optional[list] = None,
               llm_client: Optional[Any] = None, ghost_api_client: Optional[Any] = None) -> Flask:
    """Factory function to create and configure the Flask application.

    This factory pattern allows dependency injection of the events_queue, notifier,
    and config, avoiding circular imports and making the app easier to test.

    Args:
        events_queue: Thread-safe Queue instance for validated Ghost posts
        notifier: Optional PushoverNotifier instance (if None, will be created from config)
        config: Optional configuration dictionary (if None, will be loaded from config.yml)
        mastodon_clients: Optional list of MastodonClient instances
        bluesky_clients: Optional list of BlueskyClient instances
        llm_client: Optional LLMClient instance
        ghost_api_client: Optional Ghost Content API client instance

    Returns:
        Configured Flask application instance with webhook and health endpoints

    Example:
        >>> from queue import Queue
        >>> queue = Queue()
        >>> app = create_app(queue)
        >>> # Use app with test client or run with Gunicorn
    """
    app = Flask(__name__)

    # Reject request bodies larger than 1 MB to prevent memory exhaustion.
    # Ghost webhook payloads are typically a few KB; 1 MB is generous.
    app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024  # 1 MB

    # Load configuration and initialize Pushover notifier if not provided
    # Reads from config.yml and Docker secrets
    if config is None:
        config = load_config()
    timezone_name = get_timezone_name(config)

    # Configure CORS to allow requests from the blog domain(s)
    # Read origins from config.yml
    cors_config = config.get("cors") or {}
    if cors_config.get("enabled", False):
        cors_origins = cors_config.get("origins", [])
        if cors_origins:
            CORS(app, origins=cors_origins)
            logger.info("CORS enabled for %d origin(s)", len(cors_origins))
        else:
            logger.warning("CORS enabled but no origins configured")
    else:
        logger.info("CORS is disabled in configuration")

    # Store events_queue in app config for access in route handlers
    app.config["EVENTS_QUEUE"] = events_queue
    app.config["POSSE_CONFIG"] = config
    if notifier is None:
        notifier = PushoverNotifier.from_config(config)
    app.config["PUSHOVER_NOTIFIER"] = notifier

    # Store service clients for interaction discovery endpoint
    app.config["MASTODON_CLIENTS"] = mastodon_clients or []
    app.config["BLUESKY_CLIENTS"] = bluesky_clients or []
    app.config["LLM_CLIENT"] = llm_client
    app.config["GHOST_API_CLIENT"] = ghost_api_client
    app.config["TIMEZONE"] = timezone_name

    # =================================================================
    # Security Configuration
    # =================================================================
    security_config = config.get("security") or {}

    # Allowed referrers for interactions endpoint
    # If empty, referrer validation is disabled (backward compatible)
    app.config["ALLOWED_REFERRERS"] = security_config.get("allowed_referrers", [])
    if app.config["ALLOWED_REFERRERS"]:
        logger.info("Referrer validation enabled for %d origin(s)", len(app.config['ALLOWED_REFERRERS']))
    else:
        logger.info("Referrer validation disabled (no allowed_referrers configured)")

    # Reverse proxies whose X-Forwarded-For / X-Real-IP headers are believed
    # when resolving the client IP for rate limiting. Unset → loopback and
    # private ranges; an empty list → never trust forwarding headers.
    trusted_proxies = security_config.get("trusted_proxies")
    app.config["TRUSTED_PROXIES"] = parse_trusted_proxies(
        DEFAULT_TRUSTED_PROXIES if trusted_proxies is None else trusted_proxies
    )

    # Rate limiting configuration
    app.config["RATE_LIMIT_ENABLED"] = security_config.get("rate_limit_enabled", True)
    app.config["RATE_LIMIT_REQUESTS"] = security_config.get("rate_limit_requests", REQUEST_RATE_LIMIT)
    app.config["RATE_LIMIT_WINDOW"] = security_config.get("rate_limit_window_seconds", REQUEST_RATE_WINDOW_SECONDS)

    # Discovery rate limiting
    app.config["DISCOVERY_RATE_LIMIT_ENABLED"] = security_config.get("discovery_rate_limit_enabled", True)
    app.config["DISCOVERY_RATE_LIMIT"] = security_config.get("discovery_rate_limit", GLOBAL_DISCOVERY_LIMIT)
    app.config["DISCOVERY_RATE_WINDOW"] = security_config.get("discovery_rate_window_seconds", GLOBAL_DISCOVERY_WINDOW_SECONDS)

    # Internal API token for protected endpoints
    # Priority: config value > config file > environment variable
    from config import read_secret_file
    internal_token = security_config.get("internal_api_token")
    if not internal_token:
        token_file = security_config.get("internal_api_token_file")
        if token_file:
            internal_token = read_secret_file(token_file)
    if not internal_token:
        internal_token = os.environ.get("INTERNAL_API_TOKEN")
    app.config["INTERNAL_API_TOKEN"] = internal_token
    if internal_token:
        logger.info("Internal API token configured for protected endpoints")

    # Ghost webhook secret for HMAC-SHA256 signature verification
    # Priority: config value > Docker secret file > environment variable
    ghost_webhook_secret = security_config.get("ghost_webhook_secret")
    if not ghost_webhook_secret:
        secret_file = security_config.get("ghost_webhook_secret_file")
        if secret_file:
            ghost_webhook_secret = read_secret_file(secret_file)
    if not ghost_webhook_secret:
        ghost_webhook_secret = os.environ.get("GHOST_WEBHOOK_SECRET")
    app.config["GHOST_WEBHOOK_SECRET"] = ghost_webhook_secret
    if ghost_webhook_secret:
        logger.info("Ghost webhook signature verification enabled")
    else:
        logger.warning(
            "GHOST_WEBHOOK_SECRET not configured — webhook endpoints are unauthenticated"
        )

    # =================================================================
    # Webmention Reply Configuration
    # =================================================================
    reply_config = config.get("webmention_reply") or {}
    app.config["REPLY_ENABLED"] = reply_config.get("enabled", False)
    app.config["REPLY_ALLOWED_TARGET_ORIGINS"] = reply_config.get("allowed_target_origins", [])
    app.config["REPLY_BLOG_NAME"] = reply_config.get("blog_name", "Blog")
    app.config["REPLY_TURNSTILE_SITE_KEY"] = reply_config.get("turnstile_site_key", "")
    app.config["REPLY_RATE_LIMIT"] = reply_config.get("rate_limit", 5)
    app.config["REPLY_RATE_WINDOW"] = reply_config.get("rate_limit_window_seconds", 3600)

    # Turnstile secret key (from file or config)
    turnstile_secret = reply_config.get("turnstile_secret_key", "")
    if not turnstile_secret:
        turnstile_file = reply_config.get("turnstile_secret_key_file", "")
        if turnstile_file:
            from config import read_secret_file as _read_secret
            turnstile_secret = _read_secret(turnstile_file) or ""
    app.config["REPLY_TURNSTILE_SECRET_KEY"] = turnstile_secret

    # Storage path for replies (same SQLite DB as interactions)
    app.config["INTERACTIONS_STORAGE_PATH"] = (config.get("interactions") or {}).get("cache_directory", "./data")

    if app.config["REPLY_ENABLED"]:
        logger.info("Webmention reply form enabled for %d origin(s)", len(app.config['REPLY_ALLOWED_TARGET_ORIGINS']))

    # =================================================================
    # Writing Proof Configuration
    # =================================================================
    proof_config = config.get("writing_proof") or {}
    app.config["WRITING_PROOF_SIGNER"] = None
    app.config["WRITING_PROOF_TRUSTED_KEY_IDS"] = frozenset()
    # post_id -> (expires_at, (state, canonical text)) of the live post, so
    # widget views don't each call the Ghost Content API. An accepted save
    # drops the post's entry. Like the other writing proof caches, it lives
    # in this process: POSSE runs one worker (gunicorn_config.py), and with
    # more each worker would keep its own, invalidated only by saves it sees.
    live_text_cache: "OrderedDict[str, tuple[float, tuple[str, Optional[str]]]]" = OrderedDict()
    if proof_config.get("enabled", False):
        from writing_proof import load_signer
        try:
            signer = load_signer(
                proof_config.get("signing_key_file"),
                app.config["INTERACTIONS_STORAGE_PATH"],
            )
        except (OSError, ValueError) as e:
            logger.error(f"Writing proof disabled: could not load the signing key: {e}")
        else:
            app.config["WRITING_PROOF_SIGNER"] = signer
            # Histories verify only against the current key and the retired
            # keys listed here. The key table in the database records which
            # key signed what, but can't vouch for itself.
            retired = proof_config.get("trusted_key_ids") or []
            if not isinstance(retired, list):
                retired = []
                logger.error("writing_proof.trusted_key_ids must be a list of key ids; ignoring it")
            trusted = {signer.key_id}
            for position, key_id in enumerate(retired, start=1):
                if isinstance(key_id, str) and re.fullmatch(r"[0-9a-f]{32}", key_id.strip().lower()):
                    trusted.add(key_id.strip().lower())
                else:
                    # Not the value: a private key pasted here by mistake
                    # must not end up in the logs.
                    logger.error(
                        f"Ignoring writing_proof.trusted_key_ids entry {position}: "
                        "expected a 32-character hex key id"
                    )
            app.config["WRITING_PROOF_TRUSTED_KEY_IDS"] = frozenset(trusted)
            logger.info(f"Writing proof enabled (signing key {signer.key_id})")
            if not ghost_webhook_secret:
                logger.warning(
                    "Writing proof needs GHOST_WEBHOOK_SECRET: saves will not be "
                    "recorded until a webhook secret is configured"
                )

    # =================================================================
    # Webmention Receiver Configuration
    # =================================================================
    receiver_config = config.get("webmention_receiver") or {}
    app.config["RECEIVER_ENABLED"] = receiver_config.get("enabled", False)
    app.config["RECEIVER_ALLOWED_TARGET_ORIGINS"] = receiver_config.get("allowed_target_origins", [])
    app.config["RECEIVER_RATE_LIMIT"] = receiver_config.get("rate_limit", 10)
    app.config["RECEIVER_RATE_WINDOW"] = receiver_config.get("rate_limit_window_seconds", 60)

    if app.config["RECEIVER_ENABLED"]:
        logger.info("Webmention receiver enabled for %d origin(s)", len(app.config['RECEIVER_ALLOWED_TARGET_ORIGINS']))

    def _check_ghost_signature():
        """Return a 401 JSON response if the Ghost webhook signature is invalid.

        Returns None when the request should be allowed through (either because
        no secret is configured, or the signature checks out).  Returns a
        (response, status) tuple that the caller must return immediately when
        the request must be rejected.
        """
        secret = current_app.config.get("GHOST_WEBHOOK_SECRET")
        if not secret:
            return None  # Validation disabled — pass through
        raw_body = request.get_data()
        sig_header = request.headers.get(GHOST_WEBHOOK_SIGNATURE_HEADER)
        if not verify_ghost_webhook_signature(raw_body, sig_header, secret):
            logger.warning(
                "Ghost webhook rejected: invalid or missing signature "
                f"(path={request.path})"
            )
            return jsonify({"status": "error", "message": "Unauthorized"}), 401
        return None

    @app.route("/webhook/ghost/post-updated", methods=["POST"])
    def receive_ghost_post_update():
        """Webhook endpoint to receive Ghost post update notifications.

        This endpoint is triggered by Ghost when a published post is updated.
        It checks whether the post has already been syndicated to all active
        accounts. If any accounts are missing syndication, it queues the post
        for selective syndication to only those missing accounts.

        This handles the case where a post was published but syndication to
        one or more accounts failed or was not configured at the time. When
        the post is later updated in Ghost, this webhook catches it and
        syndicates to any accounts that were missed.

        Request Format:
            POST /webhook/ghost/post-updated
            Content-Type: application/json

            {
              "post": {
                "current": { ... post data ... },
                "previous": { ... previous state ... }
              }
            }

        Success Response (200):
            {
              "status": "success",
              "message": "Post update processed",
              "post_id": "507f1f77bcf86cd799439011",
              "syndicated_to": ["mastodon/personal", "bluesky/main"]
            }

        No Action Response (200):
            {
              "status": "success",
              "message": "Post already fully syndicated",
              "post_id": "507f1f77bcf86cd799439011"
            }

        Returns:
            tuple: (JSON response dict, HTTP status code)
        """
        sig_error = _check_ghost_signature()
        if sig_error is not None:
            return sig_error

        notifier = current_app.config["PUSHOVER_NOTIFIER"]
        events_queue = current_app.config["EVENTS_QUEUE"]

        try:
            # Validate Content-Type header
            if not request.is_json:
                logger.error("Received non-JSON payload on post-updated webhook")
                return jsonify({"error": "Content-Type must be application/json"}), 400

            # Parse JSON body
            payload = request.get_json()

            # Validate against Ghost post schema
            validate_ghost_post(payload)

            # Extract post data
            post_data = payload.get("post", {}).get("current", {})
            post_id = post_data.get("id", "unknown")
            post_title = post_data.get("title", "untitled")
            post_url = post_data.get("url", "")
            post_status = post_data.get("status", "")

            logger.info(f"Received Ghost post update: id={post_id}, title='{post_title}', status={post_status}")

            # Only process published posts
            if post_status != "published":
                logger.info(f"Skipping post update for non-published post: id={post_id}, status={post_status}")
                return jsonify({
                    "status": "success",
                    "message": f"Skipped non-published post (status: {post_status})",
                    "post_id": post_id
                }), 200

            # Load syndication mapping from SQLite
            from interactions.storage import InteractionDataStore
            storage_path = current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data")
            interaction_store = InteractionDataStore(storage_path)
            existing_mapping = interaction_store.get_syndication_mapping(post_id) or {}

            # Determine which accounts are already syndicated
            syndicated_accounts = set()
            for platform in ["mastodon", "bluesky"]:
                if platform in existing_mapping.get("platforms", {}):
                    for account_name in existing_mapping["platforms"][platform]:
                        syndicated_accounts.add((platform, account_name))

            logger.debug(f"Post {post_id} already syndicated to: {syndicated_accounts}")

            # Get enabled clients and filter by post tags
            from posse.posse import _extract_post_data, _filter_clients_by_tags

            _, _, _, _, _, tags = _extract_post_data(post_data)

            mastodon_clients = current_app.config.get("MASTODON_CLIENTS", [])
            bluesky_clients = current_app.config.get("BLUESKY_CLIENTS", [])

            all_clients = (
                [("mastodon", c) for c in mastodon_clients if c.enabled] +
                [("bluesky", c) for c in bluesky_clients if c.enabled]
            )

            filtered_clients = _filter_clients_by_tags(tags, all_clients)

            # Find accounts that should have been syndicated but weren't
            missing_accounts = []
            for platform, client in filtered_clients:
                if (platform.lower(), client.account_name) not in syndicated_accounts:
                    missing_accounts.append((platform.lower(), client.account_name))

            if not missing_accounts:
                logger.info(f"Post {post_id} already fully syndicated to all {len(filtered_clients)} matching accounts")
                return jsonify({
                    "status": "success",
                    "message": "Post already fully syndicated",
                    "post_id": post_id
                }), 200

            # Queue for selective syndication
            logger.info(
                f"Post {post_id} missing syndication to {len(missing_accounts)} accounts: "
                f"{[f'{p}/{a}' for p, a in missing_accounts]}"
            )

            # Add target accounts metadata to the event
            event_with_targets = dict(payload)
            event_with_targets["__target_accounts"] = missing_accounts

            events_queue.put(event_with_targets)
            logger.info(f"Post {post_id} queued for selective syndication to missing accounts")

            # Send notifications
            missing_labels = [f"{p}/{a}" for p, a in missing_accounts]
            notifier.notify_post_received(
                f"{post_title} (update - syndicating to: {', '.join(missing_labels)})",
                post_id
            )

            return jsonify({
                "status": "success",
                "message": "Post update processed, queued for syndication to missing accounts",
                "post_id": post_id,
                "syndicated_to": missing_labels
            }), 200

        except GhostPostValidationError as e:
            logger.error(f"Post update payload validation failed: {str(e)}")
            notifier.notify_validation_error(str(e))
            return jsonify({
                "status": "error",
                "message": "Invalid Ghost post payload"
            }), 400

        except Exception as e:
            logger.error("Unexpected error processing Ghost post update", exc_info=True)
            return jsonify({
                "status": "error",
                "message": "Internal server error"
            }), 500

    @app.route("/webhook/ghost/post-saved", methods=["POST"])
    def receive_ghost_post_saved():
        """Record a Ghost save in the post's signed writing history.

        Point Ghost's "Post created" and "Post updated" webhooks here. Ghost
        sends these for drafts as well as published posts, on every save. Each
        save whose content changed becomes one signed, hash-linked entry
        holding a salted fingerprint of the content (never the text); see
        writing_proof.proof. Saves never trigger syndication.

        Requires a Ghost webhook secret: without one, anyone could inject saves
        into a post's history and POSSE would sign them.

        Success Response (200):
            {"status": "success", "post_id": "...", "recorded": true,
             "reason": "changed" | "unchanged" | "stale" | "deleted",
             "version": 12}
        """
        signer = current_app.config.get("WRITING_PROOF_SIGNER")
        if signer is None:
            return jsonify({"status": "error", "message": "Writing proof is not enabled"}), 404
        if not current_app.config.get("GHOST_WEBHOOK_SECRET"):
            logger.error("Writing proof save rejected: no Ghost webhook secret configured")
            return jsonify({"status": "error", "message": "Webhook secret required"}), 503

        sig_error = _check_ghost_signature()
        if sig_error is not None:
            return sig_error

        if not request.is_json:
            return jsonify({"error": "Content-Type must be application/json"}), 400

        # Only the fields the history uses are checked: the full post schema
        # rejects drafts (Ghost sends null excerpts and comment ids for them).
        payload = request.get_json(silent=True)
        post = payload.get("post") if isinstance(payload, dict) else None
        post_data = post.get("current") if isinstance(post, dict) else None
        if not isinstance(post_data, dict):
            return jsonify({"status": "error", "message": "Invalid Ghost post payload"}), 400
        post_id = post_data.get("id")
        if not isinstance(post_id, str) or not validate_ghost_post_id(post_id):
            return jsonify({"status": "error", "message": "Invalid post ID"}), 400
        for field in ("status", "visibility", "updated_at"):
            if not isinstance(post_data.get(field), str) or not post_data[field]:
                return jsonify({"status": "error", "message": f"Missing {field}"}), 400
        from writing_proof import parse_time
        if parse_time(post_data["updated_at"]) is None:
            return jsonify({"status": "error", "message": "Invalid updated_at"}), 400
        for field in ("title", "html", "url"):
            if post_data.get(field) is not None and not isinstance(post_data[field], str):
                return jsonify({"status": "error", "message": f"Invalid {field}"}), 400

        try:
            from interactions.storage import InteractionDataStore
            from writing_proof import record_save

            store = InteractionDataStore(current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data"))
            result = record_save(store, signer, post_data, previous=post.get("previous"))
        except Exception:
            logger.error(f"Failed to record writing proof for post {post_id}", exc_info=True)
            return jsonify({"status": "error", "message": "Internal server error"}), 500

        if result["reason"] in ("changed", "unchanged"):
            # Any accepted save can change what Ghost shows (content, or a
            # republish), so look the live post up afresh.
            live_text_cache.pop(post_id, None)
        if result["recorded"]:
            logger.info(f"Writing proof: post {post_id} version {result['n']} recorded")
        else:
            logger.debug(f"Writing proof: post {post_id} save not recorded ({result['reason']})")
        return jsonify({
            "status": "success",
            "post_id": post_id,
            "recorded": result["recorded"],
            "reason": result["reason"],
            "version": result["n"],
        }), 200

    @app.route("/webhook/ghost/post-deleted", methods=["POST"])
    def receive_ghost_post_deleted():
        """Webhook endpoint to handle Ghost post deletion.

        When a post is deleted, sends webmentions to all previously-notified
        target URLs so receivers can remove or update their display of the
        mention. This implements the W3C Webmention spec's recommendation
        to notify targets when content is removed.

        Request Format:
            POST /webhook/ghost/post-deleted
            Content-Type: application/json

            {
              "post": {
                "current": {},
                "previous": { "id": "...", "url": "...", ... }
              }
            }

        Note: Ghost sends the deleted post data in "previous", not "current".
        """
        sig_error = _check_ghost_signature()
        if sig_error is not None:
            return sig_error

        notifier = current_app.config["PUSHOVER_NOTIFIER"]

        try:
            if not request.is_json:
                return jsonify({"error": "Content-Type must be application/json"}), 400

            payload = request.get_json()
            if not payload:
                return jsonify({"error": "Invalid JSON body"}), 400

            # Ghost sends deleted post data in "previous" (current is empty)
            post_data = payload.get("post", {})
            if not isinstance(post_data, dict):
                return jsonify({"error": "Invalid payload structure"}), 400

            previous = post_data.get("previous", {})
            current = post_data.get("current", {})
            if not isinstance(previous, dict) or not isinstance(current, dict):
                return jsonify({"error": "Invalid payload structure"}), 400

            # Try current first, fall back to previous
            post_id = str(current.get("id") or previous.get("id") or "unknown")[:50]
            post_url = str(current.get("url") or previous.get("url") or "")[:2048]
            post_title = str(current.get("title") or previous.get("title") or "untitled")[:300]

            logger.info(f"Received Ghost post deletion: id={post_id}, title='{post_title}'")

            # Validate post_id format (24 hex chars for Ghost/MongoDB ObjectID)
            if post_id != "unknown" and not validate_ghost_post_id(post_id):
                logger.warning(f"Post deletion with invalid post ID format: {post_id!r}")
                return jsonify({
                    "status": "error",
                    "message": "Invalid post ID format",
                }), 400

            # Stop serving the post's writing history; the signed chain is kept.
            # Only for signed requests (otherwise anyone could hide a history)
            # and only when writing proof is on (otherwise there is nothing
            # to hide, and no record should be left behind).
            if (post_id != "unknown" and current_app.config.get("GHOST_WEBHOOK_SECRET")
                    and current_app.config.get("WRITING_PROOF_SIGNER") is not None):
                try:
                    from datetime import datetime, timezone
                    from interactions.storage import InteractionDataStore
                    InteractionDataStore(
                        current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data")
                    ).mark_proof_post_deleted(
                        post_id,
                        datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    )
                except Exception:
                    logger.error(f"Could not mark writing proof of deleted post {post_id}", exc_info=True)

                    # Finish the webmention notices below, then answer 500 so
                    # the failure is visible to Ghost instead of a success.
                    @after_this_request
                    def _report_proof_failure(response):
                        if response.status_code < 300:
                            response.status_code = 500
                            response.set_data(json.dumps({
                                "status": "error",
                                "message": "Could not hide the deleted post's writing history",
                            }))
                        return response

            # Validate URL scheme if provided
            if post_url:
                try:
                    parsed_del_url = urlparse(post_url)
                    if parsed_del_url.scheme not in ("http", "https") or not parsed_del_url.netloc:
                        post_url = ""
                except Exception:
                    post_url = ""

            if not post_url:
                logger.warning(f"Post deletion without URL, cannot send webmentions: id={post_id}")
                return jsonify({
                    "status": "success",
                    "message": "Post deletion received but no URL available for webmentions",
                    "post_id": post_id,
                }), 200

            # Look up previously sent webmentions for this post
            from interactions.storage import InteractionDataStore
            from indieweb.utils import get_webmention_config
            from indieweb.webmention import send_webmention as send_wm

            storage_path = current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data")
            store = InteractionDataStore(storage_path)

            wm_config = get_webmention_config(current_app.config.get("POSSE_CONFIG", {}))
            if not wm_config["enabled"]:
                logger.debug("Webmention sending disabled, skipping delete notifications")
                return jsonify({
                    "status": "success",
                    "message": "Post deletion received, webmentions disabled",
                    "post_id": post_id,
                }), 200

            previously_sent = store.get_sent_webmention_targets(post_url)
            if not previously_sent:
                logger.info(f"No previously sent webmentions for deleted post {post_id}")
                return jsonify({
                    "status": "success",
                    "message": "Post deletion received, no webmentions to retract",
                    "post_id": post_id,
                }), 200

            # Re-send webmentions to all previously notified targets.
            # When receivers fetch the source URL, they'll get 404 (Ghost
            # returns 404 for deleted posts) and should remove the mention.
            import threading

            def _send_delete_webmentions():
                sent_count = 0
                for target_url in previously_sent:
                    try:
                        result = send_wm(post_url, target_url)
                        if result.success:
                            sent_count += 1
                            logger.info(
                                f"Delete webmention sent to {target_url} for post {post_id}"
                            )
                        else:
                            logger.debug(
                                f"Delete webmention to {target_url} failed: {result.message}"
                            )
                    except Exception as e:
                        logger.debug(f"Delete webmention error for {target_url}: {e}")

                # Clean up tracking records
                deleted_count = store.delete_sent_webmentions_for_post(post_id)
                logger.info(
                    f"Post {post_id} deletion: sent {sent_count} webmentions, "
                    f"cleaned up {deleted_count} tracking records"
                )

            thread = threading.Thread(target=_send_delete_webmentions, daemon=True)
            thread.start()

            return jsonify({
                "status": "success",
                "message": f"Post deletion received, sending webmentions to {len(previously_sent)} targets",
                "post_id": post_id,
                "targets_count": len(previously_sent),
            }), 200

        except Exception as e:
            logger.error("Unexpected error processing Ghost post deletion", exc_info=True)
            return jsonify({
                "status": "error",
                "message": "Internal server error"
            }), 500

    @app.route("/webhook/ghost", methods=["POST"])
    def receive_ghost_post():
        """Webhook endpoint to receive Ghost post notifications.
        
        This is the main webhook endpoint that Ghost will POST to whenever
        a post event occurs (published, updated, deleted). The handler:
        
        1. Validates Content-Type is application/json
        2. Parses the JSON payload
        3. Validates against Ghost post schema
        4. Logs the post reception (INFO level)
        5. Logs full payload (DEBUG level)
        6. Pushes validated post to events queue for syndication
        7. Returns success response with post ID
        
        Request Format:
            POST /webhook/ghost
            Content-Type: application/json
            
            {
              "id": "string",
              "title": "string",
              "slug": "string",
              "content": "string",
              "url": "string",
              "created_at": "ISO-8601 datetime",
              "updated_at": "ISO-8601 datetime",
              ... (additional optional fields)
            }
        
        Success Response (200):
            {
              "status": "success",
              "message": "Post received and validated",
              "post_id": "507f1f77bcf86cd799439011"
            }
        
        Error Response (400 - Validation Failed):
            {
              "status": "error",
              "message": "Invalid Ghost post payload",
              "details": "Schema validation failed: ..."
            }
        
        Error Response (400 - Non-JSON):
            {
              "error": "Content-Type must be application/json"
            }
        
        Error Response (500 - Internal Error):
            {
              "status": "error",
              "message": "Internal server error"
            }
        
        Returns:
            tuple: (JSON response dict, HTTP status code)
                - 200 on success
                - 400 on validation error or bad request
                - 500 on unexpected server error
                
        Side Effects:
            - Logs INFO message with post id and title
            - Logs DEBUG message with full payload JSON
            - Pushes validated post to events_queue for syndication
            - Logs ERROR message on validation failure
            
        Example:
            $ curl -X POST http://localhost:5000/webhook/ghost \\
                   -H "Content-Type: application/json" \\
                   -d "{"id":"123","title":"Test",...}"
        """
        sig_error = _check_ghost_signature()
        if sig_error is not None:
            return sig_error

        # Get notifier and events queue from app config at function start
        # This ensures they're accessible in exception handlers
        notifier = current_app.config["PUSHOVER_NOTIFIER"]
        events_queue = current_app.config["EVENTS_QUEUE"]

        try:
            # Step 1: Validate Content-Type header
            # Ghost should send application/json, but verify to prevent errors
            if not request.is_json:
                logger.error("Received non-JSON payload")
                return jsonify({"error": "Content-Type must be application/json"}), 400
            
            # Step 2: Parse JSON body from request
            # Flask's get_json() handles parsing and returns None if invalid
            payload = request.get_json()
            
            # Step 3: Validate payload against Ghost post schema
            # This will raise GhostPostValidationError if validation fails
            validate_ghost_post(payload)
            
            # Step 4: Extract key fields for logging and notifications
            # Navigate nested structure: payload.post.current contains the post data
            post_data = payload.get("post", {}).get("current", {})
            post_id = post_data.get("id", "unknown")
            post_title = post_data.get("title", "untitled")
            post_url = post_data.get("url", "")
            
            # Step 5: Log successful reception at INFO level
            # This provides a concise audit trail of received posts
            logger.info(f"Received Ghost post: id={post_id}, title='{post_title}'")
            
            # Step 6: Send Pushover notification for post reception
            notifier.notify_post_received(post_title, post_id)
            
            # Step 7: Log full payload at DEBUG level
            # Pretty-print JSON for readability (indent=2)
            # This is verbose but crucial for debugging processing issues
            logger.debug(f"Ghost post payload: {json.dumps(payload, indent=2)}")
            
            # Step 8: Push validated post to events queue
            # The queue will be consumed by Mastodon and Bluesky agents
            events_queue.put(payload)
            logger.debug(f"Post queued for syndication: id={post_id}")
            
            # Step 9: Send Pushover notification for post queued
            notifier.notify_post_queued(post_title, post_url)
            
            # Step 10: Return success response with post metadata
            return jsonify({
                "status": "success",
                "message": "Post received and validated",
                "post_id": post_id
            }), 200
            
        except GhostPostValidationError as e:
            # Schema validation failed - log at ERROR level
            # The error message includes which field failed and why
            logger.error(f"Payload validation failed: {str(e)}")

            # Send Pushover notification for validation error
            notifier.notify_validation_error(str(e))

            return jsonify({
                "status": "error",
                "message": "Invalid Ghost post payload"
            }), 400
            
        except Exception as e:
            # Unexpected error (parsing, I/O, etc.)
            # Log with full traceback for debugging (exc_info=True)
            logger.error("Unexpected error processing Ghost post", exc_info=True)
            return jsonify({
                "status": "error",
                "message": "Internal server error"
            }), 500
    
    @app.route("/health", methods=["GET"])
    def health_check():
        """Health check endpoint for monitoring and load balancers.
        
        Simple endpoint that returns 200 OK if the service is running.
        Used by:
        - Container orchestration (Kubernetes, Docker Swarm)
        - Load balancers (HAProxy, nginx)
        - Monitoring systems (Prometheus, Nagios)
        
        Returns:
            tuple: (JSON response, 200 status code)
            
        Example:
            $ curl http://localhost:5000/health
            {"status": "healthy"}
        """
        return jsonify({"status": "healthy"}), 200
    
    @app.route("/api/interactions/<ghost_post_id>", methods=["GET"])
    def get_interactions(ghost_post_id: str):
        """
        Retrieve interactions for a specific Ghost post.

        This endpoint returns the cached interaction data for a Ghost post,
        including comments, likes, and reposts from Mastodon and Bluesky.

        If no syndication mapping exists, the endpoint will attempt to discover
        the mapping by searching recent social media posts for links to the Ghost post.

        Security:
            - Input validation: ghost_post_id must be a valid 24-char hex string
            - IP-based rate limiting: prevents request flooding
            - Referrer validation: only allows requests from configured domains
            - Discovery rate limiting: cooldown prevents resource exhaustion
            - Global discovery limit: prevents mass enumeration attacks
            - Timing normalization: prevents timing-based information leakage

        Args:
            ghost_post_id: Ghost post ID (24 character hex string)

        Returns:
            JSON response with interaction data

        Example:
            GET /api/interactions/507f1f77bcf86cd799439011

            Response:
            {
              "ghost_post_id": "507f1f77bcf86cd799439011",
              "updated_at": "2026-01-27T10:00:00Z",
              "syndication_links": {
                "mastodon": {
                  "personal": {"post_url": "https://mastodon.social/@user/123"}
                },
                "bluesky": {
                  "main": {"post_url": "https://bsky.app/profile/user/post/abc"}
                }
              },
              "platforms": {
                "mastodon": {...},
                "bluesky": {...}
              }
            }
        """
        import random
        from interactions.interaction_sync import InteractionSyncService
        from interactions.storage import InteractionDataStore

        # =================================================================
        # Security: Rate Limiting (per IP)
        # =================================================================
        client_ip = get_client_ip_from_request()

        if current_app.config.get("RATE_LIMIT_ENABLED", True):
            rate_limit = current_app.config.get("RATE_LIMIT_REQUESTS", REQUEST_RATE_LIMIT)
            rate_window = current_app.config.get("RATE_LIMIT_WINDOW", REQUEST_RATE_WINDOW_SECONDS)
            if check_request_rate_limit(client_ip, limit=rate_limit, window=rate_window):
                logger.warning(f"Rate limit exceeded for IP: {client_ip}")
                return jsonify({
                    "status": "error",
                    "message": "Rate limit exceeded. Please try again later."
                }), 429

            record_request(client_ip)

        # =================================================================
        # Security: Referrer Validation
        # =================================================================
        allowed_referrers = current_app.config.get("ALLOWED_REFERRERS", [])
        if allowed_referrers:
            referrer = request.headers.get("Referer")
            if not validate_referrer(referrer, allowed_referrers):
                logger.warning(f"Invalid referrer rejected: {referrer!r} from IP {client_ip}")
                return jsonify({
                    "status": "error",
                    "message": "Forbidden"
                }), 403

        # =================================================================
        # Security: Input Validation
        # =================================================================
        # Validate ghost_post_id format to prevent path traversal and injection
        if not validate_ghost_post_id(ghost_post_id):
            logger.warning(f"Invalid post ID format rejected: {ghost_post_id[:50]!r}")
            # Add small random delay to prevent timing attacks
            time.sleep(random.uniform(0.01, 0.05))
            return jsonify({
                "status": "error",
                "message": "Invalid post ID format"
            }), 400

        # Get storage paths from config or use defaults
        storage_path = current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data")

        # Check for existing interaction data in SQLite
        interaction_store = InteractionDataStore(storage_path)
        interactions = interaction_store.get(ghost_post_id)
        if interactions:
            logger.debug(f"Retrieved interactions for post: {ghost_post_id}")
            return jsonify(interactions), 200

        # Check for syndication mapping in SQLite without interaction data
        try:
            mapping = interaction_store.get_syndication_mapping(ghost_post_id)

            if mapping is not None:
                # Build syndication_links from mapping
                syndication_links = {"mastodon": {}, "bluesky": {}}

                # Extract links for each platform
                for platform in ["mastodon", "bluesky"]:
                    if platform in mapping.get("platforms", {}):
                        for account_name, account_data in mapping["platforms"][platform].items():
                            if isinstance(account_data, list):
                                # Split posts - present the featured image post
                                # (split_index 0) among the entries not flagged deleted.
                                alive = [e for e in account_data if not e.get("deleted")]
                                featured = next(
                                    (e for e in alive if e.get("split_index") == 0),
                                    alive[0] if alive else None,
                                )
                                if featured:
                                    syndication_links[platform][account_name] = {
                                        "post_url": featured.get("post_url")
                                    }
                            else:
                                # Single post - skip if confirmed deleted by the sweep
                                if account_data.get("deleted"):
                                    continue
                                syndication_links[platform][account_name] = {"post_url": account_data.get("post_url")}

                logger.debug(f"Retrieved syndication links for post: {ghost_post_id}")
                return jsonify({
                    "ghost_post_id": ghost_post_id,
                    "updated_at": None,
                    "syndication_links": syndication_links,
                    "platforms": {
                        "mastodon": {},
                        "bluesky": {}
                    },
                    "message": "Syndication links available, no interaction data yet"
                }), 200

        except Exception as e:
            logger.error(f"Failed to load syndication mapping for {ghost_post_id}: {e}")
            return jsonify({
                "status": "error",
                "message": "Failed to load syndication mapping"
            }), 500

        # =================================================================
        # Security: Discovery Rate Limiting
        # =================================================================
        # Check per-ID cooldown before attempting expensive discovery operations
        if check_discovery_cooldown(ghost_post_id):
            logger.debug(f"Discovery cooldown active for post: {ghost_post_id}")
            return jsonify({
                "ghost_post_id": ghost_post_id,
                "updated_at": None,
                "syndication_links": {
                    "mastodon": {},
                    "bluesky": {}
                },
                "platforms": {
                    "mastodon": {},
                    "bluesky": {}
                },
                "message": "No syndication or interaction data available"
            }), 404

        # Check global discovery rate limit (prevents mass enumeration attacks)
        if current_app.config.get("DISCOVERY_RATE_LIMIT_ENABLED", True):
            discovery_limit = current_app.config.get("DISCOVERY_RATE_LIMIT", GLOBAL_DISCOVERY_LIMIT)
            discovery_window = current_app.config.get("DISCOVERY_RATE_WINDOW", GLOBAL_DISCOVERY_WINDOW_SECONDS)
            if check_global_discovery_limit(limit=discovery_limit, window=discovery_window):
                logger.warning(f"Global discovery rate limit exceeded, rejecting discovery for: {ghost_post_id}")
                # Still record this attempt for per-ID cooldown
                record_discovery_attempt(ghost_post_id)
                return jsonify({
                    "ghost_post_id": ghost_post_id,
                    "updated_at": None,
                    "syndication_links": {
                        "mastodon": {},
                        "bluesky": {}
                    },
                    "platforms": {
                        "mastodon": {},
                        "bluesky": {}
                    },
                    "message": "No syndication or interaction data available"
                }), 404

        # No interaction data or mapping in SQLite; try discovery
        logger.info(f"No interaction data or syndication mapping found for post: {ghost_post_id}, attempting discovery")

        # Get Ghost API client and social media clients
        ghost_api_client = current_app.config.get("GHOST_API_CLIENT")
        mastodon_clients = current_app.config.get("MASTODON_CLIENTS", [])
        bluesky_clients = current_app.config.get("BLUESKY_CLIENTS", [])

        # Record this discovery attempt for rate limiting (both per-ID and global)
        record_discovery_attempt(ghost_post_id)
        record_global_discovery()

        # Try to get the Ghost post URL
        ghost_post_url = None
        if ghost_api_client and ghost_api_client.enabled:
            try:
                post = ghost_api_client.get_post_by_id(ghost_post_id)
                if post:
                    ghost_post_url = post.get("url")
                    logger.debug(f"Retrieved Ghost post URL from API: {ghost_post_url}")
            except Exception as e:
                logger.error(f"Failed to retrieve Ghost post from API: {e}")

        # If we have the Ghost post URL, try to discover the mapping
        if ghost_post_url and (mastodon_clients or bluesky_clients):
            try:
                # Create a temporary InteractionSyncService for discovery
                sync_service = InteractionSyncService(
                    mastodon_clients=mastodon_clients,
                    bluesky_clients=bluesky_clients,
                    storage_path=storage_path,
                    timezone_name=current_app.config.get("TIMEZONE", "UTC"),
                )

                # Attempt to discover syndication mapping
                mapping_discovered = sync_service.discover_syndication_mapping(
                    ghost_post_id=ghost_post_id,
                    ghost_post_url=ghost_post_url,
                    max_posts_to_search=50
                )

                if mapping_discovered:
                    # Mapping was discovered! Now try to sync interactions
                    logger.info(f"Syndication mapping discovered for post {ghost_post_id}, syncing interactions")
                    try:
                        interactions = sync_service.sync_post_interactions(ghost_post_id)
                        logger.debug(f"Successfully synced interactions after discovery for post: {ghost_post_id}")
                        return jsonify(interactions), 200
                    except Exception as e:
                        logger.error(f"Failed to sync interactions after discovery for {ghost_post_id}: {e}")
                        # Fall through to 404 response

            except Exception as e:
                logger.error(f"Error during syndication mapping discovery for {ghost_post_id}: {e}", exc_info=True)

        # No mapping found or discovered
        logger.warning(f"No syndication mapping found or discovered for post: {ghost_post_id}")
        return jsonify({
            "ghost_post_id": ghost_post_id,
            "updated_at": None,
            "syndication_links": {
                "mastodon": {},
                "bluesky": {}
            },
            "platforms": {
                "mastodon": {},
                "bluesky": {}
            },
            "message": "No syndication or interaction data available"
        }), 404

    @app.route("/api/interactions/<ghost_post_id>/sync", methods=["POST"])
    def trigger_interaction_sync(ghost_post_id: str):
        """
        Manually trigger a sync for a specific post.

        This endpoint immediately syncs interactions for the specified post,
        bypassing the normal scheduler. Useful for testing or immediate updates.

        Security:
            - Authentication: requires X-Internal-Token header (if configured)
            - Input validation: ghost_post_id must be a valid 24-char hex string

        Args:
            ghost_post_id: Ghost post ID (24 character hex string)

        Returns:
            JSON response with sync result

        Example:
            POST /api/interactions/507f1f77bcf86cd799439011/sync
            X-Internal-Token: your-secret-token

            Response:
            {
              "status": "success",
              "message": "Interactions synced successfully",
              "ghost_post_id": "507f1f77bcf86cd799439011"
            }
        """
        # =================================================================
        # Security: Authentication (for internal/admin endpoints)
        # =================================================================
        internal_token = current_app.config.get("INTERNAL_API_TOKEN")
        if internal_token:
            provided_token = request.headers.get("X-Internal-Token")
            if not provided_token or not hmac.compare_digest(provided_token, internal_token):
                logger.warning(f"Unauthorized sync attempt for post: {ghost_post_id[:50]}")
                return jsonify({
                    "status": "error",
                    "message": "Unauthorized"
                }), 401

        # Security: Input validation
        if not validate_ghost_post_id(ghost_post_id):
            logger.warning(f"Invalid post ID format rejected for sync: {ghost_post_id[:50]!r}")
            return jsonify({
                "status": "error",
                "message": "Invalid post ID format"
            }), 400

        scheduler = current_app.config.get("INTERACTION_SCHEDULER")

        if not scheduler:
            logger.error("InteractionScheduler not configured")
            return jsonify({
                "status": "error",
                "message": "Interaction sync not enabled"
            }), 503

        try:
            # Trigger manual sync
            scheduler.trigger_manual_sync(ghost_post_id)

            logger.info(f"Manual sync triggered for post: {ghost_post_id}")
            return jsonify({
                "status": "success",
                "message": "Interactions synced successfully",
                "ghost_post_id": ghost_post_id
            }), 200

        except Exception as e:
            logger.error(f"Failed to sync interactions for {ghost_post_id}: {e}")
            return jsonify({
                "status": "error",
                "message": "Failed to sync interactions"
            }), 500

    # =================================================================
    # Webmention Query Endpoint
    # =================================================================

    @app.route("/api/webmentions", methods=["GET"])
    def get_webmentions():
        """Return verified webmentions for a given target URL.

        Query Parameters:
            target: The target URL to query webmentions for (required)
        """
        from interactions.storage import InteractionDataStore

        if not current_app.config.get("RECEIVER_ENABLED"):
            return jsonify({"error": "Webmention receiver is not enabled"}), 404

        # Rate limit
        client_ip = get_client_ip_from_request()
        if current_app.config.get("RATE_LIMIT_ENABLED", True):
            rate_limit = current_app.config.get("RATE_LIMIT_REQUESTS", REQUEST_RATE_LIMIT)
            rate_window = current_app.config.get("RATE_LIMIT_WINDOW", REQUEST_RATE_WINDOW_SECONDS)
            if check_request_rate_limit(client_ip, limit=rate_limit, window=rate_window):
                return jsonify({"error": "Too many requests"}), 429
            record_request(client_ip)

        # Referrer validation
        allowed_referrers = current_app.config.get("ALLOWED_REFERRERS", [])
        if allowed_referrers:
            referrer = request.headers.get("Referer")
            if not validate_referrer(referrer, allowed_referrers):
                return jsonify({"error": "Forbidden"}), 403

        target = request.args.get("target", "").strip()
        if not target:
            return jsonify({"error": "Missing 'target' query parameter"}), 400

        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return jsonify({"error": "Invalid target URL"}), 400

        storage_path = current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data")
        store = InteractionDataStore(storage_path)
        webmentions = store.get_webmentions_for_target(target)

        return jsonify({"webmentions": webmentions}), 200

    # =================================================================
    # Writing Proof Endpoints
    # =================================================================

    LIVE_TEXT_TTL_SECONDS = 300
    # A post Ghost says is gone is asked about again after this long.
    LIVE_GONE_TTL_SECONDS = 60
    # After a failed lookup, no post calls the Content API for this long, so
    # a hung Ghost blocks the worker at most once per period rather than
    # once per post.
    LIVE_LOOKUP_BACKOFF_SECONDS = 15
    live_lookup_backoff_until = [0.0]
    LIVE_TEXT_CACHE_SIZE = 256
    # (post_id, chain fingerprint, trusted keys) -> verified. Keyed by the
    # content of every entry and the bytes of every trusted key, so any
    # change to either is re-checked.
    verified_cache: "OrderedDict[tuple[str, str, tuple[tuple[str, bytes], ...]], bool]" = OrderedDict()
    VERIFIED_CACHE_SIZE = 256
    # The Content API is called while a widget request waits: keep it short.
    LIVE_POST_TIMEOUT_SECONDS = 2

    def _live_post_text(post_id: str) -> tuple[str, Optional[str]]:
        """The live post via the Ghost Content API.

        Returns ``("ok", canonical text)``, ``("gone", None)`` when Ghost says
        the post doesn't exist or isn't public, or ``("unknown", None)`` when
        Ghost isn't configured or can't be reached.
        """
        from ghost.ghost_api import GhostAPIUnavailable, GhostPostNotFound
        from writing_proof import canonical_content

        now = time.time()
        cached = live_text_cache.get(post_id)
        if cached and cached[0] > now:
            return cached[1]

        ghost_api_client = current_app.config.get("GHOST_API_CLIENT")
        if not ghost_api_client or not getattr(ghost_api_client, "enabled", False):
            return ("unknown", None)
        if now < live_lookup_backoff_until[0]:
            return ("unknown", None)
        try:
            post = ghost_api_client.fetch_public_post(post_id, timeout=LIVE_POST_TIMEOUT_SECONDS)
        except GhostPostNotFound:
            # One missing post says nothing about Ghost's health: no back-off.
            logger.warning(f"Writing proof: Ghost reports post {post_id} missing; not serving its history")
            result = ("gone", None)
            ttl = LIVE_GONE_TTL_SECONDS
        except GhostAPIUnavailable as e:
            logger.warning(f"Writing proof: could not fetch live post {post_id}: {e}")
            live_lookup_backoff_until[0] = now + LIVE_LOOKUP_BACKOFF_SECONDS
            return ("unknown", None)
        except Exception:
            logger.warning(f"Writing proof: unexpected error fetching live post {post_id}", exc_info=True)
            live_lookup_backoff_until[0] = now + LIVE_LOOKUP_BACKOFF_SECONDS
            return ("unknown", None)
        else:
            result = ("ok", canonical_content(post.get("title"), post.get("html"))["text"])
            ttl = LIVE_TEXT_TTL_SECONDS

        live_text_cache[post_id] = (now + ttl, result)
        live_text_cache.move_to_end(post_id)
        while len(live_text_cache) > LIVE_TEXT_CACHE_SIZE:
            live_text_cache.popitem(last=False)
        return result

    def _trusted_keys(keys: Dict[str, bytes]) -> Dict[str, bytes]:
        """The current signing key plus the configured retired keys.

        The key table lives in the same database as the entries, so it only
        supplies the bytes of keys trusted by configuration.
        """
        signer = current_app.config["WRITING_PROOF_SIGNER"]
        trusted_ids = current_app.config.get("WRITING_PROOF_TRUSTED_KEY_IDS", frozenset())
        trusted = {k: v for k, v in keys.items() if k in trusted_ids}
        trusted[signer.key_id] = signer.public_key_bytes
        return trusted

    def _chain_verified(post_id: str, entries, keys: Dict[str, bytes]) -> bool:
        from writing_proof import chain_fingerprint, verify_entries

        trusted = _trusted_keys(keys)
        cache_key = (post_id, chain_fingerprint(entries), tuple(sorted(trusted.items())))
        if cache_key in verified_cache:
            verified_cache.move_to_end(cache_key)
            return verified_cache[cache_key]
        verified = not verify_entries(entries, trusted)
        verified_cache[cache_key] = verified
        while len(verified_cache) > VERIFIED_CACHE_SIZE:
            verified_cache.popitem(last=False)
        return verified

    def _public_proof(post_id: str):
        """Return (post record, entries, keys) for a published, public post, else None.

        Histories of drafts, scheduled, members-only and unpublished posts are
        never served. Raises sqlite3.Error when the database can't be read,
        so a read error can't pass for a missing history or missing keys.
        """
        from interactions.storage import InteractionDataStore

        if not validate_ghost_post_id(post_id):
            return None
        store = InteractionDataStore(current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data"))
        post = store.get_proof_post(post_id, raise_errors=True)
        if not post or post["status"] != "published" or post["visibility"] != "public":
            return None
        entries = store.get_proof_entries(post_id, raise_errors=True)
        return (post, entries, store.get_proof_keys(raise_errors=True)) if entries else None

    def _load_public_proof(post_id: str):
        """_public_proof, with a read error turned into a 503 response."""
        import sqlite3

        try:
            return _public_proof(post_id), None
        except sqlite3.Error:
            logger.error(f"Writing proof: could not read the history of post {post_id}", exc_info=True)
            return None, (jsonify({"error": "Temporarily unavailable"}), 503)

    def _proof_rate_limited() -> bool:
        if not current_app.config.get("RATE_LIMIT_ENABLED", True):
            return False
        client_ip = get_client_ip_from_request()
        rate_limit = current_app.config.get("RATE_LIMIT_REQUESTS", REQUEST_RATE_LIMIT)
        rate_window = current_app.config.get("RATE_LIMIT_WINDOW", REQUEST_RATE_WINDOW_SECONDS)
        if check_request_rate_limit(client_ip, limit=rate_limit, window=rate_window):
            return True
        record_request(client_ip)
        return False

    def _no_history():
        response = jsonify({"versions": 0})
        response.headers["Cache-Control"] = "private, max-age=60"
        return response, 200

    @app.route("/api/proof/<post_id>", methods=["GET"])
    def get_writing_proof_summary(post_id: str):
        """Summary of a post's signed writing history, for the Ghost widget.

        ``{"versions": 0}`` unless the post is published and public, in
        POSSE's record and, when the Content API is configured, in Ghost: the
        same answer for every post without a history to show, so it reveals
        nothing, and the widget's request for one doesn't fail. 404 when
        writing proof is disabled. ``verified`` checks the whole chain against the trusted keys
        (the current one and ``writing_proof.trusted_key_ids``); ``live_match``
        compares the latest fingerprint with the live post under the latest
        salt (null when the Ghost Content API isn't configured, the post
        couldn't be read, or the latest save holds content shown only to some
        visitors, which the Content API leaves out).
        """
        from writing_proof import summarize

        signer = current_app.config.get("WRITING_PROOF_SIGNER")
        if signer is None:
            return jsonify({"error": "Writing proof is not enabled"}), 404
        if _proof_rate_limited():
            return jsonify({"error": "Too many requests"}), 429

        allowed_referrers = current_app.config.get("ALLOWED_REFERRERS", [])
        if allowed_referrers and not validate_referrer(request.headers.get("Referer"), allowed_referrers):
            return jsonify({"error": "Forbidden"}), 403

        proof, error = _load_public_proof(post_id)
        if error is not None:
            return error
        if proof is None:
            return _no_history()
        post, entries, keys = proof

        live_state, live_text = _live_post_text(post_id)
        if live_state == "gone":
            # Deleted or unpublished in Ghost without POSSE hearing of it.
            return _no_history()
        if post["gated"]:
            live_text = None
        summary = summarize(entries, _chain_verified(post_id, entries, keys), live_text)
        summary.update({
            "post_id": post_id,
            "key_ids": sorted({e["key_id"] for e in entries}),
            "log_url": f"/api/proof/{post_id}/log",
        })
        response = jsonify(summary)
        # Private: shared caches must not hand a referrer-checked response
        # to other sites.
        response.headers["Cache-Control"] = "private, max-age=60"
        return response, 200

    @app.route("/api/proof/<post_id>/log", methods=["GET"])
    def get_writing_proof_log(post_id: str):
        """The full signed writing history of a post, with its public keys.

        Deliberately not referrer-restricted: it's public, signed data meant
        to be downloaded and checked independently (docs/WRITING_PROOF.md).
        Only the latest entry carries its salt, so earlier, unpublished
        versions can't be confirmed by guessing their text. Shared caches
        must revalidate, so a post deleted in Ghost stops being served at
        once.
        """
        from writing_proof import PUBLISHED_ENTRY_FIELDS, public_jwk

        signer = current_app.config.get("WRITING_PROOF_SIGNER")
        if signer is None:
            return jsonify({"error": "Writing proof is not enabled"}), 404
        if _proof_rate_limited():
            return jsonify({"error": "Too many requests"}), 429

        proof, error = _load_public_proof(post_id)
        if error is not None:
            return error
        if proof is None:
            return jsonify({"error": "Not found"}), 404
        post, entries, keys = proof
        if _live_post_text(post_id)[0] == "gone":
            return jsonify({"error": "Not found"}), 404

        # Whitelist: everything else stored with an entry (salts, the
        # digest of the content it replaced) would let readers confirm
        # guesses at unpublished drafts.
        published = [{k: e[k] for k in PUBLISHED_ENTRY_FIELDS} for e in entries]
        published[-1]["salt"] = entries[-1]["salt"]
        used = sorted({e["key_id"] for e in entries})
        response = jsonify({
            "format": entries[0]["format"],
            "post_id": post_id,
            "title": post["title"],
            "url": post["url"],
            "public_keys": [public_jwk(keys[k]) for k in used if k in keys],
            "entries": published,
        })
        response.headers["Cache-Control"] = "public, no-cache"
        return response, 200

    # =================================================================
    # Webmention Reply Endpoints
    # =================================================================

    def _resolve_reply_theme_assets(target_url: str) -> tuple[str, str]:
        """Build CSS/font injections for reply pages using allowed Ghost origins."""
        allowed_origins = current_app.config.get("REPLY_ALLOWED_TARGET_ORIGINS", [])
        blog_origin = ""

        if target_url:
            try:
                parsed_target = urlparse(target_url)
                candidate_origin = f"{parsed_target.scheme}://{parsed_target.netloc}"
                if candidate_origin in allowed_origins:
                    blog_origin = candidate_origin
            except Exception:
                blog_origin = ""

        if not blog_origin and allowed_origins:
            blog_origin = allowed_origins[0]

        if not blog_origin:
            return "", ""

        safe_origin = html.escape(blog_origin.rstrip("/"), quote=True)
        css_link = f'<link rel="stylesheet" type="text/css" href="{safe_origin}/assets/css/style.css">'
        fonts_style = (
            "<style>"
            "@font-face {"
            "font-family: 'Montserrat';"
            "font-style: normal;"
            "font-weight: 400 700;"
            "font-display: swap;"
            f"src: url({safe_origin}/assets/fonts/Montserrat.woff2) format('woff2');"
            "}"
            "@font-face {"
            "font-family: 'Montserrat';"
            "font-style: italic;"
            "font-weight: 400 700;"
            "font-display: swap;"
            f"src: url({safe_origin}/assets/fonts/Montserrat-Italic.woff2) format('woff2');"
            "}"
            "</style>"
        )
        return css_link, fonts_style

    def _load_reply_form_style_block() -> str:
        """Extract the shared inline style block from src/static/reply.html."""
        import os as _os

        static_dir = _os.path.join(_os.path.dirname(_os.path.dirname(__file__)), "static")
        html_path = _os.path.join(static_dir, "reply.html")
        try:
            with open(html_path, "r") as f:
                reply_form_html = f.read()
        except FileNotFoundError:
            logger.warning(f"Reply form HTML not found while loading shared styles: {html_path}")
            return ""

        style_start = reply_form_html.find("<style>")
        style_end = reply_form_html.find("</style>", style_start)
        if style_start == -1 or style_end == -1:
            logger.warning("Shared style block missing in reply form HTML; using fallback reply styles.")
            return ""

        return reply_form_html[style_start:style_end + len("</style>")]

    @app.route("/webmention", methods=["GET", "POST"])
    def webmention_endpoint():
        """Combined webmention endpoint: reply form (GET) and W3C receiver (POST).

        GET: Serve the webmention reply form HTML page.
        POST: Accept incoming webmentions per W3C spec (source + target as form data).
        """
        if request.method == "POST":
            return _receive_webmention()
        return _serve_reply_form()

    def _receive_webmention():
        """W3C Webmention receiver (POST /webmention).

        Accepts source and target as application/x-www-form-urlencoded.
        Per W3C spec, returns 202 Accepted and verifies asynchronously.
        """
        import threading
        from datetime import datetime, timezone
        from indieweb.webmention import _is_private_or_loopback
        from indieweb.receiver import verify_webmention
        from interactions.storage import InteractionDataStore

        if not current_app.config.get("RECEIVER_ENABLED"):
            return jsonify({"error": "Webmention receiver is not enabled"}), 404

        # Validate Content-Type
        content_type = request.content_type or ""
        if "application/x-www-form-urlencoded" not in content_type:
            return jsonify({"error": "Content-Type must be application/x-www-form-urlencoded"}), 415

        # Rate limit
        client_ip = get_client_ip_from_request()
        if current_app.config.get("RATE_LIMIT_ENABLED", True):
            rate_limit = current_app.config.get("RECEIVER_RATE_LIMIT", 10)
            rate_window = current_app.config.get("RECEIVER_RATE_WINDOW", 60)
            rate_key = f"wm-receive:{client_ip}"
            if check_request_rate_limit(rate_key, limit=rate_limit, window=rate_window):
                logger.warning(f"Webmention receiver rate limit exceeded for IP: {client_ip}")
                return jsonify({"error": "Too many requests. Please try again later."}), 429
            record_request(rate_key)

        source = request.form.get("source", "").strip()
        target = request.form.get("target", "").strip()

        if not source or not target:
            return jsonify({"error": "Both 'source' and 'target' parameters are required"}), 400

        # Validate URLs
        for label, url in [("source", source), ("target", target)]:
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                return jsonify({"error": f"Invalid {label} URL"}), 400

        # Validate target is for an allowed origin
        allowed_origins = current_app.config.get("RECEIVER_ALLOWED_TARGET_ORIGINS", [])
        if allowed_origins:
            target_origin = f"{urlparse(target).scheme}://{urlparse(target).netloc}"
            if target_origin not in allowed_origins:
                return jsonify({"error": "Target URL is not for a supported site"}), 400

        # SSRF protection on source
        if _is_private_or_loopback(source):
            return jsonify({"error": "Invalid source URL"}), 400

        # Store as pending
        storage_path = current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data")
        store = InteractionDataStore(storage_path)
        now = datetime.now(timezone.utc).isoformat()
        store.put_received_webmention(source, target, now)

        logger.info(f"Webmention received: source={source}, target={target}, ip={client_ip}")

        # Async verification
        notifier = current_app.config.get("PUSHOVER_NOTIFIER")

        def _verify():
            try:
                result = verify_webmention(source, target, store)
                if notifier and result and result.get("status") == "verified" \
                        and result.get("mention_type") == "reply":
                    try:
                        notifier.notify_new_webmention_reply(
                            author_name=result.get("author_name") or "Anonymous",
                            content_snippet=result.get("content_text") or result.get("content_html") or "",
                            target_url=target,
                        )
                    except Exception as notify_exc:
                        logger.error(f"Failed to notify for received webmention: {notify_exc}")
            except Exception as exc:
                logger.error(f"Webmention verification error: source={source}, target={target}, error={exc}")

        thread = threading.Thread(target=_verify, daemon=True)
        thread.start()

        return jsonify({"status": "accepted"}), 202

    def _serve_reply_form():
        """Serve the webmention reply form.

        Returns the static HTML reply form page. The Turnstile site key
        is injected as a data attribute so the form can load the CAPTCHA.

        Query Parameters:
            url: The target post URL to reply to
        """
        if not current_app.config.get("REPLY_ENABLED"):
            return jsonify({"error": "Webmention reply form is not enabled"}), 404

        # Rate limit reply form loads to reduce abuse against target validation
        # and repeated Ghost API lookups by bots.
        client_ip = get_client_ip_from_request()
        if current_app.config.get("RATE_LIMIT_ENABLED", True):
            rate_limit = current_app.config.get("RATE_LIMIT_REQUESTS", REQUEST_RATE_LIMIT)
            rate_window = current_app.config.get("RATE_LIMIT_WINDOW", REQUEST_RATE_WINDOW_SECONDS)
            form_rate_key = f"reply-form:{client_ip}"
            if check_request_rate_limit(form_rate_key, limit=rate_limit, window=rate_window):
                logger.warning(f"Reply form rate limit exceeded for IP: {client_ip}")
                return jsonify({"error": "Too many requests. Please try again later."}), 429
            record_request(form_rate_key)

        import os as _os
        static_dir = _os.path.join(_os.path.dirname(_os.path.dirname(__file__)), "static")
        html_path = _os.path.join(static_dir, "reply.html")

        try:
            with open(html_path, "r") as f:
                html_content = f.read()
        except FileNotFoundError:
            logger.error(f"Reply form HTML not found at {html_path}")
            return jsonify({"error": "Reply form not available"}), 500

        allowed_origins = current_app.config.get("REPLY_ALLOWED_TARGET_ORIGINS", [])
        target_url = request.args.get("url") or request.args.get("target") or ""
        target_form_error = None
        if target_url:
            target_form_error = validate_reply_target_post(
                target_url,
                allowed_origins,
                current_app.config.get("GHOST_API_CLIENT"),
            )
        else:
            target_form_error = (
                'The requested post URL is invalid or missing. '
                'Open a published post and use its "Send a Webmention" link.'
            )

        if target_form_error:
            logger.info(
                f"Reply form target rejected before render: target={target_url or '<missing>'}, "
                f"error={target_form_error}"
            )

        css_link, fonts_style = _resolve_reply_theme_assets(target_url)
        html_content = html_content.replace("__BLOG_CSS_LINK__", css_link)
        html_content = html_content.replace("__BLOG_FONTS_STYLE__", fonts_style)

        # Inject container data attributes
        turnstile_key = current_app.config.get("REPLY_TURNSTILE_SITE_KEY", "")
        container_attrs = []
        if turnstile_key:
            container_attrs.append(f'data-turnstile-key="{html.escape(turnstile_key, quote=True)}"')
        if target_form_error:
            container_attrs.append('data-target-valid="false"')
            container_attrs.append(f'data-target-error="{html.escape(target_form_error, quote=True)}"')
        else:
            container_attrs.append('data-target-valid="true"')

        attr_suffix = ""
        if container_attrs:
            attr_suffix = " " + " ".join(container_attrs)
        html_content = html_content.replace(
            '<div class="container">',
            f'<div class="container"{attr_suffix}>',
        )
        html_content = html_content.replace(
            "__TARGET_ERROR_MESSAGE__",
            html.escape(target_form_error or "The requested post URL is invalid."),
        )

        return html_content, 200, {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy": (
                "default-src 'none'; "
                "script-src 'self' 'unsafe-inline' https://challenges.cloudflare.com; "
                "style-src 'self' 'unsafe-inline' https:; "
                "connect-src 'self'; "
                "frame-src https://challenges.cloudflare.com; "
                "img-src 'self' data: https:; "
                "font-src 'self' data: https:"
            ),
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
        }

    @app.route("/api/webmention/reply", methods=["POST"])
    def submit_reply():
        """Accept a webmention reply submission.

        Validates the submission, stores the reply in SQLite, and sends
        a webmention from the reply's h-entry page to the target post.

        Request Body (JSON):
            author_name: Name of the reply author (required)
            author_url: Website URL of the author (optional)
            content: Reply text (required, 2-2000 chars)
            target: URL of the post being replied to (required)
            website: Honeypot field (must be empty)
            cf-turnstile-response: Turnstile CAPTCHA token (if configured)

        Returns:
            JSON response with reply ID on success, error message on failure.
        """
        import threading
        from indieweb.reply import (
            validate_reply,
            is_honeypot_filled,
            verify_turnstile,
            build_reply_record,
            REPLY_RATE_LIMIT as DEFAULT_REPLY_RATE_LIMIT,
            REPLY_RATE_WINDOW_SECONDS as DEFAULT_REPLY_RATE_WINDOW,
        )
        from indieweb.webmention import send_webmention as send_wm
        from interactions.storage import InteractionDataStore

        if not current_app.config.get("REPLY_ENABLED"):
            return jsonify({"error": "Webmention replies are not enabled"}), 404

        # Rate limiting (per IP, separate window for replies)
        client_ip = get_client_ip_from_request()

        reply_limit = current_app.config.get("REPLY_RATE_LIMIT", DEFAULT_REPLY_RATE_LIMIT)
        reply_window = current_app.config.get("REPLY_RATE_WINDOW", DEFAULT_REPLY_RATE_WINDOW)

        # Use a dedicated rate limit cache key prefix for replies
        reply_rate_key = f"reply:{client_ip}"
        if check_request_rate_limit(reply_rate_key, limit=reply_limit, window=reply_window):
            logger.warning(f"Reply rate limit exceeded for IP: {client_ip}")
            return jsonify({"error": "Too many replies. Please try again later."}), 429
        record_request(reply_rate_key)

        # Parse body
        if not request.is_json:
            return jsonify({"error": "Content-Type must be application/json"}), 400

        data = request.get_json(silent=True)
        if not data:
            return jsonify({"error": "Invalid JSON body."}), 400

        # Honeypot check - silently accept to look like success to bots
        if is_honeypot_filled(data):
            logger.info(f"Honeypot triggered from IP: {client_ip}")
            return jsonify({"ok": True, "id": "accepted"}), 200

        # Validate fields
        allowed_origins = current_app.config.get("REPLY_ALLOWED_TARGET_ORIGINS", [])
        errors = validate_reply(data, allowed_origins)
        if errors:
            return jsonify({"error": errors[0]}), 400

        # Verify Turnstile if configured
        turnstile_secret = current_app.config.get("REPLY_TURNSTILE_SECRET_KEY", "")
        if turnstile_secret:
            token = data.get("cf-turnstile-response", "")
            if not token:
                return jsonify({"error": "CAPTCHA verification required."}), 400
            if not verify_turnstile(token, client_ip, turnstile_secret):
                return jsonify({"error": "CAPTCHA verification failed. Please try again."}), 403

        # Enforce that target URL points to a canonical, existing post
        target_error = validate_reply_target_post(
            data.get("target", ""),
            allowed_origins,
            current_app.config.get("GHOST_API_CLIENT"),
        )
        if target_error:
            status_code = 503 if "unavailable" in target_error.lower() else 400
            return jsonify({"error": target_error}), status_code

        # Build and store reply
        reply = build_reply_record(
            data,
            client_ip,
            timezone_name=current_app.config.get("TIMEZONE", "UTC"),
        )

        storage_path = current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data")
        store = InteractionDataStore(storage_path)
        try:
            store.put_reply(reply)
        except Exception as e:
            logger.error(f"Failed to store reply: {e}")
            return jsonify({"error": "Failed to store reply."}), 500

        logger.info(f"Reply stored: id={reply['id']}, target={reply['target']}, author={reply['author_name']}")

        # Notify about new webmention reply
        try:
            notifier = current_app.config.get("PUSHOVER_NOTIFIER")
            if notifier:
                notifier.notify_new_webmention_reply(
                    author_name=reply["author_name"],
                    content_snippet=reply["content"],
                    target_url=reply["target"],
                )
        except Exception as _notify_exc:
            logger.error(f"Failed to send Pushover notification for new webmention reply: {_notify_exc}")

        # Send webmention in background thread. Build source URL from target origin
        # so canonical HTTPS host is used even behind internal HTTP reverse proxies.
        target_url = reply["target"]
        source_origin = request.url_root.rstrip("/")
        try:
            parsed_target = urlparse(target_url)
            if parsed_target.scheme in ("http", "https") and parsed_target.netloc:
                source_origin = f"{parsed_target.scheme}://{parsed_target.netloc}"
        except Exception:
            pass
        source_url = source_origin.rstrip("/") + f"/reply/{reply['id']}"

        def _send():
            try:
                result = send_wm(source_url, target_url)
                if result.success:
                    logger.info(f"Webmention sent for reply {reply['id']}: {result.message}")
                else:
                    logger.warning(f"Webmention failed for reply {reply['id']}: {result.message}")
                    if is_webmention_refusal(result):
                        try:
                            removed = store.delete_reply(reply["id"])
                            if removed:
                                logger.warning(
                                    f"Dropped reply {reply['id']} after webmention refusal "
                                    f"(status={result.status_code}, endpoint={result.endpoint})"
                                )
                            else:
                                logger.warning(
                                    f"Reply {reply['id']} not found while attempting rollback "
                                    f"after webmention refusal"
                                )
                        except Exception as cleanup_exc:
                            logger.error(
                                f"Failed to delete refused reply {reply['id']} from storage: {cleanup_exc}"
                            )
            except Exception as exc:
                logger.error(f"Webmention send error for reply {reply['id']}: {exc}")

        thread = threading.Thread(target=_send, daemon=True)
        thread.start()

        return jsonify({"ok": True, "id": reply["id"]}), 200

    @app.route("/reply/<reply_id>", methods=["GET"])
    def serve_reply_page(reply_id: str):
        """Serve a stored reply as an h-entry page.

        This page is the source URL for the webmention. The receiving
        endpoint fetches this page, parses the h-entry microformats, and
        extracts the reply content and u-in-reply-to link.

        Args:
            reply_id: The reply ID (alphanumeric, 16 chars).
        """
        import re as _re
        from indieweb.reply import render_reply_hentry
        from interactions.storage import InteractionDataStore

        # Validate reply ID format
        if not _re.match(r'^[a-zA-Z0-9]{10,30}$', reply_id):
            return "Not Found", 404

        storage_path = current_app.config.get("INTERACTIONS_STORAGE_PATH", "./data")
        store = InteractionDataStore(storage_path)
        reply = store.get_reply(reply_id)

        if not reply:
            return "Not Found", 404

        blog_name = current_app.config.get("REPLY_BLOG_NAME", "Blog")
        css_link, fonts_style = _resolve_reply_theme_assets(reply.get("target", ""))
        html_content = render_reply_hentry(
            reply,
            blog_name,
            css_link=css_link,
            fonts_style=fonts_style,
            shared_style=_load_reply_form_style_block(),
        )

        return html_content, 200, {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy": (
                "default-src 'none'; "
                "style-src 'self' 'unsafe-inline' https:; "
                "img-src 'self' data: https:; "
                "font-src 'self' data: https:"
            ),
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "Cache-Control": "public, max-age=86400",
        }

    return app


# Note: Do not create a module-level app instance.
# Always use create_app(events_queue) to create app instances with proper dependency injection.
# The module-level app has been removed to prevent orphaned Queue issues.


class GhostPostValidationError(Exception):
    """Raised when Ghost post payload fails schema validation.
    
    This custom exception wraps jsonschema.ValidationError to provide
    more context about which field failed validation and why.
    
    Attributes:
        message: Human-readable error description including field path
        
    Example:
        >>> validate_ghost_post({"id": "123"})
        GhostPostValidationError: Schema validation failed: "title" is required at path: 
    """
    pass


def validate_ghost_post(payload: Dict[str, Any]) -> None:
    """Validate a Ghost post payload against the JSON schema.
    
    Performs strict validation of the incoming payload against the
    Ghost post schema loaded from ghost_post_schema.json. This ensures
    all required fields are present and correctly formatted before
    further processing.
    
    The validation checks:
    - Required fields exist (id, title, slug, content, url, timestamps)
    - Field types match schema (strings, booleans, arrays, objects)
    - Format constraints (URIs, date-time strings)
    - Nested object structures (authors, tags)
    
    Args:
        payload: Dictionary containing Ghost post data from webhook
        
    Raises:
        GhostPostValidationError: If validation fails, includes details about
            which field caused the failure and the validation constraint violated
            
    Example:
        >>> payload = {"id": "123", "title": "Test", ...}
        >>> validate_ghost_post(payload)  # Passes if valid
        >>> 
        >>> invalid = {"id": "123"}  # Missing required fields
        >>> validate_ghost_post(invalid)
        GhostPostValidationError: Schema validation failed: "title" is required...
    """
    try:
        # Validate against the schema (raises ValidationError on failure)
        validate(instance=payload, schema=GHOST_POST_SCHEMA)
    except ValidationError as e:
        # Construct a more informative error message
        # e.path provides the JSON path to the failing field
        # e.message describes what constraint was violated
        path_str = ".".join(str(p) for p in e.path)
        error_msg = f"Schema validation failed: {e.message} at path: {path_str}"
        raise GhostPostValidationError(error_msg) from e
