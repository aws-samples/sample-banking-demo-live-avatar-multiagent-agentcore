# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Return the *calling customer's own* profile — never one named by the model.

A Gateway tool call carries two kinds of input, and only one of them can be
trusted to say who the caller is:

* ``event`` — the tool-call arguments the MODEL produced. Everything in here is
  model-controlled: a signed-in customer only has to talk the agent into
  passing somebody else's identifier. This handler used to read
  ``event["user_id"]`` and query DynamoDB with it, which let any signed-in
  customer read any other customer's profile.
* ``context.client_context.custom`` — metadata the Gateway itself sets on the
  Lambda invocation. The model cannot write there. Request headers that the
  target allowlists arrive in it under ``bedrockAgentCorePropagatedHeaders``.

So the caller identity is taken from a forwarded, already-verified Cognito
user-pool JWT carried in a propagated request header, and re-verified here
against the user pool's JWKS before its ``sub`` is used as the lookup key. That
is the same contract ``patterns/utils/identity_context.py`` defines for the
account-opening -> fraud-research hop: the identity on the wire is only ever a
verified token, so a model-generated value has nothing to override.

Fail closed. With no verifiable assertion the tool returns an authorization
error and reads nothing — an unauthenticated profile read is never the safer
default.
"""

import json
import logging
import os
from decimal import Decimal

import boto3
import jwt
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

dynamodb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-1"))
CUSTOMERS_TABLE = os.environ.get("CUSTOMERS_TABLE", os.environ.get("DYNAMODB_TABLE_NAME", ""))
METADATA_TABLE = os.environ.get("METADATA_TABLE", "")

# Key the Gateway uses for allowlisted request headers it forwards to a Lambda
# target, and the header this tool reads the customer assertion from. The header
# carries the same value `identity_context` carries on the A2A hop: the
# requesting customer's already-verified Cognito user-pool JWT.
PROPAGATED_HEADERS_KEY = "bedrockAgentCorePropagatedHeaders"
IDENTITY_HEADER = "x-customer-identity-assertion"

# Cached per-issuer JWKS clients. PyJWKClient caches the key set itself; caching
# the client keeps it warm across invocations in a container.
_jwks_clients: dict[str, "jwt.PyJWKClient"] = {}


class AuthorizationError(Exception):
    """No verified caller identity — return an error and read no data."""


def _propagated_headers(context) -> dict[str, str]:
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


def _verified_customer_id(context) -> str:
    """Return the Cognito `sub` of the caller, from a verified JWT only.

    Mirrors `auth.verify_user_pool_jwt`, the callee-side verifier the
    fraud-research agent uses: RS256 signature against the pool's JWKS, issuer,
    expiry, and — when configured — the user-pool client the token was issued
    to. Cognito id tokens carry `aud` and access tokens carry `client_id`, so a
    match on either is accepted.

    Raises:
        AuthorizationError: If no assertion was forwarded, or it does not
            verify. The caller turns this into a tool error with no data.
    """
    assertion = _propagated_headers(context).get(IDENTITY_HEADER, "")
    if assertion.startswith("Bearer "):
        assertion = assertion[len("Bearer ") :]
    assertion = assertion.strip()

    if not assertion:
        raise AuthorizationError(
            "No verified caller identity on this request. This tool only ever returns the "
            f"signed-in customer's own profile, so it requires the {IDENTITY_HEADER} header "
            "carrying their verified Cognito user-pool JWT."
        )

    issuer = _user_pool_issuer()
    audience = os.environ.get("COGNITO_USER_POOL_CLIENT_ID")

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

    if audience:
        token_aud = claims.get("aud")
        audiences = token_aud if isinstance(token_aud, list) else [token_aud]
        if audience not in audiences and audience != claims.get("client_id"):
            raise AuthorizationError("Caller identity JWT was issued to a different user-pool client")

    customer_id = claims.get("sub")
    if not customer_id:
        raise AuthorizationError("Verified caller identity JWT has no 'sub' claim")

    logger.info("Verified caller identity: %s", customer_id)
    return customer_id


def _recent_accounts(customer_id: str, limit: int = 10) -> list[dict]:
    """Applications this caller has opened, newest first.

    Without this nothing could read back an account the Client Advisor had just
    created: open_account writes the record, and no tool returned it. The
    Relationship Manager would ask the knowledge base — which holds reports, not
    accounts — and truthfully say it had never heard of it.

    Read from the metadata table rather than the customers table, because that is
    where an application is written. The customers table holds seeded demo
    profiles keyed by customerId and does not contain the signed-in Cognito
    subject, which is why a profile lookup alone reports nothing for a real user.
    """
    if not METADATA_TABLE:
        return []
    try:
        response = dynamodb.Table(METADATA_TABLE).query(
            KeyConditionExpression="PK = :pk AND begins_with(SK, :sk)",
            ExpressionAttributeValues={":pk": f"user#{customer_id}", ":sk": "application#"},
            ScanIndexForward=False,  # SK carries an ISO timestamp
            Limit=limit,
        )
    except ClientError as e:
        logger.warning("Could not read accounts for %s: %s", customer_id, e)
        return []

    return [
        {
            "applicationId": item.get("applicationId", ""),
            "products": [p.get("name", "") for p in item.get("products", []) or []],
            "status": item.get("status", ""),
            "openedAt": item.get("timestamp", ""),
            "applicantName": item.get("applicantName", ""),
        }
        for item in response.get("Items", [])
    ]


class DecimalEncoder(json.JSONEncoder):
    """Handle Decimal types from DynamoDB."""

    def default(self, obj):
        if isinstance(obj, Decimal):
            if obj % 1 == 0:
                return int(obj)
            return float(obj)
        return super().default(obj)


def _retrieve_profile(customer_id: str) -> str:
    """Look up the profile of `customer_id` — only ever the verified caller.

    `customer_id` is the `sub` of a verified Cognito JWT, so the DynamoDB key is
    never a value the model chose. There is deliberately no lookup by any other
    key (the old phone_number fallback let a model-supplied digit string select a
    record, which is the same authorization bypass by a second route).
    """
    table = dynamodb.Table(CUSTOMERS_TABLE)

    try:
        response = table.get_item(Key={"customerId": customer_id})

        if "Item" in response:
            profile = response["Item"]
            return json.dumps(
                {
                    "found": True,
                    "user_id": customer_id,
                    "profile": profile,
                    "accounts": _recent_accounts(customer_id),
                },
                cls=DecimalEncoder,
            )

        accounts = _recent_accounts(customer_id)
        return json.dumps(
            {
                "found": False,
                "user_id": customer_id,
                # A caller with no seeded profile may still have opened accounts
                # in this session — the normal case for a real signed-in user —
                # so report those rather than only that no profile exists.
                "accounts": accounts,
                "message": (
                    f"No stored profile for user: {customer_id}. {len(accounts)} account application(s) on record."
                ),
            },
            cls=DecimalEncoder,
        )

    except ClientError as e:
        error_code = e.response["Error"]["Code"]
        if error_code == "ResourceNotFoundException":
            return json.dumps(
                {
                    "found": False,
                    "user_id": customer_id,
                    "error": f"Table '{CUSTOMERS_TABLE}' not found",
                }
            )
        raise


def handler(event, context):
    """
    User profile retrieval tool Lambda handler.

    Returns the profile of the *verified caller* — the identity comes from the
    propagated, cryptographically verified customer JWT, never from `event`.
    Any identifier the model puts in the tool-call arguments is ignored.
    """
    logger.info(f"Received event: {json.dumps(event)}")

    try:
        delimiter = "___"
        original_tool_name = context.client_context.custom["bedrockAgentCoreToolName"]
        tool_name = original_tool_name[original_tool_name.index(delimiter) + len(delimiter) :]

        logger.info(f"Processing tool: {tool_name}")

        if tool_name == "retrieve_user_profile":
            # Logged, not honoured: a user_id in the arguments means the model
            # tried to pick the subject of the lookup. The tool has no such
            # parameter in its schema and the value is discarded here.
            if isinstance(event, dict) and event.get("user_id"):
                logger.warning(
                    "Ignoring model-supplied user_id in tool arguments; identity comes from the caller's JWT"
                )

            try:
                customer_id = _verified_customer_id(context)
            except AuthorizationError as e:
                logger.warning("Refusing profile read: %s", e)
                return {"error": f"Not authorized: {e}"}

            if not CUSTOMERS_TABLE:
                return {"error": "CUSTOMERS_TABLE (or DYNAMODB_TABLE_NAME) environment variable not configured"}

            result = _retrieve_profile(customer_id)
            return {"content": [{"type": "text", "text": result}]}
        else:
            return {"error": f"This Lambda only supports 'retrieve_user_profile', received: {tool_name}"}

    except Exception as e:
        logger.error(f"Error processing request: {str(e)}", exc_info=True)
        return {"error": f"Internal server error: {str(e)}"}
