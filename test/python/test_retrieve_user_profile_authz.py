# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""retrieve_user_profile must return the caller's own profile and nothing else.

The tool's arguments are produced by the model, so they cannot say who the
caller is. An earlier version of the handler read `user_id` out of those
arguments and queried DynamoDB with it, so any signed-in customer who could
steer the agent's tool call received another customer's profile — name, email,
partial SSN, balance, applications.

The first test sends a model-supplied `{"user_id": "bob-cognito-sub"}` with no
verified identity attached. It must come back as an authorization error with no
profile data and no DynamoDB read at all. The rest pin the other half: with a
verified identity the caller gets their own profile, and a `user_id` in the
arguments is ignored rather than honoured.
"""

import json
import time

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

TEST_ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_testpool"
TEST_CLIENT_ID = "test-user-pool-client"
CUSTOMERS_TABLE = "test-customers"

ALICE = "alice-cognito-sub"
BOB = "bob-cognito-sub"

# Another customer's profile. Seeded here so a regression would
# have something to leak — a test against an empty table proves nothing.
BOB_PROFILE = {
    "customerId": BOB,
    "name": "Bob Example",
    "ssn_last4": "9999",
    "email": "bob@example.com",
}
ALICE_PROFILE = {"customerId": ALICE, "name": "Alice Caller", "email": "alice@example.com"}

# RSA key generation is slow; generate once and reuse across tests.
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _FakeSigningKey:
    """Mimics the `.key` surface of a `jwt.PyJWKClient` signing key."""

    def __init__(self, key) -> None:
        self.key = key


class _FakePyJWKClient:
    """Stand-in for `jwt.PyJWKClient` backed by the local fixture key.

    Only the network key fetch is replaced — `jwt.decode` still performs a real
    RS256 signature check, so the verification path under test runs for real.
    """

    def get_signing_key_from_jwt(self, token: str) -> _FakeSigningKey:  # noqa: ARG002
        return _FakeSigningKey(SIGNING_KEY.public_key())


class FakeTable:
    """DynamoDB table stub that records every key it was asked for."""

    def __init__(self, items: dict[str, dict]) -> None:
        self._items = items
        self.requested_keys: list[dict] = []

    def get_item(self, Key: dict):  # noqa: N803 - boto3's parameter name
        self.requested_keys.append(Key)
        item = self._items.get(Key.get("customerId"))
        return {"Item": item} if item else {}

    def query(self, **kwargs):
        return {"Items": []}


class FakeDynamoDB:
    def __init__(self, table: FakeTable) -> None:
        self.table = table

    def Table(self, name: str):  # noqa: N802 - boto3's method name
        return self.table


@pytest.fixture
def table() -> FakeTable:
    return FakeTable({BOB: BOB_PROFILE, ALICE: ALICE_PROFILE})


@pytest.fixture
def tool(load_tool, monkeypatch, table):
    module = load_tool("retrieve_user_profile")
    monkeypatch.setattr(module, "dynamodb", FakeDynamoDB(table))
    monkeypatch.setattr(module, "CUSTOMERS_TABLE", CUSTOMERS_TABLE)
    monkeypatch.setattr(module, "METADATA_TABLE", "")
    monkeypatch.setattr(module, "_get_jwks_client", lambda issuer: _FakePyJWKClient())
    monkeypatch.setenv("COGNITO_USER_POOL_ISSUER", TEST_ISSUER)
    monkeypatch.setenv("COGNITO_USER_POOL_CLIENT_ID", TEST_CLIENT_ID)
    return module


def _identity_assertion(sub: str, **overrides) -> str:
    claims = {
        "sub": sub,
        "iss": TEST_ISSUER,
        "aud": TEST_CLIENT_ID,
        "exp": int(time.time()) + 300,
        **overrides,
    }
    return pyjwt.encode(claims, SIGNING_KEY, algorithm="RS256", headers={"kid": "test-key"})


def _context(tool, lambda_context, assertion: str | None = None):
    """A Gateway Lambda context, optionally carrying a verified identity.

    The assertion rides in a propagated request header — a channel the Gateway
    populates and the model cannot write to — not in the tool-call arguments.
    """
    ctx = lambda_context("retrieve_user_profile")
    if assertion is not None:
        ctx.client_context.custom[tool.PROPAGATED_HEADERS_KEY] = {tool.IDENTITY_HEADER: assertion}
    return ctx


def _body(response: dict) -> dict:
    return json.loads(response["content"][0]["text"])


class TestUnverifiedCaller:
    def test_model_supplied_user_id_without_verified_identity_is_refused(self, tool, lambda_context, table):
        """A model-supplied user_id with no verified identity."""
        response = tool.handler({"user_id": BOB}, _context(tool, lambda_context))

        assert "error" in response
        assert "Not authorized" in response["error"]
        # No profile data of any kind came back, and nothing was even looked up.
        assert "content" not in response
        assert "Bob Example" not in json.dumps(response)
        assert table.requested_keys == []

    def test_empty_arguments_without_verified_identity_are_refused(self, tool, lambda_context, table):
        response = tool.handler({}, _context(tool, lambda_context))

        assert "Not authorized" in response["error"]
        assert table.requested_keys == []

    def test_a_forged_assertion_is_refused(self, tool, lambda_context, table):
        """A JWT the user pool did not sign must not establish an identity."""
        forged = pyjwt.encode(
            {"sub": BOB, "iss": TEST_ISSUER, "aud": TEST_CLIENT_ID, "exp": int(time.time()) + 300},
            rsa.generate_private_key(public_exponent=65537, key_size=2048),
            algorithm="RS256",
        )

        response = tool.handler({"user_id": BOB}, _context(tool, lambda_context, forged))

        assert "Not authorized" in response["error"]
        assert table.requested_keys == []

    def test_an_expired_assertion_is_refused(self, tool, lambda_context, table):
        expired = _identity_assertion(ALICE, exp=int(time.time()) - 60)

        response = tool.handler({}, _context(tool, lambda_context, expired))

        assert "Not authorized" in response["error"]
        assert table.requested_keys == []


class TestVerifiedCaller:
    def test_verified_caller_gets_their_own_profile(self, tool, lambda_context, table):
        response = tool.handler({}, _context(tool, lambda_context, _identity_assertion(ALICE)))

        body = _body(response)
        assert body["found"] is True
        assert body["user_id"] == ALICE
        assert body["profile"] == ALICE_PROFILE
        assert table.requested_keys == [{"customerId": ALICE}]

    def test_a_model_supplied_user_id_cannot_redirect_the_lookup(self, tool, lambda_context, table):
        """Alice is signed in; the model asks for Bob. Alice's profile comes back."""
        response = tool.handler({"user_id": BOB}, _context(tool, lambda_context, _identity_assertion(ALICE)))

        body = _body(response)
        assert body["user_id"] == ALICE
        assert body["profile"] == ALICE_PROFILE
        assert "Bob Example" not in json.dumps(body)
        assert table.requested_keys == [{"customerId": ALICE}]


def test_the_tool_schema_exposes_no_identity_parameter():
    """Nothing for the model to fill in means nothing for it to influence."""
    from pathlib import Path

    spec_path = Path(__file__).resolve().parents[2] / "gateway" / "tools" / "retrieve_user_profile" / "tool_spec.json"
    spec = json.loads(spec_path.read_text())

    assert spec[0]["inputSchema"].get("properties", {}) == {}
    assert spec[0]["inputSchema"].get("required", []) == []
