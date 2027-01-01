"""Tests for the signed writing history (writing_proof), its webhook and API."""

import base64
import hashlib
import hmac
import json
import os
import stat
import time
from datetime import datetime, timezone
from queue import Queue
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ghost.ghost import create_app
from ghost.ghost_api import GhostAPIUnavailable, GhostContentAPIClient, GhostPostNotFound
from interactions.storage import InteractionDataStore
from writing_proof import (
    FORMAT,
    ProofSigner,
    canonical_content,
    fingerprint,
    load_signer,
    record_save,
    salted_digest,
    verify_entries,
)
from writing_proof.proof import GENERATED_KEY_FILENAME, GENESIS_PREVIOUS, entry_hash, html_to_text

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


def _keys(*signers):
    return {s.key_id: s.public_key_bytes for s in signers}


SALT = "ab" * 32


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

    def test_unclosed_skipped_element_keeps_the_rest(self):
        # An author's HTML card that never closes its <noscript> must not
        # take the rest of the post out of the fingerprint.
        html = "<p>intro</p><noscript><p>fallback</p><p>rest of the post</p>"
        assert html_to_text(html) == "intro fallback rest of the post"
        assert html_to_text("<p>a</p><noscript>x</noscript><p>b</p>") == "a b"

    def test_whitespace_only_changes_keep_digest(self):
        a = fingerprint("Title", "<p>one two</p>\n<p>three</p>", SALT)
        b = fingerprint("  Title ", "<p>one   two</p><p>three</p>", SALT)
        assert a == b
        assert a["words"] == 3

    def test_title_and_body_changes_change_digest(self):
        base = fingerprint("Title", "<p>text</p>", SALT)
        assert fingerprint("Other", "<p>text</p>", SALT)["digest"] != base["digest"]
        assert fingerprint("Title", "<p>text!</p>", SALT)["digest"] != base["digest"]

    def test_salt_changes_digest(self):
        assert fingerprint("T", "<p>x</p>", SALT)["digest"] != fingerprint("T", "<p>x</p>", "cd" * 32)["digest"]

    def test_digest_is_documented_salted_sha256(self):
        expected = hashlib.sha256(bytes.fromhex(SALT) + "Title\n\none two".encode()).hexdigest()
        assert canonical_content("Title", "<p>one</p><p>two</p>")["text"] == "Title\n\none two"
        assert fingerprint("Title", "<p>one</p><p>two</p>", SALT)["digest"] == expected
        assert salted_digest(SALT, "Title\n\none two") == expected

    def test_empty_draft(self):
        fp = fingerprint("", None, SALT)
        assert fp["words"] == 0
        assert fp["digest"] == hashlib.sha256(bytes.fromhex(SALT) + b"\n\n").hexdigest()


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
        assert entry["key_id"] == signer.key_id
        assert entry["digest"] == salted_digest(entry["salt"], "Draft\n\nHello world")
        assert verify_entries([entry], _keys(signer)) == []
        assert store.get_proof_keys() == _keys(signer)

    def test_each_entry_has_its_own_salt(self, store, signer):
        record_save(store, signer, _post("<p>one</p>"))
        record_save(store, signer, _post("<p>two</p>", updated_at="2027-01-01T10:01:00.000Z"))
        salts = [e["salt"] for e in store.get_proof_entries(POST_ID)]
        assert len(set(salts)) == 2 and all(len(bytes.fromhex(x)) == 32 for x in salts)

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
        assert verify_entries(entries, _keys(signer)) == []

    def test_out_of_order_save_is_ignored(self, store, signer):
        record_save(store, signer, _post("<p>new</p>", title="New", updated_at="2027-01-01T10:05:00.000Z",
                                         status="published"))
        result = record_save(store, signer, _post("<p>old</p>", title="Old", updated_at="2027-01-01T10:00:00.000Z",
                                                  status="published"))
        assert result == {"recorded": False, "reason": "stale", "n": 1}
        assert len(store.get_proof_entries(POST_ID)) == 1
        assert store.get_proof_post(POST_ID)["title"] == "New"

    def test_late_save_cannot_roll_back_status(self, store, signer):
        # Published at 10:05 with the same content, then a draft save from
        # 10:03 arrives late: the post must stay published.
        record_save(store, signer, _post(updated_at="2027-01-01T10:00:00.000Z"))
        record_save(store, signer, _post(updated_at="2027-01-01T10:05:00.000Z", status="published"))
        result = record_save(store, signer, _post(updated_at="2027-01-01T10:03:00.000Z", status="draft"))
        assert result["reason"] == "stale"
        assert store.get_proof_post(POST_ID)["status"] == "published"

    def test_save_after_delete_is_ignored(self, store, signer):
        record_save(store, signer, _post(status="published"))
        store.mark_proof_post_deleted(POST_ID, "2027-01-01T11:00:30.000Z")
        # Made before the deletion, or within a minute of it: a late delivery.
        for updated_at in ("2027-01-01T11:00:00.000Z", "2027-01-01T11:01:20.000Z"):
            result = record_save(store, signer, _post("<p>new</p>", updated_at=updated_at, status="published"))
            assert result == {"recorded": False, "reason": "deleted", "n": 1}
        assert store.get_proof_post(POST_ID)["status"] == "deleted"
        assert len(store.get_proof_entries(POST_ID)) == 1

    def test_save_well_after_delete_revives_history(self, store, signer):
        # Ghost reports some changes (a post turned into a page and back) as
        # deletions; a save made after that means the post exists again.
        record_save(store, signer, _post(status="published"))
        store.mark_proof_post_deleted(POST_ID, "2027-01-01T11:00:00.000Z")
        result = record_save(store, signer, _post("<p>back</p>", updated_at="2027-01-01T11:05:00.000Z",
                                                  status="published"))
        assert result == {"recorded": True, "reason": "changed", "n": 2}
        assert store.get_proof_post(POST_ID)["status"] == "published"

    def test_key_change_keeps_history_verifiable(self, store, signer):
        other = ProofSigner(Ed25519PrivateKey.generate())
        record_save(store, signer, _post("<p>one</p>"))
        record_save(store, other, _post("<p>two</p>", updated_at="2027-01-01T10:01:00.000Z"))
        entries = store.get_proof_entries(POST_ID)
        assert [e["key_id"] for e in entries] == [signer.key_id, other.key_id]
        assert store.get_proof_keys() == _keys(signer, other)
        assert verify_entries(entries, store.get_proof_keys()) == []

    def test_same_second_late_save_of_replaced_content_is_stale(self, store, signer):
        # Two saves in one second, delivered newest first: the older one is
        # the content the newer one replaced.
        t = "2027-01-01T10:00:05.000Z"
        record_save(store, signer, _post("<p>one two</p>", updated_at=t), previous={"html": "<p>one</p>"})
        result = record_save(store, signer, _post("<p>one</p>", updated_at=t), previous={"html": ""})
        assert result == {"recorded": False, "reason": "stale", "n": 1}

    def test_same_second_revert_is_recorded(self, store, signer):
        # X, then Y, then X again within one second, delivered in order.
        t = "2027-01-01T10:00:05.000Z"
        record_save(store, signer, _post("<p>x</p>", updated_at=t), previous={"html": ""})
        record_save(store, signer, _post("<p>y</p>", updated_at=t), previous={"html": "<p>x</p>"})
        result = record_save(store, signer, _post("<p>x</p>", updated_at=t), previous={"html": "<p>y</p>"})
        assert result == {"recorded": True, "reason": "changed", "n": 3}

    def test_status_does_not_move_ahead_of_a_failed_entry(self, store, signer):
        import sqlite3
        record_save(store, signer, _post("<p>draft</p>"))
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("CREATE TRIGGER fail_insert BEFORE INSERT ON writing_proof_entries "
                         "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        with pytest.raises(sqlite3.Error):
            record_save(store, signer, _post("<p>final</p>", updated_at="2027-01-01T10:01:00.000Z",
                                             status="published"))
        assert store.get_proof_post(POST_ID)["status"] == "draft"
        assert len(store.get_proof_entries(POST_ID)) == 1

    def test_read_error_fails_instead_of_skipping_checks(self, store, signer, monkeypatch):
        import sqlite3
        record_save(store, signer, _post(status="published"))
        store.mark_proof_post_deleted(POST_ID, "2027-01-01T12:00:00.000Z")
        real = store._connect
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 2:  # the status-record read inside record_save
                raise sqlite3.OperationalError("database is locked")
            return real()
        monkeypatch.setattr(store, "_connect", flaky)
        with pytest.raises(sqlite3.Error):
            record_save(store, signer, _post("<p>new</p>", updated_at="2027-01-01T11:00:00.000Z",
                                             status="published"))
        monkeypatch.setattr(store, "_connect", real)
        assert store.get_proof_post(POST_ID)["status"] == "deleted"

    def test_same_second_status_change_delivered_late_is_stale(self, store, signer):
        # In one second: edit A->B (still published), then unpublish. The
        # unpublish arrives first; the edit must not republish the post.
        t = "2027-01-01T10:00:05.000Z"
        record_save(store, signer, _post("<p>a</p>", updated_at="2027-01-01T10:00:00.000Z", status="published"))
        unpublish = record_save(store, signer, _post("<p>b</p>", updated_at=t, status="draft"),
                                previous={"html": "<p>a</p>", "status": "published"})
        assert unpublish["reason"] == "changed"
        edit = record_save(store, signer, _post("<p>b</p>", updated_at=t, status="published"),
                           previous={"html": "<p>a</p>"})
        assert edit["reason"] == "stale"
        assert store.get_proof_post(POST_ID)["status"] == "draft"

    def test_same_second_status_change_in_order_is_accepted(self, store, signer):
        t = "2027-01-01T10:00:05.000Z"
        record_save(store, signer, _post("<p>a</p>", updated_at="2027-01-01T10:00:00.000Z", status="published"))
        record_save(store, signer, _post("<p>b</p>", updated_at=t, status="published"), previous={"html": "<p>a</p>"})
        result = record_save(store, signer, _post("<p>b</p>", updated_at=t, status="draft"),
                             previous={"status": "published"})
        assert result["reason"] == "unchanged"
        assert store.get_proof_post(POST_ID)["status"] == "draft"

    def test_same_second_save_without_previous_is_recorded(self, store, signer):
        t = "2027-01-01T10:00:05.000Z"
        record_save(store, signer, _post("<p>one</p>", updated_at=t))
        assert record_save(store, signer, _post("<p>one two</p>", updated_at=t))["reason"] == "changed"

    def test_replaced_digest_uses_current_fields_missing_from_previous(self, store, signer):
        record_save(store, signer, _post("<p>new</p>", title="T"), previous={"html": "<p>old</p>"})
        [entry] = store.get_proof_entries(POST_ID)
        assert entry["replaced"] == salted_digest(entry["salt"], "T\n\nold")

    def test_delete_before_any_record_blocks_later_saves(self, store, signer):
        store.mark_proof_post_deleted(POST_ID, "2027-01-01T12:00:00.000Z")
        result = record_save(store, signer, _post(status="published"))
        assert result == {"recorded": False, "reason": "deleted", "n": 0}
        assert store.get_proof_entries(POST_ID) == []

    def test_draft_title_and_url_are_not_stored(self, store, signer):
        record_save(store, signer, _post(title="Secret draft title"))
        post = store.get_proof_post(POST_ID)
        assert post["title"] == "" and post["url"] == ""
        record_save(store, signer, _post(title="Public title", updated_at="2027-01-01T10:01:00.000Z",
                                         status="published"))
        post = store.get_proof_post(POST_ID)
        assert post["title"] == "Public title" and post["url"].startswith("https://")

    def test_gated_content_is_flagged(self, store, signer):
        record_save(store, signer, _post('<p>a</p><!--kg-gated-block:begin nonMember:false-->'
                                         '<p>b</p><!--kg-gated-block:end-->'))
        assert store.get_proof_post(POST_ID)["gated"] is True
        record_save(store, signer, _post("<p>a</p>", updated_at="2027-01-01T10:01:00.000Z"))
        assert store.get_proof_post(POST_ID)["gated"] is False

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
        assert any("hash does not match" in p for p in verify_entries(chain, _keys(signer)))

    def test_removed_entry_breaks_chain(self, chain, signer):
        problems = verify_entries([chain[0], chain[2]], _keys(signer))
        assert any("does not link" in p for p in problems)
        assert any("position is 3" in p for p in problems)

    def test_rehashed_forgery_fails_signature(self, chain, signer):
        chain[2]["words"] = 1000
        chain[2]["hash"] = entry_hash(chain[2])
        assert any("signature does not verify" in p for p in verify_entries(chain, _keys(signer)))

    def test_salt_is_not_signed(self, chain, signer):
        chain[0]["salt"] = "00" * 32
        assert verify_entries(chain, _keys(signer)) == []

    def test_unknown_key_fails(self, chain):
        other = ProofSigner(Ed25519PrivateKey.generate())
        problems = verify_entries(chain, _keys(other))
        assert len([p for p in problems if "is unknown" in p]) == 3

    def test_unused_bad_key_is_ignored(self, chain, signer):
        other = ProofSigner(Ed25519PrivateKey.generate())
        keys = {**_keys(signer), other.key_id: b"not a key"}
        assert verify_entries(chain, keys) == []

    def test_unreadable_key_row_is_skipped(self, store, signer, chain):
        import sqlite3
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("INSERT INTO writing_proof_keys (key_id, public_key) VALUES ('bad', 'zz')")
        assert store.get_proof_keys() == _keys(signer)

    def test_key_under_wrong_id_fails(self, chain, signer):
        other = ProofSigner(Ed25519PrivateKey.generate())
        problems = verify_entries(chain, {signer.key_id: other.public_key_bytes})
        assert any("id does not match the key" in p for p in problems)
        assert len([p for p in problems if "is unknown" in p]) == 3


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

    def test_rejects_passphrase_protected_key(self, tmp_path):
        key = Ed25519PrivateKey.generate()
        path = tmp_path / "locked.pem"
        path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.BestAvailableEncryption(b"secret")))
        with pytest.raises(ValueError):
            load_signer(str(path), str(tmp_path))

    def test_generation_without_hard_links(self, tmp_path, monkeypatch):
        def no_links(src, dst):
            raise PermissionError("hard links not supported")
        monkeypatch.setattr(os, "link", no_links)
        first = load_signer(None, str(tmp_path))
        assert stat.S_IMODE(os.stat(tmp_path / GENERATED_KEY_FILENAME).st_mode) == 0o600
        assert sorted(p.name for p in tmp_path.iterdir()) == [GENERATED_KEY_FILENAME]
        assert load_signer(None, str(tmp_path)).key_id == first.key_id

    def test_failed_fallback_write_leaves_no_empty_key(self, tmp_path, monkeypatch):
        def no_links(src, dst):
            raise PermissionError("hard links not supported")
        monkeypatch.setattr(os, "link", no_links)
        real_fdopen = os.fdopen

        def fdopen(fd, mode="r", *args, **kwargs):
            f = real_fdopen(fd, mode, *args, **kwargs)
            if (tmp_path / GENERATED_KEY_FILENAME).exists():  # the fallback write
                f.close()
                raise OSError(28, "No space left on device")
            return f
        monkeypatch.setattr(os, "fdopen", fdopen)
        with pytest.raises(OSError):
            load_signer(None, str(tmp_path))
        assert list(tmp_path.iterdir()) == []

    def test_generation_leaves_no_temporary_files(self, tmp_path):
        load_signer(None, str(tmp_path))
        assert sorted(p.name for p in tmp_path.iterdir()) == [GENERATED_KEY_FILENAME]

    def test_missing_configured_key_file_raises(self, tmp_path):
        with pytest.raises(OSError):
            load_signer(str(tmp_path / "missing.pem"), str(tmp_path))

    def test_public_jwk(self, signer):
        jwk = signer.public_jwk
        assert jwk["kty"] == "OKP" and jwk["crv"] == "Ed25519"
        assert jwk["kid"] == signer.key_id and len(signer.key_id) == 32


