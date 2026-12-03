"""HTTP routes for accounts, linked BGG collections, groups and libraries.

The routes are plain functions over a small request object so the same code
runs behind sync_server.py and in tests without a socket.
"""

import email.utils
import hashlib
import os
import re
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Dict, Optional

from .accounts import AccountError, AccountStore, hash_token
from .library_builder import LibraryPaths
from .library_worker import SYNC_COOLDOWN_SECONDS, LibraryWorker

SESSION_COOKIE = "playChestSession"
SESSION_MAX_AGE = 60 * 60 * 24 * 30

GROUP_LIBRARY = re.compile(r"^/api/library/groups/(\d+)\.sqlite\.gz$")
GROUP_PATH = re.compile(r"^/api/groups/(\d+)$")
GROUP_INVITES = re.compile(r"^/api/groups/(\d+)/invites$")
GROUP_MEMBER = re.compile(r"^/api/groups/(\d+)/members/(\d+)$")
INVITE_PATH = re.compile(r"^/api/invites/([A-Za-z0-9_-]{8,100})$")
INVITE_ACCEPT = re.compile(r"^/api/invites/([A-Za-z0-9_-]{8,100})/accept$")


class RateLimiter:
    """Sliding-window limiter keyed by client address."""

    def __init__(self, limit: int, window_seconds: int):
        self.limit = limit
        self.window = window_seconds
        self.hits = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            hits = self.hits[key]
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            if len(self.hits) > 10_000:  # bound memory under abuse
                for stale in [k for k, v in self.hits.items() if not v]:
                    del self.hits[stale]
            return True


class Request:
    def __init__(self, method, path, headers, body=None, client_ip="", cookies=None):
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body if body is not None else {}
        self.client_ip = client_ip
        self.cookies = cookies or {}


class Response:
    def __init__(self, status=200, payload=None, cookies=None, file_path: Optional[Path] = None, headers=None):
        self.status = status
        self.payload = payload
        self.cookies = cookies or []
        self.file_path = file_path
        self.headers = headers or {}


def _error(message, status=400):
    return Response(status, {"error": message})


