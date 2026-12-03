"""User accounts, sessions, BGG links, groups and invites.

Stored in one SQLite file next to the other server data. Every call opens
its own connection, so it is safe to use from the HTTP threads and the
library worker at the same time.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

EMAIL_PATTERN = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,}$")
BGG_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_ -]{1,50}$")
PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 256
SESSION_TTL_SECONDS = 60 * 60 * 24 * 30
INVITE_TTL_SECONDS = 60 * 60 * 24 * 7
GROUP_NAME_MAX = 60
DISPLAY_NAME_MAX = 40
MAX_GROUPS_PER_USER = 50
MAX_MEMBERS_PER_GROUP = 100

SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    bgg_username TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS collections (
    username_key TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    game_count INTEGER NOT NULL DEFAULT 0,
    synced_at TEXT,
    requested_at REAL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS play_groups (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    game_count INTEGER NOT NULL DEFAULT 0,
    built_at TEXT
);
CREATE TABLE IF NOT EXISTS group_members (
    group_id INTEGER NOT NULL REFERENCES play_groups(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL DEFAULT 'member',
    joined_at TEXT NOT NULL,
    PRIMARY KEY (group_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_group_members_user ON group_members(user_id);
CREATE TABLE IF NOT EXISTS group_invites (
    token_hash TEXT PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES play_groups(id) ON DELETE CASCADE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS user_data (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (user_id, kind)
);
"""


