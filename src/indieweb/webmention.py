"""
Webmention protocol implementation.

Provides both generic W3C Webmention sending (with endpoint discovery)
and a configurable client for sending webmentions to one or more targets
when a post is tagged appropriately.

Webmention is a W3C standard for notifying a URL when you link to it.
The protocol is simple:

    POST {webmention-endpoint}
    Content-Type: application/x-www-form-urlencoded

    source={your-post-url}&target={linked-url}

Usage:
    >>> from indieweb.webmention import send_webmention, WebmentionClient
    >>> # Generic webmention with endpoint discovery
    >>> result = send_webmention("https://reply.example.com/reply/abc", "https://blog.example.com/post")
    >>> # Tag-triggered webmention to configured targets
    >>> client = WebmentionClient.from_config(config)
    >>> results = client.send_for_post("https://blog.example.com/my-post", ["indiewebnews"])

References:
    - W3C Webmention: https://www.w3.org/TR/webmention/
"""

import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from typing import Optional, Dict, Any, List
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool


logger = logging.getLogger(__name__)

# W3C spec-aligned defaults
WEBMENTION_USER_AGENT = "Webmention (POSSE; +https://github.com/wpowiertowski/posse)"
MAX_DISCOVERY_RESPONSE_BYTES = 1_048_576  # 1 MB
MAX_REDIRECTS = 20  # W3C Webmention spec recommendation
MAX_SEND_RESPONSE_BYTES = 65_536  # 64 KB cap for POST response bodies


class BlockedAddressError(requests.exceptions.RequestException):
    """A request target (or one of its redirect hops) resolved to a blocked address."""


def _is_blocked_ip(ip_str: str) -> bool:
    """Return True for any address that is not publicly routable.

    ``is_global`` excludes private, loopback, link-local, reserved, CGNAT
    (100.64.0.0/10), documentation and other special-purpose ranges, so an
    allowlist of "globally routable" is stricter than enumerating bad ranges.
    IPv4-mapped IPv6 addresses are checked as their IPv4 equivalent.
    """
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return not addr.is_global or addr.is_multicast


def _is_private_or_loopback(url: str) -> bool:
    """Check if a URL resolves to an address that is not publicly routable.

    Prevents SSRF by rejecting URLs whose hostname resolves to localhost,
    private networks, or any other non-global range. This is an early check
    that gives a clear error; the connection-level guard installed by
    ``_build_session`` re-checks the address actually connected to, which
    also defeats DNS rebinding between this lookup and the request.

    Args:
        url: The URL to check.

    Returns:
        True if the URL resolves to a blocked address.
    """
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not hostname:
            return True

        # Resolve hostname to IP addresses
        infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        for family, _, _, _, sockaddr in infos:
            ip_str = sockaddr[0]
            if _is_blocked_ip(ip_str):
                logger.warning(
                    f"Blocked request to non-public address: url={url}, resolved={ip_str}"
                )
                return True
    except (socket.gaierror, ValueError, OSError) as e:
        logger.warning(f"DNS resolution failed for URL {url}: {e}")
        return True

    return False


class _PublicOnlyConnectionMixin:
    """Refuse a connection whose peer turns out to be a non-public address.

    Hostnames are resolved again when the socket is opened, so checking the
    resolved address up front is not enough: a short-TTL DNS record can answer
    with a public IP for the check and a private one for the connection. This
    checks the address of the socket actually opened, before any bytes are sent.
    """

    def _new_conn(self):
        sock = super()._new_conn()
        try:
            peer_ip = sock.getpeername()[0]
            blocked = _is_blocked_ip(peer_ip)
        except (OSError, ValueError):
            sock.close()
            raise
        if blocked:
            sock.close()
            raise BlockedAddressError(
                f"Blocked connection to non-public address {peer_ip} for host {self.host}"
            )
        return sock


class _PublicOnlyHTTPConnection(_PublicOnlyConnectionMixin, HTTPConnection):
    pass


class _PublicOnlyHTTPSConnection(_PublicOnlyConnectionMixin, HTTPSConnection):
    pass


