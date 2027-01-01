"""Fingerprinting, signing and verification of a post's writing history.

A post's history is a chain of entries, one per Ghost save that changed the
content. Each entry holds only a fingerprint of the content, never the text:

    {
      "format": "posse-proof-v1",
      "post_id": "<ghost post id>",
      "n": 1,                          # 1-based position in the chain
      "digest": "<sha256 hex>",        # content fingerprint, see content_fingerprint()
      "words": 0,                      # word count of the body
      "saved": "<ISO 8601>",           # Ghost's updated_at for this save
      "recorded": "<ISO 8601>",        # when POSSE received the save (UTC)
      "previous": "<hash of entry n-1, or 64 zeros for n=1>",
      "hash": "<sha256 hex of the canonical JSON of the fields above>",
      "signature": "<Ed25519 signature of the 32 hash bytes, hex>"
    }

Canonical JSON is ``json.dumps(fields, sort_keys=True, separators=(",", ":"),
ensure_ascii=False)`` encoded as UTF-8, over every field except ``hash`` and
``signature``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

logger = logging.getLogger(__name__)

FORMAT = "posse-proof-v1"
GENESIS_PREVIOUS = "0" * 64
GENERATED_KEY_FILENAME = "writing_proof_ed25519.pem"

_SIGNED_FIELDS = ("format", "post_id", "n", "digest", "words", "saved", "recorded", "previous")

# Elements whose boundaries separate words. Inline elements (a, strong, em…)
# do not, so "foo<b>bar</b>" stays one word.
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "dd", "details", "div",
    "dl", "dt", "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5",
    "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
    "summary", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
})
_SKIP_TAGS = frozenset({"script", "style", "template", "noscript"})
_WHITESPACE = re.compile(r"\s+")


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self._parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        if tag in _BLOCK_TAGS:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _BLOCK_TAGS:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)

    def text(self) -> str:
        return _WHITESPACE.sub(" ", "".join(self._parts)).strip()


def html_to_text(html: Optional[str]) -> str:
    """Return the visible text of Ghost post HTML with whitespace collapsed."""
    if not html:
        return ""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    return parser.text()


def content_fingerprint(title: Optional[str], html: Optional[str]) -> Dict[str, Any]:
    """Fingerprint a post's title and body.

    The digest is SHA-256 over ``title + "\\n\\n" + body``, where both have runs
    of whitespace collapsed to one space and are trimmed, and the body is the
    text of the HTML (block elements separate words; scripts and styles are
    dropped). Ghost renders the same HTML for webhooks and the Content API, so
    a live post can be fingerprinted the same way and compared.
    """
    title_text = _WHITESPACE.sub(" ", title or "").strip()
    body_text = html_to_text(html)
    canonical = f"{title_text}\n\n{body_text}"
    return {
        "digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "words": len(body_text.split()),
    }


def _canonical_bytes(fields: Dict[str, Any]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def entry_hash(entry: Dict[str, Any]) -> str:
    """SHA-256 hex over the canonical JSON of an entry's signed fields."""
    return hashlib.sha256(_canonical_bytes({k: entry[k] for k in _SIGNED_FIELDS})).hexdigest()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class ProofSigner:
    """Signs chain entries with an Ed25519 private key."""

    def __init__(self, private_key: Ed25519PrivateKey):
        self._private_key = private_key
        self.public_key_bytes = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )

    @property
    def key_id(self) -> str:
        """Short, stable identifier of the public key (first 16 hex of its SHA-256)."""
        return hashlib.sha256(self.public_key_bytes).hexdigest()[:16]

    @property
    def public_jwk(self) -> Dict[str, Any]:
        return {"kty": "OKP", "crv": "Ed25519", "x": _b64url(self.public_key_bytes), "kid": self.key_id}

    def sign_entry(self, fields: Dict[str, Any]) -> Dict[str, Any]:
        """Return a complete entry: the given fields plus ``hash`` and ``signature``."""
        entry = {k: fields[k] for k in _SIGNED_FIELDS}
        digest_hex = entry_hash(entry)
        entry["hash"] = digest_hex
        entry["signature"] = self._private_key.sign(bytes.fromhex(digest_hex)).hex()
        return entry


