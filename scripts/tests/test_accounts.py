"""Tests for accounts, group libraries and the account HTTP API.

Run with: python -m unittest discover -s scripts/tests -t scripts
"""

import gzip
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gamecache.accounts import AccountError, AccountStore  # noqa: E402
from gamecache.library_builder import LibraryPaths, merge_rows, read_games, write_library  # noqa: E402
from gamecache.library_worker import LibraryWorker  # noqa: E402


def game(game_id, name, owner, expansion=False, parents=(), expansions=()):
    return {
        "id": game_id, "name": name, "description": "", "categories": "[]", "mechanics": "[]",
        "players": json.dumps([[2, "best"]]), "weight": 2.0, "playing_time": "30min - 1h",
        "min_age": 10, "rank": 1, "usersrated": 1, "numowned": 1, "rating": 7.0, "numplays": 1,
        "image": "", "tags": json.dumps(["own"]), "collection_owners": json.dumps([owner]),
        "previous_players": "[]", "expansions": json.dumps(list(expansions)), "color": "1, 2, 3",
        "is_expansion": 1 if expansion else 0, "parent_ids": json.dumps(list(parents)),
    }


FAKE_BGG = {
    "alice": [game(1, "Catan", "alice"), game(2, "Azul", "alice")],
    "bob": [game(1, "Catan", "bob"), game(3, "Wingspan", "bob"),
            game(10, "Azul: Crystal Mosaic", "bob", expansion=True, parents=[2])],
}


