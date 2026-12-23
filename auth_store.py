"""SQLite storage layer for Forest Fair authentication.

This module is intentionally independent from aiohttp, Telegram, and VK.
It contains no provider verification and must only receive identities that
have already been verified by the corresponding provider handler.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class AuthStoreError(Exception):
    """Base exception for authentication storage errors."""


class IdentityAlreadyLinked(AuthStoreError):
    """The provider identity is already linked to another Forest Fair user."""


class InactiveUser(AuthStoreError):
    """The account exists but is inactive."""


class AuthStore:
    def __init__(self, db_path: str | Path, schema_path: str | Path | None = None):
        self.db_path = Path(db_path)
        self.schema_path = (
            Path(schema_path)
            if schema_path is not None
            else Path(__file__).with_name("auth_schema.sql")
        )

    @contextmanager
    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create tables and indexes. Safe to call more than once."""
        schema = self.schema_path.read_text(encoding="utf-8")
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(schema)

    @staticmethod
    def normalize_identity(provider: str, provider_id: str | int) -> tuple[str, str]:
        provider_name = str(provider).strip().lower()
        identity = str(provider_id).strip()
        if not provider_name or not identity:
            raise ValueError("provider and provider_id must not be empty")
        if provider_name == "email":
            identity = identity.casefold()
        if len(provider_name) > 32 or len(identity) > 255:
            raise ValueError("provider identity is too long")
        return provider_name, identity

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def get_user_for_identity(
        self, provider: str, provider_id: str | int
    ) -> dict[str, Any] | None:
        provider, provider_id = self.normalize_identity(provider, provider_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.user_id, u.created_at, u.updated_at, u.is_active
                FROM auth_links AS a
                JOIN users AS u ON u.user_id = a.user_id
                WHERE a.provider = ? AND a.provider_id = ?
                """,
                (provider, provider_id),
            ).fetchone()
        return dict(row) if row else None

    def get_or_create_user_for_identity(
        self, provider: str, provider_id: str | int, *, not_after: int | None = None
    ) -> tuple[int, bool]:
        """Return (user_id, created). Caller must verify provider identity first."""
        provider, provider_id = self.normalize_identity(provider, provider_id)
        now = int(time.time())

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not_after is not None and time.time() >= not_after:
                raise InactiveUser("Temporary login window expired")
            existing = conn.execute(
                """
                SELECT u.user_id, u.is_active
                FROM auth_links AS a
                JOIN users AS u ON u.user_id = a.user_id
                WHERE a.provider = ? AND a.provider_id = ?
                """,
                (provider, provider_id),
            ).fetchone()

            if existing:
                if not existing["is_active"]:
                    raise InactiveUser("Forest Fair account is inactive")
                conn.commit()
                return int(existing["user_id"]), False

            cursor = conn.execute(
                """
                INSERT INTO users (created_at, updated_at, is_active)
                VALUES (?, ?, 1)
                """,
                (now, now),
            )
            user_id = int(cursor.lastrowid)
            conn.execute(
                """
                INSERT INTO auth_links
                    (user_id, provider, provider_id, created_at, verified_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, provider, provider_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO auth_events (user_id, event_type, provider, created_at)
                VALUES (?, 'account_created', ?, ?)
                """,
                (user_id, provider, now),
            )
            conn.commit()
            return user_id, True

    def link_identity(
        self, user_id: int, provider: str, provider_id: str | int, *, session_id: int | None = None, not_after: int | None = None, max_session_age: int | None = None
    ) -> None:
        """Link a previously verified identity to an existing active user."""
        provider, provider_id = self.normalize_identity(provider, provider_id)
        if max_session_age is not None and (session_id is None or max_session_age < 1):
            raise ValueError("recent session is required")

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            if not_after is not None and time.time() >= not_after:
                raise InactiveUser("Temporary login window expired")
            user = conn.execute(
                "SELECT is_active FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not user or not user["is_active"]:
                raise InactiveUser("Forest Fair account is unavailable")

            if session_id is not None and not conn.execute(
                "SELECT 1 FROM sessions WHERE id=? AND user_id=? AND revoked_at IS NULL AND expires_at>? "
                "AND (? IS NULL OR (created_at>=? AND created_at<=?))",
                (session_id, user_id, now, max_session_age, now-(max_session_age or 0), now),
            ).fetchone():
                raise InactiveUser("Linking session is unavailable")

            existing = conn.execute(
                "SELECT user_id FROM auth_links WHERE provider = ? AND provider_id = ?",
                (provider, provider_id),
            ).fetchone()
            if existing:
                if int(existing["user_id"]) == int(user_id):
                    conn.commit()
                    return
                raise IdentityAlreadyLinked(
                    "This provider identity is already linked to another account"
                )

            conn.execute(
                """
                INSERT INTO auth_links
                    (user_id, provider, provider_id, created_at, verified_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, provider, provider_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO auth_events (user_id, event_type, provider, created_at)
                VALUES (?, 'identity_linked', ?, ?)
                """,
                (user_id, provider, now),
            )
            conn.execute(
                "UPDATE users SET updated_at = ? WHERE user_id = ?",
                (now, user_id),
            )
            conn.commit()

    def create_email_login_session_in_transaction(
        self,
        conn: sqlite3.Connection,
        email: str,
        *,
        device_label: str | None = None,
        now: int | None = None,
        lifetime_seconds: int = 30 * 24 * 60 * 60,
    ) -> tuple[int, bool, int, str, int]:
        """Create/reuse an email identity and session inside the caller's transaction."""
        provider, provider_id = self.normalize_identity("email", email)
        timestamp = int(time.time()) if now is None else int(now)
        if lifetime_seconds < 60:
            raise ValueError("session lifetime must be at least 60 seconds")

        existing = conn.execute(
            """
            SELECT u.user_id, u.is_active
            FROM auth_links AS a
            JOIN users AS u ON u.user_id = a.user_id
            WHERE a.provider = ? AND a.provider_id = ?
            """,
            (provider, provider_id),
        ).fetchone()
        if existing:
            if not existing["is_active"]:
                raise InactiveUser("Forest Fair account is unavailable")
            user_id = int(existing["user_id"])
            created = False
        else:
            cursor = conn.execute(
                """
                INSERT INTO users (created_at, updated_at, is_active)
                VALUES (?, ?, 1)
                """,
                (timestamp, timestamp),
            )
            user_id = int(cursor.lastrowid)
            created = True
            conn.execute(
                """
                INSERT INTO auth_links
                    (user_id, provider, provider_id, created_at, verified_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, provider, provider_id, timestamp, timestamp),
            )
            conn.execute(
                """
                INSERT INTO auth_events (user_id, event_type, provider, created_at)
                VALUES (?, 'account_created', ?, ?)
                """,
                (user_id, provider, timestamp),
            )

        token = secrets.token_urlsafe(32)
        expires_at = timestamp + int(lifetime_seconds)
        label = str(device_label)[:200] or None if device_label else None
        cursor = conn.execute(
            """
            INSERT INTO sessions
                (user_id, token_hash, created_at, expires_at, last_used_at, device_label)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                self._token_hash(token),
                timestamp,
                expires_at,
                timestamp,
                label,
            ),
        )
        session_id = int(cursor.lastrowid)
        conn.execute(
            """
            INSERT INTO auth_events (user_id, event_type, created_at)
            VALUES (?, 'session_created', ?)
            """,
            (user_id, timestamp),
        )
        return user_id, created, session_id, token, expires_at

    def create_session(
        self, user_id: int, lifetime_seconds: int = 30 * 24 * 60 * 60,
        device_label: str | None = None,
    ) -> tuple[int, str, int]:
        """Create a session; return (session_id, raw_token, expires_at).

        The raw token is returned once and must never be stored in the database
        or written to logs. Store only its hash.
        """
        if lifetime_seconds < 60:
            raise ValueError("session lifetime must be at least 60 seconds")
        now = int(time.time())
        expires_at = now + int(lifetime_seconds)
        token = secrets.token_urlsafe(32)
        token_hash = self._token_hash(token)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            user = conn.execute(
                "SELECT is_active FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not user or not user["is_active"]:
                raise InactiveUser("Forest Fair account is unavailable")
            cursor = conn.execute(
                """
                INSERT INTO sessions
                    (user_id, token_hash, created_at, expires_at, last_used_at, device_label)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, token_hash, now, expires_at, now, device_label),
            )
            session_id = int(cursor.lastrowid)
            conn.execute(
                """
                INSERT INTO auth_events (user_id, event_type, created_at)
                VALUES (?, 'session_created', ?)
                """,
                (user_id, now),
            )
            conn.commit()
        return session_id, token, expires_at

    def get_session(self, token: str) -> dict[str, Any] | None:
        """Validate a raw session token and return its user/session metadata."""
        if not token:
            return None
        now = int(time.time())
        token_hash = self._token_hash(token)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT s.id AS session_id, s.user_id, s.created_at, s.expires_at,
                       s.device_label, u.is_active, s.token_hash
                FROM sessions AS s
                JOIN users AS u ON u.user_id = s.user_id
                WHERE s.token_hash = ? AND s.revoked_at IS NULL
                      AND s.expires_at > ? AND u.is_active = 1
                """,
                (token_hash, now),
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE sessions SET last_used_at = ? WHERE id = ?",
                    (now, row["session_id"]),
                )
            conn.commit()
        return dict(row) if row else None

    def list_sessions(self, user_id: int) -> list[dict[str, Any]]:
        now = int(time.time())
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, expires_at, last_used_at, device_label
                FROM sessions
                WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ?
                ORDER BY last_used_at DESC
                """,
                (user_id, now),
            ).fetchall()
        return [dict(row) for row in rows]

    def revoke_session(self, user_id: int, session_id: int) -> bool:
        now = int(time.time())
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE sessions SET revoked_at = ?
                WHERE id = ? AND user_id = ? AND revoked_at IS NULL
                """,
                (now, session_id, user_id),
            )
            if cursor.rowcount:
                conn.execute(
                    """
                    INSERT INTO auth_events (user_id, event_type, created_at)
                    VALUES (?, 'session_revoked', ?)
                    """,
                    (user_id, now),
                )
        return cursor.rowcount > 0

    def revoke_all_sessions(self, user_id: int) -> int:
        now = int(time.time())
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE sessions SET revoked_at = ?
                WHERE user_id = ? AND revoked_at IS NULL
                """,
                (now, user_id),
            )
            conn.execute(
                """
                INSERT INTO auth_events (user_id, event_type, created_at)
                VALUES (?, 'all_sessions_revoked', ?)
                """,
                (user_id, now),
            )
        return cursor.rowcount

    def get_or_create_user_for_telegram_oidc(
        self, telegram_user_id: int, subject: str
    ) -> tuple[int, bool]:
        """Resolve Telegram's signed profile id and OIDC sub to one account.

        Telegram documents profile.id as the Telegram user ID, while sub is a
        distinct OIDC subject. Both claims must come from a verified ID token.
        Never merge identities that already belong to different accounts.
        """
        telegram_provider, telegram_id = self.normalize_identity(
            "telegram", telegram_user_id
        )
        oidc_provider, oidc_subject = self.normalize_identity(
            "telegram_oidc", subject
        )
        if not telegram_id.isdigit() or int(telegram_id) <= 0:
            raise ValueError("invalid Telegram user id")

        now = int(time.time())
        identities = (
            (telegram_provider, telegram_id),
            (oidc_provider, oidc_subject),
        )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT provider, provider_id, user_id
                FROM auth_links
                WHERE (provider = ? AND provider_id = ?)
                   OR (provider = ? AND provider_id = ?)
                """,
                (telegram_provider, telegram_id, oidc_provider, oidc_subject),
            ).fetchall()
            owners = {int(row["user_id"]) for row in rows}
            if len(owners) > 1:
                raise IdentityAlreadyLinked(
                    "Telegram OIDC identity conflicts with an existing account"
                )

            created = not owners
            if created:
                cursor = conn.execute(
                    "INSERT INTO users (created_at, updated_at, is_active) VALUES (?, ?, 1)",
                    (now, now),
                )
                user_id = int(cursor.lastrowid)
                conn.execute(
                    """
                    INSERT INTO auth_events (user_id, event_type, provider, created_at)
                    VALUES (?, 'account_created', ?, ?)
                    """,
                    (user_id, oidc_provider, now),
                )
            else:
                user_id = owners.pop()
                user = conn.execute(
                    "SELECT is_active FROM users WHERE user_id = ?", (user_id,)
                ).fetchone()
                if not user or not user["is_active"]:
                    raise InactiveUser("Forest Fair account is inactive")

            existing = {
                (row["provider"], row["provider_id"]) for row in rows
            }
            for provider, provider_id in identities:
                if (provider, provider_id) not in existing:
                    conn.execute(
                        """
                        INSERT INTO auth_links
                            (user_id, provider, provider_id, created_at, verified_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (user_id, provider, provider_id, now, now),
                    )
                    if not created:
                        conn.execute(
                            """
                            INSERT INTO auth_events
                                (user_id, event_type, provider, created_at)
                            VALUES (?, 'identity_linked', ?, ?)
                            """,
                            (user_id, provider, now),
                        )

            conn.execute(
                "UPDATE users SET updated_at = ? WHERE user_id = ?",
                (now, user_id),
            )
            conn.commit()
            return user_id, created

    @staticmethod
    def _vk_state_hash(state: str) -> str:
        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    def create_vk_oauth_transaction(
        self, state: str, code_verifier: str, browser_binding: str,
        lifetime_seconds: int = 600, *, now: int | None = None,
    ) -> str:
        if not isinstance(state, str) or not 20 <= len(state) <= 256:
            raise ValueError("invalid VK OAuth state")
        if not isinstance(code_verifier, str) or not 43 <= len(code_verifier) <= 128:
            raise ValueError("invalid VK PKCE verifier")
        if not isinstance(browser_binding, str) or not 32 <= len(browser_binding) <= 256:
            raise ValueError("invalid VK browser binding")
        if not 60 <= int(lifetime_seconds) <= 900:
            raise ValueError("invalid VK transaction lifetime")
        timestamp = int(time.time()) if now is None else int(now)
        state_hash = self._vk_state_hash(state)
        browser_hash = self._token_hash(browser_binding)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM vk_oauth_transactions WHERE expires_at <= ?", (timestamp,))
            conn.execute(
                """INSERT INTO vk_oauth_transactions
                   (state_hash, code_verifier, browser_hash, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (state_hash, code_verifier, browser_hash, timestamp,
                 timestamp + int(lifetime_seconds)),
            )
            conn.commit()
        return state_hash

    def get_vk_oauth_transaction(
        self, state: str, *, now: int | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(state, str) or not 20 <= len(state) <= 256:
            return None
        timestamp = int(time.time()) if now is None else int(now)
        state_hash = self._vk_state_hash(state)
        with self._connect() as conn:
            row = conn.execute(
                """SELECT state_hash, code_verifier, browser_hash, created_at, expires_at
                   FROM vk_oauth_transactions
                   WHERE state_hash = ? AND consumed_at IS NULL AND expires_at > ?""",
                (state_hash, timestamp),
            ).fetchone()
        return dict(row) if row else None

    def consume_vk_oauth_transaction(
        self, state: str, browser_binding: str, *, now: int | None = None,
    ) -> dict[str, Any] | None:
        if (not isinstance(state, str) or not 20 <= len(state) <= 256
                or not isinstance(browser_binding, str)
                or not 32 <= len(browser_binding) <= 256):
            return None
        timestamp = int(time.time()) if now is None else int(now)
        state_hash = self._vk_state_hash(state)
        browser_hash = self._token_hash(browser_binding)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT code_verifier, browser_hash, created_at, expires_at
                   FROM vk_oauth_transactions
                   WHERE state_hash = ? AND browser_hash = ?
                     AND consumed_at IS NULL AND expires_at > ?""",
                (state_hash, browser_hash, timestamp),
            ).fetchone()
            if not row:
                conn.rollback()
                return None
            cursor = conn.execute(
                """UPDATE vk_oauth_transactions SET consumed_at = ?
                   WHERE state_hash = ? AND browser_hash = ?
                     AND consumed_at IS NULL AND expires_at > ?""",
                (timestamp, state_hash, browser_hash, timestamp),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
            return dict(row)

    def delete_expired_vk_oauth_transactions(self, *, now: int | None = None) -> int:
        timestamp = int(time.time()) if now is None else int(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM vk_oauth_transactions WHERE expires_at <= ?",
                (timestamp,),
            )
            conn.commit()
            return cursor.rowcount

    def create_yandex_oauth_transaction(
        self, state: str, code_verifier: str, browser_binding: str,
        lifetime_seconds: int = 600, *, now: int | None = None,
    ) -> str:
        if not isinstance(state, str) or not 20 <= len(state) <= 256:
            raise ValueError("invalid Yandex OAuth state")
        if not isinstance(code_verifier, str) or not 43 <= len(code_verifier) <= 128:
            raise ValueError("invalid Yandex PKCE verifier")
        if not isinstance(browser_binding, str) or not 32 <= len(browser_binding) <= 256:
            raise ValueError("invalid Yandex browser binding")
        if not 60 <= int(lifetime_seconds) <= 900:
            raise ValueError("invalid Yandex transaction lifetime")
        timestamp = int(time.time()) if now is None else int(now)
        state_hash = self._vk_state_hash(state)
        browser_hash = self._token_hash(browser_binding)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM yandex_oauth_transactions WHERE expires_at <= ?", (timestamp,))
            conn.execute(
                """INSERT INTO yandex_oauth_transactions
                   (state_hash, code_verifier, browser_hash, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (state_hash, code_verifier, browser_hash, timestamp,
                 timestamp + int(lifetime_seconds)),
            )
            conn.commit()
        return state_hash

    def get_yandex_oauth_transaction(
        self, state: str, *, now: int | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(state, str) or not 20 <= len(state) <= 256:
            return None
        timestamp = int(time.time()) if now is None else int(now)
        state_hash = self._vk_state_hash(state)
        with self._connect() as conn:
            row = conn.execute(
                """SELECT state_hash, code_verifier, browser_hash, created_at, expires_at
                   FROM yandex_oauth_transactions
                   WHERE state_hash = ? AND consumed_at IS NULL AND expires_at > ?""",
                (state_hash, timestamp),
            ).fetchone()
        return dict(row) if row else None

    def consume_yandex_oauth_transaction(
        self, state: str, browser_binding: str, *, now: int | None = None,
    ) -> dict[str, Any] | None:
        if (not isinstance(state, str) or not 20 <= len(state) <= 256
                or not isinstance(browser_binding, str)
                or not 32 <= len(browser_binding) <= 256):
            return None
        timestamp = int(time.time()) if now is None else int(now)
        state_hash = self._vk_state_hash(state)
        browser_hash = self._token_hash(browser_binding)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT code_verifier, browser_hash, created_at, expires_at
                   FROM yandex_oauth_transactions
                   WHERE state_hash = ? AND browser_hash = ?
                     AND consumed_at IS NULL AND expires_at > ?""",
                (state_hash, browser_hash, timestamp),
            ).fetchone()
            if not row:
                conn.rollback()
                return None
            cursor = conn.execute(
                """UPDATE yandex_oauth_transactions SET consumed_at = ?
                   WHERE state_hash = ? AND browser_hash = ?
                     AND consumed_at IS NULL AND expires_at > ?""",
                (timestamp, state_hash, browser_hash, timestamp),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
            return dict(row)

    def delete_expired_yandex_oauth_transactions(self, *, now: int | None = None) -> int:
        timestamp = int(time.time()) if now is None else int(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM yandex_oauth_transactions WHERE expires_at <= ?",
                (timestamp,),
            )
            conn.commit()
            return cursor.rowcount

    def create_oidc_transaction(
        self,
        state: str,
        nonce: str,
        code_verifier: str,
        lifetime_seconds: int = 600,
    ) -> None:
        """Persist a short-lived OIDC transaction without storing raw state/nonce."""
        if not isinstance(state, str) or not 20 <= len(state) <= 256:
            raise ValueError("invalid OIDC state")
        if not isinstance(nonce, str) or not 20 <= len(nonce) <= 256:
            raise ValueError("invalid OIDC nonce")
        if not isinstance(code_verifier, str) or not 43 <= len(code_verifier) <= 128:
            raise ValueError("invalid PKCE verifier")
        if not 60 <= int(lifetime_seconds) <= 900:
            raise ValueError("invalid OIDC transaction lifetime")

        now = int(time.time())
        state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
        nonce_hash = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM oidc_transactions WHERE expires_at < ?",
                (now - 86400,),
            )
            conn.execute(
                """
                INSERT INTO oidc_transactions
                    (state_hash, nonce_hash, code_verifier, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (state_hash, nonce_hash, code_verifier, now, now + int(lifetime_seconds)),
            )
            conn.commit()

    def consume_oidc_transaction(
        self, state: str, *, now: int | None = None
    ) -> dict[str, Any] | None:
        """Atomically consume an unexpired OIDC state exactly once."""
        if not isinstance(state, str) or not state or len(state) > 256:
            return None
        timestamp = int(time.time()) if now is None else int(now)
        state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT nonce_hash, code_verifier, created_at, expires_at
                FROM oidc_transactions
                WHERE state_hash = ? AND consumed_at IS NULL AND expires_at > ?
                """,
                (state_hash, timestamp),
            ).fetchone()
            if not row:
                conn.rollback()
                return None
            cursor = conn.execute(
                """
                UPDATE oidc_transactions SET consumed_at = ?
                WHERE state_hash = ? AND consumed_at IS NULL AND expires_at > ?
                """,
                (timestamp, state_hash, timestamp),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            conn.commit()
            return dict(row)

    def create_login_ticket(
        self, user_id: int, lifetime_seconds: int = 180, *, expires_not_after: int | None = None, provider: str | None = None, browser_binding: str | None = None,
        session_not_after: int | None = None
    ) -> str:
        """Create a short-lived one-time browser handoff ticket."""
        if not 60 <= int(lifetime_seconds) <= 300:
            raise ValueError("invalid login ticket lifetime")
        now = int(time.time())
        if provider not in (None, "yandex"):
            raise ValueError("invalid ticket provider")
        if provider == "yandex":
            if (not isinstance(browser_binding, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", browser_binding)
                    or type(session_not_after) is not int or type(expires_not_after) is not int
                    or session_not_after < expires_not_after):
                raise ValueError("Yandex browser binding and deadline are required")
        elif browser_binding is not None or session_not_after is not None:
            raise ValueError("unexpected ticket binding")
        ticket = ("ya." if provider == "yandex" else "") + secrets.token_urlsafe(32)
        ticket_hash = self._token_hash(ticket)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            expires_at = now + int(lifetime_seconds)
            if expires_not_after is not None:
                expires_at = min(expires_at, expires_not_after)
                if expires_at <= now:
                    raise InactiveUser("Temporary login window expired")
            conn.execute(
                "DELETE FROM auth_login_tickets WHERE expires_at < ?",
                (now - 86400,),
            )
            user = conn.execute(
                "SELECT is_active FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not user or not user["is_active"]:
                raise InactiveUser("Forest Fair account is unavailable")
            conn.execute(
                """
                INSERT INTO auth_login_tickets
                    (ticket_hash, user_id, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (ticket_hash, user_id, now, expires_at),
            )
            if provider == "yandex":
                conn.execute("INSERT INTO yandex_ticket_bindings VALUES (?,?,?)",
                             (ticket_hash, self._token_hash(browser_binding), session_not_after))
            conn.commit()
        return ticket

    def consume_login_ticket_and_create_session(
        self,
        ticket: str,
        *,
        device_label: str | None = None,
        now: int | None = None,
        lifetime_seconds: int = 30 * 24 * 60 * 60,
        browser_binding: str | None = None, window_deadline: int | None = None,
    ) -> tuple[int, str, int] | None:
        """Consume a one-time browser ticket and issue a session atomically."""
        if not isinstance(ticket, str) or not ticket or len(ticket) > 256:
            return None
        is_yandex = ticket.startswith("ya.")
        if is_yandex and (not isinstance(browser_binding, str)
                          or not re.fullmatch(r"[A-Za-z0-9_-]{43}", browser_binding)
                          or type(window_deadline) is not int):
            return None
        if not is_yandex and (browser_binding is not None or window_deadline is not None):
            return None
        timestamp = int(time.time()) if now is None else int(now)
        if lifetime_seconds < 60:
            raise ValueError("session lifetime must be at least 60 seconds")
        ticket_hash = self._token_hash(ticket)
        token = secrets.token_urlsafe(32)
        expires_at = timestamp + int(lifetime_seconds)
        label = str(device_label)[:200] or None if device_label else None

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if now is None:
                timestamp = int(time.time())
                expires_at = timestamp + int(lifetime_seconds)
            row = conn.execute(
                """
                SELECT user_id FROM auth_login_tickets
                WHERE ticket_hash = ? AND consumed_at IS NULL AND expires_at > ?
                """,
                (ticket_hash, timestamp),
            ).fetchone()
            if not row:
                conn.rollback()
                return None
            if is_yandex:
                binding = conn.execute("SELECT browser_hash, window_deadline FROM yandex_ticket_bindings WHERE ticket_hash=?",
                                       (ticket_hash,)).fetchone()
                if (not binding or binding["window_deadline"] != window_deadline
                        or window_deadline <= timestamp
                        or not hmac.compare_digest(binding["browser_hash"], self._token_hash(browser_binding))):
                    conn.rollback()
                    return None
                expires_at = min(expires_at, window_deadline)
            user_id = int(row["user_id"])
            user = conn.execute(
                "SELECT is_active FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not user or not user["is_active"]:
                conn.rollback()
                return None
            cursor = conn.execute(
                """
                UPDATE auth_login_tickets SET consumed_at = ?
                WHERE ticket_hash = ? AND consumed_at IS NULL AND expires_at > ?
                """,
                (timestamp, ticket_hash, timestamp),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None
            cursor = conn.execute(
                """
                INSERT INTO sessions
                    (user_id, token_hash, created_at, expires_at, last_used_at, device_label)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, self._token_hash(token), timestamp, expires_at, timestamp, label),
            )
            session_id = int(cursor.lastrowid)
            if is_yandex:
                conn.execute("INSERT INTO yandex_canary_sessions VALUES (?,?)",
                             (session_id, window_deadline))
            conn.execute(
                """
                INSERT INTO auth_events (user_id, event_type, created_at)
                VALUES (?, 'session_created', ?)
                """,
                (user_id, timestamp),
            )
            conn.commit()
        return session_id, token, expires_at

    def record_event(
        self, event_type: str, user_id: int | None = None,
        provider: str | None = None, details: dict[str, Any] | None = None,
    ) -> None:
        details_json = json.dumps(details, ensure_ascii=False) if details else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO auth_events
                    (user_id, event_type, provider, created_at, details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, event_type, provider, int(time.time()), details_json),
            )

    def save_user_profile(
        self,
        user_id: int,
        display_name: str | None = None,
        avatar_url: str | None = None,
    ) -> dict[str, Any]:
        """Save or update sanitized visual profile for a user."""
        user_id = int(user_id)
        cleaned_name: str | None = None
        if display_name is not None:
            cleaned_name = " ".join(str(display_name).split())[:100].strip()
            if not cleaned_name:
                cleaned_name = None

        cleaned_avatar: str | None = None
        if avatar_url is not None:
            raw_url = str(avatar_url).strip()
            if raw_url.startswith("https://") and len(raw_url) <= 500:
                cleaned_avatar = raw_url

        now = int(time.time())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            user = conn.execute(
                "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not user:
                raise AuthStoreError("User not found")

            existing = conn.execute(
                "SELECT display_name, avatar_url FROM user_profiles WHERE user_id = ?",
                (user_id,),
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO user_profiles (user_id, display_name, avatar_url, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (user_id, cleaned_name, cleaned_avatar, now),
                )
            else:
                final_name = cleaned_name if cleaned_name is not None else existing["display_name"]
                final_avatar = cleaned_avatar if cleaned_avatar is not None else existing["avatar_url"]
                conn.execute(
                    """
                    UPDATE user_profiles
                    SET display_name = ?, avatar_url = ?, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (final_name, final_avatar, now, user_id),
                )
            conn.commit()

        return self.get_user_profile(user_id)

    def get_user_profile(self, user_id: int) -> dict[str, Any]:
        """Return user profile with safe fallback display name and linked providers."""
        user_id = int(user_id)
        with self._connect() as conn:
            profile_row = conn.execute(
                "SELECT display_name, avatar_url FROM user_profiles WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            link_rows = conn.execute(
                "SELECT provider, provider_id FROM auth_links WHERE user_id = ? ORDER BY id ASC",
                (user_id,),
            ).fetchall()

        display_name = profile_row["display_name"] if profile_row else None
        avatar_url = profile_row["avatar_url"] if profile_row else None
        providers = []
        email_identity = None
        telegram_identity = None
        vk_identity = None

        for row in link_rows:
            p = row["provider"]
            if p not in providers:
                providers.append(p)
            if p == "email" and email_identity is None:
                email_identity = row["provider_id"]
            elif p == "telegram" and telegram_identity is None:
                telegram_identity = row["provider_id"]
            elif p == "vk" and vk_identity is None:
                vk_identity = row["provider_id"]

        if not display_name:
            if email_identity:
                display_name = email_identity
            elif telegram_identity:
                display_name = f"Telegram #{telegram_identity}"
            elif vk_identity:
                display_name = f"VK #{vk_identity}"
            else:
                display_name = f"ID #{user_id}"

        return {
            "user_id": user_id,
            "display_name": display_name,
            "avatar_url": avatar_url,
            "providers": providers,
        }
