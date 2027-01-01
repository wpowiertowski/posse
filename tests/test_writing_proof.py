"""Tests for the signed writing history (writing_proof) and its webhook."""

import hashlib
import hmac
import json
import os
import stat
import time
from datetime import datetime, timezone
from queue import Queue

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ghost.ghost import create_app
from interactions.storage import InteractionDataStore
from writing_proof import FORMAT, ProofSigner, content_fingerprint, load_signer, record_save, verify_entries
from writing_proof.proof import GENERATED_KEY_FILENAME, GENESIS_PREVIOUS, html_to_text

POST_ID = "695c4286fc6853000152b1fc"
SECRET = "proof-test-secret"


def _post(html="<p>Hello world</p>", title="Draft", updated_at="2027-01-01T10:00:00.000Z",
          status="draft", visibility="public"):
    return {
        "id": POST_ID,
        "uuid": "8e9d1584-c983-4c44-bbc0-2796be02fa31",
        "title": title,
        "slug": "draft",
        "status": status,
        "visibility": visibility,
        "url": f"https://blog.example.com/p/8e9d1584-c983-4c44-bbc0-2796be02fa31/",
        "html": html,
        "published_at": None,
        "created_at": "2027-01-01T09:00:00.000Z",
        "updated_at": updated_at,
    }


@pytest.fixture
def store(tmp_path):
    return InteractionDataStore(str(tmp_path))


@pytest.fixture
def signer():
    return ProofSigner(Ed25519PrivateKey.generate())


# ---------------------------------------------------------------------------
# Fingerprinting
# ---------------------------------------------------------------------------

class TestFingerprint:
    def test_text_extraction_separates_blocks_not_inline(self):
        html = "<h2>Title</h2><p>foo<strong>bar</strong> baz</p><ul><li>one</li><li>two</li></ul>"
        assert html_to_text(html) == "Title foobar baz one two"

    def test_scripts_styles_dropped_and_entities_decoded(self):
        html = "<p>a &amp; b</p><script>var x = 1;</script><style>p{}</style><p>c&nbsp;d</p>"
        assert html_to_text(html) == "a & b c d"

    def test_whitespace_only_changes_keep_digest(self):
        a = content_fingerprint("Title", "<p>one two</p>\n<p>three</p>")
        b = content_fingerprint("  Title ", "<p>one   two</p><p>three</p>")
        assert a == b
        assert a["words"] == 3

    def test_title_and_body_changes_change_digest(self):
        base = content_fingerprint("Title", "<p>text</p>")
        assert content_fingerprint("Other", "<p>text</p>")["digest"] != base["digest"]
        assert content_fingerprint("Title", "<p>text!</p>")["digest"] != base["digest"]

    def test_digest_is_documented_sha256(self):
        expected = hashlib.sha256("Title\n\none two".encode()).hexdigest()
        assert content_fingerprint("Title", "<p>one</p><p>two</p>")["digest"] == expected

    def test_empty_draft(self):
        fp = content_fingerprint("", None)
        assert fp["words"] == 0
        assert fp["digest"] == hashlib.sha256(b"\n\n").hexdigest()


# ---------------------------------------------------------------------------
# Recording and verification
# ---------------------------------------------------------------------------