class _PublicOnlyHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicOnlyHTTPConnection


class _PublicOnlyHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicOnlyHTTPSConnection


class _PublicOnlyAdapter(HTTPAdapter):
    """HTTPAdapter whose connections may only reach publicly routable addresses."""

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicOnlyHTTPConnectionPool,
            "https": _PublicOnlyHTTPSConnectionPool,
        }


def _build_session() -> requests.Session:
    """Build a requests Session with webmention-appropriate settings.

    Configures User-Agent and redirect limits per W3C spec recommendations,
    and only allows connections to publicly routable addresses. Environment
    proxy settings are ignored: through a proxy the peer is the proxy itself,
    so the connection-level address check could not protect the request.
    """
    session = requests.Session()
    session.headers["User-Agent"] = WEBMENTION_USER_AGENT
    session.max_redirects = MAX_REDIRECTS
    session.trust_env = False
    adapter = _PublicOnlyAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _checked_get(session: requests.Session, url: str, **kwargs) -> requests.Response:
    """GET ``url`` while validating every hop against the SSRF guard.

    requests' own redirect following only happens after a connection is made, so
    letting it auto-follow would let an attacker-controlled ``Location`` send us
    to an internal address even though the initial URL passed the guard. Instead
    we follow redirects manually, re-running ``_is_private_or_loopback`` on each
    hop *before* connecting to it.

    Returns the final (non-redirect) response. Raises:
        BlockedAddressError: a hop resolved to a private/loopback address.
        requests.exceptions.TooManyRedirects: the chain exceeded MAX_REDIRECTS.
        requests.exceptions.RequestException: any underlying transport error.
    """
    kwargs.pop("allow_redirects", None)
    current_url = url
    for _ in range(MAX_REDIRECTS + 1):
        if _is_private_or_loopback(current_url):
            raise BlockedAddressError(
                f"Blocked request to private/loopback address: {current_url}"
            )
        response = session.get(current_url, allow_redirects=False, **kwargs)
        if response.is_redirect:
            location = response.headers.get("Location")
            response.close()
            if not location:
                return response
            current_url = urljoin(current_url, location)
            continue
        return response
    raise requests.exceptions.TooManyRedirects(
        f"Exceeded {MAX_REDIRECTS} redirects fetching {url}"
    )


@dataclass
class WebmentionResult:
    """Result of a webmention send attempt.

    Attributes:
        success: Whether the webmention was accepted
        status_code: HTTP status code from the response (0 for connection errors)
        message: Human-readable status message
        location: Optional status URL returned by some endpoints
        endpoint: Optional webmention endpoint URL used for this send
        target_name: Optional human-readable name of the target
    """
    success: bool
    status_code: int
    message: str
    location: Optional[str] = None
    endpoint: Optional[str] = None
    target_name: Optional[str] = None


@dataclass
class WebmentionTarget:
    """A webmention target: a destination that should receive webmentions for matching posts.

    Attributes:
        name: Human-readable name for this target (e.g. "IndieWeb News EN")
        endpoint: Webmention endpoint URL to POST to
        target: Target URL sent as the 'target' parameter in the webmention
        tag: Tag slug that triggers sending to this target
        timeout: Request timeout in seconds
    """
    name: str
    endpoint: str
    target: str
    tag: str
    timeout: float = 30.0


