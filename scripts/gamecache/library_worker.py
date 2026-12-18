"""Background queue that builds user collections and group libraries.

Jobs run one at a time so the server never hits BoardGameGeek with
parallel imports. Group merges are local and fast; collection imports call
download_and_index.py in a subprocess.
"""

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from .accounts import AccountStore
from .library_builder import LibraryPaths, build_group_library, count_games

logger = logging.getLogger(__name__)

SYNC_COOLDOWN_SECONDS = 10 * 60


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def run_download_and_index(app_dir: Path, username: str, output: Path, status_path: Path):
    """Import one BGG collection into its own library file."""
    command = [
        sys.executable,
        str(Path(app_dir) / "scripts" / "download_and_index.py"),
        "--cache_bgg",
        "--usernames", username,
        "--output", str(output),
        "--keep_orphan_expansions",
    ]
    env = dict(os.environ, GAMECACHE_SYNC_STATUS_PATH=str(status_path))
    result = subprocess.run(command, cwd=str(app_dir), capture_output=True, text=True, env=env, check=False)
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    if result.returncode != 0:
        lines = [line for line in (result.stderr or result.stdout or "").strip().splitlines() if line.strip()]
        message = next((line[len("Error: "):] for line in reversed(lines) if line.startswith("Error: ")), None)
        raise RuntimeError(message or (lines[-1] if lines else "Import from BoardGameGeek failed"))


class LibraryWorker:
    def __init__(
        self,
        store: AccountStore,
        paths: LibraryPaths,
        app_dir: Path,
        import_collection: Optional[Callable[[str, Path, Path], None]] = None,
    ):
        self.store = store
        self.paths = paths
        self.app_dir = Path(app_dir)
        self.import_collection = import_collection or (
            lambda username, output, status: run_download_and_index(self.app_dir, username, output, status))
        self.jobs: "queue.Queue" = queue.Queue()
        self.pending = set()
        self.lock = threading.Lock()
        self.current = None
        self.thread = None

    # ----------------------------------------------------------- scheduling

    def start(self):
        if self.thread:
            return
        # Resume imports that were queued or running when the server stopped.
        for collection in self.store.collections_in_use():
            path = self.paths.collection(collection["username"])
            if collection["status"] in ("queued", "syncing") or not path.exists():
                self.enqueue_collection(collection["username"], force=True)
        for group_id in self.store.all_group_ids():
            if not self.paths.group(group_id).exists():
                self.enqueue_group(group_id)
        self.thread = threading.Thread(target=self._run, name="library-worker", daemon=True)
        self.thread.start()

    def _enqueue(self, job):
        with self.lock:
            if job in self.pending:
                return False
            self.pending.add(job)
        self.jobs.put(job)
        return True

    def enqueue_collection(self, username: str, force: bool = False) -> bool:
        """Queue a BGG import. Without force, honours a cooldown since the last request."""
        if not username:
            return False
        collection = self.store.get_collection(username) or {}
        if not force and collection.get("requestedAt") and \
                time.time() - collection["requestedAt"] < SYNC_COOLDOWN_SECONDS and \
                collection.get("status") in ("queued", "syncing", "ready"):
            return False
        self.store.update_collection(username, status="queued", requested_at=time.time(), error=None)
        return self._enqueue(("collection", username.lower(), username))

    def enqueue_group(self, group_id: int) -> bool:
        return self._enqueue(("group", int(group_id), None))

    def enqueue_groups_for_user(self, user_id: int):
        for group_id in self.store.group_ids_for_user(user_id):
            self.enqueue_group(group_id)

    def refresh_stale(self, max_age_seconds: int):
        """Queue collections not synced within max_age_seconds."""
        cutoff = time.time() - max_age_seconds
        for collection in self.store.collections_in_use():
            synced = collection.get("syncedAt")
            try:
                synced_ts = datetime.fromisoformat(synced).timestamp() if synced else 0
            except ValueError:
                synced_ts = 0
            if synced_ts < cutoff and collection["status"] not in ("queued", "syncing"):
                self.enqueue_collection(collection["username"], force=True)

    def is_busy(self, kind, key) -> bool:
        with self.lock:
            return any(job[0] == kind and job[1] == key for job in self.pending)

    # -------------------------------------------------------------- running

    def _run(self):
        while True:
            job = self.jobs.get()
            try:
                self.run_job(job)
            except Exception:  # keep the worker alive whatever happens
                logger.exception("Library job %s failed", job)
            finally:
                with self.lock:
                    self.pending.discard(job)
                self.jobs.task_done()

    def run_job(self, job):
        kind, key, username = job
        if kind == "collection":
            self._build_collection(username)
        elif kind == "group":
            self._build_group(key)

    def drain(self):
        """Run queued jobs on the calling thread (used by tests and one-off scripts)."""
        while True:
            try:
                job = self.jobs.get_nowait()
            except queue.Empty:
                return
            try:
                self.run_job(job)
            finally:
                with self.lock:
                    self.pending.discard(job)
                self.jobs.task_done()

    def _build_collection(self, username):
        self.store.update_collection(username, status="syncing", error=None)
        output = self.paths.collection(username)
        status_path = self.paths.collection_status(username)
        temp_output = output.with_name(output.name.replace(".sqlite.gz", ".new.sqlite.gz"))
        try:
            self.import_collection(username, temp_output, status_path)
            game_count = count_games(temp_output)
            os.replace(temp_output, output)
        except Exception as error:
            if temp_output.exists():
                temp_output.unlink()
            message = str(error)[-500:] or "Import from BoardGameGeek failed"
            # Keep serving the last good copy if there is one.
            self.store.update_collection(username, status="ready" if output.exists() else "failed",
                                         error=message)
            logger.warning("Import of %s failed: %s", username, message)
            return
        self.store.update_collection(username, status="ready", game_count=game_count,
                                     synced_at=_now_iso(), error=None)
        for group_id in self.store.group_ids_for_username(username):
            self.enqueue_group(group_id)

    def _build_group(self, group_id):
        if not self.store.group_exists(group_id):
            path = self.paths.group(group_id)
            if path.exists():
                path.unlink()
            return
        files = [self.paths.collection(name) for name in self.store.group_usernames(group_id)]
        game_count = build_group_library(files, self.paths.group(group_id))
        self.store.set_group_built(group_id, game_count or 0)

    def status_json(self):
        with self.lock:
            return json.dumps(sorted(str(job) for job in self.pending))
