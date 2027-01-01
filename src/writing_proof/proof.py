"""Fingerprinting, signing and verification of a post's writing history.

A post's history is a chain of entries, one per Ghost save that changed the
content. Each entry holds only a salted fingerprint of the content, never the
text:

    {
      "format": "posse-proof-v1",
      "post_id": "<ghost post id>",
      "n": 1,                          # 1-based position in the chain
      "key_id": "<16 hex>",            # which signing key signed this entry
      "digest": "<sha256 hex>",        # salted content fingerprint, see fingerprint()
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

Each entry also has a random ``salt`` that is stored but not signed. Only the
latest entry's salt is ever published, so the latest digest can be checked
against the live post while earlier, unpublished versions can't be confirmed
by guessing their text.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Mapping, Optional

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

logger = logging.getLogger(__name__)

FORMAT = "posse-proof-v1"
GENESIS_PREVIOUS = "0" * 64
GENERATED_KEY_FILENAME = "writing_proof_ed25519.pem"
SALT_BYTES = 32

SIGNED_FIELDS = ("format", "post_id", "n", "key_id", "digest", "words", "saved", "recorded", "previous")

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


def canonical_content(title: Optional[str], html: Optional[str]) -> Dict[str, Any]:
    """The canonical content string of a post and its body word count.

    ``title + "\\n\\n" + body``, where both have runs of whitespace collapsed
    to one space and are trimmed, and the body is the text of the HTML (block
    elements separate words; scripts and styles are dropped). Ghost renders
    the same HTML for webhooks and the Content API, so the live post can be
    canonicalized the same way.
    """
    title_text = _WHITESPACE.sub(" ", title or "").strip()
    body_text = html_to_text(html)
    return {"text": f"{title_text}\n\n{body_text}", "words": len(body_text.split())}


def salted_digest(salt_hex: str, canonical_text: str) -> str:
    """SHA-256 hex of the salt bytes followed by the UTF-8 canonical content."""
    return hashlib.sha256(bytes.fromhex(salt_hex) + canonical_text.encode("utf-8")).hexdigest()


def fingerprint(title: Optional[str], html: Optional[str], salt_hex: str) -> Dict[str, Any]:
    """Salted fingerprint of a post: ``{"digest": ..., "words": ...}``."""
    content = canonical_content(title, html)
    return {"digest": salted_digest(salt_hex, content["text"]), "words": content["words"]}


def _canonical_bytes(fields: Dict[str, Any]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def entry_hash(entry: Mapping[str, Any]) -> str:
    """SHA-256 hex over the canonical JSON of an entry's signed fields."""
    return hashlib.sha256(_canonical_bytes({k: entry[k] for k in SIGNED_FIELDS})).hexdigest()


def key_id_for(public_key_bytes: bytes) -> str:
    """Short, stable identifier of a public key: first 16 hex of its SHA-256."""
    return hashlib.sha256(public_key_bytes).hexdigest()[:16]


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def public_jwk(public_key_bytes: bytes) -> Dict[str, Any]:
    """A raw Ed25519 public key as a JWK, with its key id as ``kid``."""
    return {"kty": "OKP", "crv": "Ed25519", "x": _b64url(public_key_bytes), "kid": key_id_for(public_key_bytes)}


class ProofSigner:
    """Signs chain entries with an Ed25519 private key."""

    def __init__(self, private_key: Ed25519PrivateKey):
        self._private_key = private_key
        self.public_key_bytes = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.key_id = key_id_for(self.public_key_bytes)

    @property
    def public_jwk(self) -> Dict[str, Any]:
        return public_jwk(self.public_key_bytes)

    def sign_entry(self, fields: Mapping[str, Any]) -> Dict[str, Any]:
        """Return the signed fields plus ``hash`` and ``signature``."""
        entry = {k: fields[k] for k in SIGNED_FIELDS}
        digest_hex = entry_hash(entry)
        entry["hash"] = digest_hex
        entry["signature"] = self._private_key.sign(bytes.fromhex(digest_hex)).hex()
        return entry


