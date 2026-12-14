import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app, get_enqueuer, get_store


def sign(body: bytes, secret: str = "test-secret") -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def pr_payload(action="opened", sha="abc123", draft=False) -> bytes:
    return json.dumps(
        {
            "action": action,
            "pull_request": {"number": 7, "state": "open", "draft": draft, "head": {"sha": sha}},
            "repository": {"full_name": "acme/shop"},
            "installation": {"id": 42},
        }
    ).encode()


@pytest.fixture
def client(settings, store):
    queued: list[str] = []
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_enqueuer] = lambda: queued.append
    with TestClient(app) as c:
        c.queued = queued
        yield c
    app.dependency_overrides.clear()


def post(client, body: bytes, event="pull_request", signature=None):
    return client.post(
        "/webhooks/github",
        content=body,
        headers={"X-GitHub-Event": event, "X-Hub-Signature-256": signature or sign(body)},
    )


def test_rejects_bad_signature(client):
    resp = post(client, pr_payload(), signature="sha256=bad")
    assert resp.status_code == 401
    assert client.queued == []


def test_ping(client):
    resp = post(client, b"{}", event="ping")
    assert resp.json() == {"status": "pong"}


def test_pr_opened_enqueues_once_per_commit(client, store):
    first = post(client, pr_payload())
    assert first.status_code == 202
    review_id = first.json()["review_id"]
    assert client.queued == [review_id]

    # GitHub redelivery of the same commit is de-duplicated.
    again = post(client, pr_payload(action="synchronize"))
    assert again.json() == {"status": "duplicate", "review_id": review_id}
    assert client.queued == [review_id]

    job = store.get(review_id)
    assert job["repo"] == "acme/shop" and job["pr_number"] == 7 and job["installation_id"] == 42
    assert job["status"] == "queued"


def test_new_commit_gets_new_review_and_becomes_latest(client, store):
    post(client, pr_payload(sha="one"))
    resp = post(client, pr_payload(action="synchronize", sha="two"))
    assert resp.status_code == 202
    assert len(client.queued) == 2
    assert store.get_latest_sha("acme/shop", 7) == "two"


def test_ignores_drafts_and_other_events(client):
    assert post(client, pr_payload(draft=True)).json()["status"] == "ignored"
    assert post(client, pr_payload(action="closed")).json()["status"] == "ignored"
    assert post(client, b'{"ref": "main"}', event="push").json()["status"] == "ignored"
    assert client.queued == []


def test_review_status_requires_key(client):
    review_id = post(client, pr_payload()).json()["review_id"]
    assert client.get(f"/reviews/{review_id}").status_code == 401
    resp = client.get(f"/reviews/{review_id}", headers={"X-API-Key": "admin-key"})
    assert resp.status_code == 200 and resp.json()["status"] == "queued"
    assert client.get("/reviews/nope", headers={"X-API-Key": "admin-key"}).status_code == 404
