"""Cloud mode: a replica of the published snapshot, changed through operations (PLAN06 §4.2)."""

import gzip
import sqlite3

import pytest
from fastapi.testclient import TestClient

from bmk import db as dbmod
from bmk.api import create_app
from bmk.cloud import TEMP_ID_START
from bmk.config import Config
from bmk.service import Library
from bmk.sync import run, snapshot
from bmk.sync.store import DirStore, S3Store, StoreError

AUTH = {"X-BMK-Token": "cloud-secret"}


@pytest.fixture
def config(tmp_path):
    config = Config()
    config.db_path = tmp_path / "mac" / "library.db"
    config.sync_bucket = f"file://{tmp_path / 'store'}"
    config.enrich = False
    return config


@pytest.fixture
def lib(config):
    library = Library(dbmod.connect(config.db_path), config)
    yield library
    library.close()


@pytest.fixture
def store(tmp_path):
    return DirStore(tmp_path / "store")


def add(lib, url="https://example.com/a", **kwargs) -> int:
    return lib.add(url, **kwargs)[1]


def mac_sync(config, store):
    return run.sync(config, store=store, scan=False)


@pytest.fixture
def cloud(tmp_path, store):
    """A factory: each call is a fresh instance, with nothing of the Mac's but the store."""
    made = []

    def make(**overrides) -> TestClient:
        config = Config()
        config.db_path = tmp_path / "not-used" / "library.db"
        config.mode, config.cloud_token, config.auth = "cloud", "cloud-secret", "off"
        for name, value in overrides.items():
            setattr(config, name, value)
        app = create_app(config, store=overrides.get("store", store))
        made.append(app)
        return TestClient(app)

    yield make
    for app in made:
        app.state.replica.close()


def items(client, view="active"):
    return {i["url"]: i for i in client.get(f"/api/bookmarks?view={view}").json()["items"]}


def test_changes_reach_the_mac(config, lib, store, cloud, tmp_path):
    first, second = add(lib, title="A"), add(lib, "https://example.com/b")
    category = lib.add_category("Code")["id"]
    mac_sync(config, store)

    web = cloud()
    assert set(items(web)) == {"https://example.com/a", "https://example.com/b"}
    patched = web.patch(f"/api/bookmarks/{first}", json={"title": "New", "starred": True, "category_id": category}, headers=AUTH)
    assert patched.status_code == 200 and patched.json()["title"] == "New"
    assert web.delete(f"/api/bookmarks/{second}", headers=AUTH).status_code == 200
    assert web.delete(f"/api/bookmarks/{second}", headers=AUTH).status_code == 200  # again: nothing more to send
    assert len(store.list("ops/")) == 2
    assert web.get("/api/meta").json()["cloud"]["waiting"] == 2
    assert set(items(web)) == {"https://example.com/a"}
    assert set(items(cloud())) == {"https://example.com/a"}  # another instance replays the same operations
    assert not (tmp_path / "not-used").exists()

    mac_sync(config, store)
    assert lib.get(first)["title"] == "New" and lib.get(first)["starred"] and lib.get(first)["category_id"] == category
    assert lib.get(second)["deleted_at"]
    assert web.get("/api/meta").json()["cloud"]["waiting"] == 0  # the new snapshot includes them
    assert items(web)["https://example.com/a"]["title"] == "New"


def test_add_bulk_and_restore(config, lib, store, cloud):
    existing = add(lib)
    lib.delete(existing)
    mac_sync(config, store)
    web = cloud()

    assert web.post(f"/api/bookmarks/{existing}/restore", headers=AUTH).status_code == 200
    made = web.post("/api/bookmarks", json={"url": "https://example.com/new", "remarks": "later", "saved_at": "2026-12-01T08:00:00.000Z"}, headers=AUTH).json()
    assert made["outcome"] == "new" and made["id"] >= TEMP_ID_START
    assert web.get(f"/api/bookmarks/{made['id']}").json()["remarks"] == "later"
    web.post("/api/bookmarks/bulk", json={"ids": [existing, made["id"]], "action": "status", "status": "kept"}, headers=AUTH)
    assert cloud().get(f"/api/bookmarks/{made['id']}").json()["status"] == "kept"

    taken = add(lib, "https://example.com/mac-only")  # the Mac uses the next id before it syncs
    mac_sync(config, store)
    by_url = items(web, "active")
    new = by_url["https://example.com/new"]
    assert new["status"] == "kept" and new["remarks"] == "later" and taken < new["id"] < TEMP_ID_START
    assert by_url["https://example.com/a"]["status"] == "kept"
    assert by_url["https://example.com/mac-only"]["status"] == "inbox"
    assert web.get(f"/api/bookmarks/{made['id']}").status_code == 404  # the temporary id is gone