class WebmentionClient:
    """Client for sending webmentions to configured targets.

    Sends webmentions to one or more targets based on post tags.
    Each target specifies a tag that triggers sending, an endpoint
    URL, and a target URL.

    Example:
        >>> client = WebmentionClient([
        ...     WebmentionTarget(
        ...         name="IndieWeb News",
        ...         endpoint="https://news.indieweb.org/en/webmention",
        ...         target="https://news.indieweb.org/en",
        ...         tag="indiewebnews",
        ...     )
        ... ])
        >>> results = client.send_for_post("https://blog.example.com/post", ["indiewebnews"])
    """

    def __init__(self, targets: Optional[List[WebmentionTarget]] = None):
        """Initialize the webmention client.

        Args:
            targets: List of webmention targets to send to.
        """
        self.targets = targets or []

    @classmethod
    def from_config(cls, config: Dict[str, Any]) -> "WebmentionClient":
        """Create client from configuration dictionary.

        Args:
            config: Configuration dictionary from config.yml

        Returns:
            Initialized WebmentionClient instance

        Example:
            >>> config = load_config()
            >>> client = WebmentionClient.from_config(config)
        """
        wm_config = config.get("webmention", {})
        targets_config = wm_config.get("targets", [])

        targets = []
        for t in targets_config:
            targets.append(WebmentionTarget(
                name=t.get("name", ""),
                endpoint=t["endpoint"],
                target=t["target"],
                tag=t.get("tag", ""),
                timeout=t.get("timeout", 30.0),
            ))

        return cls(targets=targets)

    def send_for_post(
        self, source_url: str, post_tags: List[str]
    ) -> List[WebmentionResult]:
        """Send webmentions to all targets whose tag matches the post's tags.

        Args:
            source_url: The full URL of the published post.
            post_tags: List of tag slugs on the post (lowercase).

        Returns:
            List of WebmentionResult for each matching target.
        """
        post_tags_lower = {t.lower() for t in post_tags}
        results = []

        for target in self.targets:
            if target.tag.lower() not in post_tags_lower:
                continue

            result = self._send_webmention(source_url, target)
            results.append(result)

        return results

    def _send_webmention(
        self, source_url: str, target: WebmentionTarget
    ) -> WebmentionResult:
        """Send a webmention to a single target.

        Args:
            source_url: The full URL of the published post.
            target: The webmention target to send to.

        Returns:
            WebmentionResult with success status and details.
        """
        # SSRF protection: block private/loopback endpoints
        if _is_private_or_loopback(target.endpoint):
            return WebmentionResult(
                success=False,
                status_code=0,
                message=f"Endpoint resolves to a private or loopback address: {target.endpoint}",
                endpoint=target.endpoint,
                target_name=target.name,
            )

        payload = {
            "source": source_url,
            "target": target.target,
        }

        target_label = target.name or target.target
        logger.info(
            f"Sending webmention to {target_label}: source={source_url}, target={target.target}"
        )

        session = _build_session()
        try:
            response = session.post(
                target.endpoint,
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=target.timeout,
                stream=True,
                # Endpoint already passed the SSRF guard; don't auto-follow a
                # redirect to an unvalidated (possibly internal) address.
                allow_redirects=False,
            )

            # Read bounded response body to prevent memory exhaustion
            body = _read_bounded_response(response, MAX_SEND_RESPONSE_BYTES)

            if response.ok:
                location = response.headers.get("Location")
                logger.info(
                    f"Webmention accepted by {target_label}: "
                    f"source={source_url}, status_code={response.status_code}, location={location}"
                )
                return WebmentionResult(
                    success=True,
                    status_code=response.status_code,
                    message="Webmention accepted",
                    location=location,
                    endpoint=target.endpoint,
                    target_name=target.name,
                )

            error_msg = _parse_error_response(body, response.status_code, response.reason)
            logger.warning(
                f"Webmention rejected by {target_label}: "
                f"source={source_url}, status_code={response.status_code}, error={error_msg}"
            )
            return WebmentionResult(
                success=False,
                status_code=response.status_code,
                message=error_msg,
                endpoint=target.endpoint,
                target_name=target.name,
            )

        except requests.exceptions.Timeout:
            logger.error(f"Webmention request timed out: target={target_label}, source={source_url}")
            return WebmentionResult(
                success=False,
                status_code=0,
                message="Request timed out",
                endpoint=target.endpoint,
                target_name=target.name,
            )
        except requests.exceptions.RequestException as e:
            logger.error(
                f"Webmention request failed: target={target_label}, source={source_url}, error={str(e)}"
            )
            return WebmentionResult(
                success=False,
                status_code=0,
                message=f"Request failed: {e}",
                endpoint=target.endpoint,
                target_name=target.name,
            )


# =========================================================================
# Generic W3C Webmention: endpoint discovery + sending
# =========================================================================

