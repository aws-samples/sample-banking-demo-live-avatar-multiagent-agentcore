"""The shared Gateway MCP client sends the verified customer token, or nothing.

Identity-bound Gateway tools take the customer only from the
``x-customer-identity-assertion`` header. The machine bearer authenticates the
agent; the second header names the customer. It must be present exactly when
the caller has a verified token, and absent otherwise so the tools refuse.
"""

from __future__ import annotations

import customer_identity
import pytest
from utils import gateway_tools, mcp_client

GATEWAY_URL = "https://gateway.example/mcp"


@pytest.fixture
def opened_headers(monkeypatch):
    """Build a client, open its transport, and return the headers it used."""
    recorded: list[dict] = []

    def fake_transport(*, url, headers):
        recorded.append({"url": url, "headers": headers})
        return object()

    monkeypatch.setattr(mcp_client, "streamablehttp_client", fake_transport)

    def build(**kwargs) -> dict:
        captured: dict = {}

        def client_factory(transport, **factory_kwargs):
            captured["transport"] = transport
            captured.update(factory_kwargs)
            return object()

        mcp_client.create_gateway_mcp_client(GATEWAY_URL, "machine-token", client_factory=client_factory, **kwargs)
        captured["transport"]()
        assert recorded[-1]["url"] == GATEWAY_URL
        return recorded[-1]["headers"]

    return build


def test_verified_token_is_sent_next_to_the_bearer(opened_headers):
    headers = opened_headers(customer_jwt="customer.jwt.value")

    assert headers["Authorization"] == "Bearer machine-token"
    assert headers["x-customer-identity-assertion"] == "customer.jwt.value"


def test_bearer_prefix_on_the_customer_token_is_stripped(opened_headers):
    headers = opened_headers(customer_jwt="Bearer customer.jwt.value")

    assert headers["x-customer-identity-assertion"] == "customer.jwt.value"


@pytest.mark.parametrize("customer_jwt", ["", "   "])
def test_no_identity_header_without_a_token(opened_headers, customer_jwt):
    headers = opened_headers(customer_jwt=customer_jwt)

    assert headers == {"Authorization": "Bearer machine-token"}


def test_default_sends_no_identity_header(opened_headers):
    assert "x-customer-identity-assertion" not in opened_headers()


def test_header_name_matches_the_tool_layer():
    assert gateway_tools.CUSTOMER_IDENTITY_HEADER == customer_identity.IDENTITY_HEADER