class TestRecordSave:
    def test_first_save_starts_chain(self, store, signer):
        result = record_save(store, signer, _post())
        assert result == {"recorded": True, "reason": "changed", "n": 1}
        [entry] = store.get_proof_entries(POST_ID)
        assert entry["format"] == FORMAT
        assert entry["previous"] == GENESIS_PREVIOUS
        assert entry["words"] == 2
        assert entry["saved"] == "2027-01-01T10:00:00.000Z"
        assert entry["recorded"].endswith("Z")
        assert verify_entries([entry], signer.public_key_bytes) == []

    def test_unchanged_content_adds_no_entry_but_updates_status(self, store, signer):
        record_save(store, signer, _post())
        result = record_save(store, signer, _post(updated_at="2027-01-01T10:05:00.000Z", status="published"))
        assert result == {"recorded": False, "reason": "unchanged", "n": 1}
        assert len(store.get_proof_entries(POST_ID)) == 1
        assert store.get_proof_post(POST_ID)["status"] == "published"

    def test_changes_link_into_a_valid_chain(self, store, signer):
        record_save(store, signer, _post("<p>one</p>", updated_at="2027-01-01T10:00:00.000Z"))
        record_save(store, signer, _post("<p>one two</p>", updated_at="2027-01-01T10:01:00.000Z"))
        record_save(store, signer, _post("<p>one two three</p>", updated_at="2027-01-01T10:02:00.000Z"))
        entries = store.get_proof_entries(POST_ID)
        assert [e["n"] for e in entries] == [1, 2, 3]
        assert [e["words"] for e in entries] == [1, 2, 3]
        assert entries[1]["previous"] == entries[0]["hash"]
        assert entries[2]["previous"] == entries[1]["hash"]
        assert verify_entries(entries, signer.public_key_bytes) == []

    def test_out_of_order_save_is_ignored(self, store, signer):
        record_save(store, signer, _post("<p>new</p>", title="New", updated_at="2027-01-01T10:05:00.000Z"))
        result = record_save(store, signer, _post("<p>old</p>", title="Old", updated_at="2027-01-01T10:00:00.000Z"))
        assert result == {"recorded": False, "reason": "stale", "n": 1}
        assert len(store.get_proof_entries(POST_ID)) == 1
        assert store.get_proof_post(POST_ID)["title"] == "New"

    def test_recorded_time_uses_utc(self, store, signer):
        now = datetime(2027, 1, 1, 12, 30, 0, 123000, tzinfo=timezone.utc)
        record_save(store, signer, _post(), now=now)
        assert store.get_proof_entries(POST_ID)[0]["recorded"] == "2027-01-01T12:30:00.123Z"


class TestVerifyEntries:
    @pytest.fixture
    def chain(self, store, signer):
        for i, text in enumerate(["a", "a b", "a b c"]):
            record_save(store, signer, _post(f"<p>{text}</p>", updated_at=f"2027-01-01T10:0{i}:00.000Z"))
        return store.get_proof_entries(POST_ID)

    def test_edited_field_breaks_hash(self, chain, signer):
        chain[1]["words"] = 99
        assert any("hash does not match" in p for p in verify_entries(chain, signer.public_key_bytes))

    def test_removed_entry_breaks_chain(self, chain, signer):
        problems = verify_entries([chain[0], chain[2]], signer.public_key_bytes)
        assert any("does not link" in p for p in problems)
        assert any("position is 3" in p for p in problems)

    def test_rehashed_forgery_fails_signature(self, chain, signer):
        from writing_proof.proof import entry_hash
        chain[2]["words"] = 1000
        chain[2]["hash"] = entry_hash(chain[2])
        assert any("signature does not verify" in p for p in verify_entries(chain, signer.public_key_bytes))

    def test_other_key_fails(self, chain):
        other = ProofSigner(Ed25519PrivateKey.generate())
        problems = verify_entries(chain, other.public_key_bytes)
        assert len([p for p in problems if "signature" in p]) == 3


# ---------------------------------------------------------------------------
# Signing key
# ---------------------------------------------------------------------------

class TestLoadSigner:
    def test_generates_private_key_once(self, tmp_path):
        first = load_signer(None, str(tmp_path))
        key_path = tmp_path / GENERATED_KEY_FILENAME
        assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600
        assert load_signer(None, str(tmp_path)).public_key_bytes == first.public_key_bytes

    def test_configured_key_file(self, tmp_path):
        key = Ed25519PrivateKey.generate()
        path = tmp_path / "key.pem"
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
        signer = load_signer(str(path), str(tmp_path / "data"))
        assert signer.public_key_bytes == key.public_key().public_bytes(serialization.Encoding.Raw,
                                                                         serialization.PublicFormat.Raw)
        assert not (tmp_path / "data" / GENERATED_KEY_FILENAME).exists()

    def test_rejects_non_ed25519_key(self, tmp_path):
        key = ec.generate_private_key(ec.SECP256R1())
        path = tmp_path / "ec.pem"
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
        with pytest.raises(ValueError):
            load_signer(str(path), str(tmp_path))

    def test_missing_configured_key_file_raises(self, tmp_path):
        with pytest.raises(OSError):
            load_signer(str(tmp_path / "missing.pem"), str(tmp_path))

    def test_public_jwk(self, signer):
        jwk = signer.public_jwk
        assert jwk["kty"] == "OKP" and jwk["crv"] == "Ed25519"
        assert jwk["kid"] == signer.key_id and len(signer.key_id) == 16


# ---------------------------------------------------------------------------
# Webhook endpoint
# ---------------------------------------------------------------------------

