"""Build the per-user and per-group library files served to the browser.

Each linked BGG username gets one gzipped SQLite file built by
download_and_index.py. A group's library is those files merged locally,
so adding a member or re-syncing one never refetches other members from BGG.
"""

import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .library_schema import GAME_COLUMNS, create_games_table


def collection_key(username: str) -> str:
    """Stable, filesystem-safe key for a BGG username (case-insensitive)."""
    return hashlib.sha256(username.strip().lower().encode("utf-8")).hexdigest()[:24]


class LibraryPaths:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir) / "libraries"
        self.collections = self.root / "collections"
        self.groups = self.root / "groups"
        self.status = self.root / "status"
        for path in (self.collections, self.groups, self.status):
            path.mkdir(parents=True, exist_ok=True)

    def collection(self, username: str) -> Path:
        return self.collections / f"{collection_key(username)}.sqlite.gz"

    def collection_status(self, username: str) -> Path:
        return self.status / f"{collection_key(username)}.json"

    def group(self, group_id: int) -> Path:
        return self.groups / f"{int(group_id)}.sqlite.gz"


def _json_list(value) -> list:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def read_games(gz_path: Path) -> List[Dict]:
    """Read every row of a gzipped library into dicts keyed by column name."""
    raw = gzip.decompress(Path(gz_path).read_bytes())
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as handle:
        handle.write(raw)
        temp_path = handle.name
    try:
        conn = sqlite3.connect(temp_path)
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute("SELECT * FROM games")]
        conn.close()
    finally:
        os.unlink(temp_path)
    for row in rows:
        row.setdefault("is_expansion", 0)
        row.setdefault("parent_ids", "[]")
    return rows


def _union(first: list, second: list) -> list:
    merged = list(first)
    for item in second:
        if item not in merged:
            merged.append(item)
    return merged


def _merge_expansion_lists(first: list, second: list) -> list:
    merged = list(first)
    seen = {item.get("id") for item in merged if isinstance(item, dict)}
    for item in second:
        if isinstance(item, dict) and item.get("id") not in seen:
            merged.append(item)
            seen.add(item.get("id"))
    return merged


def _expansion_entry(row: Dict) -> Dict:
    return {
        "id": row.get("id"),
        "name": row.get("name") or "",
        "players": _json_list(row.get("players")),
        "image": row.get("image") or "",
    }


def merge_rows(sources: Iterable[List[Dict]]) -> List[Dict]:
    """Merge library rows the same way household collections are merged."""
    bases: Dict[int, Dict] = {}
    hidden_expansions: Dict[int, Dict] = {}

    for rows in sources:
        for row in rows:
            target = hidden_expansions if row.get("is_expansion") else bases
            existing = target.get(row["id"])
            if existing is None:
                target[row["id"]] = dict(row)
                continue
            existing["collection_owners"] = json.dumps(_union(
                _json_list(existing.get("collection_owners")), _json_list(row.get("collection_owners"))))
            existing["tags"] = json.dumps(sorted(set(
                _json_list(existing.get("tags")) + _json_list(row.get("tags")))))
            existing["previous_players"] = json.dumps(sorted(set(
                _json_list(existing.get("previous_players")) + _json_list(row.get("previous_players")))))
            existing["numplays"] = max(existing.get("numplays") or 0, row.get("numplays") or 0)
            existing["expansions"] = json.dumps(_merge_expansion_lists(
                _json_list(existing.get("expansions")), _json_list(row.get("expansions"))))
            existing["parent_ids"] = json.dumps(_union(
                _json_list(existing.get("parent_ids")), _json_list(row.get("parent_ids"))))

    # Attach expansions whose base game another member owns.
    leftovers = []
    for expansion in hidden_expansions.values():
        attached = False
        for parent_id in _json_list(expansion.get("parent_ids")):
            parent = bases.get(parent_id)
            if not parent:
                continue
            parent["expansions"] = json.dumps(_merge_expansion_lists(
                _json_list(parent.get("expansions")), [_expansion_entry(expansion)]))
            attached = True
        if not attached:
            leftovers.append(expansion)

    return list(bases.values()) + leftovers


def write_library(rows: List[Dict], out_path: Path) -> int:
    """Write rows to a gzipped SQLite library atomically. Returns visible game count."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_sqlite = tempfile.mkstemp(suffix=".sqlite", dir=str(out_path.parent))
    os.close(fd)
    try:
        conn = sqlite3.connect(temp_sqlite)
        cursor = conn.cursor()
        create_games_table(cursor)
        placeholders = ", ".join("?" for _ in GAME_COLUMNS)
        cursor.executemany(
            f"INSERT INTO games ({', '.join(GAME_COLUMNS)}) VALUES ({placeholders})",
            [tuple(row.get(column) for column in GAME_COLUMNS) for row in rows],
        )
        conn.commit()
        conn.close()
        temp_gz = f"{temp_sqlite}.gz"
        with open(temp_sqlite, "rb") as source, gzip.open(temp_gz, "wb") as target:
            target.write(source.read())
        os.replace(temp_gz, out_path)
    finally:
        if os.path.exists(temp_sqlite):
            os.unlink(temp_sqlite)
    return sum(1 for row in rows if not row.get("is_expansion"))


def build_group_library(member_files: List[Path], out_path: Path) -> Optional[int]:
    """Merge the members' collection files. Returns game count, or None if no member has data."""
    sources = [read_games(path) for path in member_files if Path(path).exists()]
    if not sources:
        if Path(out_path).exists():
            Path(out_path).unlink()
        return None
    return write_library(merge_rows(sources), out_path)


def count_games(gz_path: Path) -> int:
    return sum(1 for row in read_games(gz_path) if not row.get("is_expansion"))