def _load_key_file(path: str) -> ProofSigner:
    try:
        with open(path, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
    except (TypeError, ValueError, UnsupportedAlgorithm) as e:
        # TypeError: the key is passphrase-protected.
        raise ValueError(f"{path} is not an unencrypted PEM private key: {e}") from e
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(f"{path} is not an Ed25519 private key")
    return ProofSigner(key)


def load_signer(key_file: Optional[str], storage_path: str) -> ProofSigner:
    """Load the signing key, generating one on first use when none is configured.

    With ``key_file`` set, the file must hold an unencrypted PEM Ed25519
    private key. Without it, the key lives at
    ``<storage_path>/writing_proof_ed25519.pem`` and is created (mode 0600)
    the first time. Raises OSError or ValueError when the key can't be used.
    """
    if key_file:
        return _load_key_file(key_file)

    path = os.path.join(storage_path, GENERATED_KEY_FILENAME)
    if not os.path.exists(path):
        os.makedirs(storage_path, exist_ok=True)
        pem = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        # Write a complete file under a temporary name, then link it into
        # place: the link fails if another process got there first, and no
        # reader ever sees a half-written key.
        fd, tmp_path = tempfile.mkstemp(dir=storage_path, prefix=".writing_proof_key.")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(pem)
            os.link(tmp_path, path)
            logger.info("Generated a new writing proof signing key at %s", path)
        except FileExistsError:
            pass  # Another process created it first; load theirs below.
        finally:
            os.unlink(tmp_path)
    return _load_key_file(path)


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _is_older(value: Optional[str], than: Optional[str]) -> bool:
    a, b = _parse_time(value), _parse_time(than)
    return bool(a and b and a < b)


def record_save(store: Any, signer: ProofSigner, post: Dict[str, Any],
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """Record one Ghost save of ``post`` (the webhook's ``post.current``).

    Returns ``{"recorded": bool, "reason": str, "n": int}``, where ``n`` is the
    latest chain position for the post after this call (0 when it has none).

    - ``deleted``: the post was deleted in Ghost; nothing changes.
    - ``stale``: the save is older than the latest entry or the latest status
      POSSE knows of (a webhook delivered late or retried); nothing changes.
    - ``unchanged``: the content matches the latest entry; only the post's
      status record is updated.
    - ``changed``: a new entry is appended.
    """
    post_id = post["id"]
    saved = post.get("updated_at") or ""
    content = canonical_content(post.get("title"), post.get("html"))
    recorded = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    with store.transaction():
        last = store.get_last_proof_entry(post_id)
        last_n = last["n"] if last else 0
        known = store.get_proof_post(post_id)
        if known and known["status"] == "deleted":
            return {"recorded": False, "reason": "deleted", "n": last_n}
        if (last and _is_older(saved, last["saved"])) or (known and _is_older(saved, known["updated_at"])):
            return {"recorded": False, "reason": "stale", "n": last_n}

        store.put_proof_post({
            "post_id": post_id,
            "title": post.get("title") or "",
            "url": post.get("url") or "",
            "status": post.get("status") or "",
            "visibility": post.get("visibility") or "",
            "updated_at": saved,
        })

        if last and salted_digest(last["salt"], content["text"]) == last["digest"]:
            return {"recorded": False, "reason": "unchanged", "n": last_n}

        salt = secrets.token_hex(SALT_BYTES)
        store.put_proof_key(signer.key_id, signer.public_key_bytes.hex())
        entry = signer.sign_entry({
            "format": FORMAT,
            "post_id": post_id,
            "n": last_n + 1,
            "key_id": signer.key_id,
            "digest": salted_digest(salt, content["text"]),
            "words": content["words"],
            "saved": saved,
            "recorded": recorded.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "previous": last["hash"] if last else GENESIS_PREVIOUS,
        })
        entry["salt"] = salt
        store.insert_proof_entry(entry)
        return {"recorded": True, "reason": "changed", "n": entry["n"]}


def verify_entries(entries: List[Mapping[str, Any]], public_keys: Mapping[str, bytes]) -> List[str]:
    """Check a chain end to end. Returns a list of problems; empty means valid.

    ``public_keys`` maps key ids to raw Ed25519 public keys. Checks that
    positions run 1..N, each entry links to the previous hash, each hash
    matches the entry's fields, and each signature verifies with the key the
    entry names (whose id must match the key itself). It can't tell whether
    entries were dropped from the end of the chain.
    """
    problems: List[str] = []
    loaded: Dict[str, Ed25519PublicKey] = {}
    for key_id, raw in public_keys.items():
        if key_id_for(raw) == key_id:
            loaded[key_id] = Ed25519PublicKey.from_public_bytes(raw)
        else:
            problems.append(f"key {key_id}: id does not match the key")

    previous = GENESIS_PREVIOUS
    for index, entry in enumerate(entries, start=1):
        if entry.get("n") != index:
            problems.append(f"entry {index}: position is {entry.get('n')}, expected {index}")
        if entry.get("format") != FORMAT:
            problems.append(f"entry {index}: unknown format {entry.get('format')!r}")
        if entry.get("previous") != previous:
            problems.append(f"entry {index}: does not link to the previous entry")
        previous = entry.get("hash", "")
        try:
            expected_hash = entry_hash(entry)
        except KeyError as e:
            problems.append(f"entry {index}: missing field {e.args[0]}")
            continue
        if entry.get("hash") != expected_hash:
            problems.append(f"entry {index}: hash does not match its contents")
        key = loaded.get(entry.get("key_id"))
        if key is None:
            problems.append(f"entry {index}: signing key {entry.get('key_id')!r} is unknown")
            continue
        try:
            key.verify(bytes.fromhex(entry.get("signature", "")), bytes.fromhex(expected_hash))
        except (InvalidSignature, ValueError):
            problems.append(f"entry {index}: signature does not verify")
    return problems
