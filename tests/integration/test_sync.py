"""Cloud sync (PLAN06 phase 1): replaying operations, snapshots, the sync run and the Bedrock classifier."""

import gzip
import json
import plistlib
import sqlite3
from types import SimpleNamespace

import pytest

from bmk import db, doctor, launchd
from bmk.ai import categorize, jobs
from bmk.ai.bedrock import BedrockClassifier
from bmk.ingest.cloudtabs import run_import
from bmk.service import Library
from bmk.sync import ops, run, snapshot
from bmk.sync.store import DirStore, S3Store, StoreError

OLD = "2020-01-01T00:00:00.000000+00:00"


@pytest.fixture
def store(tmp_path) -> DirStore:
    return DirStore(tmp_path / "bucket")


@pytest.fixture
def cloud(lib) -> Library:
    return Library(lib.conn, lib.config, actor="cloud")


def add(lib, url="https://example.com/a", title="A"):
    return lib.get(lib.add(url, title=title)[1])


def op(bookmark, type="edit", **kwargs):
    return ops.Op(type, bookmark_id=bookmark["id"], url_canonical=bookmark["url_canonical"], **kwargs)


def send(store, *operations):
    for o in operations:
        store.put(o.key, o.to_bytes())


# ------------------------------------------------------------------ operations


def test_operations_apply_once_in_time_order(lib, cloud, store):
    b = add(lib)
    send(store, op(b, fields={"status": "kept", "title": "Better"}), op(b, fields={"status": "inbox"}))
    assert ops.apply_pending(cloud, store) == {"applied": 2, "skipped": 0, "failed": 0}
    assert (lib.get(b["id"])["status"], lib.get(b["id"])["title"]) == ("inbox", "Better")
    events = len(lib.get(b["id"])["events"])
    assert ops.apply_pending(cloud, store) == {"applied": 0, "skipped": 0, "failed": 0}
    assert len(lib.get(b["id"])["events"]) == events


def test_trash_restore_and_add(lib, cloud, store):
    b = add(lib)
    send(store, op(b, "trash"))
    ops.apply_pending(cloud, store)
    assert lib.get(b["id"])["deleted_at"]
    send(store, op(b, "restore"), ops.Op("add", url="https://example.com/new", title="New", remarks="from the phone"))
    ops.apply_pending(cloud, store)
    assert lib.get(b["id"])["deleted_at"] is None
    assert [r["remarks"] for r in lib.search("New")] == ["from the phone"]


def test_a_later_edit_here_wins(lib, cloud, store):
    b = add(lib)
    stale = op(b, at=OLD, fields={"title": "Old cloud title", "remarks": "kept"})
    lib.update(b["id"], title="Mac title")
    send(store, stale, op(b, "trash", at=OLD))
    lib.delete(b["id"])
    lib.restore(b["id"])
    assert ops.apply_pending(cloud, store) == {"applied": 1, "skipped": 1, "failed": 0}
    now = lib.get(b["id"])
    assert (now["title"], now["remarks"], now["deleted_at"]) == ("Mac title", "kept", None)


def test_finds_the_bookmark_by_address_and_follows_merges(lib, cloud, store):
    first, second = add(lib), add(lib, "https://example.com/b", "B")
    wrong_id = ops.Op("edit", bookmark_id=999, url_canonical=second["url_canonical"], fields={"starred": True})
    lib.merge_bookmarks(first["id"], [second["id"]])
    send(store, wrong_id)
    ops.apply_pending(cloud, store)
    assert lib.get(first["id"])["starred"] == 1


def test_bad_operations_do_not_block_the_rest(lib, cloud, store):
    b = add(lib)
    send(store, op(b, fields={"category_id": 42}))
    broken = op(b)
    store.put(broken.key, b"not json")
    send(store, op(b, fields={"starred": True}))
    assert ops.apply_pending(cloud, store) == {"applied": 1, "skipped": 0, "failed": 2}
    assert ops.apply_pending(cloud, store) == {"applied": 0, "skipped": 0, "failed": 0}


def test_operation_validation():
    with pytest.raises(ValueError):
        ops.Op("edit", bookmark_id=1, url_canonical="x", fields={"url": "https://evil.example"})
    with pytest.raises(ValueError):
        ops.Op("trash", bookmark_id=1)
    with pytest.raises(ValueError):
        ops.Op("add")