def test_only_listed_routes_answer(config, lib, store, cloud):
    bookmark = add(lib)
    mac_sync(config, store)
    web = cloud()
    from fastapi.routing import APIRoute

    allowed = {
        ("GET", "/api/health"), ("GET", "/api/meta"), ("GET", "/api/categories"), ("GET", "/api/runs"),
        ("GET", "/api/export"), ("GET", "/api/doctor"), ("GET", "/api/runs/{run_id}/items"), ("GET", "/api/bookmarks"),
        ("POST", "/api/bookmarks"), ("GET", "/api/bookmarks/{bookmark_id}"), ("PATCH", "/api/bookmarks/{bookmark_id}"),
        ("DELETE", "/api/bookmarks/{bookmark_id}"), ("POST", "/api/bookmarks/bulk"),
        ("POST", "/api/bookmarks/{bookmark_id}/restore"), ("GET", "/"),
    }  # fmt: skip
    routes = [r for r in web.app.routes if isinstance(r, APIRoute)]
    assert len(routes) > len(allowed)
    for route in routes:  # so a route added later is refused until it is listed
        path = route.path.replace("{action}", "pause")
        for name in ("{bookmark_id}", "{run_id}", "{category_id}", "{changeset_id}", "{item_id}", "{merge_id}", "{job_id}"):
            path = path.replace(name, str(bookmark))
        for method in route.methods:
            response = web.request(method, path, headers=AUTH)
            refused = response.status_code == 403 and response.json()["detail"] == "not available in the cloud"
            assert refused == ((method, route.path) not in allowed), (method, route.path)

    assert web.get("/api/export?format=json").status_code == 403
    assert web.get("/api/export?format=csv").status_code == 200
    assert web.post("/api/bookmarks/bulk", json={"ids": [bookmark], "action": "refetch"}, headers=AUTH).status_code == 400
    assert web.patch(f"/api/bookmarks/{bookmark}", json={"url": "https://example.com/z"}, headers=AUTH).status_code == 400


def test_bad_requests_store_nothing(config, lib, store, cloud):
    bookmark = add(lib)
    mac_sync(config, store)
    web = cloud()
    assert web.patch(f"/api/bookmarks/{bookmark}", json={"title": "x"}).status_code == 403  # no token
    assert web.patch(f"/api/bookmarks/{bookmark}", json={"title": "x"}, headers={"X-BMK-Token": "no"}).status_code == 403
    assert web.patch("/api/bookmarks/999", json={"title": "x"}, headers=AUTH).status_code == 404
    assert web.patch(f"/api/bookmarks/{bookmark}", json={"status": "nonsense"}, headers=AUTH).status_code == 400
    assert web.patch(f"/api/bookmarks/{bookmark}", json={"category_id": 77}, headers=AUTH).status_code in (400, 404)
    assert web.post("/api/bookmarks", json={"url": "javascript:alert(1)"}, headers=AUTH).status_code == 400
    assert store.list("ops/") == []
    assert "cloud-secret" in web.get("/").text and 'content="cloud"' in web.get("/").text


def test_hosts_and_settings(config, lib, store, cloud):
    mac_sync(config, store)
    web = cloud(allowed_hosts=["bookmarks.example.com"])  # sign-in is off here, so only this machine
    assert web.get("/api/health").status_code == 200
    assert web.get("/api/health", headers={"Host": "bookmarks.example.com"}).status_code == 400
    with pytest.raises(ValueError, match="BMK_TOKEN"):
        cloud(cloud_token=None)
    with pytest.raises(ValueError, match="BMK_MODE"):
        cloud(mode="clod")


