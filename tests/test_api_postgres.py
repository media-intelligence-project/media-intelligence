"""Each test instance gets its own PostgreSQL schema."""
import os
from pathlib import Path
from uuid import uuid4
import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")
pytest.importorskip("alembic")
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from media_intelligence.api import create_app
from media_intelligence.config import Settings
from media_intelligence.models import Package
from media_intelligence.pull import PullError
from media_intelligence.storage import Store

BASE = Path(__file__).resolve().parents[1]
LOCAL_A, LOCAL_B = "a" * 64, "b" * 64
AUTH_A = {"Authorization": "Bearer " + LOCAL_A}
AUTH_B = {"Authorization": "Bearer " + LOCAL_B}
OTHER_KEY = "c" * 64


@pytest.fixture
def database(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a dedicated PostgreSQL database")
    admin = create_engine(url)
    schemas, stores = [], []

    def new_schema():
        schema = "test_" + uuid4().hex
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        schemas.append(schema)
        scoped = make_url(url).update_query_dict({"options": "-csearch_path=" + schema}).render_as_string(hide_password=False)
        monkeypatch.setenv("DATABASE_URL", scoped)
        config = Config(str(BASE / "alembic.ini"))
        config.set_main_option("script_location", str(BASE / "migrations"))
        command.upgrade(config, "head")
        store = Store(scoped)
        stores.append(store)
        return scoped, store

    try:
        yield new_schema
    finally:
        for store in stores:
            store.engine.dispose()
        with admin.begin() as connection:
            for schema in schemas:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture
def client(database):
    scoped, store = database()
    settings = Settings(organization="org-a", local_token=LOCAL_A, database_url=scoped)
    with TestClient(create_app(settings, store)) as client:
        yield client, store, settings


@pytest.fixture
def pair(database):
    """org-a provides and org-b subscribes. The pull is routed to org-a's app in-process."""
    scoped_a, store_a = database()
    scoped_b, store_b = database()
    settings_a = Settings(organization="org-a", local_token=LOCAL_A, database_url=scoped_a)
    app_a = TestClient(create_app(settings_a, store_a))
    key = app_a.post("/subscribers", headers=AUTH_A, json={"recipient": "org-b"}).json()["key"]

    def fetch(url, supplied_key, timeout=30):
        response = app_a.get("/exchange/public", headers={"Authorization": "Bearer " + supplied_key})
        if response.status_code != 200:
            raise PullError(f"Provider answered HTTP {response.status_code}")
        return Package.model_validate(response.json())

    settings_b = Settings(organization="org-b", local_token=LOCAL_B, database_url=scoped_b,
                          subscriptions={"org-a": {"url": "https://a.example", "key": key}})
    app_b = TestClient(create_app(settings_b, store_b, fetch=fetch))
    yield app_a, app_b, key
    app_a.close()
    app_b.close()


def post_hash(client, headers=AUTH_A, **changes):
    payload = {"algorithm": "sha256", "value": "a" * 64, "calculated_at": "2026-01-01T00:00:00Z"}
    payload.update(changes)
    return client.post("/artifacts/hashes", headers=headers, json=payload)


def make_public(client, object_id):
    return client.put(f"/objects/{object_id}/visibility", headers=AUTH_A, json={"visibility": "public"})


def test_authentication_and_private_default(client):
    api, _, _ = client
    assert api.get("/objects").status_code == 401
    assert api.get("/objects", headers={"Authorization": "Bearer " + OTHER_KEY}).status_code == 401
    result = post_hash(api)
    assert result.status_code == 201, result.text
    object_id = result.json()["id"]
    assert api.get(f"/objects/{object_id}/visibility", headers=AUTH_A).json() == {
        "id": object_id, "visibility": "private", "effective_public": False}


def test_idempotency_key(client):
    api, _, _ = client
    payload = {"type": "KeywordArtifact", "data": {"value": "synthetic", "source": "tag"}}
    headers = {**AUTH_A, "Idempotency-Key": "request-one"}
    first = api.post("/objects", headers=headers, json=payload)
    second = api.post("/objects", headers=headers, json=payload)
    assert first.status_code == 201 and first.json() == second.json()
    payload["data"]["value"] = "changed"
    assert api.post("/objects", headers=headers, json=payload).status_code == 409


def test_batch_is_atomic_and_applies_batch_visibility(client):
    api, _, _ = client
    before = api.get("/objects", headers=AUTH_A).json()["total"]
    result = api.post("/artifacts/batch", headers=AUTH_A, json={"items": [
        {"type": "KeywordArtifact", "data": {"value": "synthetic", "source": "tag"}},
        {"type": "HashArtifact", "data": {"algorithm": "sha256", "value": "bad", "calculated_at": "2026-01-01T00:00:00Z"}}
    ]})
    assert result.status_code == 422 and result.json()["detail"]["index"] == 1
    assert api.get("/objects", headers=AUTH_A).json()["total"] == before
    ok = api.post("/artifacts/batch", headers=AUTH_A, json={"visibility": "public", "items": [
        {"type": "KeywordArtifact", "data": {"value": "synthetic", "source": "tag"}}]})
    assert ok.status_code == 201
    assert api.get("/objects?visibility=public", headers=AUTH_A).json()["total"] == 1


def test_versioning_and_restart(client):
    api, store, settings = client
    case = api.post("/cases", headers=AUTH_A, json={"name": "Synthetic"}).json()
    endpoint = f"/objects/{case['id']}/versions"
    assert api.post(endpoint, headers=AUTH_A, json={"expected_version": 1, "changes": {"name": "Updated"}}).status_code == 201
    assert api.post(endpoint, headers=AUTH_A, json={"expected_version": 1, "changes": {"name": "Stale"}}).status_code == 409
    with TestClient(create_app(settings, store)) as restarted:
        assert restarted.get(f"/objects/{case['id']}", headers=AUTH_A).json()["version"] == 2
        assert restarted.get(endpoint, headers=AUTH_A).json()["total"] == 2


def test_oversized_input_is_rejected(client):
    api, _, _ = client
    response = api.post("/objects", headers={**AUTH_A, "Content-Type": "application/json"}, content=b" " * (2 * 1024 * 1024 + 1))
    assert response.status_code == 413


def test_subscriber_keys_are_per_recipient_and_can_be_replaced_and_revoked(client):
    api, _, _ = client
    first = api.post("/subscribers", headers=AUTH_A, json={"recipient": "org-b"}).json()["key"]
    assert api.post("/subscribers", headers=AUTH_A, json={"recipient": "org-a"}).status_code == 409
    assert api.get("/exchange/public", headers={"Authorization": "Bearer " + first}).status_code == 200
    second = api.post("/subscribers", headers=AUTH_A, json={"recipient": "org-b"}).json()["key"]
    assert first != second
    assert api.get("/exchange/public", headers={"Authorization": "Bearer " + first}).status_code == 401
    assert api.get("/exchange/public", headers={"Authorization": "Bearer " + second}).status_code == 200
    assert api.get("/exchange/public", headers=AUTH_A).status_code == 401
    assert api.delete("/subscribers/org-b", headers=AUTH_A).status_code == 200
    assert api.get("/exchange/public", headers={"Authorization": "Bearer " + second}).status_code == 401
    listing = api.get("/subscribers", headers=AUTH_A).json()["items"]
    assert listing[0]["recipient"] == "org-b" and listing[0]["revoked_at"] is not None and "key" not in listing[0]


def test_pull_delivers_only_public_objects(pair):
    a, b, _ = pair
    public = post_hash(a, value="a" * 64).json()
    post_hash(a, value="b" * 64)
    assert make_public(a, public["id"]).json()["effective_public"] is True
    assert b.get("/objects", headers=AUTH_B).json()["total"] == 0
    result = b.post("/subscriptions/org-a/pull", headers=AUTH_B)
    assert result.status_code == 200 and result.json()["inserted"] == 1
    assert [x["id"] for x in b.get("/objects", headers=AUTH_B).json()["items"]] == [public["id"]]
    assert b.post("/subscriptions/org-a/pull", headers=AUTH_B).json()["status"] == "already-present"
    assert b.post("/subscriptions/org-z/pull", headers=AUTH_B).status_code == 404


def test_going_private_is_not_recalled_and_imports_are_not_shared(pair):
    a, b, _ = pair
    shared = post_hash(a).json()
    make_public(a, shared["id"])
    b.post("/subscriptions/org-a/pull", headers=AUTH_B)
    changed = a.put(f"/objects/{shared['id']}/visibility", headers=AUTH_A, json={"visibility": "private"})
    assert changed.json()["changed"] is True
    assert a.get(f"/objects/{shared['id']}", headers=AUTH_A).json() == shared
    assert b.post("/subscriptions/org-a/pull", headers=AUTH_B).json()["inserted"] == 0
    assert b.get(f"/objects/{shared['id']}", headers=AUTH_B).json() == shared
    assert b.put(f"/objects/{shared['id']}/visibility", headers=AUTH_B, json={"visibility": "public"}).status_code == 409


def test_pulled_observations_correlate_with_local_ones(pair):
    a, b, _ = pair
    remote = post_hash(a).json()
    make_public(a, remote["id"])
    local = post_hash(b, headers=AUTH_B).json()
    b.post("/subscriptions/org-a/pull", headers=AUTH_B)
    hits = b.get("/correlations", headers=AUTH_B).json()
    assert hits["total"] == 1
    assert {hits["items"][0]["left_id"], hits["items"][0]["right_id"]} == {remote["id"], local["id"]}


def test_failed_provider_response_changes_nothing(pair):
    a, b, _ = pair
    a.delete("/subscribers/org-b", headers=AUTH_A)
    assert b.post("/subscriptions/org-a/pull", headers=AUTH_B).status_code == 502
    assert b.get("/objects", headers=AUTH_B).json()["total"] == 0