@pytest.mark.parametrize("arrives_before_scan", [True, False])
def test_keep_protects_or_revives_a_closed_tab(config, cloudtabs, cloud, lib, store, arrives_before_scan):
    cloudtabs.open_tab("t1", "https://example.com/tab", "Tab")
    cloudtabs.open_tab("t2", "https://example.com/other", "Other")
    run_import(lib, config, cloudtabs.path)
    b = lib.get(lib.search("Tab")[0]["id"])
    keep = op(b, fields={"status": "kept"})
    cloudtabs.close_tab("t1")
    if arrives_before_scan:
        send(store, keep)
        ops.apply_pending(cloud, store)
        run_import(lib, config, cloudtabs.path)
    else:
        run_import(lib, config, cloudtabs.path)
        assert lib.get(b["id"])["deleted_at"]
        send(store, keep)
        ops.apply_pending(cloud, store)
    assert (lib.get(b["id"])["status"], lib.get(b["id"])["deleted_at"]) == ("kept", None)


# ------------------------------------------------------------------ snapshot, store, sync


def test_snapshot_drops_old_scan_rows_from_the_copy_only(lib, tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot, "KEEP_RUNS", 1)
    b = add(lib)
    lib.delete(b["id"])
    lib.conn.execute("UPDATE import_items SET outcome='suppressed_resaved'")
    add(lib, "https://example.com/b")
    add(lib, "https://example.com/c")
    path = tmp_path / "copy.db"
    path.write_bytes(gzip.decompress(snapshot.build(lib.conn)))
    copy = sqlite3.connect(path)
    assert copy.execute("SELECT COUNT(*) FROM import_items").fetchone()[0] == 2  # the resaved row and the last run
    assert copy.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0] == 3
    assert copy.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    copy.close()
    assert lib.conn.execute("SELECT COUNT(*) FROM import_items").fetchone()[0] == 3


def test_sync_publishes_only_when_something_changed(config, lib, store):
    config.sync_bucket, config.enrich = "file:///unused", False
    add(lib)
    assert run.sync(config, store=store, scan=False).published
    assert not run.sync(config, store=store, scan=False).published
    send(store, op(lib.get(1), fields={"starred": True}))
    report = run.sync(config, store=store, scan=False)
    assert report.published and report.ops["applied"] == 1 and not report.errors
    assert doctor.check_sync(config).status == doctor.OK


def test_sync_carries_on_when_the_store_is_unreachable(config, lib):
    class Offline:
        def list(self, prefix):
            raise StoreError("offline")

        def put(self, key, data):
            raise StoreError("offline")

    config.sync_bucket, config.enrich = "b", False
    add(lib)
    assert run.sync(config, store=Offline(), scan=False).errors == ["offline", "offline"]
    assert not config.sync_state_path.exists()


def test_sync_classifies_each_bookmark_once_until_the_categories_change(config, lib, store):
    config.sync_bucket, config.enrich, config.sync_categorize = "b", False, True
    lib.add_category("Code", "Programming")
    add(lib)
    asked = []

    def nothing_fits(state, instructions, options):
        asked.append(state)
        return {"other": 0.9}

    for _ in range(3):
        run.sync(config, store=store, scan=False, classify=nothing_fits)
    assert len(asked) == 1
    assert len(categorize.candidates(lib)) == 1  # a run you start yourself still looks again
    lib.add_category("Food")
    run.sync(config, store=store, scan=False, classify=nothing_fits)
    assert len(asked) == 2
    assert [j["state"] for j in jobs.list_(lib)] == ["succeeded", "succeeded"]


def test_sync_does_not_categorise_by_default(config, lib, store):
    config.sync_bucket, config.enrich = "b", False
    lib.add_category("Code")
    add(lib)
    run.sync(config, store=store, scan=False, classify=lambda *a: pytest.fail("asked the model"))
    assert jobs.list_(lib) == []


def test_new_only_waits_for_the_first_fetch(config, lib):
    config.enrich = True
    lib.add_category("Code")
    add(lib)
    lib.enqueue_missing()
    assert categorize.candidates(lib, new_only=True) == []
    assert len(categorize.candidates(lib)) == 1


def test_s3_store():
    class Client:
        def __init__(self):
            self.objects = {}

        def put_object(self, Bucket, Key, Body):
            self.objects[Key] = Body

        def get_object(self, Bucket, Key):
            if Key not in self.objects:
                error = Exception("missing")
                error.response = {"Error": {"Code": "NoSuchKey"}}
                raise error
            return {"Body": SimpleNamespace(read=lambda: self.objects[Key])}

        def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
            keys = sorted(k for k in self.objects if k.startswith(Prefix))
            start = int(ContinuationToken or 0)
            more = start + 1 < len(keys)
            return {"Contents": [{"Key": k} for k in keys[start : start + 1]], "IsTruncated": more, "NextContinuationToken": str(start + 1)}

    client = Client()
    s3 = S3Store("s3://bucket/library", client=client)
    s3.put("ops/b", b"2")
    s3.put("ops/a", b"1")
    assert sorted(client.objects) == ["library/ops/a", "library/ops/b"]
    assert s3.list("ops/") == ["ops/a", "ops/b"]
    assert (s3.get("ops/a"), s3.get("ops/none")) == (b"1", None)


