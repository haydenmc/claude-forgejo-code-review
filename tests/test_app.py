from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from forgejo_reviewer.app import ROUTES, Service
from forgejo_reviewer.events import SYNC
from forgejo_reviewer.store import Store

from .conftest import BOT, fixture, make_settings


class FakeQueue:
    active = 0

    def __init__(self):
        self.events = []

    def submit(self, event):
        self.events.append(event)


@pytest.fixture
def queue():
    return FakeQueue()


@pytest.fixture
def client(tmp_path, queue):
    app = Starlette(routes=ROUTES)
    app.state.service = Service(
        settings=make_settings(tmp_path),
        store=Store(":memory:"),
        forgejo=None,  # type: ignore[arg-type]
        queue=queue,  # type: ignore[arg-type]
        bot_username=BOT,
        forgejo_version="15.0.12",
    )
    return TestClient(app)


def post(client, name="pull_request_opened", *, secret="s3cret", delivery="d-1", mutate=None):
    data = fixture(name)
    if mutate:
        mutate(data["payload"])
    body = json.dumps(data["payload"]).encode()
    headers = {
        "X-Forgejo-Event-Type": data["event_type"],
        "X-Forgejo-Delivery": delivery,
        "X-Forgejo-Signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
        "Content-Type": "application/json",
    }
    return client.post("/webhook", content=body, headers=headers)


def test_valid_delivery_is_queued(client, queue):
    response = post(client)
    assert response.status_code == 202 and response.json() == {"status": "queued", "job": SYNC}
    assert [(e.kind, e.repo, e.number) for e in queue.events] == [(SYNC, "alice/demo", 1)]


def test_bad_or_missing_signature_is_rejected(client, queue):
    assert post(client, secret="wrong").status_code == 401
    assert client.post("/webhook", content=b"{}").status_code == 401
    assert queue.events == []


def test_repository_outside_the_allow_list_is_ignored(client, queue):
    def other_repo(payload):
        payload["repository"]["full_name"] = "mallory/demo"

    response = post(client, mutate=other_repo)
    assert response.status_code == 200 and response.json()["status"] == "ignored"
    assert queue.events == []


def test_redelivery_is_ignored(client, queue):
    assert post(client, delivery="same").status_code == 202
    assert post(client, delivery="same").json()["reason"] == "duplicate delivery"
    assert len(queue.events) == 1


def test_bot_events_are_acknowledged_but_not_queued(client, queue):
    response = post(client, "review_submitted_by_bot")
    assert response.status_code == 200 and response.json()["status"] == "ignored"
    assert queue.events == []


def test_healthz(client):
    body = client.get("/healthz").json()
    assert body["status"] == "ok" and body["bot"] == BOT
