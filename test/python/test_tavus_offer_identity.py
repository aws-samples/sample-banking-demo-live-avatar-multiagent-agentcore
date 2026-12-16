"""The Tavus offer Lambda forwards the verified id token, and only that.

API Gateway's Cognito authorizer verifies the caller's id token before the
Lambda runs. The Lambda hands that token to the worker as ``identity_context``
so the worker can present it to the AgentCore Gateway, where identity-bound
tools verify it again. A value the browser puts in ``requestData`` must never
reach the worker.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
OFFER_LAMBDA = REPO_ROOT / "lambdas" / "tavus-offer" / "index.py"

VERIFIED_SUB = "cognito-sub-1234"
VERIFIED_TOKEN = "header.verified.signature"


@pytest.fixture
def offer(monkeypatch):
    spec = importlib.util.spec_from_file_location("_tavus_offer_identity", OFFER_LAMBDA)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "WORKER_CONNECT_URL", "http://worker.internal/start")
    return module


@pytest.fixture
def worker_posts(offer, monkeypatch):
    posts: list[dict] = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return b'{"room_url": "https://tavus.daily.co/room"}'

        def getcode(self):
            return 200

    def fake_urlopen(req, timeout=None):  # noqa: ARG001
        posts.append(json.loads(req.data.decode("utf-8")))
        return _Response()

    monkeypatch.setattr(offer.urllib.request, "urlopen", fake_urlopen)
    return posts


def _event(*, headers: dict | None = None, body: dict | None = None) -> dict:
    return {
        "headers": headers if headers is not None else {},
        "body": json.dumps(body or {}),
        "requestContext": {"authorizer": {"claims": {"sub": VERIFIED_SUB}}},
    }


def test_verified_token_is_forwarded_as_identity_context(offer, worker_posts):
    result = offer.handler(_event(headers={"authorization": f"Bearer {VERIFIED_TOKEN}"}), None)

    assert result["statusCode"] == 200
    assert worker_posts[0]["body"]["identity_context"] == VERIFIED_TOKEN


def test_client_supplied_identity_context_is_replaced(offer, worker_posts):
    event = _event(
        headers={"Authorization": f"Bearer {VERIFIED_TOKEN}"},
        body={"requestData": {"identity_context": "client.chosen.token", "persona": "friendly"}},
    )
    offer.handler(event, None)

    assert worker_posts[0]["body"]["identity_context"] == VERIFIED_TOKEN


def test_without_authorization_header_no_identity_context_is_sent(offer, worker_posts):
    event = _event(body={"requestData": {"identity_context": "client.chosen.token"}})
    offer.handler(event, None)

    assert "identity_context" not in worker_posts[0]["body"]


def test_user_id_is_still_the_authorizer_sub(offer, worker_posts):
    event = _event(
        headers={"authorization": f"Bearer {VERIFIED_TOKEN}"},
        body={"requestData": {"user_id": "someone-else"}},
    )
    offer.handler(event, None)

    assert worker_posts[0]["body"]["user_id"] == VERIFIED_SUB
