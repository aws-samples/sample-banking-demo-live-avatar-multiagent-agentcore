# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Agent runtimes send the customer token they verified to the Gateway.

Identity-bound Gateway tools take the customer only from the
``x-customer-identity-assertion`` header. These spy tests follow the token from
where each runtime receives it to the Gateway client it builds:

* section-researcher: the A2A ``identity_context`` the executor verified;
* Tavus worker: the ``identity_context`` the offer Lambda put in the session body;
* planner (one of the four standalone agents, which share the pattern): the
  Authorization token the runtime's JWT authorizer accepted.

Each path is driven with its network and model seams replaced, so no AWS call
is made.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest
from strands import tool
from strands.multiagent.a2a.executor import StrandsA2AExecutor

REPO_ROOT = Path(__file__).resolve().parents[2]
PATTERNS = REPO_ROOT / "patterns"
IDENTITY_HEADER = "x-customer-identity-assertion"
CUSTOMER_SUB = "customer-42"
# The planner reads `sub` from the token without verifying it (its runtime's JWT
# authorizer already did), so the token only has to decode.
CUSTOMER_JWT = pyjwt.encode({"sub": CUSTOMER_SUB}, "test-only-signing-secret-of-adequate-length", algorithm="HS256")


def _load(module_name: str, path: Path):
    """Load an agent module from its file under a private module name."""
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- section-researcher ---------------------------------------------------


@pytest.fixture(scope="module")
def section():
    """Load section_researcher_agent with its own ``agent_card`` module.

    The fraud-research agent ships a module of the same name, so the one already
    in ``sys.modules`` is set aside while this agent imports, then restored.
    """
    agent_dir = str(PATTERNS / "section-researcher-agent")
    saved = sys.modules.pop("agent_card", None)
    sys.path.insert(0, agent_dir)
    try:
        return _load(
            "_section_researcher_under_test", PATTERNS / "section-researcher-agent" / "section_researcher_agent.py"
        )
    finally:
        sys.path.remove(agent_dir)
        sys.modules.pop("agent_card", None)
        if saved is not None:
            sys.modules["agent_card"] = saved


@tool
def _research_tool(query: str) -> str:
    """Stand-in research tool so the agent builds without a live Gateway."""
    return query


class _FakeModel:
    """Minimal stand-in for a Strands model (only `stateful` is read at build)."""

    stateful = False


class _Ctx:
    """Minimal A2A RequestContext stand-in the executor reads via `_get`."""

    def __init__(self, message: Any, context_id: str) -> None:
        self.message = message
        self.context_id = context_id


def test_section_researcher_sends_the_verified_assertion_to_the_gateway(section, monkeypatch):
    verified: list[str] = []
    customer_jwts: list[str] = []

    def verifier(token: str) -> dict[str, Any]:
        verified.append(token)
        return {"sub": CUSTOMER_SUB}

    def client_factory(access_token: str, customer_jwt: str = ""):  # noqa: ARG001
        customer_jwts.append(customer_jwt)
        return _research_tool

    executor = section.SectionResearchExecutor(
        verifier=verifier,
        gateway_token_provider=lambda: "section-token",
        gateway_client_factory=client_factory,
        guardrail_loader=lambda: None,
        model_factory=lambda guardrail_config: _FakeModel(),  # noqa: ARG005
    )

    async def fake_base(self, context, event_queue):  # noqa: ANN001, ARG001
        self._build_agent_for_context(context.context_id)

    monkeypatch.setattr(StrandsA2AExecutor, "execute", fake_base)
    ctx = _Ctx(message={"metadata": {"identity_context": CUSTOMER_JWT}}, context_id="ctx-section")
    asyncio.run(executor.execute(ctx, object()))

    assert verified == [CUSTOMER_JWT]
    assert customer_jwts == [CUSTOMER_JWT]


# --- Tavus pipecat worker -------------------------------------------------


class _StopAfterGateway(Exception):
    """Raised right after the Gateway connection so run_session stops there."""


