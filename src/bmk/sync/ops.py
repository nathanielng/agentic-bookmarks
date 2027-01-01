"""Operations: one change made away from the Mac, and how it is replayed onto a library (PLAN06 §4.2).

Replaying is shared by both sides: the Mac applies operations to the master library, the cloud applies the
ones not yet in its snapshot to its copy. Applying an operation twice does nothing the second time.
"""

import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from .. import db as dbmod
from ..service import Conflict, Library
from ..timeutil import now_utc, parse_iso

PREFIX = "ops/"
TYPES = ("edit", "trash", "restore", "add", "purge")
EDIT_FIELDS = ("title", "remarks", "status", "starred", "category_id")
# Deletes and restores the library makes by itself; a person's operation overrides them.
_AUTOMATIC = ("closed_tab", "saved again")
_KEY_RE = re.compile(r"^ops/\d{8}T\d{6}\.\d{6}Z-([0-9a-f]{32})\.json$")


@dataclass
class Op:
    type: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="microseconds"))
    bookmark_id: int | None = None
    url_canonical: str | None = None  # with the id, finds the bookmark even if the ids differ
    fields: dict[str, Any] = field(default_factory=dict)  # edit
    url: str | None = None  # add
    title: str | None = None  # add
    remarks: str | None = None  # add

    def __post_init__(self) -> None:
        if self.type not in TYPES:
            raise ValueError(f"operation type must be one of {', '.join(TYPES)}")
        if not re.fullmatch(r"[0-9a-f]{32}", self.id):
            raise ValueError("operation id must be 32 hex digits")
        parse_iso(self.at)
        if self.type == "add":
            if not self.url:
                raise ValueError("an add operation needs a url")
        elif self.bookmark_id is None or not self.url_canonical:
            raise ValueError(f"a {self.type} operation needs bookmark_id and url_canonical")
        if unknown := set(self.fields) - set(EDIT_FIELDS):
            raise ValueError(f"not editable from the cloud: {', '.join(sorted(unknown))}")

    @property
    def key(self) -> str:
        """Store key; sorting by key sorts by time."""
        when = parse_iso(self.at).astimezone(UTC)
        return f"{PREFIX}{when:%Y%m%dT%H%M%S.%f}Z-{self.id}.json"

    def to_bytes(self) -> bytes:
        return json.dumps(asdict(self), ensure_ascii=False).encode()

    @classmethod
    def from_bytes(cls, data: bytes) -> "Op":
        return cls(**json.loads(data))


def _changed_since(lib: Library, bookmark_id: int, at: datetime) -> tuple[set[str], bool]:
    """What a person changed on this side after `at`: edited fields, and whether they deleted or restored."""
    fields, deletion = set(), False
    rows = lib.conn.execute(
        "SELECT at, kind, data_json FROM bookmark_events WHERE bookmark_id=? AND actor != 'cloud'"
        " AND kind IN ('edit', 'delete', 'restore')", (bookmark_id,))  # fmt: skip
    for row in rows:
        if parse_iso(row["at"]) <= at:
            continue
        data = json.loads(row["data_json"] or "{}")
        if row["kind"] == "edit":
            fields |= set(data)
        elif data.get("reason") not in _AUTOMATIC:
            deletion = True
    return fields, deletion


def _trashed_by_closed_tab(lib: Library, bookmark_id: int) -> bool:
    row = lib.conn.execute(
        "SELECT e.data_json FROM bookmarks b JOIN bookmark_events e ON e.bookmark_id = b.id AND e.kind = 'delete'"
        " AND e.at = b.deleted_at WHERE b.id = ? ORDER BY e.id DESC LIMIT 1", (bookmark_id,)).fetchone()  # fmt: skip
    return bool(row) and json.loads(row["data_json"] or "{}").get("reason") == "closed_tab"


def apply_op(lib: Library, op: Op) -> tuple[str, str | None]:
    """Replay one operation; returns (outcome, detail). Raises ValueError or LookupError if it can't be done."""
    if op.type == "add":
        outcome, _ = lib.add(op.url, title=op.title, remarks=op.remarks, saved_at=op.at)
        return "applied", outcome
    if op.type == "purge":
        # exactly this bookmark: following a merge to another one could delete the wrong bookmark
        row = lib.conn.execute("SELECT 1 FROM bookmarks WHERE id=? AND url_canonical=?", (op.bookmark_id, op.url_canonical)).fetchone()
        if row is None:
            return "skipped", "no such bookmark"
        try:
            lib.purge(op.bookmark_id)
        except Conflict as exc:  # restored, or its tab opened again, since it was asked for
            return "skipped", str(exc)
        return "applied", None
    bookmark_id = lib.resolve(op.bookmark_id, op.url_canonical)
    if bookmark_id is None:
        return "skipped", "no such bookmark"
    edited, deletion = _changed_since(lib, bookmark_id, parse_iso(op.at))
    if op.type in ("trash", "restore"):
        if deletion:
            return "skipped", "deleted or restored here later"
        (lib.delete if op.type == "trash" else lib.restore)(bookmark_id)
        return "applied", None
    fields = {k: v for k, v in op.fields.items() if k not in edited}
    if not fields:
        return "skipped", "changed here later"
    if (fields.get("starred") or fields.get("status") == "kept") and _trashed_by_closed_tab(lib, bookmark_id):
        lib.restore(bookmark_id)  # closing the tab trashed it before this Keep or Star arrived
    lib.update(bookmark_id, **fields)
    return "applied", ", ".join(f"{k} changed here later" for k in sorted(set(op.fields) - set(fields))) or None


def record(lib: Library, op_id: str, op_type: str | None, outcome: str, detail: str | None) -> None:
    lib.conn.execute(
        "INSERT OR IGNORE INTO applied_ops (op_id, op_type, applied_at, outcome, detail) VALUES (?, ?, ?, ?, ?)",
        (op_id, op_type, now_utc(), outcome, detail),
    )


def apply_pending(lib: Library, store) -> dict[str, int]:
    """Apply the store's operations that this library hasn't seen, oldest first. One that can't be applied is
    recorded as failed and doesn't block the rest; database or store errors propagate, to be retried."""
    if lib.actor != "cloud":
        raise ValueError("operations are applied with Library(actor='cloud')")
    dbmod.apply_migrations(lib.conn)
    done = {r[0] for r in lib.conn.execute("SELECT op_id FROM applied_ops")}
    counts = {"applied": 0, "skipped": 0, "failed": 0}
    for key in store.list(PREFIX):
        match = _KEY_RE.match(key)
        if not match or match[1] in done:
            continue
        op_id, data = match[1], store.get(key)
        if data is None:
            continue
        op_type = None
        try:
            op = Op.from_bytes(data)
            op_type = op.type
            outcome, detail = apply_op(lib, op)
        except (ValueError, LookupError, TypeError) as exc:
            outcome, detail = "failed", str(exc)
        record(lib, op_id, op_type, outcome, detail)
        counts[outcome] += 1
    return counts