def _app(tmp_path, enabled=True, secret=SECRET):
    config = {
        "interactions": {"cache_directory": str(tmp_path)},
        "writing_proof": {"enabled": enabled},
        "security": {"ghost_webhook_secret": secret} if secret else {},
    }
    app = create_app(Queue(), config=config)
    app.config["TESTING"] = True
    return app


def _signed_post(client, payload, secret=SECRET):
    body = json.dumps(payload).encode()
    ts = str(int(time.time() * 1000))
    mac = hmac.new(secret.encode(), body + ts.encode(), hashlib.sha256).hexdigest()
    return client.post(
        "/webhook/ghost/post-saved",
        data=body,
        content_type="application/json",
        headers={"X-Ghost-Signature": f"sha256={mac}, t={ts}"},
    )


class TestPostSavedWebhook:
    def test_records_draft_saves(self, tmp_path):
        app = _app(tmp_path)
        with app.test_client() as client:
            r1 = _signed_post(client, {"post": {"current": _post("<p>hi</p>")}})
            r2 = _signed_post(client, {"post": {"current": _post("<p>hi there</p>",
                                                                 updated_at="2027-01-01T10:01:00.000Z")}})
        assert r1.status_code == 200 and r1.get_json()["version"] == 1
        assert r2.get_json() == {"status": "success", "post_id": POST_ID, "recorded": True,
                                 "reason": "changed", "version": 2}
        entries = InteractionDataStore(str(tmp_path)).get_proof_entries(POST_ID)
        assert verify_entries(entries, app.config["WRITING_PROOF_SIGNER"].public_key_bytes) == []

    def test_empty_new_draft(self, tmp_path):
        with _app(tmp_path).test_client() as client:
            resp = _signed_post(client, {"post": {"current": _post(html=None, title="(Untitled)")}})
        assert resp.status_code == 200 and resp.get_json()["recorded"] is True

    def test_does_not_queue_syndication(self, tmp_path):
        app = _app(tmp_path)
        with app.test_client() as client:
            _signed_post(client, {"post": {"current": _post(status="published")}})
        assert app.config["EVENTS_QUEUE"].empty()

    def test_disabled_returns_404(self, tmp_path):
        with _app(tmp_path, enabled=False).test_client() as client:
            assert _signed_post(client, {"post": {"current": _post()}}).status_code == 404

    def test_requires_webhook_secret(self, tmp_path):
        with _app(tmp_path, secret=None).test_client() as client:
            resp = client.post("/webhook/ghost/post-saved", json={"post": {"current": _post()}})
        assert resp.status_code == 503
        assert InteractionDataStore(str(tmp_path)).get_proof_entries(POST_ID) == []

    def test_rejects_bad_signature(self, tmp_path):
        with _app(tmp_path).test_client() as client:
            resp = _signed_post(client, {"post": {"current": _post()}}, secret="wrong")
        assert resp.status_code == 401

    def test_rejects_invalid_payload(self, tmp_path):
        with _app(tmp_path).test_client() as client:
            resp = _signed_post(client, {"post": {"current": {"id": POST_ID}}})
        assert resp.status_code == 400

    def test_rejects_malformed_post_id(self, tmp_path):
        payload = _post()
        payload["id"] = "not-a-ghost-id"
        with _app(tmp_path).test_client() as client:
            assert _signed_post(client, {"post": {"current": payload}}).status_code == 400

    def test_signing_key_generated_in_storage(self, tmp_path):
        _app(tmp_path)
        assert (tmp_path / GENERATED_KEY_FILENAME).exists()

    def test_post_deleted_webhook_marks_history_deleted(self, tmp_path):
        app = _app(tmp_path)
        with app.test_client() as client:
            _signed_post(client, {"post": {"current": _post(status="published")}})
            body = json.dumps({"post": {"current": {}, "previous": {"id": POST_ID, "title": "Draft"}}}).encode()
            ts = str(int(time.time() * 1000))
            mac = hmac.new(SECRET.encode(), body + ts.encode(), hashlib.sha256).hexdigest()
            resp = client.post("/webhook/ghost/post-deleted", data=body, content_type="application/json",
                               headers={"X-Ghost-Signature": f"sha256={mac}, t={ts}"})
        assert resp.status_code == 200
        store = InteractionDataStore(str(tmp_path))
        assert store.get_proof_post(POST_ID)["status"] == "deleted"
        assert len(store.get_proof_entries(POST_ID)) == 1
