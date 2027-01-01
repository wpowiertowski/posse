"""Fingerprinting, signing and verification of a post's writing history.

A post's history is a chain of entries, one per Ghost save that changed the
content. Each entry holds only a salted fingerprint of the content, never the
text:

    {
      "format": "posse-proof-v1",
      "post_id": "<ghost post id>",
      "n": 1,                          # 1-based position in the chain
      "key_id": "<32 hex>",            # which signing key signed this entry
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
by guessing their text. Entries also keep, privately, a salted digest of the
content they replaced (``replaced``), used to spot an older save that arrives
late with the same timestamp.

Inspired by Mat Duggan's provenance-worker:
https://gitlab.com/matdevdug/minimal-ghost-theme/-/tree/main/provenance-worker
(see https://matduggan.com/how-can-i-prove-this-wasnt-written-by-an-llm/).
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
from datetime import datetime, timedelta, timezone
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
KEY_ID_HEX_CHARS = 32  # 128 bits: long enough to pin a key by its id
# Ghost wraps cards shown only to some visitors in these comments. The
# anonymous Content API leaves such blocks out, so the live post can't be
# compared with a save that contains one.
GATED_BLOCK_MARKER = "<!--kg-gated-block:begin"

SIGNED_FIELDS = ("format", "post_id", "n", "key_id", "digest", "words", "saved", "recorded", "previous")
# What the public log holds of each entry. The latest entry also carries its
# salt; nothing else stored with an entry is ever published.
PUBLISHED_ENTRY_FIELDS = SIGNED_FIELDS + ("hash", "signature")

# Elements whose boundaries separate words. Inline elements (a, strong, em…)
# do not, so "foo<b>bar</b>" stays one word.
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "dd", "details", "div",
    "dl", "dt", "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5",
    "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
    "summary", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
})
_SKIP_TAGS = frozenset({"script", "style", "template", "noscript"})
# A save this long after POSSE recorded a deletion means the post exists
# again in Ghost (allows for clock differences between Ghost and POSSE).
REVIVE_AFTER = timedelta(minutes=1)
_WHITESPACE = re.compile(r"\s+")


class _TextExtractor(HTMLParser):
    """Visible text of HTML.

    Text inside skipped elements is dropped once the element closes. If one
    is never closed, its text counts after all, so the rest of the post
    can't drop out of the fingerprint.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: List[str] = []
        self._skipped: List[str] = []
        self._skip_depth = 0

    def _out(self) -> List[str]:
        return self._skipped if self._skip_depth else self._parts

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self._out().append(" ")

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        if tag in _BLOCK_TAGS:
            self._out().append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            if not self._skip_depth:
                self._skipped.clear()
        elif tag in _BLOCK_TAGS:
            self._out().append(" ")

    def handle_data(self, data: str) -> None:
        self._out().append(data)

    def text(self) -> str:
        parts = self._parts + ([" "] + self._skipped if self._skip_depth else [])
        return _WHITESPACE.sub(" ", "".join(parts)).strip()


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
    """Stable identifier of a public key: first 32 hex (128 bits) of its SHA-256."""
    return hashlib.sha256(public_key_bytes).hexdigest()[:KEY_ID_HEX_CHARS]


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
        _write_new_key(path, pem)
    return _load_key_file(path)


def _write_new_key(path: str, pem: bytes) -> None:
    """Create ``path`` (mode 0600) holding ``pem``, unless it already exists.

    Writes a complete file under a temporary name, then links it into place:
    the link fails if another process got there first, and no reader ever sees
    a half-written key. Where the filesystem has no hard links, falls back to
    an exclusive create.
    """
    directory = os.path.dirname(path)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".writing_proof_key.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(pem)
        try:
            os.link(tmp_path, path)
        except FileExistsError:
            return  # Another process created it first; the caller loads theirs.
        except OSError:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(pem)
            except BaseException:
                os.unlink(path)  # An empty key file would block every later start.
                raise
        logger.info("Generated a new writing proof signing key at %s", path)
    finally:
        os.unlink(tmp_path)