class AccountError(Exception):
    """A request the user can fix; the message is safe to show."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return "scrypt${}${}${}${}${}".format(
        SCRYPT_N, SCRYPT_R, SCRYPT_P,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# A real hash so unknown-email logins take as long as wrong-password ones.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(12))


def clean_email(value) -> str:
    email = str(value or "").strip().lower()
    if len(email) > 254 or not EMAIL_PATTERN.match(email):
        raise AccountError("Enter a valid email address")
    return email


def clean_display_name(value) -> str:
    name = " ".join(str(value or "").split())
    if not name:
        raise AccountError("Enter a display name")
    if len(name) > DISPLAY_NAME_MAX:
        raise AccountError(f"Display name must be at most {DISPLAY_NAME_MAX} characters")
    return name


def clean_password(value) -> str:
    password = str(value or "")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise AccountError(f"Password must be at least {PASSWORD_MIN_LENGTH} characters")
    if len(password) > PASSWORD_MAX_LENGTH:
        raise AccountError("Password is too long")
    return password


def clean_bgg_username(value) -> str:
    username = str(value or "").strip()
    if not BGG_USERNAME_PATTERN.match(username):
        raise AccountError("Enter a valid BoardGameGeek username")
    return username


def clean_group_name(value) -> str:
    name = " ".join(str(value or "").split())
    if not name:
        raise AccountError("Enter a group name")
    if len(name) > GROUP_NAME_MAX:
        raise AccountError(f"Group name must be at most {GROUP_NAME_MAX} characters")
    return name


class AccountStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ users

    def create_user(self, email, password, display_name) -> Dict:
        email = clean_email(email)
        password = clean_password(password)
        display_name = clean_display_name(display_name)
        password_hash = hash_password(password)
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                raise AccountError("An account with this email already exists", 409)
            cursor = conn.execute(
                "INSERT INTO users (email, display_name, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (email, display_name, password_hash, now_iso()),
            )
            return self._user_by_id(conn, cursor.lastrowid)

    def authenticate(self, email, password) -> Optional[Dict]:
        try:
            email = clean_email(email)
        except AccountError:
            verify_password(str(password or ""), _DUMMY_HASH)
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if not row:
            verify_password(str(password or ""), _DUMMY_HASH)
            return None
        if not verify_password(str(password or ""), row["password_hash"]):
            return None
        return self._public_user(row)

    def get_user(self, user_id) -> Optional[Dict]:
        with self._connect() as conn:
            return self._user_by_id(conn, user_id)

    def update_profile(self, user_id, display_name=None) -> Dict:
        with self._connect() as conn:
            if display_name is not None:
                conn.execute("UPDATE users SET display_name = ? WHERE id = ?",
                             (clean_display_name(display_name), user_id))
            return self._user_by_id(conn, user_id)

    def change_password(self, user_id, current_password, new_password, keep_session_hash=None):
        new_password = clean_password(new_password)
        with self._connect() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row or not verify_password(str(current_password or ""), row["password_hash"]):
                raise AccountError("Current password is wrong", 403)
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_password), user_id))
            # Sign out every other device.
            conn.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                         (user_id, keep_session_hash or ""))

    def delete_user(self, user_id, password) -> List[int]:
        """Delete the account and the groups it owns. Returns affected group ids."""
        with self._connect() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row or not verify_password(str(password or ""), row["password_hash"]):
                raise AccountError("Password is wrong", 403)
            owned = [r["id"] for r in conn.execute("SELECT id FROM play_groups WHERE owner_id = ?", (user_id,))]
            member_of = [r["group_id"] for r in conn.execute(
                "SELECT group_id FROM group_members WHERE user_id = ?", (user_id,))]
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return sorted(set(owned + member_of))

    def _user_by_id(self, conn, user_id) -> Optional[Dict]:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._public_user(row) if row else None

    @staticmethod
    def _public_user(row) -> Dict:
        return {
            "id": row["id"],
            "email": row["email"],
            "displayName": row["display_name"],
            "bggUsername": row["bgg_username"],
            "createdAt": row["created_at"],
        }

    # --------------------------------------------------------------- sessions

    def create_session(self, user_id) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (hash_token(token), user_id, now, now + SESSION_TTL_SECONDS),
            )
        return token

    def user_for_session(self, token) -> Optional[Dict]:
        if not token or len(token) > 200:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT users.* FROM sessions JOIN users ON users.id = sessions.user_id "
                "WHERE sessions.token_hash = ? AND sessions.expires_at > ?",
                (hash_token(token), time.time()),
            ).fetchone()
        return self._public_user(row) if row else None

    def delete_session(self, token):
        if not token:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))

    # ------------------------------------------------------------ collections

    def set_bgg_username(self, user_id, username) -> Optional[str]:
        """Link (or with None, unlink) a BGG username. Returns the previous one."""
        if username is not None:
            username = clean_bgg_username(username)
        with self._connect() as conn:
            row = conn.execute("SELECT bgg_username FROM users WHERE id = ?", (user_id,)).fetchone()
            previous = row["bgg_username"] if row else None
            conn.execute("UPDATE users SET bgg_username = ? WHERE id = ?", (username, user_id))
            if username:
                conn.execute(
                    "INSERT INTO collections (username_key, username, status) VALUES (?, ?, 'queued') "
                    "ON CONFLICT(username_key) DO NOTHING",
                    (username.lower(), username),
                )
        return previous

    def get_collection(self, username) -> Optional[Dict]:
        if not username:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM collections WHERE username_key = ?", (username.lower(),)).fetchone()
        return self._collection_payload(row) if row else None

    def update_collection(self, username, **fields):
        allowed = {"status", "game_count", "synced_at", "requested_at", "error"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{key} = ?" for key in updates)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO collections (username_key, username) VALUES (?, ?) ON CONFLICT(username_key) DO NOTHING",
                (username.lower(), username),
            )
            conn.execute(f"UPDATE collections SET {assignments} WHERE username_key = ?",
                         (*updates.values(), username.lower()))

    def collections_in_use(self) -> List[Dict]:
        """Collections linked to at least one account."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT collections.* FROM collections "
                "JOIN users ON lower(users.bgg_username) = collections.username_key"
            ).fetchall()
        return [self._collection_payload(row) for row in rows]

    @staticmethod
    def _collection_payload(row) -> Dict:
        return {
            "username": row["username"],
            "status": row["status"],
            "gameCount": row["game_count"],
            "syncedAt": row["synced_at"],
            "requestedAt": row["requested_at"],
            "error": row["error"],
        }

    # ----------------------------------------------------------------- groups

    def create_group(self, owner_id, name) -> Dict:
        name = clean_group_name(name)
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM group_members WHERE user_id = ?", (owner_id,)).fetchone()[0]
            if count >= MAX_GROUPS_PER_USER:
                raise AccountError(f"You can be in at most {MAX_GROUPS_PER_USER} groups")
            cursor = conn.execute(
                "INSERT INTO play_groups (name, owner_id, created_at) VALUES (?, ?, ?)",
                (name, owner_id, now_iso()),
            )
            group_id = cursor.lastrowid
            conn.execute(
                "INSERT INTO group_members (group_id, user_id, role, joined_at) VALUES (?, ?, 'owner', ?)",
                (group_id, owner_id, now_iso()),
            )
        return self.get_group(group_id, owner_id)

    def membership(self, group_id, user_id) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT role FROM group_members WHERE group_id = ? AND user_id = ?",
                               (group_id, user_id)).fetchone()
        return row["role"] if row else None

    def require_member(self, group_id, user_id) -> str:
        role = self.membership(group_id, user_id)
        if not role:
            raise AccountError("Group not found", 404)
        return role

    def get_group(self, group_id, user_id) -> Dict:
        role = self.require_member(group_id, user_id)
        with self._connect() as conn:
            group = conn.execute("SELECT * FROM play_groups WHERE id = ?", (group_id,)).fetchone()
            members = conn.execute(
                "SELECT users.id, users.display_name, users.bgg_username, group_members.role, "
                "group_members.joined_at, collections.status, collections.game_count "
                "FROM group_members JOIN users ON users.id = group_members.user_id "
                "LEFT JOIN collections ON collections.username_key = lower(users.bgg_username) "
                "WHERE group_members.group_id = ? ORDER BY group_members.role = 'owner' DESC, users.display_name",
                (group_id,),
            ).fetchall()
        return {
            "id": group["id"],
            "name": group["name"],
            "role": role,
            "gameCount": group["game_count"],
            "builtAt": group["built_at"],
            "members": [{
                "id": member["id"],
                "displayName": member["display_name"],
                "bggUsername": member["bgg_username"],
                "role": member["role"],
                "joinedAt": member["joined_at"],
                "collectionStatus": member["status"] if member["bgg_username"] else "unlinked",
                "gameCount": member["game_count"] or 0,
            } for member in members],
        }

    def groups_for_user(self, user_id) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT play_groups.*, group_members.role, "
                "(SELECT COUNT(*) FROM group_members gm WHERE gm.group_id = play_groups.id) AS member_count "
                "FROM group_members JOIN play_groups ON play_groups.id = group_members.group_id "
                "WHERE group_members.user_id = ? ORDER BY play_groups.name COLLATE NOCASE",
                (user_id,),
            ).fetchall()
        return [{
            "id": row["id"],
            "name": row["name"],
            "role": row["role"],
            "memberCount": row["member_count"],
            "gameCount": row["game_count"],
            "builtAt": row["built_at"],
        } for row in rows]

    def group_ids_for_username(self, username) -> List[int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT group_members.group_id FROM group_members "
                "JOIN users ON users.id = group_members.user_id WHERE lower(users.bgg_username) = ?",
                (username.lower(),),
            ).fetchall()
        return [row["group_id"] for row in rows]

    def group_ids_for_user(self, user_id) -> List[int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT group_id FROM group_members WHERE user_id = ?", (user_id,)).fetchall()
        return [row["group_id"] for row in rows]

    def group_usernames(self, group_id) -> List[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT users.bgg_username FROM group_members JOIN users ON users.id = group_members.user_id "
                "WHERE group_members.group_id = ? AND users.bgg_username IS NOT NULL",
                (group_id,),
            ).fetchall()
        names = []
        for row in rows:
            if row["bgg_username"].lower() not in {name.lower() for name in names}:
                names.append(row["bgg_username"])
        return names

    def group_exists(self, group_id) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM play_groups WHERE id = ?", (group_id,)).fetchone() is not None

    def all_group_ids(self) -> List[int]:
        with self._connect() as conn:
            return [row["id"] for row in conn.execute("SELECT id FROM play_groups")]

    def set_group_built(self, group_id, game_count):
        with self._connect() as conn:
            conn.execute("UPDATE play_groups SET game_count = ?, built_at = ? WHERE id = ?",
                         (game_count or 0, now_iso(), group_id))

    def rename_group(self, group_id, user_id, name) -> Dict:
        if self.require_member(group_id, user_id) != "owner":
            raise AccountError("Only the group owner can rename it", 403)
        with self._connect() as conn:
            conn.execute("UPDATE play_groups SET name = ? WHERE id = ?", (clean_group_name(name), group_id))
        return self.get_group(group_id, user_id)

    def delete_group(self, group_id, user_id):
        if self.require_member(group_id, user_id) != "owner":
            raise AccountError("Only the group owner can delete it", 403)
        with self._connect() as conn:
            conn.execute("DELETE FROM play_groups WHERE id = ?", (group_id,))

    def remove_member(self, group_id, acting_user_id, member_id):
        role = self.require_member(group_id, acting_user_id)
        member_role = self.membership(group_id, member_id)
        if not member_role:
            raise AccountError("That person is not in this group", 404)
        if acting_user_id != member_id and role != "owner":
            raise AccountError("Only the group owner can remove members", 403)
        if member_role == "owner":
            raise AccountError("The owner can't leave. Delete the group instead.", 400)
        with self._connect() as conn:
            conn.execute("DELETE FROM group_members WHERE group_id = ? AND user_id = ?", (group_id, member_id))

    # ---------------------------------------------------------------- invites

    def create_invite(self, group_id, user_id) -> Dict:
        self.require_member(group_id, user_id)
        token = secrets.token_urlsafe(18)
        now = time.time()
        with self._connect() as conn:
            conn.execute("DELETE FROM group_invites WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO group_invites (token_hash, group_id, created_by, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (hash_token(token), group_id, user_id, now, now + INVITE_TTL_SECONDS),
            )
        return {"token": token, "expiresAt": datetime.fromtimestamp(now + INVITE_TTL_SECONDS, timezone.utc).isoformat()}

    def _invite_group(self, conn, token):
        if not token or len(token) > 100:
            return None
        return conn.execute(
            "SELECT play_groups.* FROM group_invites JOIN play_groups ON play_groups.id = group_invites.group_id "
            "WHERE group_invites.token_hash = ? AND group_invites.expires_at > ?",
            (hash_token(token), time.time()),
        ).fetchone()

    def preview_invite(self, token, user_id=None) -> Dict:
        with self._connect() as conn:
            group = self._invite_group(conn, token)
            if not group:
                raise AccountError("This invite link is invalid or has expired", 404)
            member_count = conn.execute("SELECT COUNT(*) FROM group_members WHERE group_id = ?",
                                        (group["id"],)).fetchone()[0]
            owner = conn.execute("SELECT display_name FROM users WHERE id = ?", (group["owner_id"],)).fetchone()
            already = bool(user_id) and conn.execute(
                "SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ?", (group["id"], user_id)).fetchone()
        return {
            "groupId": group["id"],
            "groupName": group["name"],
            "ownerName": owner["display_name"] if owner else None,
            "memberCount": member_count,
            "alreadyMember": bool(already),
        }

    def accept_invite(self, token, user_id) -> int:
        with self._connect() as conn:
            group = self._invite_group(conn, token)
            if not group:
                raise AccountError("This invite link is invalid or has expired", 404)
            if conn.execute("SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ?",
                            (group["id"], user_id)).fetchone():
                return group["id"]
            members = conn.execute("SELECT COUNT(*) FROM group_members WHERE group_id = ?",
                                   (group["id"],)).fetchone()[0]
            if members >= MAX_MEMBERS_PER_GROUP:
                raise AccountError("This group is full")
            groups = conn.execute("SELECT COUNT(*) FROM group_members WHERE user_id = ?", (user_id,)).fetchone()[0]
            if groups >= MAX_GROUPS_PER_USER:
                raise AccountError(f"You can be in at most {MAX_GROUPS_PER_USER} groups")
            conn.execute(
                "INSERT INTO group_members (group_id, user_id, role, joined_at) VALUES (?, ?, 'member', ?)",
                (group["id"], user_id, now_iso()),
            )
            return group["id"]

    # --------------------------------------------------- notes, saved nights

    def get_user_data(self, user_id, kind, default):
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM user_data WHERE user_id = ? AND kind = ?",
                               (user_id, kind)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["payload"])
        except ValueError:
            return default

    def set_user_data(self, user_id, kind, payload):
        encoded = json.dumps(payload)
        if len(encoded) > 1_000_000:
            raise AccountError("That is too much data to save", 413)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO user_data (user_id, kind, payload) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, kind) DO UPDATE SET payload = excluded.payload",
                (user_id, kind, encoded),
            )