def load_signer(key_file: Optional[str], storage_path: str) -> ProofSigner:
    """Load the signing key, generating one on first use when none is configured.

    With ``key_file`` set, the file must hold a PEM Ed25519 private key.
    Without it, the key lives at ``<storage_path>/writing_proof_ed25519.pem``
    and is created (mode 0600) the first time. Losing this key means new
    entries are signed by a different key, so keep it with the database.
    """
    if key_file:
        with open(key_file, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("writing_proof.signing_key_file is not an Ed25519 private key")
        return ProofSigner(key)

    path = os.path.join(storage_path, GENERATED_KEY_FILENAME)
    if not os.path.exists(path):
        os.makedirs(storage_path, exist_ok=True)
        pem = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass  # Another process created it first; load theirs below.
        else:
            with os.fdopen(fd, "wb") as f:
                f.write(pem)
            logger.info("Generated a new writing proof signing key at %s", path)
    return load_signer(path, storage_path)


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def record_save(store: Any, signer: ProofSigner, post: Dict[str, Any],
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """Record one Ghost save of ``post`` (the webhook's ``post.current``).

    Returns ``{"recorded": bool, "reason": str, "n": int}``, where ``n`` is the
    latest chain position for the post after this call. A save whose content
    fingerprint matches the latest entry adds nothing; a save older than the
    latest entry (a webhook delivered out of order) is ignored entirely.
    """
    post_id = post["id"]
    saved = post.get("updated_at") or ""
    fingerprint = content_fingerprint(post.get("title"), post.get("html"))
    recorded = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    with store.transaction():
        last = store.get_last_proof_entry(post_id)
        if last:
            last_saved, this_saved = _parse_time(last["saved"]), _parse_time(saved)
            if last_saved and this_saved and this_saved < last_saved:
                return {"recorded": False, "reason": "stale", "n": last["n"]}

        store.put_proof_post({
            "post_id": post_id,
            "title": post.get("title") or "",
            "url": post.get("url") or "",
            "status": post.get("status") or "",
            "visibility": post.get("visibility") or "",
            "updated_at": saved,
        })

        if last and last["digest"] == fingerprint["digest"]:
            return {"recorded": False, "reason": "unchanged", "n": last["n"]}

        entry = signer.sign_entry({
            "format": FORMAT,
            "post_id": post_id,
            "n": last["n"] + 1 if last else 1,
            "digest": fingerprint["digest"],
            "words": fingerprint["words"],
            "saved": saved,
            "recorded": recorded.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "previous": last["hash"] if last else GENESIS_PREVIOUS,
        })
        store.insert_proof_entry(entry)
        return {"recorded": True, "reason": "changed", "n": entry["n"]}


def verify_entries(entries: List[Dict[str, Any]], public_key_bytes: bytes) -> List[str]:
    """Check a chain end to end. Returns a list of problems; empty means valid.

    Checks that positions run 1..N, each entry links to the previous hash,
    each hash matches the entry's fields, and each signature verifies.
    """
    problems: List[str] = []
    public_key = Ed25519PublicKey.from_public_bytes(public_key_bytes)
    previous = GENESIS_PREVIOUS
    for index, entry in enumerate(entries, start=1):
        n = entry.get("n")
        if n != index:
            problems.append(f"entry {index}: position is {n}, expected {index}")
        if entry.get("format") != FORMAT:
            problems.append(f"entry {index}: unknown format {entry.get('format')!r}")
        if entry.get("previous") != previous:
            problems.append(f"entry {index}: does not link to the previous entry")
        try:
            expected_hash = entry_hash(entry)
        except KeyError as e:
            problems.append(f"entry {index}: missing field {e.args[0]}")
            previous = entry.get("hash", "")
            continue
        if entry.get("hash") != expected_hash:
            problems.append(f"entry {index}: hash does not match its contents")
        try:
            public_key.verify(bytes.fromhex(entry.get("signature", "")), bytes.fromhex(expected_hash))
        except (InvalidSignature, ValueError):
            problems.append(f"entry {index}: signature does not verify")
        previous = entry.get("hash", "")
    return problems
