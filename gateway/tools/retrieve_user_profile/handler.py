# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Return the *calling customer's own* profile — never one named by the model.

The tool-call arguments in ``event`` are produced by the model, so they cannot
say who the caller is. The customer is identified instead by
``customer_identity.require_verified_customer``, which re-verifies the
customer's Cognito user-pool JWT that the Gateway propagates in the
``x-customer-identity-assertion`` header and returns its ``sub``. See the
``customer_identity`` layer module for the mechanism.

Fail closed. With no verifiable assertion the tool returns an authorization
error and reads nothing — an unauthenticated profile read is never the safer
default.
"""

import json
import logging
import os
from decimal import Decimal

import boto3
import customer_identity
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

dynamodb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-1"))
CUSTOMERS_TABLE = os.environ.get("CUSTOMERS_TABLE", os.environ.get("DYNAMODB_TABLE_NAME", ""))
METADATA_TABLE = os.environ.get("METADATA_TABLE", "")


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
            try:
                customer_id = customer_identity.require_verified_customer(event, context)
            except customer_identity.AuthorizationError as e:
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
