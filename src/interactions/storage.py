"""SQLite-backed storage for syndicated interaction data."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from typing import Any, Dict, Optional

from jsonschema import ValidationError, validate
from schema import INTERACTION_DATA_PAYLOAD_SCHEMA, SYNDICATION_MAPPING_PAYLOAD_SCHEMA

logger = logging.getLogger(__name__)


# Read-modify-write sequences on a row (load payload, mutate it, write it back)
# are not atomic across SQLite connections, and several threads touch the same
# rows concurrently: the event-processor thread pool (store_syndication_mapping),
# the scheduler sync thread, and the dead-link sweep thread. A per-database
# reentrant lock serializes those sequences within the process so concurrent
# writers don't clobber each other. Keyed by absolute db path so every store
# instance pointed at the same file shares one lock.
_db_locks: Dict[str, threading.RLock] = {}
_db_locks_guard = threading.Lock()


def _get_db_lock(db_path: str) -> threading.RLock:
    key = os.path.abspath(db_path)
    with _db_locks_guard:
        lock = _db_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _db_locks[key] = lock
        return lock


def _normalize_interaction_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(data)
    platforms = normalized.get("platforms")
    if not isinstance(platforms, dict):
        platforms = {}
    normalized["platforms"] = {
        "mastodon": platforms.get("mastodon", {}),
        "bluesky": platforms.get("bluesky", {}),
    }

    links = normalized.get("syndication_links")
    if not isinstance(links, dict):
        links = {}
    normalized["syndication_links"] = {
        "mastodon": links.get("mastodon", {}),
        "bluesky": links.get("bluesky", {}),
    }
    return normalized


def _normalize_syndication_mapping_payload(mapping: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(mapping)
    platforms = normalized.get("platforms")
    if not isinstance(platforms, dict):
        platforms = {}
    normalized["platforms"] = {
        "mastodon": platforms.get("mastodon", {}),
        "bluesky": platforms.get("bluesky", {}),
    }
    return normalized


class InteractionDataStore:
    """Persistent interaction storage backed by SQLite."""

    def __init__(self, storage_path: str):
        self.storage_path = storage_path
        os.makedirs(self.storage_path, mode=0o755, exist_ok=True)
        self.db_path = os.path.join(self.storage_path, "interactions.db")
        self._lock = _get_db_lock(self.db_path)
        self._ensure_schema()

    def transaction(self) -> threading.RLock:
        """Return the per-database lock for guarding read-modify-write sequences.

        Use as a context manager around a load/mutate/store sequence so it runs
        atomically with respect to other threads writing the same row::

            with store.transaction():
                data = store.get(post_id)
                data["x"] = ...
                store.put(post_id, data)

        The lock is reentrant, so nested ``with store.transaction()`` blocks on
        the same thread are safe.
        """
        return self._lock

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS interaction_data (
                        ghost_post_id TEXT PRIMARY KEY,
                        payload TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_interaction_updated_at "
                    "ON interaction_data(updated_at)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS syndication_mappings (
                        ghost_post_id TEXT PRIMARY KEY,
                        payload TEXT NOT NULL,
                        syndicated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_syndication_syndicated_at "
                    "ON syndication_mappings(syndicated_at)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS webmention_replies (
                        id TEXT PRIMARY KEY,
                        author_name TEXT NOT NULL,
                        author_url TEXT,
                        content TEXT NOT NULL,
                        target TEXT NOT NULL,
                        ip_hash TEXT,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_replies_target "
                    "ON webmention_replies(target)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_replies_created_at "
                    "ON webmention_replies(created_at)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sent_webmentions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source_url TEXT NOT NULL,
                        target_url TEXT NOT NULL,
                        post_id TEXT,
                        endpoint TEXT,
                        sent_at TEXT NOT NULL,
                        UNIQUE(source_url, target_url)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sent_wm_source "
                    "ON sent_webmentions(source_url)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sent_wm_post_id "
                    "ON sent_webmentions(post_id)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS received_webmentions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        source TEXT NOT NULL,
                        target TEXT NOT NULL,
                        mention_type TEXT DEFAULT 'mention',
                        author_name TEXT,
                        author_url TEXT,
                        author_photo TEXT,
                        content_html TEXT,
                        content_text TEXT,
                        received_at TEXT NOT NULL,
                        verified_at TEXT,
                        status TEXT DEFAULT 'pending',
                        UNIQUE(source, target)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_received_wm_target "
                    "ON received_webmentions(target)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_received_wm_status "
                    "ON received_webmentions(status)"
                )
                # Writing proof: one signed, hash-linked fingerprint per content
                # change (see writing_proof.proof), plus the post's latest
                # status so proofs are only served for public posts.
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS writing_proof_entries (
                        post_id TEXT NOT NULL,
                        n INTEGER NOT NULL,
                        format TEXT NOT NULL,
                        key_id TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        words INTEGER NOT NULL,
                        saved TEXT NOT NULL,
                        recorded TEXT NOT NULL,
                        previous TEXT NOT NULL,
                        hash TEXT NOT NULL,
                        signature TEXT NOT NULL,
                        salt TEXT NOT NULL,
                        replaced TEXT,
                        PRIMARY KEY (post_id, n)
                    )
                    """
                )
                # Every public key that has signed an entry, so histories
                # stay verifiable after the signing key changes.
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS writing_proof_keys (
                        key_id TEXT PRIMARY KEY,
                        public_key TEXT NOT NULL,
                        first_used TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS writing_proof_posts (
                        post_id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        url TEXT NOT NULL,
                        status TEXT NOT NULL,
                        visibility TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        gated INTEGER NOT NULL DEFAULT 0,
                        deleted_at TEXT
                    )
                    """
                )
        except sqlite3.Error as e:
            logger.error(f"Failed to initialize interactions database {self.db_path}: {e}")

    def get(self, ghost_post_id: str) -> Optional[Dict[str, Any]]:
        """Get interaction payload by post ID from SQLite."""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload FROM interaction_data WHERE ghost_post_id = ?",
                    (ghost_post_id,),
                ).fetchone()
                if row:
                    return json.loads(row["payload"])
        except (sqlite3.Error, json.JSONDecodeError) as e:
            logger.error(f"Failed to read interaction data for {ghost_post_id} from SQLite: {e}")

        return None

    def put(self, ghost_post_id: str, data: Dict[str, Any]) -> None:
        """Upsert interaction payload by post ID."""
        data = _normalize_interaction_payload(data)
        try:
            validate(instance=data, schema=INTERACTION_DATA_PAYLOAD_SCHEMA)
        except ValidationError as e:
            logger.error(f"Invalid interaction payload for {ghost_post_id}: {e.message}")
            return

        updated_at = str(data.get("updated_at", ""))
        payload = json.dumps(data)

        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO interaction_data (ghost_post_id, payload, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(ghost_post_id) DO UPDATE SET
                        payload = excluded.payload,
                        updated_at = excluded.updated_at
                    """,
                    (ghost_post_id, payload, updated_at),
                )
        except sqlite3.Error as e:
            logger.error(f"Failed to store interaction data for {ghost_post_id} in SQLite: {e}")

    def exists(self, ghost_post_id: str) -> bool:
        """Check whether interaction data exists in SQLite."""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM interaction_data WHERE ghost_post_id = ?",
                    (ghost_post_id,),
                ).fetchone()
                if row:
                    return True
        except sqlite3.Error as e:
            logger.error(f"Failed to check interaction data existence for {ghost_post_id}: {e}")

        return False

    def get_syndication_mapping(self, ghost_post_id: str) -> Optional[Dict[str, Any]]:
        """Get syndication mapping by post ID from SQLite."""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload FROM syndication_mappings WHERE ghost_post_id = ?",
                    (ghost_post_id,),
                ).fetchone()
                if row:
                    return json.loads(row["payload"])
        except (sqlite3.Error, json.JSONDecodeError) as e:
            logger.error(
                f"Failed to read syndication mapping for {ghost_post_id} from SQLite: {e}"
            )

        return None

    def put_syndication_mapping(self, ghost_post_id: str, mapping: Dict[str, Any]) -> None:
        """Upsert syndication mapping by post ID."""
        mapping = _normalize_syndication_mapping_payload(mapping)
        try:
            validate(instance=mapping, schema=SYNDICATION_MAPPING_PAYLOAD_SCHEMA)
        except ValidationError as e:
            logger.error(f"Invalid syndication mapping payload for {ghost_post_id}: {e.message}")
            return

        syndicated_at = str(mapping.get("syndicated_at", ""))
        payload = json.dumps(mapping)

        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO syndication_mappings (ghost_post_id, payload, syndicated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(ghost_post_id) DO UPDATE SET
                        payload = excluded.payload,
                        syndicated_at = excluded.syndicated_at
                    """,
                    (ghost_post_id, payload, syndicated_at),
                )
        except sqlite3.Error as e:
            logger.error(
                f"Failed to store syndication mapping for {ghost_post_id} in SQLite: {e}"
            )

    def put_reply(self, reply: Dict[str, Any]) -> None:
        """Store a webmention reply."""
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO webmention_replies (id, author_name, author_url, content, target, ip_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        reply["id"],
                        reply["author_name"],
                        reply.get("author_url", ""),
                        reply["content"],
                        reply["target"],
                        reply.get("ip_hash", ""),
                        reply["created_at"],
                    ),
                )
        except sqlite3.Error as e:
            logger.error(f"Failed to store reply {reply.get('id')}: {e}")
            raise

    def get_reply(self, reply_id: str) -> Optional[Dict[str, Any]]:
        """Get a webmention reply by ID."""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT id, author_name, author_url, content, target, ip_hash, created_at "
                    "FROM webmention_replies WHERE id = ?",
                    (reply_id,),
                ).fetchone()
                if row:
                    return {
                        "id": row["id"],
                        "author_name": row["author_name"],
                        "author_url": row["author_url"],
                        "content": row["content"],
                        "target": row["target"],
                        "ip_hash": row["ip_hash"],
                        "created_at": row["created_at"],
                    }
        except sqlite3.Error as e:
            logger.error(f"Failed to read reply {reply_id}: {e}")
        return None

    def delete_reply(self, reply_id: str) -> bool:
        """Delete a webmention reply by ID."""
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM webmention_replies WHERE id = ?",
                    (reply_id,),
                )
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to delete reply {reply_id}: {e}")
            raise

    def list_syndication_mappings(self) -> list[Dict[str, Any]]:
        """Return all syndication mappings stored in SQLite."""
        mappings: list[Dict[str, Any]] = []
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT ghost_post_id, payload FROM syndication_mappings"
                ).fetchall()
            for row in rows:
                try:
                    mapping = json.loads(row["payload"])
                except json.JSONDecodeError:
                    logger.error(
                        f"Invalid syndication mapping payload JSON for {row['ghost_post_id']}"
                    )
                    continue
                mappings.append(mapping)
        except sqlite3.Error as e:
            logger.error(f"Failed to list syndication mappings from SQLite: {e}")
        return mappings

    # =====================================================================
    # Sent Webmentions tracking
    # =====================================================================

    # Maximum lengths for sent webmention fields to prevent database bloat
    _MAX_URL_LENGTH = 2048
    _MAX_POST_ID_LENGTH = 50

    def record_sent_webmention(
        self,
        source_url: str,
        target_url: str,
        post_id: str = "",
        endpoint: str = "",
        sent_at: str = "",
    ) -> None:
        """Record a successfully sent webmention.

        Upserts by (source_url, target_url) so re-sends update the timestamp.
        """
        # Validate and truncate inputs to prevent database bloat
        source_url = (source_url or "")[:self._MAX_URL_LENGTH]
        target_url = (target_url or "")[:self._MAX_URL_LENGTH]
        post_id = (post_id or "")[:self._MAX_POST_ID_LENGTH]
        endpoint = (endpoint or "")[:self._MAX_URL_LENGTH]

        if not source_url or not target_url:
            logger.warning("Skipping sent webmention record: missing source_url or target_url")
            return

        if not sent_at:
            from datetime import datetime, timezone
            sent_at = datetime.now(timezone.utc).isoformat()
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO sent_webmentions (source_url, target_url, post_id, endpoint, sent_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(source_url, target_url) DO UPDATE SET
                        endpoint = excluded.endpoint,
                        sent_at = excluded.sent_at
                    """,
                    (source_url, target_url, post_id, endpoint, sent_at),
                )
        except sqlite3.Error as e:
            logger.error(f"Failed to record sent webmention: source={source_url}, target={target_url}: {e}")

    def get_sent_webmention_targets(self, source_url: str) -> list[str]:
        """Get all target URLs that received webmentions for a given source URL."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT target_url FROM sent_webmentions WHERE source_url = ?",
                    (source_url,),
                ).fetchall()
                return [row["target_url"] for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to list sent webmentions for {source_url}: {e}")
            return []

    def get_sent_webmention_targets_by_post_id(self, post_id: str) -> list[str]:
        """Get all target URLs that received webmentions for a given Ghost post ID."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT target_url FROM sent_webmentions WHERE post_id = ?",
                    (post_id,),
                ).fetchall()
                return [row["target_url"] for row in rows]
        except sqlite3.Error as e:
            logger.error(f"Failed to list sent webmentions for post {post_id}: {e}")
            return []

    def delete_sent_webmentions_for_post(self, post_id: str) -> int:
        """Delete all sent webmention records for a post. Returns count deleted."""
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM sent_webmentions WHERE post_id = ?",
                    (post_id,),
                )
                return cursor.rowcount
        except sqlite3.Error as e:
            logger.error(f"Failed to delete sent webmentions for post {post_id}: {e}")
            return 0

    # =====================================================================
    # Received Webmentions (W3C receiver)
    # =====================================================================

    def put_received_webmention(self, source: str, target: str, received_at: str) -> None:
        """Upsert a received webmention by (source, target).

        Resets status to 'pending' on re-submission so verification runs again.
        """
        source = (source or "")[:self._MAX_URL_LENGTH]
        target = (target or "")[:self._MAX_URL_LENGTH]

        if not source or not target:
            logger.warning("Skipping received webmention: missing source or target")
            return

        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO received_webmentions (source, target, received_at, status)
                    VALUES (?, ?, ?, 'pending')
                    ON CONFLICT(source, target) DO UPDATE SET
                        received_at = excluded.received_at,
                        status = 'pending',
                        verified_at = NULL
                    """,
                    (source, target, received_at),
                )
        except sqlite3.Error as e:
            logger.error(f"Failed to store received webmention: source={source}, target={target}: {e}")

    def get_webmentions_for_target(self, target: str) -> list[Dict[str, Any]]:
        """Return all verified webmentions for a target URL."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT source, target, mention_type, author_name, author_url,
                           author_photo, content_html, content_text, received_at, verified_at
                    FROM received_webmentions
                    WHERE target = ? AND status = 'verified'
                    ORDER BY verified_at DESC
                    """,
                    (target,),
                ).fetchall()
                return [
                    {
                        "source_url": row["source"],
                        "target_url": row["target"],
                        "mention_type": row["mention_type"],
                        "author_name": row["author_name"] or "",
                        "author_url": row["author_url"] or "",
                        "author_photo": row["author_photo"] or "",
                        "content_html": row["content_html"] or "",
                        "content_text": row["content_text"] or "",
                        "received_at": row["received_at"],
                        "verified_at": row["verified_at"] or "",
                    }
                    for row in rows
                ]
        except sqlite3.Error as e:
            logger.error(f"Failed to query webmentions for target {target}: {e}")
            return []

    def update_webmention_verification(
        self,
        source: str,
        target: str,
        status: str,
        mention_type: str = "mention",
        author_name: str = "",
        author_url: str = "",
        author_photo: str = "",
        content_html: str = "",
        content_text: str = "",
        verified_at: str = "",
    ) -> None:
        """Update a received webmention after async verification."""
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE received_webmentions
                    SET status = ?, mention_type = ?, author_name = ?, author_url = ?,
                        author_photo = ?, content_html = ?, content_text = ?, verified_at = ?
                    WHERE source = ? AND target = ?
                    """,
                    (
                        status, mention_type, author_name, author_url,
                        author_photo, content_html, content_text, verified_at,
                        source, target,
                    ),
                )
        except sqlite3.Error as e:
            logger.error(f"Failed to update webmention verification: source={source}, target={target}: {e}")

    def delete_received_webmention(self, source: str, target: str) -> bool:
        """Delete a received webmention (e.g. source returned 404/410)."""
        try:
            with self._connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM received_webmentions WHERE source = ? AND target = ?",
                    (source, target),
                )
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"Failed to delete received webmention: source={source}, target={target}: {e}")
            return False

    # ------------------------------------------------------------------
    # Writing proof
    # ------------------------------------------------------------------

    _PROOF_ENTRY_COLUMNS = (
        "post_id", "n", "format", "key_id", "digest", "words", "saved",
        "recorded", "previous", "hash", "signature", "salt", "replaced",
    )

    def _put_proof_post(self, conn: sqlite3.Connection, post: Dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT INTO writing_proof_posts (post_id, title, url, status, visibility, updated_at, gated)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(post_id) DO UPDATE SET
                title = excluded.title,
                url = excluded.url,
                status = excluded.status,
                visibility = excluded.visibility,
                updated_at = excluded.updated_at,
                gated = excluded.gated
            """,
            (
                post["post_id"], post["title"], post["url"][:self._MAX_URL_LENGTH],
                post["status"], post["visibility"], post["updated_at"],
                1 if post.get("gated") else 0,
            ),
        )

    def put_proof_post(self, post: Dict[str, Any]) -> None:
        """Upsert the latest known title, URL, status and visibility of a post.

        ``gated`` records whether the latest save holds content shown only to
        some visitors.
        """
        with self._connect() as conn:
            self._put_proof_post(conn, post)

    def record_proof_version(self, post: Dict[str, Any], key_id: str, public_key_hex: str,
                             entry: Dict[str, Any]) -> None:
        """Store a post's status record, its signing key and a new signed entry.

        All three are written in one SQLite transaction, so the status can't
        move ahead of the entry it describes. Raises sqlite3.Error on failure:
        a silently dropped entry would break the chain, so the caller must see
        it.
        """
        columns = ", ".join(self._PROOF_ENTRY_COLUMNS)
        placeholders = ", ".join("?" for _ in self._PROOF_ENTRY_COLUMNS)
        with self._connect() as conn:
            self._put_proof_post(conn, post)
            conn.execute(
                "INSERT OR IGNORE INTO writing_proof_keys (key_id, public_key) VALUES (?, ?)",
                (key_id, public_key_hex),
            )
            conn.execute(
                f"INSERT INTO writing_proof_entries ({columns}) VALUES ({placeholders})",
                tuple(entry[c] for c in self._PROOF_ENTRY_COLUMNS),
            )

    def get_proof_entries(self, post_id: str, raise_errors: bool = False) -> list[Dict[str, Any]]:
        """Return a post's writing proof entries in chain order.

        With ``raise_errors``, a read error raises sqlite3.Error instead of
        looking like an empty history.
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT {', '.join(self._PROOF_ENTRY_COLUMNS)} FROM writing_proof_entries "
                    "WHERE post_id = ? ORDER BY n",
                    (post_id,),
                ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as e:
            if raise_errors:
                raise
            logger.error(f"Failed to read writing proof entries for post_id={post_id}: {e}")
            return []

    def get_last_proof_entry(self, post_id: str) -> Optional[Dict[str, Any]]:
        """Return the latest writing proof entry for a post, or None.

        Raises sqlite3.Error on failure, so a read error can't restart the chain.
        """
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(self._PROOF_ENTRY_COLUMNS)} FROM writing_proof_entries "
                "WHERE post_id = ? ORDER BY n DESC LIMIT 1",
                (post_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_proof_post(self, post_id: str, raise_errors: bool = False) -> Optional[Dict[str, Any]]:
        """Return the stored status record for a post with a writing proof, or None.

        With ``raise_errors``, a read error raises sqlite3.Error instead of
        looking like a missing record, so recording can't skip its checks.
        """
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT post_id, title, url, status, visibility, updated_at, gated, deleted_at "
                    "FROM writing_proof_posts WHERE post_id = ?",
                    (post_id,),
                ).fetchone()
        except sqlite3.Error as e:
            if raise_errors:
                raise
            logger.error(f"Failed to read writing proof post for post_id={post_id}: {e}")
            return None
        if not row:
            return None
        post = dict(row)
        post["gated"] = bool(post["gated"])
        return post

    def mark_proof_post_deleted(self, post_id: str, deleted_at: str) -> None:
        """Mark a post deleted in Ghost so its writing history is no longer served.

        ``deleted_at`` is when POSSE learned of the deletion (ISO 8601, UTC).
        Also records posts POSSE has no history for yet, so a save delivered
        after the deletion can't start one.
        """
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO writing_proof_posts (post_id, title, url, status, visibility, updated_at, deleted_at)
                VALUES (?, '', '', 'deleted', '', '', ?)
                ON CONFLICT(post_id) DO UPDATE SET
                    status = 'deleted', title = '', url = '', deleted_at = excluded.deleted_at
                """,
                (post_id, deleted_at),
            )

    def get_proof_keys(self, raise_errors: bool = False) -> Dict[str, bytes]:
        """Return every known signing public key as ``{key_id: raw bytes}``.

        These come from the same database as the entries, so they say which
        key an entry names, not whether to trust it. Rows that don't decode
        are skipped. With ``raise_errors``, a read error raises sqlite3.Error
        instead of looking like an empty key table.
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT key_id, public_key FROM writing_proof_keys ORDER BY first_used, key_id"
                ).fetchall()
        except sqlite3.Error as e:
            if raise_errors:
                raise
            logger.error(f"Failed to read writing proof keys: {e}")
            return {}
        keys: Dict[str, bytes] = {}
        for row in rows:
            try:
                keys[row["key_id"]] = bytes.fromhex(row["public_key"])
            except (TypeError, ValueError):
                logger.error(f"Skipping unreadable writing proof key {row['key_id']!r}")
        return keys
