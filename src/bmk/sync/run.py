"""`bmk sync`: apply cloud operations, scan, fetch, publish (PLAN06 §4.1); categorising is opt-in.

A step that fails is reported and the others still run: offline, the tabs are still scanned.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from .. import db as dbmod
from .. import dedupe
from ..config import Config
from ..ingest.cloudtabs import CloudTabsError, run_import
from ..service import Library
from ..timeutil import now_utc, parse_iso
from . import ops, snapshot
from .store import StoreError, open_store

log = logging.getLogger(__name__)
REPUBLISH_AFTER = timedelta(hours=24)


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    published: bool = False
    ops: dict[str, int] = field(default_factory=dict)


def read_state(config: Config) -> dict:
    try:
        return json.loads(config.sync_state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(config: Config, **changes) -> None:
    config.sync_state_path.write_text(json.dumps({**read_state(config), **changes}) + "\n", encoding="utf-8")


def publish(config: Config, lib: Library, store, *, force: bool = False) -> bool:
    """Upload a snapshot if the library changed since the last one (or that was a day ago)."""
    state = read_state(config)
    fingerprint = snapshot.fingerprint(lib.conn)
    same_place = state.get("location") == config.sync_bucket and state.get("fingerprint") == fingerprint
    recent = same_place and datetime.now(UTC) - parse_iso(state["published_at"]) < REPUBLISH_AFTER
    if recent and not force:
        return False
    store.put(snapshot.KEY, snapshot.build(lib.conn))
    write_state(config, location=config.sync_bucket, fingerprint=fingerprint, published_at=now_utc())
    return True


def _enrich_and_dedupe(config: Config, say: Callable[[str], None]) -> None:
    if config.enrich and config.process_budget > 0:
        try:
            from ..enrich.worker import Worker
        except ImportError:  # the "enrich" extra is not installed
            pass
        else:
            if stats := Worker(config).run(budget=config.process_budget):
                say("enrich " + " ".join(f"{k}={v}" for k, v in sorted(stats.items())))
    lib = Library(dbmod.connect(config.db_path), config)
    try:
        dedupe.scan(lib)
    finally:
        lib.close()


def _categorise_new(config: Config, say: Callable[[str], None], report: Report, classify=None) -> None:
    """Classify bookmarks not yet looked at, as an AI job. The model is only opened if there are any."""
    from ..ai import categorize, jobs

    lib = Library(dbmod.connect(config.db_path), config)
    try:
        if not lib.categories() or not categorize.candidates(lib, new_only=True):
            return
        if busy := [j for j in jobs.active(lib) if j["kind"] == "categorize"]:
            say(f"categorise: skipped, job {busy[0]['id']} is {busy[0]['state']}")
            return
        job = jobs.claim(lib, jobs.create(lib, "categorize", {"new_only": True}, author="sync"))
        if job is None:  # another job is running; the queued one runs after it
            return
        job = jobs.execute(lib, config, job, choose=classify)
        say(f"categorise: {job['state']}, {job['message']}")
        if job["state"] == "failed":
            report.errors.append(f"categorise: {job['error']}")
    finally:
        lib.close()


def quick(config: Config, *, store=None, say: Callable[[str], None] = log.info) -> Report:
    """Only the cloud's changes: apply the waiting operations and, if there were any, publish. One cheap request to
    the store when nothing is waiting, so it can run every couple of minutes."""
    store = store or open_store(config)
    report = Report()
    lib = Library(dbmod.connect(config.db_path), config, actor="cloud")
    try:
        report.ops = ops.apply_pending(lib, store)
    except StoreError as exc:
        report.errors.append(str(exc))
        return report
    finally:
        lib.close()
    if not any(report.ops.values()):
        return report
    say("cloud changes: " + " ".join(f"{k}={v}" for k, v in report.ops.items() if v))
    lib = Library(dbmod.connect(config.db_path), config)
    try:
        report.published = publish(config, lib, store)
        say("published a new snapshot" if report.published else "nothing new to publish")
    except StoreError as exc:
        report.errors.append(str(exc))
    finally:
        lib.close()
    return report


def auto(config: Config, *, store=None, scan: bool = True, say: Callable[[str], None] = log.info, now: datetime | None = None) -> Report:
    """What the background job runs every few minutes: `quick` each time, and a full `sync` when the last one
    was at least `poll_interval` ago."""
    now = now or datetime.now(UTC)
    last = read_state(config).get("full_sync_at")
    if last and now - parse_iso(last) < timedelta(seconds=config.poll_interval - 30):  # 30 s of slack for the start time
        return quick(config, store=store, say=say)
    report = sync(config, store=store, scan=scan, say=say)
    write_state(config, full_sync_at=now_utc())
    return report


def sync(config: Config, *, store=None, scan: bool = True, say: Callable[[str], None] = log.info, classify=None) -> Report:
    store = store or open_store(config)
    report = Report()
    lib = Library(dbmod.connect(config.db_path), config, actor="cloud")
    try:
        # Operations first, so a Keep or Star made in the cloud protects a bookmark from closed-tab auto-trash.
        try:
            report.ops = ops.apply_pending(lib, store)
            if any(report.ops.values()):
                say("cloud changes: " + " ".join(f"{k}={v}" for k, v in report.ops.items() if v))
        except StoreError as exc:
            report.errors.append(str(exc))
    finally:
        lib.close()

    if scan:
        lib = Library(dbmod.connect(config.db_path), config)
        try:
            say(run_import(lib, config).line())
        except CloudTabsError as exc:
            report.errors.append(f"scan: {exc}")
        finally:
            lib.close()
    _enrich_and_dedupe(config, say)
    if config.sync_categorize:
        _categorise_new(config, say, report, classify)

    lib = Library(dbmod.connect(config.db_path), config)
    try:
        report.published = publish(config, lib, store)
        say("published a new snapshot" if report.published else "nothing new to publish")
    except StoreError as exc:
        report.errors.append(str(exc))
    finally:
        lib.close()
    return report
