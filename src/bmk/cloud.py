"""Cloud mode (BMK_MODE=cloud, PLAN06 §4.2): a read copy of the published library, changed only through operations.

The copy lives in a temporary folder and is replaced whenever the Mac publishes a new snapshot. A change is
applied to it and written to the store as an operation; the Mac applies that to the master library. The copy
itself is never uploaded.
"""

import gzip
import json
import shutil
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import db as dbmod
from .config import Config
from .service import Conflict, Library
from .sync import ops, snapshot
from .sync.store import StoreError

TEMP_ID_START = 1_000_000_000  # bookmarks added here, until the Mac publishes them under its own ids
STALE_AFTER = timedelta(hours=48)


class Replica:
    def __init__(self, config: Config, store):
        self.config = config
        self.store = store
        self.lock = threading.RLock()
        self.directory = Path(tempfile.mkdtemp(prefix="bmk-cloud-"))
        self.path: Path | None = None
        self.version: str | None = None  # of the snapshot in use
        self.published_at: datetime | None = None
        self.outdated = False  # the snapshot is from newer code than this
        self._published_ops = 0  # operations the snapshot already includes
        self._loads = 0

    # ------------------------------------------------------------------ reading

    def refresh(self) -> None:
        """Take a newer snapshot if there is one, then replay the operations it doesn't include."""
        with self.lock:
            found = self.store.stat(snapshot.KEY)
            version = found[0] if found else None
            if self.path is None or version != self.version:
                self._load(version)
                self.published_at = found[1] if found else None
            if self.version is None or self.outdated:
                return
            lib = self._open()
            try:
                ops.apply_pending(lib, self.store)
            finally:
                lib.close()

    def _load(self, version: str | None) -> None:
        data = self.store.get(snapshot.KEY) if version else None
        self._loads += 1
        path = self.directory / f"library-{self._loads}.db"  # a new name: open connections keep the old file
        path.touch(mode=0o600)
        if data is not None:
            path.write_bytes(gzip.decompress(data))
        conn = dbmod.connect(path, migrate=False)
        try:
            self.outdated = dbmod.schema_version(conn) > dbmod.latest_version()
            if not self.outdated:
                dbmod.apply_migrations(conn)
            self._published_ops = 0 if self.outdated else conn.execute("SELECT COUNT(*) FROM applied_ops").fetchone()[0]
        finally:
            conn.close()
        old, self.path = self.path, path
        self.version = version if data is not None else None
        if old is not None:
            for suffix in ("", "-wal", "-shm"):
                Path(f"{old}{suffix}").unlink(missing_ok=True)

    def _open(self) -> Library:
        lib = Library(dbmod.connect(self.path, migrate=False), self.config, actor="cloud")
        lib.min_new_id = TEMP_ID_START
        return lib

    def library(self) -> "CloudLibrary":
        """An up-to-date library for one request."""
        with self.lock:
            self.refresh()
            return CloudLibrary(dbmod.connect(self.path, migrate=False), self.config, self)

    def close(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)

    # ------------------------------------------------------------------ writing

    def send(self, conn, op: ops.Op) -> str | None:
        """Apply `op` to the copy, then store it for the Mac. Nothing is stored if it can't be applied."""
        if self.version is None:
            raise Conflict("nothing has been published yet: run `bmk sync` on your Mac first")
        if self.outdated:
            raise Conflict("the cloud needs deploying: the Mac runs a newer version of bmk")
        with self.lock:
            lib = Library(conn, self.config, actor="cloud")
            lib.min_new_id = TEMP_ID_START
            outcome, detail = ops.apply_op(lib, op)
            if outcome == "skipped":
                raise Conflict(detail)
            ops.record(lib, op.id, op.type, outcome, detail)
            try:
                self.store.put(op.key, op.to_bytes())
            except StoreError:
                self.path = None  # the copy has a change the Mac will never see: load it afresh
                raise
            return detail

    # ------------------------------------------------------------------ status

    def status(self, conn) -> dict[str, Any]:
        waiting = 0
        if self.version is not None and not self.outdated:
            waiting = conn.execute("SELECT COUNT(*) FROM applied_ops").fetchone()[0] - self._published_ops
        published = self.published_at.isoformat() if self.published_at else None
        return {"published_at": published, "waiting": waiting, "outdated": self.outdated}

    def checks(self, conn) -> list[dict[str, str]]:
        """What the Health panel shows in place of `bmk doctor`."""
        state = self.status(conn)

        def check(name: str, status: str, detail: str, fix: str = "") -> dict[str, str]:
            return {"name": name, "status": status, "detail": detail, "fix": fix}

        if self.version is None:
            return [check("Snapshot", "fail", "nothing has been published yet", "run `bmk sync` on your Mac")]
        age = datetime.now(UTC) - self.published_at
        local = self.published_at.astimezone(ZoneInfo(self.config.display_tz))
        found = [check("Snapshot", "warn" if age > STALE_AFTER else "ok", f"published {local:%Y-%m-%d %H:%M}",
                       "check that your Mac is awake and `bmk sync` is running")]  # fmt: skip
        if self.outdated:
            found.append(check("Version", "fail", "the Mac runs a newer version of bmk", "deploy the cloud app"))
            return found
        found.append(check("Waiting for your Mac", "ok", f"{state['waiting']} change(s)"))
        failed = conn.execute(
            "SELECT op_type, applied_at, detail FROM applied_ops WHERE outcome = 'failed' ORDER BY applied_at DESC LIMIT 10"
        ).fetchall()
        if failed:
            lines = "; ".join(f"{r['op_type'] or 'unreadable'} at {r['applied_at']}: {r['detail']}" for r in failed)
            found.append(check("Failed changes", "warn", lines, "make the change again"))
        return found


class CloudLibrary(Library):
    """The same reads as `Library`; the few changes allowed in the cloud are sent as operations."""

    def __init__(self, conn, config: Config, replica: Replica):
        super().__init__(conn, config, actor="cloud")
        self.replica = replica

    def _send(self, type_: str, bookmark_id: int, **extra: Any) -> None:
        current = self.get(bookmark_id)
        self.replica.send(self.conn, ops.Op(type_, bookmark_id=bookmark_id, url_canonical=current["url_canonical"], **extra))

    def update(self, bookmark_id: int, **fields: Any) -> dict[str, Any]:
        fields = {k: v for k, v in fields.items() if v is not None}
        if fields:
            self._send("edit", bookmark_id, fields=fields)
        return self.get(bookmark_id)

    def delete(self, bookmark_id: int) -> None:
        if not self.get(bookmark_id)["deleted_at"]:
            self._send("trash", bookmark_id)

    def restore(self, bookmark_id: int) -> None:
        if self.get(bookmark_id)["deleted_at"]:
            self._send("restore", bookmark_id)

    def purge(self, bookmark_id: int) -> None:
        if reason := self.purge_blocker(bookmark_id):  # checked on this copy; the Mac checks again
            raise Conflict(f"can't delete it for good: {reason}")
        self._send("purge", bookmark_id)

    def add(self, url: str, title: str | None = None, remarks: str | None = None, saved_at: str | None = None) -> tuple[str, int | None]:
        extra = {"at": saved_at} if saved_at else {}
        with self.replica.lock:
            outcome = self.replica.send(self.conn, ops.Op("add", url=url, title=title, remarks=remarks, **extra))
            row = self.conn.execute("SELECT bookmark_id FROM import_items ORDER BY id DESC LIMIT 1").fetchone()
        return outcome, row[0]

    def refetch(self, bookmark_ids) -> None:
        raise ValueError("pages are fetched by your Mac, not in the cloud")
