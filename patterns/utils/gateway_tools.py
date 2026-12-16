"""Gateway tool naming, shared by every transport that scopes a tool call.

Deliberately free of Strands and LiveKit imports. Both transports need the same
answer to "is this tool user-scoped, and what is it called": the AgentCore path
through Strands hooks (`tool_guard`, `pipeline_scope`) and the LiveKit worker
through its own MCP layer (`patterns/livekit-agent`). The LiveKit image does not
install Strands, so importing the hook module there fails at startup — but
duplicating the set would be worse than a dependency, because a drift between the
two copies would silently disable scoping on one path and nothing would say so.
"""

# Separator the AgentCore Gateway puts between a target name and its tool name.
GATEWAY_NAME_SEPARATOR = "___"

# Request header that carries the end customer's verified Cognito JWT to the
# Gateway. Must equal ``customer_identity.IDENTITY_HEADER`` in the tool layer
# (gateway/layers/identity/python/customer_identity.py) and the header the CDK
# stack allowlists on each identity-bound Gateway target.
CUSTOMER_IDENTITY_HEADER = "x-customer-identity-assertion"


def gateway_request_headers(access_token: str, customer_jwt: str = "") -> dict[str, str]:
    """Build the HTTP headers for a Gateway MCP connection.

    ``Authorization`` authenticates the agent's machine client to the Gateway.
    It says nothing about which customer the call is for. The second header,
    ``x-customer-identity-assertion``, carries the end customer's verified
    Cognito user-pool JWT; the Gateway propagates it to identity-bound tools,
    which re-verify it and take the customer from its ``sub``
    (gateway/layers/identity/python/customer_identity.py). A tool argument
    cannot stand in for it: the model writes tool arguments, so anything a
    prompt can steer would decide whose data a tool reads.

    Callers must pass only a token they verified themselves or that their
    runtime's JWT authorizer verified. With no such token, pass ``""``: the
    header is then omitted and identity-bound tools refuse the call instead of
    guessing a customer.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    token = (customer_jwt or "").strip()
    if token.startswith("Bearer "):
        token = token[len("Bearer ") :].strip()
    if token:
        headers[CUSTOMER_IDENTITY_HEADER] = token
    return headers


def bare_tool_name(registered_name: str) -> str:
    """Reduce a registered tool name to the tool itself.

    A gateway tool reaches the agent as ``<prefix>_<target>___<tool>``, e.g.
    ``gateway_pdf-generator___pdf_generator`` — the target segment uses hyphens
    and the client prefix is prepended. Matching on the full string therefore
    never succeeded, and the hooks in this package returned early for every call:
    nothing was ever injected or filtered. Probed against the live gateway, all 17
    registered names differed from the values the scoped set used to list, so the
    overlap was zero.

    Comparing only the trailing segment is stable against both the prefix and the
    target's own naming.
    """
    return registered_name.rsplit(GATEWAY_NAME_SEPARATOR, 1)[-1]


# Gateway tools that require the verified user_id, by bare tool name.
USER_SCOPED_TOOLS: frozenset[str] = frozenset(
    {
        "kb_search",
        "pdf_generator",
        "recall_memories",
        "analyze_patterns",
        "retrieve_user_profile",
        "image_generate",
        "image_history",
        "open_account",
    }
)