def parse_time(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO 8601 timestamp (naive means UTC), or None if it doesn't parse."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _is_older(value: Optional[str], than: Optional[str]) -> bool:
    a, b = parse_time(value), parse_time(than)
    return bool(a and b and a < b)


def _replaced_text(post: Mapping[str, Any], previous: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Canonical content this save replaced, from the webhook's ``post.previous``.

    Ghost's ``previous`` holds only the fields that changed, so unchanged ones
    come from the current post. None when neither the title nor the HTML is in
    it.
    """
    if not isinstance(previous, Mapping) or not ("title" in previous or "html" in previous):
        return None
    title = previous["title"] if "title" in previous else post.get("title")
    html = previous["html"] if "html" in previous else post.get("html")
    if not (title is None or isinstance(title, str)) or not (html is None or isinstance(html, str)):
        return None
    return canonical_content(title, html)["text"]


def record_save(store: Any, signer: ProofSigner, post: Dict[str, Any],
                previous: Optional[Mapping[str, Any]] = None,
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """Record one Ghost save of ``post`` (the webhook's ``post.current``).

    ``previous`` is the webhook's ``post.previous``, if any. Returns
    ``{"recorded": bool, "reason": str, "n": int}``, where ``n`` is the latest
    chain position for the post after this call (0 when it has none).

    - ``deleted``: the post was deleted in Ghost, and this save isn't from
      more than a minute after POSSE learned of it; nothing changes.
    - ``stale``: the save is older than the latest entry or the latest status
      POSSE knows of (a webhook delivered late or retried), or it has the
      latest entry's timestamp and the content that entry replaced, without
      replacing that entry's content itself, or it has the timestamp POSSE
      holds but didn't start from the status and visibility POSSE holds;
      nothing changes.
    - ``unchanged``: the content matches the latest entry; only the post's
      status record is updated.
    - ``changed``: a new entry is appended.

    The post's title and URL are kept only while it is published and public,
    so nothing of a draft's text is stored.
    """
    post_id = post["id"]
    saved = post.get("updated_at") or ""
    html = post.get("html") or ""
    content = canonical_content(post.get("title"), html)
    recorded = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    status = post.get("status") or ""
    visibility = post.get("visibility") or ""
    public = status == "published" and visibility == "public"

    # store.transaction() is an in-process lock: this read-check-append is
    # safe because POSSE runs one worker process (gunicorn_config.py). With
    # more, it would need a BEGIN IMMEDIATE transaction around it.
    with store.transaction():
        last = store.get_last_proof_entry(post_id)
        last_n = last["n"] if last else 0
        known = store.get_proof_post(post_id, raise_errors=True)
        if known and known["status"] == "deleted":
            # A save made well after the deletion means the post exists again
            # (Ghost reports some changes, such as turning a post into a page
            # and back, as deletions); anything else is a late delivery.
            deleted_at, this_save = parse_time(known.get("deleted_at")), parse_time(saved)
            if not (deleted_at and this_save and this_save > deleted_at + REVIVE_AFTER):
                return {"recorded": False, "reason": "deleted", "n": last_n}
        if (last and _is_older(saved, last["saved"])) or (known and _is_older(saved, known["updated_at"])):
            return {"recorded": False, "reason": "stale", "n": last_n}
        replaced_text = _replaced_text(post, previous)
        if (last and last["replaced"] and last["replaced"] != last["digest"]
                and parse_time(saved) == parse_time(last["saved"])
                and salted_digest(last["salt"], content["text"]) == last["replaced"]
                and not (replaced_text is not None
                         and salted_digest(last["salt"], replaced_text) == last["digest"])):
            # Same second, and this is the content the latest entry replaced,
            # and it doesn't itself replace the latest entry (which would make
            # it a genuine revert): an older save arriving late.
            return {"recorded": False, "reason": "stale", "n": last_n}
        if (known and known["status"] != "deleted" and isinstance(previous, Mapping)
                and parse_time(saved) == parse_time(known["updated_at"])
                and (previous.get("status", status) != known["status"]
                     or previous.get("visibility", visibility) != known["visibility"])):
            # Same second, but this save didn't start from the status POSSE
            # holds (Ghost's previous lists only fields that changed): an
            # older save arriving late, whose status must not win.
            return {"recorded": False, "reason": "stale", "n": last_n}

        post_record = {
            "post_id": post_id,
            "title": (post.get("title") or "") if public else "",
            "url": (post.get("url") or "") if public else "",
            "status": status,
            "visibility": visibility,
            "updated_at": saved,
            "gated": GATED_BLOCK_MARKER in html,
        }

        if last and salted_digest(last["salt"], content["text"]) == last["digest"]:
            store.put_proof_post(post_record)
            return {"recorded": False, "reason": "unchanged", "n": last_n}

        salt = secrets.token_hex(SALT_BYTES)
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
        entry["replaced"] = None if replaced_text is None else salted_digest(salt, replaced_text)
        store.record_proof_version(post_record, signer.key_id, signer.public_key_bytes.hex(), entry)
        return {"recorded": True, "reason": "changed", "n": entry["n"]}


def verify_entries(entries: List[Mapping[str, Any]], public_keys: Mapping[str, bytes]) -> List[str]:
    """Check a chain end to end. Returns a list of problems; empty means valid.

    ``public_keys`` maps key ids to raw Ed25519 public keys: the keys the
    caller trusts. Checks that positions run 1..N, each entry links to the
    previous hash, each hash matches the entry's fields, and each signature
    verifies with the key the entry names (whose id must match the key
    itself). Keys no entry names are ignored. It can't tell whether entries
    were dropped from the end of the chain.
    """
    problems: List[str] = []
    loaded: Dict[str, Ed25519PublicKey] = {}
    for key_id in sorted({e.get("key_id") for e in entries if e.get("key_id") in public_keys}):
        raw = public_keys[key_id]
        try:
            if key_id_for(raw) != key_id:
                raise ValueError("id does not match the key")
            loaded[key_id] = Ed25519PublicKey.from_public_bytes(raw)
        except (TypeError, ValueError):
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
            problems.append(f"entry {index}: signing key {entry.get('key_id')!r} is unknown or not trusted")
            continue
        try:
            key.verify(bytes.fromhex(entry.get("signature", "")), bytes.fromhex(expected_hash))
        except (InvalidSignature, ValueError):
            problems.append(f"entry {index}: signature does not verify")
    return problems


def chain_fingerprint(entries: List[Mapping[str, Any]]) -> str:
    """SHA-256 over every entry's signed fields, hash and signature.

    Any change to a stored entry changes it, so a verification result can be
    cached under it without re-checking every signature on each request.
    """
    digest = hashlib.sha256()
    for entry in entries:
        fields = {k: entry.get(k) for k in SIGNED_FIELDS + ("hash", "signature")}
        digest.update(_canonical_bytes(fields) + b"\n")
    return digest.hexdigest()


def summarize(entries: List[Mapping[str, Any]], verified: bool,
              live_text: Optional[str]) -> Dict[str, Any]:
    """Summarize a non-empty chain for display.

    ``verified`` is the result of verify_entries against the trusted keys.
    ``live_match`` compares the latest fingerprint with ``live_text`` (the
    live post's canonical content, see canonical_content) under the latest
    entry's salt, or is None when the live post couldn't be compared.
    """
    first, last = entries[0], entries[-1]
    return {
        "format": FORMAT,
        "versions": len(entries),
        "words": last["words"],
        "first_saved": first["saved"],
        "last_saved": last["saved"],
        "first_recorded": first["recorded"],
        "last_recorded": last["recorded"],
        "verified": verified,
        "live_match": None if live_text is None else salted_digest(last["salt"], live_text) == last["digest"],
    }