def discover_webmention_endpoint(target_url: str, timeout: float = 30.0) -> Optional[str]:
    """Discover the webmention endpoint for a target URL.

    Follows the W3C Webmention discovery algorithm:
    1. Check HTTP Link header for rel="webmention"
    2. Parse HTML for <link rel="webmention"> or <a rel="webmention">

    Applies SSRF protection (rejects private/loopback addresses),
    redirect limit (max 20), response size limit (1 MB), and
    includes "Webmention" in User-Agent per the spec.

    Args:
        target_url: The URL to discover the webmention endpoint for.
        timeout: Request timeout in seconds.

    Returns:
        The absolute webmention endpoint URL, or None if not found.
    """
    # SSRF protection: block private/loopback targets
    if _is_private_or_loopback(target_url):
        logger.warning(f"Blocked discovery for private/loopback URL: {target_url}")
        return None

    session = _build_session()
    try:
        response = _checked_get(
            session,
            target_url,
            headers={"Accept": "text/html"},
            timeout=timeout,
            stream=True,
        )
        response.raise_for_status()
    except requests.exceptions.TooManyRedirects:
        logger.error(f"Too many redirects during webmention discovery: {target_url}")
        return None
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to fetch target for webmention discovery: {target_url}, error={e}")
        return None

    # 1. Check Link header (before reading body — avoids unnecessary download)
    link_header = response.headers.get("Link", "")
    if link_header:
        # Match: <URL>; rel="webmention"  or  <URL>; rel=webmention
        match = re.search(r'<([^>]+)>;\s*rel="?webmention"?', link_header)
        if match:
            response.close()
            return urljoin(target_url, match.group(1))

    # 2. Read body with size limit to prevent abuse
    chunks = []
    bytes_read = 0
    try:
        for chunk in response.iter_content(chunk_size=8192, decode_unicode=False):
            chunks.append(chunk)
            bytes_read += len(chunk)
            if bytes_read > MAX_DISCOVERY_RESPONSE_BYTES:
                logger.warning(
                    f"Response too large during webmention discovery ({bytes_read}+ bytes): {target_url}"
                )
                break
    finally:
        response.close()

    # Decode with response encoding (fall back to utf-8)
    encoding = response.encoding or "utf-8"
    try:
        html_body = b"".join(chunks).decode(encoding, errors="replace")
    except (LookupError, UnicodeDecodeError):
        html_body = b"".join(chunks).decode("utf-8", errors="replace")

    # Parse HTML for <link> or <a> with rel="webmention"
    # <link rel="webmention" href="...">
    pattern1 = re.search(
        r'<link[^>]+rel=["\']?webmention["\']?[^>]+href=["\']([^"\']+)["\']',
        html_body, re.IGNORECASE,
    )
    if pattern1:
        return urljoin(target_url, pattern1.group(1))

    # <link href="..." rel="webmention">
    pattern2 = re.search(
        r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\']?webmention["\']?',
        html_body, re.IGNORECASE,
    )
    if pattern2:
        return urljoin(target_url, pattern2.group(1))

    # <a rel="webmention" href="...">
    pattern3 = re.search(
        r'<a[^>]+rel=["\']?webmention["\']?[^>]+href=["\']([^"\']+)["\']',
        html_body, re.IGNORECASE,
    )
    if pattern3:
        return urljoin(target_url, pattern3.group(1))

    logger.info(f"No webmention endpoint found for: {target_url}")
    return None


