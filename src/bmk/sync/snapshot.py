"""The published copy of the library: consistent, without the bulk of the scan log, compressed."""

import gzip
import hashlib
import sqlite3
import tempfile
from pathlib import Path

KEY = "snapshots/library.db.gz"  # one key; the bucket's versioning keeps earlier copies
KEEP_RUNS = 20  # what the UI's run history shows

# What a reader of the copy can see. Scan bookkeeping (runs, last_seen_at) is left out, so a scan that
# finds nothing new doesn't publish again.
_FINGERPRINT = (
    "SELECT id, updated_at, deleted_at, status, starred, category_id, fetch_status, last_fetched_at, merged_into_id"
    " FROM bookmarks ORDER BY id",
    "SELECT id, bookmark_id, closed_at FROM sources ORDER BY id",
    "SELECT * FROM categories ORDER BY id",
    "SELECT id, status FROM changesets ORDER BY id",
    "SELECT COUNT(*), MAX(id) FROM bookmark_events",
    "SELECT COUNT(*) FROM applied_ops",
)


def fingerprint(conn: sqlite3.Connection) -> str:
    digest = hashlib.sha256()
    for query in _FINGERPRINT:
        for row in conn.execute(query):
            digest.update(repr(tuple(row)).encode())
    return digest.hexdigest()


def build(conn: sqlite3.Connection) -> bytes:
    """A gzipped copy of the database. The library itself is not changed."""
    with tempfile.TemporaryDirectory(prefix="bmk-snapshot-") as tmp:
        path = Path(tmp) / "library.db"
        copy = sqlite3.connect(path, isolation_level=None)
        try:
            conn.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")  # a single file, readable without -wal
            # "Deleted but saved again" is built from suppressed_resaved rows, so those all stay.
            copy.execute(
                "DELETE FROM import_items WHERE outcome != 'suppressed_resaved'"
                " AND import_run_id NOT IN (SELECT id FROM import_runs ORDER BY id DESC LIMIT ?)", (KEEP_RUNS,))  # fmt: skip
            copy.execute("VACUUM")
        finally:
            copy.close()
        return gzip.compress(path.read_bytes())
