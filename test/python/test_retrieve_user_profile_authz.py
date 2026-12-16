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
arguments is ignored rather than honoured. Forged and expired assertions are
covered against the shared verifier in test_customer_identity.py.
"""

import json

import pytest

TOOL = "retrieve_user_profile"
CUSTOMERS_TABLE = "test-customers"

ALICE = "alice-cognito-sub"
BOB = "bob-cognito-sub"

# Another customer's profile. Seeded here so a regression would have something
# to leak — a test against an empty table proves nothing.
BOB_PROFILE = {
    "customerId": BOB,
    "name": "Bob Example",
    "ssn_last4": "9999",
    "email": "bob@example.com",
}
ALICE_PROFILE = {"customerId": ALICE, "name": "Alice Caller", "email": "alice@example.com"}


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
    module = load_tool(TOOL)
    monkeypatch.setattr(module, "dynamodb", FakeDynamoDB(table))
    monkeypatch.setattr(module, "CUSTOMERS_TABLE", CUSTOMERS_TABLE)
    monkeypatch.setattr(module, "METADATA_TABLE", "")
    return module


def _body(response: dict) -> dict:
    return json.loads(response["content"][0]["text"])


class TestUnverifiedCaller:
    def test_model_supplied_user_id_without_verified_identity_is_refused(self, tool, verified_caller, table):
        """A model-supplied user_id with no verified identity."""
        response = tool.handler({"user_id": BOB}, verified_caller(TOOL))

        assert "error" in response
        assert "Not authorized" in response["error"]
        # No profile data of any kind came back, and nothing was even looked up.
        assert "content" not in response
        assert "Bob Example" not in json.dumps(response)
        assert table.requested_keys == []

    def test_empty_arguments_without_verified_identity_are_refused(self, tool, verified_caller, table):
        response = tool.handler({}, verified_caller(TOOL))

        assert "Not authorized" in response["error"]
        assert table.requested_keys == []


class TestVerifiedCaller:
    def test_verified_caller_gets_their_own_profile(self, tool, verified_caller, table):
        response = tool.handler({}, verified_caller(TOOL, ALICE))

        body = _body(response)
        assert body["found"] is True
        assert body["user_id"] == ALICE
        assert body["profile"] == ALICE_PROFILE
        assert table.requested_keys == [{"customerId": ALICE}]

    def test_a_model_supplied_user_id_cannot_redirect_the_lookup(self, tool, verified_caller, table):
        """Alice is signed in; the model asks for Bob. Alice's profile comes back."""
        response = tool.handler({"user_id": BOB}, verified_caller(TOOL, ALICE))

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
