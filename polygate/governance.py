"""Administrator identities, roles, sessions and immutable audit events."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any

from .schema import SCHEMA_VERSIONS, ensure_schema_version

ROLE_LEVEL = {"viewer": 10, "operator": 20, "owner": 30}
VALID_ROLES = frozenset(ROLE_LEVEL)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    last_login_at REAL
);
CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    csrf_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    revoked_at REAL
);
CREATE INDEX IF NOT EXISTS idx_admin_sessions_user ON admin_sessions(user_id, expires_at);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    role TEXT NOT NULL,
    action TEXT NOT NULL,
    resource TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'ok',
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    before_hash TEXT NOT NULL DEFAULT '',
    after_hash TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_events(actor, ts);
CREATE TRIGGER IF NOT EXISTS audit_events_no_update
BEFORE UPDATE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit events are immutable');
END;
CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
BEFORE DELETE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit events are immutable');
END;
"""

_DUMMY_PASSWORD_HASH = (
    "scrypt$16384$MDAwMDAwMDAwMDAwMDAwMA==$"
    "AA7zXkNZ1g7p4z6B2s7Y6jYz7S8xQ9uYb0I5wV4Xv2H8="
)


@dataclass(frozen=True)
class AdminIdentity:
    actor: str
    role: str
    method: str
    user_id: str = ""

    def allows(self, minimum: str) -> bool:
        return ROLE_LEVEL.get(self.role, 0) >= ROLE_LEVEL.get(minimum, 999)


@dataclass(frozen=True)
class AdminSession:
    token: str
    csrf_token: str
    identity: AdminIdentity
    expires_at: float


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    rounds = 2**14
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=rounds, r=8, p=1, dklen=32)
    return "scrypt${}${}${}".format(
        rounds,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(derived).decode("ascii"),
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, rounds_text, salt_text, digest_text = encoded.split("$", 3)
        if scheme != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_text.encode("ascii"))
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=int(rounds_text), r=8, p=1, dklen=len(expected)
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


