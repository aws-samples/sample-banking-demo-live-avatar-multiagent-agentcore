# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The orchestrator hands the customer's verified token to its Gateway client.

Identity-bound Gateway tools take the customer only from the verified
``x-customer-identity-assertion`` header, never from tool arguments. The
orchestrator must therefore pass the token its runtime authorizer verified to
the shared client builder, and pass nothing when it has none.
"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def orch():
    for extra in (REPO_ROOT / "patterns" / "orchestrator-agent", REPO_ROOT / "patterns"):
        if str(extra) not in sys.path:
            sys.path.insert(0, str(extra))
    path = REPO_ROOT / "patterns" / "orchestrator-agent" / "orchestrator_agent.py"
    spec = importlib.util.spec_from_file_location("_orchestrator_gateway_identity", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def builder_spy(orch, monkeypatch):
    calls: list[dict] = []

    def fake_builder(gateway_url, access_token, **kwargs):
        calls.append({"gateway_url": gateway_url, "access_token": access_token, **kwargs})
        return object()

    monkeypatch.setenv("STACK_NAME", "test-stack")
    monkeypatch.setattr(orch, "get_ssm_parameter", lambda _name: "https://gateway.example/mcp")
    monkeypatch.setattr(orch, "create_gateway_mcp_client", fake_builder)
    return calls


def test_verified_token_reaches_the_client_builder(orch, builder_spy):
    orch._create_gateway_mcp_client("machine-token", customer_jwt="customer.jwt.value")

    assert len(builder_spy) == 1
    assert builder_spy[0]["access_token"] == "machine-token"
    assert builder_spy[0]["customer_jwt"] == "customer.jwt.value"


def test_tool_filters_and_token_are_both_forwarded(orch, builder_spy):
    filters = {"allowed": ["kb_search"]}
    orch._create_gateway_mcp_client("machine-token", filters, customer_jwt="customer.jwt.value")

    assert builder_spy[0]["tool_filters"] is filters
    assert builder_spy[0]["customer_jwt"] == "customer.jwt.value"


def test_no_token_forwards_an_empty_assertion(orch, builder_spy):
    orch._create_gateway_mcp_client("machine-token")

    assert builder_spy[0]["customer_jwt"] == ""


def test_customer_jwt_comes_from_the_authorization_header(orch):
    context = SimpleNamespace(request_headers={"Authorization": "Bearer customer.jwt.value"})
    assert orch._extract_customer_jwt(context) == "customer.jwt.value"


def test_missing_authorization_header_yields_no_token(orch):
    assert orch._extract_customer_jwt(SimpleNamespace(request_headers={})) == ""
    assert orch._extract_customer_jwt(SimpleNamespace(request_headers=None)) == ""
