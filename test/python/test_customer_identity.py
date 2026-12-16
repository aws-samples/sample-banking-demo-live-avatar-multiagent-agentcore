# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""customer_identity accepts only a verified user-pool JWT as the caller.

Every identity-bound gateway tool asks this layer module who the caller is. The
answer must come from the Gateway-propagated assertion header, verified against
the user pool, and every way that can fail must raise AuthorizationError so the
tool refuses before touching data.
"""

import json
import time

import customer_identity
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

TOOL = "retrieve_user_profile"
ALICE = "alice-cognito-sub"
BOB = "bob-cognito-sub"


def _with_header(lambda_context, value):
    """A context whose propagated headers are exactly `value` (any encoding)."""
    ctx = lambda_context(TOOL)
    ctx.client_context.custom[customer_identity.PROPAGATED_HEADERS_KEY] = value
    return ctx


class TestAccepted:
    def test_a_valid_assertion_returns_its_sub(self, verified_caller):
        assert customer_identity.verified_customer_id(verified_caller(TOOL, ALICE)) == ALICE

    def test_a_bearer_prefix_is_accepted(self, verified_caller):
        token = verified_caller.sign(verified_caller.claims(ALICE))

        ctx = verified_caller(TOOL, raw=f"Bearer {token}")

        assert customer_identity.verified_customer_id(ctx) == ALICE

    def test_json_string_header_encoding_is_accepted(self, verified_caller, lambda_context):
        token = verified_caller.sign(verified_caller.claims(ALICE))
        ctx = _with_header(lambda_context, json.dumps({customer_identity.IDENTITY_HEADER: token}))

        assert customer_identity.verified_customer_id(ctx) == ALICE

    def test_the_header_name_is_case_insensitive(self, verified_caller, lambda_context):
        token = verified_caller.sign(verified_caller.claims(ALICE))
        ctx = _with_header(lambda_context, {"X-Customer-Identity-Assertion": token})

        assert customer_identity.verified_customer_id(ctx) == ALICE

    def test_an_access_token_matching_on_client_id_is_accepted(self, verified_caller):
        ctx = verified_caller(TOOL, ALICE, aud=None, client_id=verified_caller.client_id)

        assert customer_identity.verified_customer_id(ctx) == ALICE


class TestRefused:
    def test_no_header_is_refused(self, verified_caller):
        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(verified_caller(TOOL))

    def test_a_signature_the_pool_did_not_make_is_refused(self, verified_caller):
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged = verified_caller.sign(verified_caller.claims(BOB), key=other_key)

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(verified_caller(TOOL, raw=forged))

    def test_an_expired_assertion_is_refused(self, verified_caller):
        ctx = verified_caller(TOOL, ALICE, exp=int(time.time()) - 60)

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(ctx)

    def test_an_assertion_without_exp_is_refused(self, verified_caller):
        ctx = verified_caller(TOOL, ALICE, exp=None)

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(ctx)

    def test_a_different_issuer_is_refused(self, verified_caller):
        ctx = verified_caller(TOOL, ALICE, iss="https://cognito-idp.us-east-1.amazonaws.com/us-east-1_otherpool")

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(ctx)

    def test_a_different_client_is_refused(self, verified_caller):
        ctx = verified_caller(TOOL, ALICE, aud="other-client", client_id="other-client")

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(ctx)

    def test_an_assertion_without_sub_is_refused(self, verified_caller):
        claims = verified_caller.claims(ALICE)
        del claims["sub"]
        token = verified_caller.sign(claims)

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(verified_caller(TOOL, raw=token))

    def test_no_user_pool_configured_is_refused(self, verified_caller, monkeypatch):
        ctx = verified_caller(TOOL, ALICE)
        monkeypatch.delenv("COGNITO_USER_POOL_ISSUER", raising=False)
        monkeypatch.delenv("COGNITO_USER_POOL_ID", raising=False)

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(ctx)

    def test_unparseable_json_string_headers_are_refused(self, verified_caller, lambda_context):
        ctx = _with_header(lambda_context, "{not json")

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(ctx)

    @pytest.mark.parametrize("client_id", ["", "   "])
    def test_an_empty_client_id_setting_is_refused(self, verified_caller, monkeypatch, client_id):
        ctx = verified_caller(TOOL, ALICE)
        monkeypatch.setenv("COGNITO_USER_POOL_CLIENT_ID", client_id)

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(ctx)

    @pytest.mark.parametrize("value", [123, ["a.b.c"], {"token": "a.b.c"}])
    def test_a_non_string_header_value_is_refused(self, verified_caller, lambda_context, value):
        ctx = _with_header(lambda_context, {customer_identity.IDENTITY_HEADER: value})

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.verified_customer_id(ctx)


class TestRequireVerifiedCustomer:
    def test_a_user_id_argument_is_removed_and_the_verified_sub_wins(self, verified_caller):
        event = {"user_id": BOB, "query": "balance"}

        customer_id = customer_identity.require_verified_customer(event, verified_caller(TOOL, ALICE))

        assert customer_id == ALICE
        assert event == {"query": "balance"}

    def test_a_user_id_argument_does_not_stand_in_for_a_missing_identity(self, verified_caller):
        event = {"user_id": BOB}

        with pytest.raises(customer_identity.AuthorizationError):
            customer_identity.require_verified_customer(event, verified_caller(TOOL))
        assert "user_id" not in event
