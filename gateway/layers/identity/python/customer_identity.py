# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Verified customer identity for gateway tool Lambdas.

A Gateway tool call carries two kinds of input, and only one of them can be
trusted to say who the caller is:

* ``event`` — the tool-call arguments the MODEL produced. Everything in here is
  model-controlled: a signed-in customer only has to talk the agent into
  passing somebody else's identifier. A tool that keys a read or a write on
  ``event["user_id"]`` lets any signed-in customer act as any other customer.
* ``context.client_context.custom`` — metadata the Gateway itself sets on the
  Lambda invocation. The model cannot write there. Request headers that the
  target allowlists arrive in it under ``bedrockAgentCorePropagatedHeaders``.

So the customer is identified from the ``x-customer-identity-assertion``
propagated header, which carries the customer's already-verified Cognito
user-pool JWT. It is re-verified here against the user pool's JWKS before its
``sub`` is used. That is the same contract ``patterns/utils/identity_context.py``
defines for the account-opening -> fraud-research A2A hop: the identity on the
wire is only ever a verified token, so a model-generated value has nothing to
override.

Fail closed. Every failure — no header, a bad signature, an expired token, the
wrong issuer or client, no ``sub``, no user pool configured — raises
``AuthorizationError``, and callers return a tool error before any read or
write. The token itself is never logged.

Shipped as a Lambda layer so every identity-bound tool verifies identically; a
per-tool copy could drift. The layer ships only this module: a tool that
imports it must list ``PyJWT[crypto]`` in its own ``requirements.txt``.
"""

import json
import logging
import os

import jwt

logger = logging.getLogger(__name__)

# Key the Gateway uses for allowlisted request headers it forwards to a Lambda
# target, and the header the customer assertion travels in.
PROPAGATED_HEADERS_KEY = "bedrockAgentCorePropagatedHeaders"
IDENTITY_HEADER = "x-customer-identity-assertion"

# Cached per-issuer JWKS clients. PyJWKClient caches the key set itself; caching
# the client keeps it warm across invocations in a container.
_jwks_clients: dict[str, "jwt.PyJWKClient"] = {}


class AuthorizationError(Exception):
    """No verified caller identity — return an error and touch no data."""


def propagated_headers(context) -> dict[str, str]:
    """Read the Gateway-propagated request headers off the Lambda context.

    The Gateway encodes them as a nested object (``JSON_NESTED``, the default)
    or as a serialized JSON string (``JSON_STRING``); accept either. Header
    names are lower-cased because HTTP header names are case-insensitive.
    """
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    raw = custom.get(PROPAGATED_HEADERS_KEY) or {}

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Could not parse %s as JSON", PROPAGATED_HEADERS_KEY)
            return {}

    if not isinstance(raw, dict):
        return {}

    return {str(name).lower(): value for name, value in raw.items()}


def _user_pool_issuer() -> str:
    """Resolve the Cognito user-pool issuer URL from the environment."""
    issuer = os.environ.get("COGNITO_USER_POOL_ISSUER")
    if issuer:
        return issuer.rstrip("/")

    user_pool_id = os.environ.get("COGNITO_USER_POOL_ID")
    if user_pool_id:
        region = os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1"))
        return f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"

    raise AuthorizationError(
        "Cannot verify the caller: no user pool configured "
        "(set COGNITO_USER_POOL_ISSUER or COGNITO_USER_POOL_ID on this function)"
    )


def _get_jwks_client(issuer: str) -> "jwt.PyJWKClient":
    """Get or create the JWKS client for `issuer` (seam the tests replace)."""
    if issuer not in _jwks_clients:
        _jwks_clients[issuer] = jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json")
    return _jwks_clients[issuer]


def verified_customer_id(context) -> str:
    """Return the Cognito `sub` of the caller, from a verified JWT only.

    Mirrors `auth.verify_user_pool_jwt`, the callee-side verifier the
    fraud-research agent uses: RS256 signature against the pool's JWKS, issuer,
    expiry, and — when configured — the user-pool client the token was issued
    to. Cognito id tokens carry `aud` and access tokens carry `client_id`, so a
    match on either is accepted. A `COGNITO_USER_POOL_CLIENT_ID` that is set but
    empty is treated as missing config and refused, like an unset issuer.

    Raises:
        AuthorizationError: If no assertion was forwarded, or it does not
            verify. The caller turns this into a tool error with no data.
    """
    assertion = propagated_headers(context).get(IDENTITY_HEADER, "")
    if not isinstance(assertion, str):
        raise AuthorizationError(f"Caller identity header {IDENTITY_HEADER} is not a string")
    if assertion.startswith("Bearer "):
        assertion = assertion[len("Bearer ") :]
    assertion = assertion.strip()

    if not assertion:
        raise AuthorizationError(
            "No verified caller identity on this request. This tool only ever acts for the "
            f"signed-in customer, so it requires the {IDENTITY_HEADER} header carrying "
            "their verified Cognito user-pool JWT."
        )

    issuer = _user_pool_issuer()
    audience = os.environ.get("COGNITO_USER_POOL_CLIENT_ID")
    if audience is not None and not audience.strip():
        raise AuthorizationError(
            "Cannot verify the caller: COGNITO_USER_POOL_CLIENT_ID is set but empty on this function"
        )

    try:
        signing_key = _get_jwks_client(issuer).get_signing_key_from_jwt(assertion)
        claims = jwt.decode(
            jwt=assertion,
            key=signing_key.key,
            algorithms=["RS256"],
            issuer=issuer,
            # Audience is checked below so both `aud` and `client_id` work.
            options={"verify_aud": False, "require": ["exp"]},
        )
    except (jwt.PyJWKClientError, jwt.InvalidTokenError) as exc:
        raise AuthorizationError(f"Caller identity JWT failed verification: {exc}") from exc

    if audience is not None:
        token_aud = claims.get("aud")
        audiences = token_aud if isinstance(token_aud, list) else [token_aud]
        if audience not in audiences and audience != claims.get("client_id"):
            raise AuthorizationError("Caller identity JWT was issued to a different user-pool client")

    customer_id = claims.get("sub")
    if not customer_id:
        raise AuthorizationError("Verified caller identity JWT has no 'sub' claim")

    logger.info("Verified caller identity: %s", customer_id)
    return customer_id


def require_verified_customer(event, context) -> str:
    """Return the verified caller's `sub`, discarding any `user_id` argument.

    A `user_id` in the tool-call arguments is removed from `event` so no later
    code in the handler can read it by mistake. It is logged at INFO rather than
    WARNING because the runtime's UserScopeHook adds one to every hooked call;
    its presence is normal, it is just never used.

    Raises:
        AuthorizationError: See `verified_customer_id`.
    """
    if isinstance(event, dict) and "user_id" in event:
        event.pop("user_id")
        logger.info("Ignoring user_id in tool arguments; identity comes from the verified session")

    return verified_customer_id(context)