class AccountApi:
    def __init__(self, store: AccountStore, worker: LibraryWorker, paths: LibraryPaths,
                 instance_library: Optional[Path] = None):
        self.store = store
        self.worker = worker
        self.paths = paths
        self.instance_library = instance_library
        self.login_limiter = RateLimiter(10, 15 * 60)
        self.signup_limiter = RateLimiter(5, 60 * 60)
        self.write_limiter = RateLimiter(120, 60)

    @staticmethod
    def signups_enabled() -> bool:
        return os.environ.get("GAMECACHE_ALLOW_SIGNUPS", "true").strip().lower() not in ("0", "false", "no", "off")

    # ---------------------------------------------------------------- helpers

    def handles(self, path: str) -> bool:
        return path == "/api/me" or path.startswith((
            "/api/auth/", "/api/me/", "/api/groups", "/api/invites/", "/api/library/"))

    def session_token(self, request: Request) -> str:
        return request.cookies.get(SESSION_COOKIE, "")

    def current_user(self, request: Request) -> Optional[Dict]:
        return self.store.user_for_session(self.session_token(request))

    def session_cookie(self, request: Request, token: str, clear=False) -> str:
        flags = "Path=/; HttpOnly; SameSite=Lax"
        forwarded = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if forwarded == "https":
            flags += "; Secure"
        if clear:
            return f"{SESSION_COOKIE}=; {flags}; Max-Age=0"
        return f"{SESSION_COOKIE}={token}; {flags}; Max-Age={SESSION_MAX_AGE}"

    def library_descriptor(self, user: Dict) -> list:
        libraries = []
        if user.get("bggUsername"):
            collection = self.store.get_collection(user["bggUsername"]) or {}
            libraries.append({
                "id": "me",
                "name": "My collection",
                "kind": "collection",
                "available": self.paths.collection(user["bggUsername"]).exists(),
                "gameCount": collection.get("gameCount") or 0,
            })
        for group in self.store.groups_for_user(user["id"]):
            libraries.append({
                "id": f"group:{group['id']}",
                "name": group["name"],
                "kind": "group",
                "groupId": group["id"],
                "memberCount": group["memberCount"],
                "available": self.paths.group(group["id"]).exists(),
                "gameCount": group["gameCount"] or 0,
            })
        return libraries

    def me_payload(self, user: Optional[Dict]) -> Dict:
        payload = {
            "user": None,
            "signupsEnabled": self.signups_enabled(),
            "instanceLibrary": bool(self.instance_library and self.instance_library.exists()
                                    and self.instance_library.stat().st_size > 0),
        }
        if not user:
            return payload
        collection = None
        if user.get("bggUsername"):
            collection = self.store.get_collection(user["bggUsername"]) or {
                "username": user["bggUsername"], "status": "queued"}
            collection["syncing"] = self.worker.is_busy("collection", user["bggUsername"].lower())
            collection["cooldownSeconds"] = SYNC_COOLDOWN_SECONDS
        payload.update({
            "user": user,
            "collection": collection,
            "groups": self.store.groups_for_user(user["id"]),
            "libraries": self.library_descriptor(user),
        })
        return payload

    # --------------------------------------------------------------- dispatch

    def dispatch(self, request: Request) -> Response:
        try:
            return self._dispatch(request)
        except AccountError as error:
            return _error(str(error), error.status)

    def _dispatch(self, request: Request) -> Response:
        method, path = request.method, request.path
        writes = method in ("POST", "PUT", "PATCH", "DELETE")
        if writes:
            # Cross-site forms can't send JSON, so this blocks CSRF on cookie auth.
            content_type = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if content_type != "application/json":
                return _error("Send requests as JSON", 415)
            if not self.write_limiter.allow(request.client_ip):
                return _error("Too many requests. Slow down a little.", 429)

        # ---- auth
        if path == "/api/auth/register" and method == "POST":
            return self.register(request)
        if path == "/api/auth/login" and method == "POST":
            return self.login(request)
        if path == "/api/auth/logout" and method == "POST":
            self.store.delete_session(self.session_token(request))
            return Response(200, {"user": None}, cookies=[self.session_cookie(request, "", clear=True)])

        # ---- invite preview works signed out, so the page can say what you're joining
        match = INVITE_PATH.match(path)
        if match and method == "GET":
            user = self.current_user(request)
            return Response(200, self.store.preview_invite(match.group(1), user["id"] if user else None))

        user = self.current_user(request)
        if path == "/api/me" and method == "GET":
            return Response(200, self.me_payload(user))
        if not user:
            return _error("Sign in first", 401)

        # ---- account
        if path == "/api/me" and method == "PATCH":
            self.store.update_profile(user["id"], display_name=request.body.get("displayName"))
            return Response(200, self.me_payload(self.store.get_user(user["id"])))
        if path == "/api/me" and method == "DELETE":
            groups = self.store.delete_user(user["id"], request.body.get("password"))
            for group_id in groups:
                self.worker.enqueue_group(group_id)
            return Response(200, {"deleted": True}, cookies=[self.session_cookie(request, "", clear=True)])
        if path == "/api/me/password" and method == "POST":
            self.store.change_password(user["id"], request.body.get("currentPassword"),
                                       request.body.get("newPassword"),
                                       keep_session_hash=hash_token(self.session_token(request)))
            return Response(200, {"changed": True})

        # ---- BGG link
        if path == "/api/me/bgg" and method == "PUT":
            username = request.body.get("username")
            previous = self.store.set_bgg_username(user["id"], username)
            user = self.store.get_user(user["id"])
            changed = (previous or "").lower() != user["bggUsername"].lower()
            if changed or not self.paths.collection(user["bggUsername"]).exists():
                self.worker.enqueue_collection(user["bggUsername"], force=True)
            if changed:
                self.worker.enqueue_groups_for_user(user["id"])
            return Response(200, self.me_payload(user))
        if path == "/api/me/bgg" and method == "DELETE":
            self.store.set_bgg_username(user["id"], None)
            self.worker.enqueue_groups_for_user(user["id"])
            return Response(200, self.me_payload(self.store.get_user(user["id"])))
        if path == "/api/me/bgg/sync" and method == "POST":
            if not user.get("bggUsername"):
                return _error("Link your BoardGameGeek account first")
            if not self.worker.enqueue_collection(user["bggUsername"]):
                if not self.worker.is_busy("collection", user["bggUsername"].lower()):
                    return _error("Your collection was refreshed a few minutes ago. Try again later.", 429)
            return Response(202, self.me_payload(user))

        # ---- groups
        if path == "/api/groups" and method == "GET":
            return Response(200, {"groups": self.store.groups_for_user(user["id"])})
        if path == "/api/groups" and method == "POST":
            group = self.store.create_group(user["id"], request.body.get("name"))
            self.worker.enqueue_group(group["id"])
            return Response(201, group)

        match = GROUP_PATH.match(path)
        if match:
            group_id = int(match.group(1))
            if method == "GET":
                group = self.store.get_group(group_id, user["id"])
                group["available"] = self.paths.group(group_id).exists()
                group["building"] = self.worker.is_busy("group", group_id)
                return Response(200, group)
            if method == "PATCH":
                return Response(200, self.store.rename_group(group_id, user["id"], request.body.get("name")))
            if method == "DELETE":
                self.store.delete_group(group_id, user["id"])
                self.worker.enqueue_group(group_id)  # removes the merged file
                return Response(200, {"deleted": True})

        match = GROUP_INVITES.match(path)
        if match and method == "POST":
            return Response(201, self.store.create_invite(int(match.group(1)), user["id"]))

        match = GROUP_MEMBER.match(path)
        if match and method == "DELETE":
            group_id, member_id = int(match.group(1)), int(match.group(2))
            self.store.remove_member(group_id, user["id"], member_id)
            self.worker.enqueue_group(group_id)
            return Response(200, {"removed": True})

        match = INVITE_ACCEPT.match(path)
        if match and method == "POST":
            group_id = self.store.accept_invite(match.group(1), user["id"])
            self.worker.enqueue_group(group_id)
            return Response(200, self.store.get_group(group_id, user["id"]))

        # ---- library files
        if method in ("GET", "HEAD"):
            if path == "/api/library/me.sqlite.gz":
                if not user.get("bggUsername"):
                    return _error("Link your BoardGameGeek account first", 404)
                return self.library_file(request, self.paths.collection(user["bggUsername"]))
            match = GROUP_LIBRARY.match(path)
            if match:
                group_id = int(match.group(1))
                self.store.require_member(group_id, user["id"])
                return self.library_file(request, self.paths.group(group_id))

        return _error("Not found", 404)

    # ------------------------------------------------------------ handlers

    def register(self, request: Request) -> Response:
        if not self.signups_enabled():
            return _error("Sign-ups are closed on this server", 403)
        if not self.signup_limiter.allow(request.client_ip):
            return _error("Too many sign-ups from your network. Try again later.", 429)
        body = request.body
        user = self.store.create_user(body.get("email"), body.get("password"), body.get("displayName"))
        if body.get("bggUsername"):
            self.store.set_bgg_username(user["id"], body.get("bggUsername"))
            user = self.store.get_user(user["id"])
            self.worker.enqueue_collection(user["bggUsername"], force=not self.paths.collection(
                user["bggUsername"]).exists())
        token = self.store.create_session(user["id"])
        return Response(201, self.me_payload(user), cookies=[self.session_cookie(request, token)])

    def login(self, request: Request) -> Response:
        if not self.login_limiter.allow(request.client_ip):
            return _error("Too many sign-in attempts. Try again in a few minutes.", 429)
        user = self.store.authenticate(request.body.get("email"), request.body.get("password"))
        if not user:
            return _error("Email or password is wrong", 401)
        token = self.store.create_session(user["id"])
        return Response(200, self.me_payload(user), cookies=[self.session_cookie(request, token)])

    def library_file(self, request: Request, path: Path) -> Response:
        if not path.exists():
            return _error("This library is still being prepared", 404)
        stat = path.stat()
        etag = '"' + hashlib.sha1(f"{path.name}:{stat.st_mtime_ns}:{stat.st_size}".encode()).hexdigest()[:20] + '"'
        headers = {
            "Content-Type": "application/gzip",
            "Cache-Control": "private, no-cache",
            "Last-Modified": email.utils.formatdate(stat.st_mtime, usegmt=True),
            "ETag": etag,
            "Content-Length": str(stat.st_size),
        }
        if request.headers.get("If-None-Match") == etag:
            return Response(304, headers=headers)
        return Response(200, file_path=None if request.method == "HEAD" else path, headers=headers)