# ---------------------------------------------------------------------------
# Webhook endpoint
# ---------------------------------------------------------------------------

def _app(tmp_path, enabled=True, secret=SECRET, trusted_key_ids=None):
    proof = {"enabled": enabled}
    if trusted_key_ids is not None:
        proof["trusted_key_ids"] = trusted_key_ids
    config = {
        "interactions": {"cache_directory": str(tmp_path)},
        "writing_proof": proof,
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
        store = InteractionDataStore(str(tmp_path))
        assert verify_entries(store.get_proof_entries(POST_ID), store.get_proof_keys()) == []

    def test_empty_new_draft(self, tmp_path):
        with _app(tmp_path).test_client() as client:
            resp = _signed_post(client, {"post": {"current": _post(html=None, title="(Untitled)")}})
        assert resp.status_code == 200 and resp.get_json()["recorded"] is True

    def test_accepts_draft_fields_the_post_schema_rejects(self, tmp_path):
        post = _post(html=None, title="")
        post.update({"excerpt": None, "comment_id": None, "custom_excerpt": None, "feature_image": None})
        with _app(tmp_path).test_client() as client:
            resp = _signed_post(client, {"post": {"current": post}})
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

    def test_passes_previous_to_the_record(self, tmp_path):
        t = "2027-01-01T10:00:05.000Z"
        with _app(tmp_path).test_client() as client:
            _signed_post(client, {"post": {"current": _post("<p>one two</p>", updated_at=t),
                                           "previous": {"html": "<p>one</p>"}}})
            late = _signed_post(client, {"post": {"current": _post("<p>one</p>", updated_at=t), "previous": {}}})
        assert late.get_json()["reason"] == "stale"

    def test_trusted_key_ids(self, tmp_path):
        retired = "0123456789abcdef0123456789abcdef"
        app = _app(tmp_path, trusted_key_ids=[retired.upper(), "short", 5])
        assert app.config["WRITING_PROOF_TRUSTED_KEY_IDS"] == {retired, app.config["WRITING_PROOF_SIGNER"].key_id}

    def test_invalid_trusted_key_id_is_not_logged(self, tmp_path, caplog):
        pasted = "-----BEGIN PRIVATE KEY-----MC4CAQAwBQYDK2VwBCIEI"
        with caplog.at_level("ERROR"):
            _app(tmp_path, trusted_key_ids=[pasted])
        assert "trusted_key_ids entry 1" in caplog.text
        assert pasted not in caplog.text

    @pytest.mark.parametrize("payload", [
        {"post": {"current": {**_post(), "updated_at": "yesterday"}}},
        {"post": {"current": {"id": POST_ID}}},
        {"post": "not an object"},
        [],
        {"post": {"current": {**_post(), "html": 5}}},
        {"post": {"current": {**_post(), "updated_at": None}}},
    ])
    def test_rejects_invalid_payload(self, tmp_path, payload):
        with _app(tmp_path).test_client() as client:
            resp = _signed_post(client, payload)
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

    def test_failed_deletion_record_answers_500(self, tmp_path, monkeypatch):
        app = _app(tmp_path)

        def fail(self, post_id, deleted_at):
            raise RuntimeError("disk full")
        monkeypatch.setattr(InteractionDataStore, "mark_proof_post_deleted", fail)
        with app.test_client() as client:
            body = json.dumps({"post": {"current": {}, "previous": {"id": POST_ID, "title": "Draft"}}}).encode()
            ts = str(int(time.time() * 1000))
            mac = hmac.new(SECRET.encode(), body + ts.encode(), hashlib.sha256).hexdigest()
            resp = client.post("/webhook/ghost/post-deleted", data=body, content_type="application/json",
                               headers={"X-Ghost-Signature": f"sha256={mac}, t={ts}"})
        assert resp.status_code == 500
        assert resp.get_json()["status"] == "error"

    def test_post_deleted_leaves_no_record_when_disabled(self, tmp_path):
        with _app(tmp_path, enabled=False).test_client() as client:
            body = json.dumps({"post": {"current": {}, "previous": {"id": POST_ID, "title": "Draft"}}}).encode()
            ts = str(int(time.time() * 1000))
            mac = hmac.new(SECRET.encode(), body + ts.encode(), hashlib.sha256).hexdigest()
            client.post("/webhook/ghost/post-deleted", data=body, content_type="application/json",
                        headers={"X-Ghost-Signature": f"sha256={mac}, t={ts}"})
        assert InteractionDataStore(str(tmp_path)).get_proof_post(POST_ID) is None

    def test_empty_config_sections_start(self, tmp_path):
        config = {"interactions": {"cache_directory": str(tmp_path)}, "writing_proof": None, "security": None,
                  "cors": None, "webmention_reply": None, "webmention_receiver": None}
        app = create_app(Queue(), config=config)
        assert app.config["WRITING_PROOF_SIGNER"] is None

    def test_unsigned_post_deleted_does_not_hide_history(self, tmp_path):
        # Recorded while a secret was configured; later the app runs without
        # one, so deletions can't be authenticated.
        with _app(tmp_path).test_client() as client:
            _signed_post(client, {"post": {"current": _post(status="published")}})
        with _app(tmp_path, secret=None).test_client() as client:
            client.post("/webhook/ghost/post-deleted",
                        json={"post": {"current": {}, "previous": {"id": POST_ID, "title": "Draft"}}})
        assert InteractionDataStore(str(tmp_path)).get_proof_post(POST_ID)["status"] == "published"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _api_app(tmp_path, ghost_api_client=None, referrers=None, enabled=True, trusted_key_ids=None):
    security = {"ghost_webhook_secret": SECRET}
    if referrers:
        security["allowed_referrers"] = referrers
    proof = {"enabled": enabled}
    if trusted_key_ids:
        proof["trusted_key_ids"] = trusted_key_ids
    config = {
        "interactions": {"cache_directory": str(tmp_path)},
        "writing_proof": proof,
        "security": security,
    }
    app = create_app(Queue(), config=config, ghost_api_client=ghost_api_client)
    app.config["TESTING"] = True
    return app


def _write_history(app, status="published", visibility="public"):
    """Record three saves, the last one with the given status/visibility."""
    store = InteractionDataStore(app.config["INTERACTIONS_STORAGE_PATH"])
    signer = app.config["WRITING_PROOF_SIGNER"]
    record_save(store, signer, _post("<p>one</p>", title="Post", updated_at="2027-01-01T10:00:00.000Z"))
    record_save(store, signer, _post("<p>one two</p>", title="Post", updated_at="2027-01-01T10:01:00.000Z"))
    record_save(store, signer, _post("<p>one two three</p>", title="Post", updated_at="2027-01-01T10:02:00.000Z",
                                     status=status, visibility=visibility))
    return store


def _ghost_client(html="<p>one two three</p>", title="Post"):
    client = MagicMock()
    client.enabled = True
    client.fetch_public_post.return_value = {"id": POST_ID, "title": title, "html": html}
    return client


class TestProofApi:
    def test_summary_for_public_post(self, tmp_path):
        app = _api_app(tmp_path)
        _write_history(app)
        with app.test_client() as client:
            resp = client.get(f"/api/proof/{POST_ID}")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["versions"] == 3 and data["words"] == 3
        assert data["verified"] is True
        assert data["live_match"] is None  # no Content API configured
        assert data["first_saved"] == "2027-01-01T10:00:00.000Z"
        assert data["last_saved"] == "2027-01-01T10:02:00.000Z"
        assert data["log_url"] == f"/api/proof/{POST_ID}/log"
        assert data["key_ids"] == [app.config["WRITING_PROOF_SIGNER"].key_id]
        assert resp.headers["Cache-Control"] == "private, max-age=60"

    @pytest.mark.parametrize("status,visibility", [
        ("draft", "public"), ("scheduled", "public"), ("published", "members"), ("published", "paid"),
    ])
    def test_non_public_posts_are_hidden(self, tmp_path, status, visibility):
        app = _api_app(tmp_path)
        _write_history(app, status=status, visibility=visibility)
        with app.test_client() as client:
            resp = client.get(f"/api/proof/{POST_ID}")
            assert resp.status_code == 200 and resp.get_json() == {"versions": 0}
            assert client.get(f"/api/proof/{POST_ID}/log").status_code == 404

    def test_unknown_and_malformed_ids(self, tmp_path):
        app = _api_app(tmp_path)
        with app.test_client() as client:
            # The summary answers the same for every post without a history,
            # so the widget's request doesn't fail and nothing is revealed.
            for post_id in ("aaaaaaaaaaaaaaaaaaaaaaaa", "not-an-id"):
                resp = client.get(f"/api/proof/{post_id}")
                assert resp.status_code == 200 and resp.get_json() == {"versions": 0}
            assert client.get("/api/proof/not-an-id/log").status_code == 404

    def test_disabled(self, tmp_path):
        with _api_app(tmp_path, enabled=False).test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").status_code == 404

    def test_log_verifies_independently(self, tmp_path):
        app = _api_app(tmp_path)
        _write_history(app)
        with app.test_client() as client:
            log = client.get(f"/api/proof/{POST_ID}/log").get_json()
        assert log["format"] == FORMAT and log["title"] == "Post"
        keys = {}
        for jwk in log["public_keys"]:
            keys[jwk["kid"]] = base64.urlsafe_b64decode(jwk["x"] + "=" * (-len(jwk["x"]) % 4))
        assert [e["n"] for e in log["entries"]] == [1, 2, 3]
        assert verify_entries(log["entries"], keys) == []

    def test_log_publishes_only_the_latest_salt(self, tmp_path):
        app = _api_app(tmp_path)
        _write_history(app)
        with app.test_client() as client:
            entries = client.get(f"/api/proof/{POST_ID}/log").get_json()["entries"]
        assert ["salt" in e for e in entries] == [False, False, True]
        # Nothing else stored with an entry is published.
        from writing_proof import PUBLISHED_ENTRY_FIELDS
        assert [set(e) - {"salt"} for e in entries] == [set(PUBLISHED_ENTRY_FIELDS)] * 3
        assert salted_digest(entries[-1]["salt"], "Post\n\none two three") == entries[-1]["digest"]

    def test_history_survives_key_change(self, tmp_path):
        other = ProofSigner(Ed25519PrivateKey.generate())
        app = _api_app(tmp_path, trusted_key_ids=[other.key_id])
        store = _write_history(app)
        record_save(store, other, _post("<p>one two three four</p>", title="Post",
                                        updated_at="2027-01-01T10:03:00.000Z", status="published"))
        with app.test_client() as client:
            summary = client.get(f"/api/proof/{POST_ID}").get_json()
            log = client.get(f"/api/proof/{POST_ID}/log").get_json()
        assert summary["verified"] is True and summary["versions"] == 4
        assert sorted(summary["key_ids"]) == sorted([app.config["WRITING_PROOF_SIGNER"].key_id, other.key_id])
        assert sorted(k["kid"] for k in log["public_keys"]) == summary["key_ids"]

    def test_key_only_in_the_database_is_not_trusted(self, tmp_path):
        # Someone with database access but not the key file adds a key and
        # re-signs the chain: POSSE must not call it verified.
        app = _api_app(tmp_path)
        store = _write_history(app)
        forger = ProofSigner(Ed25519PrivateKey.generate())
        import sqlite3
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("DELETE FROM writing_proof_entries")
        for i, text in enumerate(["<p>one</p>", "<p>one two</p>", "<p>one two three</p>"]):
            record_save(store, forger, _post(text, title="Post", updated_at=f"2027-01-01T10:0{i + 5}:00.000Z",
                                             status="published"))
        assert forger.key_id in store.get_proof_keys()
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["verified"] is False

    def test_unreadable_key_row_does_not_break_summary(self, tmp_path):
        app = _api_app(tmp_path)
        store = _write_history(app)
        import sqlite3
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("INSERT INTO writing_proof_keys (key_id, public_key) VALUES ('bad', 'zz')")
        with app.test_client() as client:
            resp = client.get(f"/api/proof/{POST_ID}")
        assert resp.status_code == 200 and resp.get_json()["verified"] is True

    def test_gated_post_has_no_live_match(self, tmp_path):
        ghost = _ghost_client()
        app = _api_app(tmp_path, ghost_api_client=ghost)
        store = InteractionDataStore(app.config["INTERACTIONS_STORAGE_PATH"])
        record_save(store, app.config["WRITING_PROOF_SIGNER"],
                    _post('<p>one</p><!--kg-gated-block:begin nonMember:false--><p>paid</p>'
                          '<!--kg-gated-block:end-->', title="Post", status="published"))
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["live_match"] is None

    def test_unreachable_ghost_backs_off_for_every_post(self, tmp_path, monkeypatch):
        other_id = "aaaaaaaaaaaaaaaaaaaaaaaa"
        ghost = _ghost_client()
        ghost.fetch_public_post.side_effect = GhostAPIUnavailable("ReadTimeout")
        app = _api_app(tmp_path, ghost_api_client=ghost)
        store = _write_history(app)
        record_save(store, app.config["WRITING_PROOF_SIGNER"], {**_post(status="published"), "id": other_id})
        clock = [1_000_000.0]
        monkeypatch.setattr("ghost.ghost.time.time", lambda: clock[0])
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["live_match"] is None
            clock[0] += 5
            assert client.get(f"/api/proof/{other_id}").get_json()["live_match"] is None
            assert ghost.fetch_public_post.call_count == 1
            clock[0] += 15
            ghost.fetch_public_post.side_effect = None
            ghost.fetch_public_post.return_value = {"id": POST_ID, "title": "Post", "html": "<p>one two three</p>"}
            assert client.get(f"/api/proof/{POST_ID}").get_json()["live_match"] is True
        assert ghost.fetch_public_post.call_count == 2

    def test_post_gone_in_ghost_is_hidden_without_backing_off(self, tmp_path, monkeypatch):
        # Deleted in Ghost, but the delete webhook never reached POSSE.
        other_id = "aaaaaaaaaaaaaaaaaaaaaaaa"
        ghost = _ghost_client()
        app = _api_app(tmp_path, ghost_api_client=ghost)
        store = _write_history(app)
        record_save(store, app.config["WRITING_PROOF_SIGNER"],
                    {**_post("<p>one two three</p>", title="Post", status="published"), "id": other_id})
        ghost.fetch_public_post.side_effect = lambda post_id, timeout: (
            (_ for _ in ()).throw(GhostPostNotFound(post_id)) if post_id == POST_ID
            else {"id": other_id, "title": "Post", "html": "<p>one two three</p>"})
        clock = [1_000_000.0]
        monkeypatch.setattr("ghost.ghost.time.time", lambda: clock[0])
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json() == {"versions": 0}
            assert client.get(f"/api/proof/{POST_ID}/log").status_code == 404
            # The other post is still compared with Ghost.
            assert client.get(f"/api/proof/{other_id}").get_json()["live_match"] is True
            # The gone post is asked about again only after a minute.
            clock[0] += 30
            client.get(f"/api/proof/{POST_ID}")
            assert ghost.fetch_public_post.call_count == 2
            clock[0] += 31
            client.get(f"/api/proof/{POST_ID}")
        assert ghost.fetch_public_post.call_count == 3

    def test_republish_clears_a_cached_gone(self, tmp_path):
        # Ghost briefly reported the post missing (unpublished), then it is
        # republished with the same text: the history must come back at once.
        ghost = _ghost_client()
        ghost.fetch_public_post.side_effect = GhostPostNotFound(POST_ID)
        app = _api_app(tmp_path, ghost_api_client=ghost)
        _write_history(app)
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json() == {"versions": 0}
            ghost.fetch_public_post.side_effect = None
            republished = _post("<p>one two three</p>", title="Post", updated_at="2027-01-01T10:10:00.000Z",
                                status="published")
            assert _signed_post(client, {"post": {"current": republished}}).get_json()["reason"] == "unchanged"
            assert client.get(f"/api/proof/{POST_ID}").get_json()["versions"] == 3

    def test_database_read_error_is_503_not_a_false_result(self, tmp_path, monkeypatch):
        import sqlite3
        app = _api_app(tmp_path)
        _write_history(app)

        def fail(self, raise_errors=False):
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(InteractionDataStore, "get_proof_keys", fail)
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").status_code == 503
            assert client.get(f"/api/proof/{POST_ID}/log").status_code == 503

    def test_log_is_revalidated_by_shared_caches(self, tmp_path):
        app = _api_app(tmp_path)
        _write_history(app)
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}/log").headers["Cache-Control"] == "public, no-cache"

    def test_replaced_digest_is_never_published(self, tmp_path):
        app = _api_app(tmp_path)
        store = InteractionDataStore(app.config["INTERACTIONS_STORAGE_PATH"])
        signer = app.config["WRITING_PROOF_SIGNER"]
        record_save(store, signer, _post("<p>draft</p>", title="Post"))
        record_save(store, signer, _post("<p>final</p>", title="Post", updated_at="2027-01-01T10:01:00.000Z",
                                         status="published"), previous={"html": "<p>draft</p>"})
        assert store.get_proof_entries(POST_ID)[-1]["replaced"]
        with app.test_client() as client:
            body = client.get(f"/api/proof/{POST_ID}/log").get_data(as_text=True)
        assert "replaced" not in body
        assert store.get_proof_entries(POST_ID)[-1]["replaced"] not in body

    def test_repaired_key_row_is_rechecked(self, tmp_path):
        other = ProofSigner(Ed25519PrivateKey.generate())
        app = _api_app(tmp_path, trusted_key_ids=[other.key_id])
        store = _write_history(app)
        record_save(store, other, _post("<p>one two three four</p>", title="Post",
                                        updated_at="2027-01-01T10:03:00.000Z", status="published"))
        import sqlite3
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("UPDATE writing_proof_keys SET public_key = ? WHERE key_id = ?", ("00" * 32, other.key_id))
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["verified"] is False
            with sqlite3.connect(store.db_path) as conn:
                conn.execute("UPDATE writing_proof_keys SET public_key = ? WHERE key_id = ?",
                             (other.public_key_bytes.hex(), other.key_id))
            assert client.get(f"/api/proof/{POST_ID}").get_json()["verified"] is True

    def test_verification_is_cached_until_the_chain_changes(self, tmp_path, monkeypatch):
        import writing_proof
        app = _api_app(tmp_path)
        store = _write_history(app)
        calls = []
        real = writing_proof.verify_entries
        monkeypatch.setattr(writing_proof, "verify_entries", lambda *a: calls.append(1) or real(*a))
        import sqlite3
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["verified"] is True
            assert client.get(f"/api/proof/{POST_ID}").get_json()["verified"] is True
            assert len(calls) == 1
            with sqlite3.connect(store.db_path) as conn:
                conn.execute("UPDATE writing_proof_entries SET words = 999 WHERE post_id = ? AND n = 2", (POST_ID,))
            assert client.get(f"/api/proof/{POST_ID}").get_json()["verified"] is False
        assert len(calls) == 2

    def test_live_match(self, tmp_path):
        ghost = _ghost_client()
        app = _api_app(tmp_path, ghost_api_client=ghost)
        _write_history(app)
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["live_match"] is True
            client.get(f"/api/proof/{POST_ID}")
        # Second view served from cache; the lookup uses a short timeout.
        ghost.fetch_public_post.assert_called_once_with(POST_ID, timeout=2)

    def test_recorded_save_refreshes_live_match(self, tmp_path):
        ghost = _ghost_client()
        app = _api_app(tmp_path, ghost_api_client=ghost)
        _write_history(app)
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["live_match"] is True
            edited = _post("<p>one two three four</p>", title="Post", updated_at="2027-01-01T10:05:00.000Z",
                           status="published")
            assert _signed_post(client, {"post": {"current": edited}}).get_json()["recorded"] is True
            ghost.fetch_public_post.return_value = {"id": POST_ID, "title": "Post", "html": edited["html"]}
            assert client.get(f"/api/proof/{POST_ID}").get_json()["live_match"] is True
        assert ghost.fetch_public_post.call_count == 2

    def test_live_mismatch(self, tmp_path):
        app = _api_app(tmp_path, ghost_api_client=_ghost_client(html="<p>edited outside the record</p>"))
        _write_history(app)
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["live_match"] is False

    def test_live_post_unavailable(self, tmp_path):
        ghost = _ghost_client()
        ghost.fetch_public_post.side_effect = GhostAPIUnavailable("HTTP 500")
        app = _api_app(tmp_path, ghost_api_client=ghost)
        _write_history(app)
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["live_match"] is None

    def test_tampered_history_is_not_verified(self, tmp_path):
        app = _api_app(tmp_path)
        store = _write_history(app)
        import sqlite3
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("UPDATE writing_proof_entries SET words = 999 WHERE post_id = ? AND n = 2", (POST_ID,))
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").get_json()["verified"] is False

    def test_summary_checks_referrer_but_log_does_not(self, tmp_path):
        app = _api_app(tmp_path, referrers=["https://blog.example.com"])
        _write_history(app)
        with app.test_client() as client:
            assert client.get(f"/api/proof/{POST_ID}").status_code == 403
            ok = client.get(f"/api/proof/{POST_ID}", headers={"Referer": "https://blog.example.com/post/"})
            assert ok.status_code == 200
            assert client.get(f"/api/proof/{POST_ID}/log").status_code == 200