def test_nothing_published_then_outdated(config, lib, store, cloud):
    web = cloud()
    assert web.get("/api/bookmarks").json()["total"] == 0
    assert web.get("/api/meta").json()["cloud"]["published_at"] is None
    assert web.post("/api/bookmarks", json={"url": "https://example.com/x"}, headers=AUTH).status_code == 409
    assert web.get("/api/doctor").json()[0]["status"] == "fail"

    bookmark = add(lib)
    mac_sync(config, store)
    assert web.get("/api/bookmarks").json()["total"] == 1

    raw = store.root / "newer.db"
    raw.write_bytes(gzip.decompress(store.get(snapshot.KEY)))
    conn = sqlite3.connect(raw)
    conn.execute(f"PRAGMA user_version = {dbmod.latest_version() + 1}")
    conn.commit()
    conn.close()
    store.put(snapshot.KEY, gzip.compress(raw.read_bytes()))
    assert web.get("/api/meta").json()["cloud"]["outdated"]
    assert web.get("/api/bookmarks").json()["total"] == 1
    assert web.delete(f"/api/bookmarks/{bookmark}", headers=AUTH).status_code == 409


def test_a_change_that_cannot_be_stored_is_not_kept(config, lib, store, cloud, monkeypatch):
    bookmark = add(lib)
    mac_sync(config, store)
    web = cloud()

    def fail(key, data):
        raise StoreError("S3 is away")

    monkeypatch.setattr(store, "put", fail)
    response = web.delete(f"/api/bookmarks/{bookmark}", headers=AUTH)
    assert response.status_code == 503 and "S3 is away" in response.json()["detail"]
    assert set(items(web)) == {"https://example.com/a"}


def test_failed_operations_show_in_health(config, lib, store, cloud):
    add(lib)
    mac_sync(config, store)
    store.put("ops/20260101T000000.000000Z-" + "a" * 32 + ".json", b"not json")
    checks = {c["name"]: c for c in cloud().get("/api/doctor").json()}
    assert checks["Snapshot"]["status"] == "ok"
    assert checks["Failed changes"]["status"] == "warn"


def test_s3_stat():
    class Missing(Exception):
        response = {"Error": {"Code": "404"}}

    class Client:
        def head_object(self, Bucket, Key):
            if Key != "p/there":
                raise Missing()
            return {"ETag": '"abc"', "LastModified": "when"}

    s3 = S3Store("s3://bucket/p", client=Client())
    assert s3.stat("there") == ('"abc"', "when")
    assert s3.stat("gone") is None


def test_delete_for_good_from_the_cloud(config, lib, store, cloud):
    old, recent, open_tab = (add(lib, f"https://example.com/{n}") for n in "abc")
    for bookmark_id in (old, recent, open_tab):
        lib.delete(bookmark_id)
    lib.conn.execute("UPDATE bookmarks SET deleted_at='2020-01-01T00:00:00.000000+00:00' WHERE id IN (?, ?)", (old, open_tab))
    lib._insert_source(open_tab, "cloudtabs", "iPhone", "loc", "https://example.com/c", "c", None, "2020", None)
    lib.conn.commit()
    mac_sync(config, store)

    web = cloud()
    trash = items(web, "trash")
    assert {u: bool(i["purgeable"]) for u, i in trash.items()} == {
        "https://example.com/a": True, "https://example.com/b": False, "https://example.com/c": False}  # fmt: skip
    r = web.post("/api/bookmarks/bulk", json={"ids": [old, recent, open_tab], "action": "purge"}, headers=AUTH)
    assert r.json()["purged"] == 1 and r.json()["skipped"] == 2
    assert set(items(web, "trash")) == {"https://example.com/b", "https://example.com/c"}  # gone at once here
    assert [k for k in store.list("ops/")] and len(store.list("ops/")) == 1  # only the one that was allowed

    mac_sync(config, store)
    left = {r[0] for r in lib.conn.execute("SELECT url_canonical FROM bookmarks")}
    assert "https://example.com/a" not in left and len(left) == 2
    assert set(items(web, "trash")) == {"https://example.com/b", "https://example.com/c"}
