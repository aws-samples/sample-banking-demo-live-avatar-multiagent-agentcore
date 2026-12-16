"""Shared pytest fixtures for the isolation test suite.

These tests cover the invariants that make the three logical KB pipelines and
per-user scoping actually safe at runtime:

1. `PipelineScopeHook` — runtime-side injector of the KB read filter and
   pdf_generator write tag. Lives in `patterns/utils/pipeline_scope.py`.
2. `UserScopeHook` — runtime-side injector of the verified user_id. Lives in
   `patterns/utils/tool_guard.py`.
3. `kb_search._build_filter` — composes the Bedrock KB filter from user_id
   + pipelines.
4. `kb_ingest._resolve_pipeline` — maps S3 object metadata to a pipeline tag.

Tests exercise the hooks and helper functions directly without Strands Agent
instantiation or AWS calls, so the harness runs in pre-commit on any laptop.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# The memory reader tools import `agentcore_memory` from a Lambda layer. At
# runtime the layer lands on sys.path automatically; here it has to be added, or
# importing those handlers fails before a single assertion runs.
_MEMORY_LAYER = REPO_ROOT / "gateway" / "layers" / "memory" / "python"
if str(_MEMORY_LAYER) not in sys.path:
    sys.path.insert(0, str(_MEMORY_LAYER))

# Identity-bound tools import `customer_identity` from the identity layer.
_IDENTITY_LAYER = REPO_ROOT / "gateway" / "layers" / "identity" / "python"
if str(_IDENTITY_LAYER) not in sys.path:
    sys.path.insert(0, str(_IDENTITY_LAYER))

TEST_USER_POOL_ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_testpool"
TEST_USER_POOL_CLIENT_ID = "test-user-pool-client"


def _load_tool_handler(tool_name: str) -> ModuleType:
    """Load `gateway/tools/<tool_name>/handler.py` as a standalone module.

    Every tool's file is named `handler.py`, so we can't share pythonpath
    entries between them — the first import wins. Loading via
    `importlib.util.spec_from_file_location` with a unique module name
    sidesteps the collision and lets each test pick exactly the handler
    it needs.
    """
    module_name = f"_gateway_tool_{tool_name}"
    if module_name in sys.modules:
        return sys.modules[module_name]

    handler_path = REPO_ROOT / "gateway" / "tools" / tool_name / "handler.py"
    spec = importlib.util.spec_from_file_location(module_name, handler_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {handler_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def load_tool():
    """Factory for loading a gateway tool handler by its directory name."""
    return _load_tool_handler


class FakeBeforeToolCallEvent:
    """Minimal stand-in for Strands' BeforeToolCallEvent.

    The real event carries a `tool_use` dict with `name` and `input` keys. The
    hook reads and mutates `tool_use["input"]` in place. That's all we need
    for the isolation assertions.
    """

    def __init__(self, name: str, tool_input: dict[str, Any] | None = None) -> None:
        self.tool_use: dict[str, Any] = {"name": name, "input": tool_input or {}}


@pytest.fixture
def make_event():
    """Factory fixture for constructing FakeBeforeToolCallEvent instances."""

    def _factory(name: str, **tool_input: Any) -> FakeBeforeToolCallEvent:
        return FakeBeforeToolCallEvent(name=name, tool_input=dict(tool_input))

    return _factory


@pytest.fixture
def lambda_context():
    """Stand-in for Lambda context with the bedrockAgentCoreToolName client_context.

    Gateway tool Lambdas read the MCP tool name out of client_context.custom
    (the Gateway prefixes the tool name with the target name + "___" delimiter).
    Tests pass a plain `tool_name` and this fixture wraps it correctly.
    """

    def _factory(tool_name: str) -> SimpleNamespace:
        return SimpleNamespace(
            client_context=SimpleNamespace(custom={"bedrockAgentCoreToolName": f"target___{tool_name}"})
        )

    return _factory


_SIGNING_KEY = None


def _signing_key():
    """The test user pool's RSA private key, generated once per session (slow)."""
    global _SIGNING_KEY
    if _SIGNING_KEY is None:
        from cryptography.hazmat.primitives.asymmetric import rsa

        _SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return _SIGNING_KEY


class _FakeSigningKey:
    """Mimics the `.key` surface of a `jwt.PyJWKClient` signing key."""

    def __init__(self, key) -> None:
        self.key = key


class _FakePyJWKClient:
    """Stand-in for `jwt.PyJWKClient` backed by the test user pool's key.

    Only the network key fetch is replaced — `jwt.decode` still performs a real
    RS256 signature check, so the verification path under test runs for real.
    """

    def get_signing_key_from_jwt(self, token: str) -> _FakeSigningKey:  # noqa: ARG002
        return _FakeSigningKey(_signing_key().public_key())


@pytest.fixture
def verified_caller(monkeypatch, lambda_context):
    """Factory for a Gateway Lambda context carrying a signed identity assertion.

    `verified_caller(tool_name, sub)` returns `lambda_context(tool_name)` with an
    RS256 user-pool JWT for `sub` in the propagated
    `x-customer-identity-assertion` header — the Gateway-set channel the model
    cannot write to. Extra keyword arguments override claims (e.g.
    `exp=...`, `iss=...`, `aud=...`); a claim set to None is removed. Pass
    `raw=...` to put a value in the header verbatim, or neither `sub` nor `raw`
    for a context with no header at all.

    The fixture also points `customer_identity` at the test user pool. Use
    `verified_caller.sign(claims, key=None)` to build a token directly (pass a
    different `key` for a signature the pool did not make), and
    `verified_caller.claims(sub, **overrides)` for the default claim set.
    """
    import time

    import customer_identity
    import jwt

    monkeypatch.setattr(customer_identity, "_get_jwks_client", lambda issuer: _FakePyJWKClient())
    monkeypatch.setenv("COGNITO_USER_POOL_ISSUER", TEST_USER_POOL_ISSUER)
    monkeypatch.setenv("COGNITO_USER_POOL_CLIENT_ID", TEST_USER_POOL_CLIENT_ID)

    def claims(sub: str, **overrides: Any) -> dict[str, Any]:
        merged = {
            "sub": sub,
            "iss": TEST_USER_POOL_ISSUER,
            "aud": TEST_USER_POOL_CLIENT_ID,
            "exp": int(time.time()) + 300,
            **overrides,
        }
        return {name: value for name, value in merged.items() if value is not None}

    def sign(token_claims: dict[str, Any], key=None) -> str:
        return jwt.encode(token_claims, key or _signing_key(), algorithm="RS256", headers={"kid": "test-key"})

    def _factory(tool_name: str, sub: str | None = None, *, raw: str | None = None, **claim_overrides: Any):
        ctx = lambda_context(tool_name)
        if raw is not None:
            assertion = raw
        elif sub is not None:
            assertion = sign(claims(sub, **claim_overrides))
        else:
            return ctx
        ctx.client_context.custom[customer_identity.PROPAGATED_HEADERS_KEY] = {
            customer_identity.IDENTITY_HEADER: assertion
        }
        return ctx

    _factory.sign = sign
    _factory.claims = claims
    _factory.issuer = TEST_USER_POOL_ISSUER
    _factory.client_id = TEST_USER_POOL_CLIENT_ID
    return _factory