def fake_import(username, output, status_path):
    rows = FAKE_BGG.get(username.lower())
    if rows is None:
        raise RuntimeError(f"No owned games found on BoardGameGeek for {username}.")
    write_library([dict(row) for row in rows], output)


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.store = AccountStore(self.tmp / "accounts.sqlite")
        self.paths = LibraryPaths(self.tmp)
        self.worker = LibraryWorker(self.store, self.paths, self.tmp, import_collection=fake_import)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class MergeTests(unittest.TestCase):
    def test_merge_unions_owners_and_attaches_other_members_expansions(self):
        merged = {row["id"]: row for row in merge_rows([FAKE_BGG["alice"], FAKE_BGG["bob"]])}
        self.assertEqual(json.loads(merged[1]["collection_owners"]), ["alice", "bob"])
        azul_expansions = json.loads(merged[2]["expansions"])
        self.assertEqual([item["id"] for item in azul_expansions], [10])
        self.assertNotIn(10, merged)  # attached, so no separate row is needed

    def test_unattached_expansion_stays_hidden(self):
        merged = {row["id"]: row for row in merge_rows([FAKE_BGG["bob"]])}
        self.assertEqual(merged[10]["is_expansion"], 1)

    def test_write_library_round_trip(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            count = write_library(FAKE_BGG["bob"], tmp / "bob.sqlite.gz")
            self.assertEqual(count, 2)
            self.assertEqual(len(read_games(tmp / "bob.sqlite.gz")), 3)
        finally:
            shutil.rmtree(tmp)


class StoreTests(TempDirTest):
    def test_register_and_login(self):
        user = self.store.create_user("Ann@Example.com", "correct horse", "Ann")
        self.assertEqual(user["email"], "ann@example.com")
        self.assertIsNone(self.store.authenticate("ann@example.com", "wrong password"))
        self.assertEqual(self.store.authenticate("ANN@example.com", "correct horse")["id"], user["id"])
        with self.assertRaises(AccountError):
            self.store.create_user("ann@example.com", "another one", "Ann 2")
        with self.assertRaises(AccountError):
            self.store.create_user("x@example.com", "short", "X")

    def test_sessions(self):
        user = self.store.create_user("a@example.com", "password1", "A")
        token = self.store.create_session(user["id"])
        self.assertEqual(self.store.user_for_session(token)["id"], user["id"])
        self.store.delete_session(token)
        self.assertIsNone(self.store.user_for_session(token))

    def test_group_permissions(self):
        owner = self.store.create_user("o@example.com", "password1", "Owner")
        guest = self.store.create_user("g@example.com", "password1", "Guest")
        stranger = self.store.create_user("s@example.com", "password1", "Stranger")
        group = self.store.create_group(owner["id"], "Friday crew")
        invite = self.store.create_invite(group["id"], owner["id"])
        self.store.accept_invite(invite["token"], guest["id"])
        self.assertEqual(len(self.store.get_group(group["id"], guest["id"])["members"]), 2)
        with self.assertRaises(AccountError) as ctx:
            self.store.get_group(group["id"], stranger["id"])
        self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(AccountError):
            self.store.remove_member(group["id"], guest["id"], owner["id"])
        with self.assertRaises(AccountError):
            self.store.delete_group(group["id"], guest["id"])
        self.store.remove_member(group["id"], guest["id"], guest["id"])  # leave
        self.assertIsNone(self.store.membership(group["id"], guest["id"]))


class WorkerTests(TempDirTest):
    def test_collections_and_group_library(self):
        alice = self.store.create_user("alice@example.com", "password1", "Alice")
        bob = self.store.create_user("bob@example.com", "password1", "Bob")
        self.store.set_bgg_username(alice["id"], "Alice")
        self.store.set_bgg_username(bob["id"], "bob")
        self.worker.enqueue_collection("Alice", force=True)
        self.worker.enqueue_collection("bob", force=True)
        group = self.store.create_group(alice["id"], "Game club")
        self.store.accept_invite(self.store.create_invite(group["id"], alice["id"])["token"], bob["id"])
        self.worker.enqueue_group(group["id"])
        self.worker.drain()

        self.assertEqual(self.store.get_collection("alice")["status"], "ready")
        self.assertEqual(self.store.get_collection("alice")["gameCount"], 2)
        rows = {row["id"]: row for row in read_games(self.paths.group(group["id"]))}
        self.assertEqual(sorted(i for i, r in rows.items() if not r["is_expansion"]), [1, 2, 3])
        self.assertEqual(self.store.get_group(group["id"], alice["id"])["gameCount"], 3)

    def test_failed_import_is_reported(self):
        user = self.store.create_user("c@example.com", "password1", "C")
        self.store.set_bgg_username(user["id"], "nobody")
        self.worker.enqueue_collection("nobody", force=True)
        self.worker.drain()
        collection = self.store.get_collection("nobody")
        self.assertEqual(collection["status"], "failed")
        self.assertIn("No owned games", collection["error"])


class HttpApiTests(unittest.TestCase):
    """Drive the real request handler over a socket."""

    @classmethod
    def setUpClass(cls):
        import sync_server
        cls.tmp = Path(tempfile.mkdtemp())
        cls.sync_server = sync_server
        sync_server.DATA_DIR = cls.tmp
        sync_server.NOTES_PATH = cls.tmp / "personal-notes.json"
        sync_server.NIGHTS_PATH = cls.tmp / "saved-nights.json"
        sync_server.DB_PATH = cls.tmp / "missing.sqlite.gz"
        sync_server.ACCOUNT_API = sync_server.create_account_api(cls.tmp, import_collection=fake_import,
                                                                 start_worker=False)
        cls.server = sync_server.SyncApiServer(("127.0.0.1", 0), sync_server.SyncApiHandler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def client(self):
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def call(self, opener, method, path, body=None, content_type="application/json"):
        data = json.dumps(body).encode() if body is not None else (b"{}" if method != "GET" else None)
        request = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", content_type)
        try:
            with opener.open(request) as response:
                raw = response.read()
                kind = response.headers.get("Content-Type")
                return response.status, (json.loads(raw) if kind == "application/json" else raw)
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def drain(self):
        self.sync_server.ACCOUNT_API.worker.drain()

    def test_full_flow(self):
        alice, bob, eve = self.client(), self.client(), self.client()
        status, me = self.call(alice, "GET", "/api/me")
        self.assertEqual((status, me["user"]), (200, None))

        status, me = self.call(alice, "POST", "/api/auth/register", {
            "email": "alice@example.com", "password": "password1", "displayName": "Alice", "bggUsername": "alice"})
        self.assertEqual(status, 201)
        self.assertEqual(me["collection"]["status"], "queued")
        self.call(bob, "POST", "/api/auth/register", {
            "email": "bob@example.com", "password": "password1", "displayName": "Bob"})
        status, me = self.call(bob, "PUT", "/api/me/bgg", {"username": "bob"})
        self.assertEqual(me["user"]["bggUsername"], "bob")
        self.call(eve, "POST", "/api/auth/register", {
            "email": "eve@example.com", "password": "password1", "displayName": "Eve"})
        self.drain()

        status, raw = self.call(alice, "GET", "/api/library/me.sqlite.gz")
        self.assertEqual(status, 200)
        self.assertTrue(gzip.decompress(raw).startswith(b"SQLite format 3"))

        status, group = self.call(alice, "POST", "/api/groups", {"name": "Board game club"})
        self.assertEqual(status, 201)
        status, invite = self.call(alice, "POST", f"/api/groups/{group['id']}/invites")
        status, preview = self.call(self.client(), "GET", f"/api/invites/{invite['token']}")
        self.assertEqual(preview["groupName"], "Board game club")
        status, joined = self.call(bob, "POST", f"/api/invites/{invite['token']}/accept")
        self.assertEqual(status, 200)
        self.drain()

        status, raw = self.call(bob, "GET", f"/api/library/groups/{group['id']}.sqlite.gz")
        self.assertEqual(status, 200)
        db_path = self.tmp / "group.sqlite"
        db_path.write_bytes(gzip.decompress(raw))
        names = sorted(r[0] for r in sqlite3.connect(db_path).execute(
            "SELECT name FROM games WHERE is_expansion = 0"))
        self.assertEqual(names, ["Azul", "Catan", "Wingspan"])

        # Outsiders can't see the group or its library.
        self.assertEqual(self.call(eve, "GET", f"/api/groups/{group['id']}")[0], 404)
        self.assertEqual(self.call(eve, "GET", f"/api/library/groups/{group['id']}.sqlite.gz")[0], 404)
        self.assertEqual(self.call(self.client(), "GET", "/api/library/me.sqlite.gz")[0], 401)

        # Notes are per user.
        self.call(alice, "PUT", "/api/notes", {"1": {"note": "Alice's note", "customTags": []}})
        self.assertEqual(self.call(bob, "GET", "/api/notes")[1], {})
        self.assertEqual(self.call(alice, "GET", "/api/notes")[1]["1"]["note"], "Alice's note")

        status, me = self.call(alice, "GET", "/api/me")
        self.assertEqual([lib["id"] for lib in me["libraries"]], ["me", f"group:{group['id']}"])

        # Writes need JSON, which blocks cross-site form posts.
        self.assertEqual(self.call(alice, "POST", "/api/groups", {"name": "x"}, "text/plain")[0], 415)

        self.call(alice, "POST", "/api/auth/logout")
        self.assertIsNone(self.call(alice, "GET", "/api/me")[1]["user"])
        self.assertEqual(self.call(alice, "POST", "/api/auth/login",
                                   {"email": "alice@example.com", "password": "nope"})[0], 401)
        self.assertEqual(self.call(alice, "POST", "/api/auth/login",
                                   {"email": "alice@example.com", "password": "password1"})[0], 200)


if __name__ == "__main__":
    unittest.main()