@pytest.fixture
def tavus(monkeypatch):
    """Load the Tavus worker with Nova Sonic stubbed out.

    run_session is stopped before the Nova Sonic service is built, so its module
    is replaced; that also keeps the test independent of the installed
    aws_sdk_bedrock_runtime version.
    """
    nova = types.ModuleType("pipecat.services.aws.nova_sonic.llm")
    nova.AWSNovaSonicLLMService = object
    monkeypatch.setitem(sys.modules, "pipecat.services.aws.nova_sonic.llm", nova)
    module = _load("_tavus_pipecat_agent_under_test", PATTERNS / "tavus-pipecat-agent" / "tavus_pipecat_agent.py")

    opened: list[dict[str, str]] = []

    def fake_streamablehttp_client(url, headers=None):  # noqa: ARG001
        opened.append(headers)
        raise ConnectionError("no gateway in tests")

    def stop(**kwargs):  # noqa: ARG001
        raise _StopAfterGateway

    monkeypatch.setenv("TAVUS_API_KEY", "tavus-test-key")
    monkeypatch.setattr(module, "TavusTransport", lambda **kwargs: object())
    monkeypatch.setattr(module, "get_ssm_parameter", lambda name: "https://gateway.example/mcp")
    monkeypatch.setattr(module, "get_gateway_access_token", lambda: "machine-token")
    monkeypatch.setattr(module, "streamablehttp_client", fake_streamablehttp_client)
    monkeypatch.setattr(module, "ToolsSchema", stop)
    module.opened = opened
    return module


def test_tavus_session_sends_the_verified_id_token_to_the_gateway(tavus):
    body = {"user_id": CUSTOMER_SUB, "identity_context": CUSTOMER_JWT}

    with pytest.raises(_StopAfterGateway):
        asyncio.run(tavus.run_session(body))

    assert tavus.opened == [{"Authorization": "Bearer machine-token", IDENTITY_HEADER: CUSTOMER_JWT}]


def test_tavus_session_without_a_token_sends_no_identity_header(tavus):
    with pytest.raises(_StopAfterGateway):
        asyncio.run(tavus.run_session({"user_id": CUSTOMER_SUB}))

    assert tavus.opened == [{"Authorization": "Bearer machine-token"}]


# --- planner (standalone agent) -------------------------------------------


@pytest.fixture
def planner(monkeypatch):
    """Load the planner with its Gateway, memory and model seams replaced."""
    module = _load("_planner_agent_under_test", PATTERNS / "planner-agent" / "planner_agent.py")

    opened: list[dict[str, str]] = []
    built: dict[str, Any] = {}

    class FakeMCPClient:
        def __init__(self, transport, **kwargs):  # noqa: ARG002
            self.transport = transport

    class FakeAgent:
        def __init__(self, **kwargs):
            built["tools"] = kwargs["tools"]

        async def stream_async(self, prompt):  # noqa: ARG002
            return
            yield

    def fake_streamablehttp_client(*, url, headers):  # noqa: ARG001
        opened.append(headers)
        return object()

    monkeypatch.setenv("STACK_NAME", "teststack")
    monkeypatch.setenv("MEMORY_ID", "memory-test")
    monkeypatch.setattr(module, "get_ssm_parameter", lambda name: "https://gateway.example/mcp")
    monkeypatch.setattr(module, "get_gateway_access_token", lambda: "machine-token-for-tests")
    monkeypatch.setattr(module, "streamablehttp_client", fake_streamablehttp_client)
    monkeypatch.setattr(module, "MCPClient", FakeMCPClient)
    monkeypatch.setattr(module, "Agent", FakeAgent)
    monkeypatch.setattr(module, "BedrockModel", lambda **kwargs: object())
    monkeypatch.setattr(module, "AgentCoreMemoryConfig", lambda **kwargs: object())
    monkeypatch.setattr(module, "AgentCoreMemorySessionManager", lambda **kwargs: object())
    monkeypatch.setattr(module, "_load_guardrail_config", lambda: None)
    module.opened = opened
    module.built = built
    return module


async def _drain(stream) -> list[Any]:
    return [event async for event in stream]


def test_planner_sends_the_authorized_customer_token_to_the_gateway(planner):
    context = types.SimpleNamespace(request_headers={"Authorization": f"Bearer {CUSTOMER_JWT}"})
    payload = {"prompt": "plan research", "runtimeSessionId": "session-planner"}

    events = asyncio.run(_drain(planner.agent_stream(payload, context)))
    assert not [event for event in events if event.get("status") == "error"]

    (gateway_client,) = planner.built["tools"]
    gateway_client.transport()

    assert planner.opened == [{"Authorization": "Bearer machine-token-for-tests", IDENTITY_HEADER: CUSTOMER_JWT}]