# ---------------------------------------------------------------------------
# Ghost Content API lookup for the live post
# ---------------------------------------------------------------------------

class TestFetchPublicPost:
    @pytest.fixture
    def client(self):
        return GhostContentAPIClient(api_url="https://blog.example.com", api_key="k" * 26)

    def _response(self, status, body):
        response = MagicMock()
        response.status_code = status
        response.ok = 200 <= status < 300
        response.json.return_value = body
        return response

    def test_returns_post(self, client, monkeypatch):
        import requests
        monkeypatch.setattr(requests, "get", lambda *a, **k: self._response(200, {"posts": [{"id": POST_ID}]}))
        assert client.fetch_public_post(POST_ID, timeout=5) == {"id": POST_ID}

    @pytest.mark.parametrize("status,body", [
        (404, {"errors": [{"message": "Resource not found error, cannot read post.", "type": "NotFoundError"}]}),
        (200, {"posts": []}),
    ])
    def test_not_found(self, client, monkeypatch, status, body):
        import requests
        monkeypatch.setattr(requests, "get", lambda *a, **k: self._response(status, body))
        with pytest.raises(GhostPostNotFound):
            client.fetch_public_post(POST_ID)

    @pytest.mark.parametrize("status,body", [
        (404, None),                          # an HTML 404 page: wrong URL or a proxy
        (404, {"error": "no such route"}),    # another service's JSON
        (200, {"data": []}),                  # not the Content API
    ])
    def test_responses_not_from_ghost_are_unavailable(self, client, monkeypatch, status, body):
        import requests
        response = self._response(status, body)
        if body is None:
            response.json.side_effect = ValueError("not JSON")
        monkeypatch.setattr(requests, "get", lambda *a, **k: response)
        with pytest.raises(GhostAPIUnavailable):
            client.fetch_public_post(POST_ID)

    def test_server_error_and_timeout_are_unavailable(self, client, monkeypatch):
        import requests
        monkeypatch.setattr(requests, "get", lambda *a, **k: self._response(503, {}))
        with pytest.raises(GhostAPIUnavailable):
            client.fetch_public_post(POST_ID)

        def timeout(*a, **k):
            raise requests.exceptions.ReadTimeout("https://blog.example.com/?key=" + "k" * 26)
        monkeypatch.setattr(requests, "get", timeout)
        with pytest.raises(GhostAPIUnavailable) as e:
            client.fetch_public_post(POST_ID)
        assert "k" * 26 not in str(e.value)

    def test_passes_timeout(self, client, monkeypatch):
        import requests
        seen = {}

        def get(url, params, timeout):
            seen.update(url=url, timeout=timeout)
            return self._response(200, {"posts": [{"id": POST_ID}]})
        monkeypatch.setattr(requests, "get", get)
        client.fetch_public_post(POST_ID, timeout=5)
        assert seen["url"].endswith(f"/ghost/api/content/posts/{POST_ID}") and seen["timeout"] == 5