def send_webmention(source_url: str, target_url: str, timeout: float = 30.0) -> WebmentionResult:
    """Send a webmention from source to target with automatic endpoint discovery.

    Discovers the webmention endpoint from the target URL, then sends
    the webmention per W3C spec. Applies SSRF protection, redirect limits,
    response size caps, and includes "Webmention" in User-Agent.

    Args:
        source_url: The URL of the page that mentions the target.
        target_url: The URL being mentioned (the blog post).
        timeout: Request timeout in seconds.

    Returns:
        WebmentionResult with success status and details.

    Example:
        >>> result = send_webmention(
        ...     "https://reply.example.com/reply/abc123",
        ...     "https://blog.example.com/my-post"
        ... )
        >>> if result.success:
        ...     print("Webmention sent!")
    """
    # Discover endpoint (includes SSRF protection for target_url)
    endpoint = discover_webmention_endpoint(target_url, timeout=timeout)
    if not endpoint:
        return WebmentionResult(
            success=False,
            status_code=0,
            message=f"No webmention endpoint found for {target_url}",
            endpoint=None,
        )

    # SSRF protection: block private/loopback endpoints
    if _is_private_or_loopback(endpoint):
        return WebmentionResult(
            success=False,
            status_code=0,
            message=f"Endpoint resolves to a private or loopback address: {endpoint}",
            endpoint=endpoint,
        )

    logger.info(f"Sending webmention: source={source_url}, target={target_url}, endpoint={endpoint}")

    session = _build_session()
    try:
        response = session.post(
            endpoint,
            data={"source": source_url, "target": target_url},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=timeout,
            stream=True,
            # Endpoint already passed the SSRF guard; don't auto-follow a
            # redirect to an unvalidated (possibly internal) address.
            allow_redirects=False,
        )

        # Read bounded response body to prevent memory exhaustion
        body = _read_bounded_response(response, MAX_SEND_RESPONSE_BYTES)

        if response.ok:
            location = response.headers.get("Location")
            logger.info(
                f"Webmention accepted: source={source_url}, target={target_url}, "
                f"status_code={response.status_code}, location={location}"
            )
            return WebmentionResult(
                success=True,
                status_code=response.status_code,
                message="Webmention accepted",
                location=location,
                endpoint=endpoint,
            )

        # Parse error
        error_msg = _parse_error_response(body, response.status_code, response.reason)
        logger.warning(
            f"Webmention rejected: source={source_url}, target={target_url}, "
            f"status_code={response.status_code}, error={error_msg}"
        )
        return WebmentionResult(
            success=False,
            status_code=response.status_code,
            message=error_msg,
            endpoint=endpoint,
        )

    except requests.exceptions.TooManyRedirects:
        logger.error(f"Too many redirects sending webmention: endpoint={endpoint}")
        return WebmentionResult(success=False, status_code=0, message="Too many redirects", endpoint=endpoint)
    except requests.exceptions.Timeout:
        logger.error(f"Webmention request timed out: endpoint={endpoint}")
        return WebmentionResult(success=False, status_code=0, message="Request timed out", endpoint=endpoint)
    except requests.exceptions.RequestException as e:
        logger.error(f"Webmention request failed: endpoint={endpoint}, error={e}")
        return WebmentionResult(success=False, status_code=0, message=f"Request failed: {e}", endpoint=endpoint)


def _read_bounded_response(response: requests.Response, max_bytes: int) -> bytes:
    """Read response body with a size cap, then close the stream.

    Prevents memory exhaustion from malicious endpoints returning huge bodies.
    """
    chunks = []
    bytes_read = 0
    try:
        for chunk in response.iter_content(chunk_size=8192, decode_unicode=False):
            chunks.append(chunk)
            bytes_read += len(chunk)
            if bytes_read >= max_bytes:
                break
    finally:
        response.close()
    return b"".join(chunks)[:max_bytes]


def _parse_error_response(body: bytes, status_code: int, reason: str) -> str:
    """Parse error message from a bounded response body.

    Args:
        body: The response body bytes (already bounded by _read_bounded_response).
        status_code: HTTP status code.
        reason: HTTP reason phrase.
    """
    try:
        text = body.decode("utf-8", errors="replace").strip()

        # Try to parse as JSON for structured error messages
        try:
            import json
            data = json.loads(text)
            if isinstance(data, dict) and "error" in data:
                msg = str(data.get("error_description", data["error"]))
                return msg[:200]
        except (json.JSONDecodeError, ValueError):
            pass

        # Fall back to plain text (truncated)
        if text and len(text) < 200:
            return f"HTTP {status_code}: {text}"
    except Exception:
        pass
    return f"HTTP {status_code}: {reason}"