def test_launchd_runs_sync_when_set_up(config):
    def arguments():
        return plistlib.loads(launchd.render_plist(config, python="py", env={}))["ProgramArguments"][3:]

    assert arguments() == ["ingest", "cloudtabs"]
    config.sync_bucket = "bucket"
    assert arguments() == ["sync"]


def test_migration_011_on_an_existing_library(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    assert db.schema_version(conn) == 11
    conn.close()


# ------------------------------------------------------------------ Bedrock classifier


HAIKU = "anthropic.claude-haiku-5-5"


class FakeConverse:
    def __init__(self, text='{"category": "Code", "confidence": 0.8}', stop="end_turn"):
        self.requests = []
        content = [{"reasoningContent": {"reasoningText": {"text": "hmm"}}}, {"text": text}]
        self.response = {"stopReason": stop, "output": {"message": {"content": content}}, "usage": {"inputTokens": 700}}

    def converse(self, **request):
        self.requests.append(request)
        return self.response


class FakeClaude:
    def __init__(self, text='{"category": "Code", "confidence": 0.8}', stop_reason="end_turn"):
        self.requests = []
        self.response = SimpleNamespace(stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=text)],
                                        usage=SimpleNamespace(input_tokens=900))  # fmt: skip
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **request):
        self.requests.append(request)
        return self.response


OPTIONS = {"Code": "Programming", "other": "None fits"}


def test_bedrock_converse_models(config):
    fake = FakeConverse('<think>{a}</think>\n```json\n{"category": "code", "confidence": 0.6}\n```')
    classifier = BedrockClassifier(config, client=fake).__enter__()
    assert classifier.choose("Title: x", "Which?", OPTIONS) == {"Code": 0.6}
    request = fake.requests[0]
    assert request["modelId"] == "qwen.qwen3-32b-v1:0"
    assert "- Code: Programming" in request["system"][0]["text"]
    assert classifier.last_tokens == 700

    def choose(**kwargs):
        return BedrockClassifier(config, client=FakeConverse(**kwargs)).choose("s", "i", OPTIONS)

    assert choose(stop="content_filtered") == {"other": 0.0}
    for bad in ({"stop": "max_tokens"}, {"text": "Code, I think"}, {"text": '{"category": "Nope", "confidence": 1}'}):
        with pytest.raises(ValueError):
            choose(**bad)


def test_bedrock_claude_request_and_answer(config):
    config.bedrock_model = HAIKU
    fake = FakeClaude()
    classifier = BedrockClassifier(config, client=fake).__enter__()
    assert classifier.choose("Title: x", "Which?", OPTIONS) == {"Code": 0.8}
    request = fake.requests[0]
    assert request["model"] == HAIKU
    assert request["output_config"]["format"]["schema"]["properties"]["category"]["enum"] == ["Code", "other"]
    assert "- Code: Programming" in request["system"]
    assert classifier.last_tokens == 900


def test_bedrock_claude_refusal_and_bad_answers(config):
    config.bedrock_model = HAIKU
    def choose(**kwargs):
        return BedrockClassifier(config, client=FakeClaude(**kwargs)).choose("s", "i", OPTIONS)

    assert choose(stop_reason="refusal") == {"other": 0.0}
    with pytest.raises(ValueError):
        choose(stop_reason="max_tokens")
    with pytest.raises(ValueError):
        choose(text=json.dumps({"category": "Nope", "confidence": 1}))
    assert choose(text=json.dumps({"category": "Code", "confidence": 7})) == {"Code": 1.0}


@pytest.mark.parametrize(("threshold", "applied"), [(0, None), (0.5, "ai")])
def test_bedrock_jobs_review_everything_unless_told_otherwise(config, lib, threshold, applied):
    config.categorizer, config.bedrock_auto_approve_min, config.auto_approve_min = "bedrock", threshold, 0.5
    lib.add_category("Code")
    b = add(lib)
    job = jobs.claim(lib, jobs.create(lib, "categorize"))
    jobs.execute(lib, config, job, choose=lambda *a: {"Code": 0.99})
    assert lib.get(b["id"])["category_assigned_by"] == applied
    row = lib.conn.execute("SELECT provider, model FROM changesets").fetchone()
    assert tuple(row) == ("bedrock", "qwen.qwen3-32b-v1:0")
