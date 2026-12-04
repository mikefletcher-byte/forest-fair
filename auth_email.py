"""Secure one-time email verification codes for Forest Fair.

The caller is responsible for actually delivering the returned code by email
and for linking the verified email to an account after successful verification.
Never log or persist the plaintext code or pepper.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, TypeVar


_Result = TypeVar("_Result")


class EmailCodeError(Exception):
    """Base class for email-code errors."""


class EmailCodeRateLimited(EmailCodeError):
    """The per-address or service-wide email-code send limit was reached."""

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class EmailCodeService:
    PURPOSES = {"login", "link", "replace"}
    GLOBAL_SEND_LIMIT = 10
    GLOBAL_SEND_WINDOW_SECONDS = 600

    def __init__(
        self,
        db_path: str | Path,
        pepper: str | bytes,
        *,
        code_ttl_seconds: int = 600,
        resend_cooldown_seconds: int = 60,
        max_attempts: int = 5,
        clock=None,
    ):
        if isinstance(pepper, str):
            pepper = pepper.encode("utf-8")
        if not pepper or len(pepper) < 32:
            raise ValueError("email-code pepper must contain at least 32 bytes")
        if code_ttl_seconds < 60:
            raise ValueError("code TTL must be at least 60 seconds")
        if resend_cooldown_seconds < 1:
            raise ValueError("resend cooldown must be positive")
        if not 1 <= max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10")

        self.db_path = Path(db_path)
        self._pepper = bytes(pepper)
        self.code_ttl_seconds = int(code_ttl_seconds)
        self.resend_cooldown_seconds = int(resend_cooldown_seconds)
        self.max_attempts = int(max_attempts)
        self._clock = clock or time.time

    @staticmethod
    def normalize_email(email: str) -> str:
        normalized = str(email).strip().casefold()
        if (
            not normalized
            or len(normalized) > 254
            or normalized.count("@") != 1
            or normalized.startswith("@")
            or normalized.endswith("@")
            or any(ch.isspace() for ch in normalized)
        ):
            raise ValueError("invalid email address")
        return normalized

    @contextmanager
    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path), timeout=10, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            yield conn
        finally:
            conn.close()

    def _code_hash(self, email: str, purpose: str, code: str) -> str:
        message = f"{email}\n{purpose}\n{code}".encode("utf-8")
        return hmac.new(self._pepper, message, hashlib.sha256).hexdigest()

    def create_code(
        self, email: str, purpose: str = "login", user_id: int | None = None
    ) -> str:
        email = self.normalize_email(email)
        purpose = str(purpose).strip().lower()
        if purpose not in self.PURPOSES:
            raise ValueError("unsupported email-code purpose")
        if purpose in {"link", "replace"} and user_id is None:
            raise ValueError("user_id is required for link/replace codes")

        now = int(self._clock())
        code = f"{secrets.randbelow(1_000_000):06d}"
        code_hash = self._code_hash(email, purpose, code)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            recent = conn.execute(
                """
                SELECT created_at FROM email_codes
                WHERE email = ? AND purpose = ?
                ORDER BY created_at DESC, id DESC LIMIT 1
                """,
                (email, purpose),
            ).fetchone()
            if recent and now - int(recent["created_at"]) < self.resend_cooldown_seconds:
                retry_after = self.resend_cooldown_seconds - (
                    now - int(recent["created_at"])
                )
                conn.rollback()
                raise EmailCodeRateLimited(
                    "please wait before requesting another code", retry_after
                )

            window_start = now - self.GLOBAL_SEND_WINDOW_SECONDS
            conn.execute(
                "DELETE FROM email_code_send_events WHERE created_at <= ?",
                (window_start,),
            )
            recent_sends = int(
                conn.execute(
                    "SELECT COUNT(*) FROM email_code_send_events WHERE created_at > ?",
                    (window_start,),
                ).fetchone()[0]
            )
            if recent_sends >= self.GLOBAL_SEND_LIMIT:
                oldest = int(
                    conn.execute(
                        """
                        SELECT MIN(created_at) FROM email_code_send_events
                        WHERE created_at > ?
                        """,
                        (window_start,),
                    ).fetchone()[0]
                )
                retry_after = max(
                    1, oldest + self.GLOBAL_SEND_WINDOW_SECONDS - now
                )
                conn.rollback()
                raise EmailCodeRateLimited(
                    "email code send limit reached", retry_after
                )

            # Invalidate all older unconsumed codes for this email and purpose.
            conn.execute(
                """
                UPDATE email_codes SET consumed_at = ?
                WHERE email = ? AND purpose = ? AND consumed_at IS NULL
                """,
                (now, email, purpose),
            )
            conn.execute(
                "INSERT INTO email_code_send_events (created_at) VALUES (?)",
                (now,),
            )
            conn.execute(
                """
                INSERT INTO email_codes
                    (email, code_hash, purpose, user_id, created_at, expires_at, attempts)
                VALUES (?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    email, code_hash, purpose, user_id, now,
                    now + self.code_ttl_seconds,
                ),
            )
            conn.commit()
        return code

    def resend_seconds_remaining(self, email: str, purpose: str = "login") -> int:
        email = self.normalize_email(email)
        purpose = str(purpose).strip().lower()
        if purpose not in self.PURPOSES:
            raise ValueError("unsupported email-code purpose")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT created_at FROM email_codes
                WHERE email = ? AND purpose = ?
                ORDER BY created_at DESC, id DESC LIMIT 1
                """,
                (email, purpose),
            ).fetchone()
        if not row:
            return 0
        elapsed = int(self._clock()) - int(row["created_at"])
        return max(0, self.resend_cooldown_seconds - elapsed)

    def invalidate_code(self, email: str, purpose: str = "login") -> None:
        """Invalidate the newest unconsumed code, for example after mail delivery fails."""
        email = self.normalize_email(email)
        purpose = str(purpose).strip().lower()
        if purpose not in self.PURPOSES:
            raise ValueError("unsupported email-code purpose")
        now = int(self._clock())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE email_codes SET consumed_at = ?
                WHERE id = (
                    SELECT id FROM email_codes
                    WHERE email = ? AND purpose = ? AND consumed_at IS NULL
                    ORDER BY created_at DESC, id DESC LIMIT 1
                )
                """,
                (now, email, purpose),
            )

    def verify_code(
        self,
        email: str,
        code: str,
        purpose: str = "login",
        user_id: int | None = None,
    ) -> bool:
        """Consume a valid code once. Invalid attempts count toward lockout."""
        valid, _ = self.verify_code_with_transaction(
            email,
            code,
            lambda _conn: None,
            purpose=purpose,
            user_id=user_id,
        )
        return valid

    def verify_code_with_transaction(
        self,
        email: str,
        code: str,
        on_valid: Callable[[sqlite3.Connection], _Result],
        purpose: str = "login",
        user_id: int | None = None,
    ) -> tuple[bool, _Result | None]:
        """Run on_valid and consume the OTP in one SQLite transaction.

        Invalid attempts are committed as usual. If on_valid raises, account,
        session and OTP changes all roll back, leaving the valid code usable.
        """
        email = self.normalize_email(email)
        purpose = str(purpose).strip().lower()
        if purpose not in self.PURPOSES:
            raise ValueError("unsupported email-code purpose")
        if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
            candidate_hash = self._code_hash(email, purpose, "invalid-input")
        else:
            candidate_hash = self._code_hash(email, purpose, code)

        now = int(self._clock())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT id, code_hash, user_id, expires_at, attempts
                    FROM email_codes
                    WHERE email = ? AND purpose = ? AND consumed_at IS NULL
                    ORDER BY created_at DESC, id DESC LIMIT 1
                    """,
                    (email, purpose),
                ).fetchone()

                if not row or int(row["expires_at"]) <= now:
                    if row:
                        conn.execute(
                            "UPDATE email_codes SET consumed_at = ? WHERE id = ?",
                            (now, row["id"]),
                        )
                    conn.commit()
                    return False, None

                if int(row["attempts"]) >= self.max_attempts:
                    conn.execute(
                        "UPDATE email_codes SET consumed_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                    conn.commit()
                    return False, None

                valid = hmac.compare_digest(
                    candidate_hash, str(row["code_hash"])
                )
                if user_id is not None and row["user_id"] != user_id:
                    valid = False
                if purpose in {"link", "replace"} and user_id is None:
                    valid = False

                if not valid:
                    new_attempts = int(row["attempts"]) + 1
                    conn.execute(
                        """
                        UPDATE email_codes
                        SET attempts = ?, consumed_at = ?
                        WHERE id = ?
                        """,
                        (
                            new_attempts,
                            now if new_attempts >= self.max_attempts else None,
                            row["id"],
                        ),
                    )
                    conn.commit()
                    return False, None

                result = on_valid(conn)
                cursor = conn.execute(
                    """
                    UPDATE email_codes SET consumed_at = ?
                    WHERE id = ? AND consumed_at IS NULL
                    """,
                    (now, row["id"]),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    return False, None
                conn.commit()
                return True, result
            except Exception:
                conn.rollback()
                raise