class GovernanceStore:
    """SQLite-backed local administrators, short-lived sessions and audit trail."""

    def __init__(self, db_path: str | None = None, *, session_hours: float = 12.0):
        self.session_seconds = max(300.0, float(session_hours) * 3600.0)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._users: dict[str, dict[str, Any]] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._audit: list[dict[str, Any]] = []
        if db_path:
            self._conn = sqlite3.connect(db_path, check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()
            ensure_schema_version(
                self._conn,
                "governance",
                SCHEMA_VERSIONS["governance"],
                "administrators, sessions and immutable audit events",
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _public_user(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "username": row["username"],
            "display_name": row.get("display_name", ""),
            "role": row["role"],
            "active": bool(row.get("active", 1)),
            "created_at": row.get("created_at"),
            "last_login_at": row.get("last_login_at"),
        }

    def create_user(
        self,
        username: str,
        password: str,
        *,
        role: str = "operator",
        display_name: str = "",
    ) -> dict[str, Any]:
        username = str(username or "").strip()
        if not username or len(username) > 80:
            raise ValueError("username is required and must be at most 80 characters")
        if role not in VALID_ROLES:
            raise ValueError(f"role must be one of: {', '.join(sorted(VALID_ROLES))}")
        if len(str(password or "")) < 10:
            raise ValueError("password must contain at least 10 characters")
        row = {
            "id": uuid.uuid4().hex,
            "username": username,
            "display_name": str(display_name or "").strip()[:120],
            "password_hash": hash_password(str(password)),
            "role": role,
            "active": 1,
            "created_at": time.time(),
            "last_login_at": None,
        }
        with self._lock:
            if self._conn is None:
                if any(item["username"] == username for item in self._users.values()):
                    raise ValueError("username already exists")
                self._users[row["id"]] = row
            else:
                try:
                    self._conn.execute(
                        "INSERT INTO admin_users(id,username,display_name,password_hash,role,active,created_at,last_login_at) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        tuple(row[key] for key in (
                            "id", "username", "display_name", "password_hash", "role", "active", "created_at", "last_login_at",
                        )),
                    )
                    self._conn.commit()
                except sqlite3.IntegrityError as exc:
                    raise ValueError("username already exists") from exc
        return self._public_user(row)

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._conn is None:
                rows = list(self._users.values())
            else:
                cursor = self._conn.execute(
                    "SELECT id,username,display_name,role,active,created_at,last_login_at,password_hash "
                    "FROM admin_users ORDER BY created_at ASC"
                )
                rows = [
                    {
                        "id": r[0], "username": r[1], "display_name": r[2], "role": r[3],
                        "active": r[4], "created_at": r[5], "last_login_at": r[6], "password_hash": r[7],
                    }
                    for r in cursor.fetchall()
                ]
        return [self._public_user(row) for row in rows]

    def user_count(self) -> int:
        return len(self.list_users())

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        return next((item for item in self.list_users() if item["id"] == str(user_id)), None)

    def update_user(self, user_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if "display_name" in patch and patch["display_name"] is not None:
            fields["display_name"] = str(patch["display_name"]).strip()[:120]
        if "role" in patch and patch["role"] is not None:
            if patch["role"] not in VALID_ROLES:
                raise ValueError("invalid role")
            fields["role"] = patch["role"]
        if "active" in patch and patch["active"] is not None:
            fields["active"] = 1 if patch["active"] else 0
        if "password" in patch and patch["password"] is not None:
            password = str(patch["password"])
            if len(password) < 10:
                raise ValueError("password must contain at least 10 characters")
            fields["password_hash"] = hash_password(password)
        if not fields:
            user = self.get_user(user_id)
            if user is None:
                raise KeyError(user_id)
            return user
        assignments = ",".join(f"{key}=?" for key in fields)
        with self._lock:
            if self._conn is None:
                item = self._users.get(user_id)
                if item is None:
                    raise KeyError(user_id)
                if (
                    bool(item.get("active")) and item.get("role") == "owner"
                    and (fields.get("active") == 0 or ("role" in fields and fields["role"] != "owner"))
                    and not any(
                        other["id"] != user_id and other.get("active") and other.get("role") == "owner"
                        for other in self._users.values()
                    )
                ):
                    raise ValueError("cannot demote or deactivate the last active owner")
                item.update(fields)
            else:
                current = self._conn.execute(
                    "SELECT role,active FROM admin_users WHERE id=?", (user_id,)
                ).fetchone()
                if current is None:
                    raise KeyError(user_id)
                becoming_non_owner = bool(current[1]) and current[0] == "owner" and (
                    fields.get("active") == 0 or ("role" in fields and fields["role"] != "owner")
                )
                if becoming_non_owner:
                    other = self._conn.execute(
                        "SELECT 1 FROM admin_users WHERE id<>? AND role='owner' AND active=1 LIMIT 1",
                        (user_id,),
                    ).fetchone()
                    if other is None:
                        raise ValueError("cannot demote or deactivate the last active owner")
                cursor = self._conn.execute(
                    f"UPDATE admin_users SET {assignments} WHERE id=?", (*fields.values(), user_id)
                )
                if cursor.rowcount == 0:
                    raise KeyError(user_id)
                self._conn.commit()
        user = self.get_user(user_id)
        if user is None:
            raise KeyError(user_id)
        return user

    def authenticate(self, username: str, password: str) -> dict[str, Any] | None:
        with self._lock:
            if self._conn is None:
                row = next((item for item in self._users.values() if item["username"] == username), None)
            else:
                r = self._conn.execute(
                    "SELECT id,username,display_name,password_hash,role,active,created_at,last_login_at "
                    "FROM admin_users WHERE username=?",
                    (str(username),),
                ).fetchone()
                row = None if r is None else {
                    "id": r[0], "username": r[1], "display_name": r[2], "password_hash": r[3],
                    "role": r[4], "active": r[5], "created_at": r[6], "last_login_at": r[7],
                }
        if row is None:
            # Keep unknown-user logins on the same scrypt path to reduce account
            # enumeration through response timing.
            verify_password(password, _DUMMY_PASSWORD_HASH)
            return None
        if not row.get("active") or not verify_password(password, row["password_hash"]):
            return None
        now = time.time()
        with self._lock:
            if self._conn is None:
                self._users[row["id"]]["last_login_at"] = now
            else:
                self._conn.execute("UPDATE admin_users SET last_login_at=? WHERE id=?", (now, row["id"]))
                self._conn.commit()
        row["last_login_at"] = now
        return self._public_user(row)

    def create_session(
        self, user: dict[str, Any], *, ip: str = "", user_agent: str = ""
    ) -> AdminSession:
        token = secrets.token_urlsafe(40)
        csrf = secrets.token_urlsafe(32)
        now = time.time()
        expires = now + self.session_seconds
        with self._lock:
            if self._conn is None:
                self._sessions[_digest(token)] = {
                    "user_id": user["id"], "csrf_hash": _digest(csrf), "created_at": now,
                    "expires_at": expires, "revoked_at": None,
                }
            else:
                # Expired/revoked session rows are cheap to prune while the
                # administrator is already authenticating.
                self._conn.execute(
                    "DELETE FROM admin_sessions WHERE expires_at<? OR revoked_at IS NOT NULL",
                    (now - 86400,),
                )
                self._conn.execute(
                    "INSERT INTO admin_sessions(token_hash,user_id,csrf_hash,created_at,expires_at,ip,user_agent,revoked_at) "
                    "VALUES(?,?,?,?,?,?,?,NULL)",
                    (_digest(token), user["id"], _digest(csrf), now, expires, ip, user_agent[:300]),
                )
                self._conn.commit()
        identity = AdminIdentity(
            actor=user["username"], role=user["role"], method="session", user_id=user["id"]
        )
        return AdminSession(token=token, csrf_token=csrf, identity=identity, expires_at=expires)

    def resolve_session(self, token: str) -> tuple[AdminIdentity, str] | None:
        if not token:
            return None
        now = time.time()
        with self._lock:
            if self._conn is None:
                session = self._sessions.get(_digest(token))
                user = self._users.get(session["user_id"]) if session else None
                csrf_hash = session.get("csrf_hash", "") if session else ""
            else:
                r = self._conn.execute(
                    "SELECT s.user_id,s.csrf_hash,s.expires_at,s.revoked_at,u.username,u.role,u.active "
                    "FROM admin_sessions s JOIN admin_users u ON u.id=s.user_id WHERE s.token_hash=?",
                    (_digest(token),),
                ).fetchone()
                if r is None:
                    session = user = None
                    csrf_hash = ""
                else:
                    session = {"user_id": r[0], "expires_at": r[2], "revoked_at": r[3]}
                    user = {"id": r[0], "username": r[4], "role": r[5], "active": r[6]}
                    csrf_hash = r[1]
        if not session or not user or not user.get("active") or session.get("revoked_at"):
            return None
        if float(session.get("expires_at") or 0) <= now:
            return None
        identity = AdminIdentity(
            actor=user["username"], role=user["role"], method="session", user_id=user["id"]
        )
        return identity, csrf_hash

    def revoke_session(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            if self._conn is None:
                session = self._sessions.get(_digest(token))
                if session:
                    session["revoked_at"] = time.time()
            else:
                self._conn.execute(
                    "UPDATE admin_sessions SET revoked_at=? WHERE token_hash=?",
                    (time.time(), _digest(token)),
                )
                self._conn.commit()

    def revoke_user_sessions(self, user_id: str) -> None:
        if not user_id:
            return
        now = time.time()
        with self._lock:
            if self._conn is None:
                for session in self._sessions.values():
                    if session.get("user_id") == str(user_id):
                        session["revoked_at"] = now
            else:
                self._conn.execute(
                    "UPDATE admin_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                    (now, str(user_id)),
                )
                self._conn.commit()

    def csrf_valid(self, session_token: str, csrf_token: str) -> bool:
        resolved = self.resolve_session(session_token)
        if not resolved:
            return False
        _, csrf_hash = resolved
        return bool(csrf_token) and hmac.compare_digest(csrf_hash, _digest(csrf_token))

    def audit(
        self,
        identity: AdminIdentity | None,
        action: str,
        *,
        resource: str = "",
        outcome: str = "ok",
        ip: str = "",
        user_agent: str = "",
        before_hash: str = "",
        after_hash: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        identity = identity or AdminIdentity("anonymous", "viewer", "anonymous")
        row = {
            "id": uuid.uuid4().hex,
            "ts": time.time(),
            "actor": identity.actor,
            "role": identity.role,
            "action": str(action),
            "resource": str(resource or ""),
            "outcome": str(outcome or "ok"),
            "ip": str(ip or ""),
            "user_agent": str(user_agent or "")[:300],
            "before_hash": str(before_hash or ""),
            "after_hash": str(after_hash or ""),
            "detail": dict(detail or {}),
        }
        with self._lock:
            if self._conn is None:
                self._audit.append(row)
            else:
                self._conn.execute(
                    "INSERT INTO audit_events(ts,actor,role,action,resource,outcome,ip,user_agent,before_hash,after_hash,detail_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        row["ts"], row["actor"], row["role"], row["action"], row["resource"],
                        row["outcome"], row["ip"], row["user_agent"], row["before_hash"],
                        row["after_hash"], json.dumps(row["detail"], ensure_ascii=False),
                    ),
                )
                self._conn.commit()

    def list_audit(self, limit: int = 50, offset: int = 0, actor: str | None = None) -> list[dict[str, Any]]:
        where = ""
        params: list[Any] = []
        if actor:
            where = " WHERE actor=?"
            params.append(actor)
        with self._lock:
            if self._conn is None:
                rows = list(reversed(self._audit))
                if actor:
                    rows = [row for row in rows if row["actor"] == actor]
                rows = rows[offset: offset + limit]
            else:
                cursor = self._conn.execute(
                    "SELECT id,ts,actor,role,action,resource,outcome,ip,user_agent,before_hash,after_hash,detail_json "
                    f"FROM audit_events{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                    (*params, limit, offset),
                )
                rows = [
                    {
                        "id": r[0], "ts": r[1], "actor": r[2], "role": r[3], "action": r[4],
                        "resource": r[5], "outcome": r[6], "ip": r[7], "user_agent": r[8],
                        "before_hash": r[9], "after_hash": r[10],
                        "detail": json.loads(r[11]) if r[11] else {},
                    }
                    for r in cursor.fetchall()
                ]
        return rows
