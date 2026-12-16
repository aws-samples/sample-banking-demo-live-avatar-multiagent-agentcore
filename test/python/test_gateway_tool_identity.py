# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every identity-bound Gateway tool acts only for the verified caller.

The tool-call arguments are produced by the model, so a `user_id` in them says
nothing trustworthy about who is asking. Each tool below takes the customer from
the Gateway-propagated, re-verified identity JWT instead
(`customer_identity.require_verified_customer`) and refuses without it.

For each tool, three cases are pinned against fakes that record every read and
write the tool makes:

1. A `user_id` argument and no identity header: refused, and nothing was read
   or written.
2. A verified caller and no `user_id` argument: the read or write is keyed on
   the verified caller.
3. A verified caller plus a `user_id` argument naming another customer: still
   keyed only on the verified caller, and the other customer appears in no
   recorded call.

No AWS calls are made: each tool's AWS clients are replaced on the module.
"""

from __future__ import annotations

import base64
import io
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

GATEWAY_TOOLS = Path(__file__).resolve().parents[2] / "gateway" / "tools"

CALLER = "alice"
OTHER = "other-customer"

# Modules pdf_generator imports from reportlab. reportlab is a Lambda bundle
# dependency, not a test dependency; generation itself is faked below, so empty
# stand-ins are enough to import the handler.
_REPORTLAB_MODULES = (
    "reportlab",
    "reportlab.lib",
    "reportlab.lib.colors",
    "reportlab.lib.enums",
    "reportlab.lib.pagesizes",
    "reportlab.lib.styles",
    "reportlab.lib.units",
    "reportlab.platypus",
)


@dataclass
class Harness:
    """A tool handler wired to recording fakes."""

    name: str
    module: Any
    event: Callable[[], dict]
    calls: list = field(default_factory=list)
    # Identities the recorded reads/writes were keyed on.
    keyed_on: Callable[[list], list] = lambda calls: []
    # Whether a handler response is the tool's refusal.
    refused: Callable[[dict], bool] = lambda resp: False


def _not_authorized_error(resp: dict) -> bool:
    return "Not authorized" in resp.get("error", "")


class _FakeTable:
    def __init__(self, calls: list) -> None:
        self.calls = calls

    def query(self, **kwargs):
        # boto3's Key(...).eq(...) & Key(...).begins_with(...): the left operand
        # of the AND carries the partition equality.
        partition = kwargs["KeyConditionExpression"]._values[0]._values[1]
        self.calls.append(("query", partition))
        return {"Items": []}

    def put_item(self, Item):  # noqa: N803 - boto3 keyword
        self.calls.append(("put_item", Item))
        return {}


def _fake_dynamodb(calls: list) -> SimpleNamespace:
    table = _FakeTable(calls)
    return SimpleNamespace(Table=lambda name: table)


def _arm_kb_search(load_tool, monkeypatch) -> Harness:
    mod = load_tool("kb_search")
    h = Harness(
        name=mod.__name__.removeprefix("_gateway_tool_"),
        module=mod,
        event=lambda: {"query": "account fees", "pipelines": ["services"]},
    )
    monkeypatch.setenv("KNOWLEDGE_BASE_ID", "kb-test")

    def retrieve(**kwargs):
        h.calls.append(("retrieve", kwargs))
        return {"retrievalResults": []}

    monkeypatch.setattr(mod, "bedrock_agent", SimpleNamespace(retrieve=retrieve))

    def keyed_on(calls):
        keys = []
        for _, kwargs in calls:
            flt = kwargs["retrievalConfiguration"]["vectorSearchConfiguration"]["filter"]
            for clause in flt.get("andAll", [flt]):
                equals = clause.get("equals", {})
                if equals.get("key") == "user_id":
                    keys.append(equals["value"])
        return keys

    h.keyed_on = keyed_on
    h.refused = lambda resp: json.loads(resp["content"][0]["text"]).get("reason") == "caller-scope-required"
    return h


def _arm_memory_reader(mod, monkeypatch, event) -> Harness:
    h = Harness(
        name=mod.__name__.removeprefix("_gateway_tool_"), module=mod, event=event, refused=_not_authorized_error
    )

    def long_term_records(memory_id, user_id, *args, **kwargs):
        h.calls.append(("long_term_records", user_id))
        return []

    def short_term_events(memory_id, user_id, *args, **kwargs):
        h.calls.append(("short_term_events", user_id))
        return []

    monkeypatch.setattr(mod.agentcore_memory, "long_term_records", long_term_records)
    monkeypatch.setattr(mod.agentcore_memory, "short_term_events", short_term_events)
    h.keyed_on = lambda calls: [actor for _, actor in calls]
    return h


def _arm_recall_memories(load_tool, monkeypatch) -> Harness:
    mod = load_tool("recall_memories")
    monkeypatch.setenv("MEMORY_ID", "mem-test")
    monkeypatch.setattr(mod, "NEPTUNE_ENDPOINT", "")
    return _arm_memory_reader(mod, monkeypatch, lambda: {"query": "statements"})


def _arm_analyze_patterns(load_tool, monkeypatch) -> Harness:
    mod = load_tool("analyze_patterns")
    monkeypatch.setattr(mod, "MEMORY_ID", "mem-test")
    return _arm_memory_reader(mod, monkeypatch, lambda: {})


def _arm_image_history(load_tool, monkeypatch) -> Harness:
    mod = load_tool("image_history")
    h = Harness(
        name=mod.__name__.removeprefix("_gateway_tool_"),
        module=mod,
        event=lambda: {"limit": 10},
        refused=_not_authorized_error,
    )
    monkeypatch.setattr(mod, "METADATA_TABLE", "metadata-test")
    monkeypatch.setattr(mod, "IMAGES_BUCKET", "")
    monkeypatch.setattr(mod, "dynamodb", _fake_dynamodb(h.calls))
    h.keyed_on = lambda calls: [partition.removeprefix("user#") for _, partition in calls]
    return h


def _arm_open_account(load_tool, monkeypatch) -> Harness:
    mod = load_tool("open_account")
    h = Harness(
        name=mod.__name__.removeprefix("_gateway_tool_"),
        module=mod,
        event=lambda: {"products": [{"name": "Everyday Checking"}], "applicant_name": "Alice Example"},
    )
    monkeypatch.setattr(mod, "METADATA_TABLE", "metadata-test")
    monkeypatch.setattr(mod, "dynamodb", _fake_dynamodb(h.calls))
    h.keyed_on = lambda calls: [k for _, item in calls for k in (item["PK"].removeprefix("user#"), item["customerId"])]

    def refused(resp):
        text = resp["content"][0]["text"]
        return text.startswith("Not authorized") and "not submitted" in text

    h.refused = refused
    return h


def _arm_image_generate(load_tool, monkeypatch) -> Harness:
    mod = load_tool("image_generate")
    h = Harness(
        name=mod.__name__.removeprefix("_gateway_tool_"),
        module=mod,
        event=lambda: {"prompt": "a vault door"},
        refused=_not_authorized_error,
    )
    monkeypatch.setattr(mod, "IMAGES_BUCKET", "images-test")
    monkeypatch.setattr(mod, "METADATA_TABLE", "metadata-test")

    def invoke_model(**kwargs):
        h.calls.append(("invoke_model", kwargs))
        body = json.dumps({"images": [base64.b64encode(b"png-bytes").decode()]}).encode()
        return {"body": io.BytesIO(body)}

    def put_object(**kwargs):
        h.calls.append(("put_object", kwargs))
        return {}

    monkeypatch.setattr(mod, "bedrock_runtime", SimpleNamespace(invoke_model=invoke_model))
    monkeypatch.setattr(
        mod,
        "s3_client",
        SimpleNamespace(put_object=put_object, generate_presigned_url=lambda *a, **k: "https://example.invalid/i"),
    )
    monkeypatch.setattr(mod, "dynamodb", _fake_dynamodb(h.calls))
    h.keyed_on = lambda calls: [
        k for name, item in calls if name == "put_item" for k in (item["PK"].removeprefix("user#"), item["user_id"])
    ]
    return h


def _arm_pdf_generator(load_tool, monkeypatch) -> Harness:
    for name in _REPORTLAB_MODULES:
        monkeypatch.setitem(sys.modules, name, MagicMock())
    # Load a fresh copy against the stand-ins and drop it afterwards, so no
    # other test inherits a handler bound to them.
    monkeypatch.delitem(sys.modules, "_gateway_tool_pdf_generator", raising=False)
    mod = load_tool("pdf_generator")
    h = Harness(
        name=mod.__name__.removeprefix("_gateway_tool_"),
        module=mod,
        event=lambda: {"topic": "Savings outlook", "report": {}},
        refused=_not_authorized_error,
    )
    monkeypatch.setattr(mod, "REPORTS_BUCKET", "reports-test")

    def generate_pdf(topic, report, user_id="", pipeline="strategy_research"):
        h.calls.append(("_generate_pdf", user_id))
        return json.dumps({"success": True})

    def generate_services_pdf(title, services_data, user_id="", pipeline="services"):
        h.calls.append(("_generate_services_pdf", user_id))
        return json.dumps({"success": True})

    monkeypatch.setattr(mod, "_generate_pdf", generate_pdf)
    monkeypatch.setattr(mod, "_generate_services_pdf", generate_services_pdf)
    h.keyed_on = lambda calls: [user_id for _, user_id in calls]
    return h


def _arm_website_generator(load_tool, monkeypatch) -> Harness:
    mod = load_tool("website_generator")
    h = Harness(
        name=mod.__name__.removeprefix("_gateway_tool_"),
        module=mod,
        event=lambda: {
            "mode": "create",
            "layout": "article",
            "title": "Savings Rates",
            "content": {"sections": [{"heading": "Rates", "body": "Current savings rates."}]},
        },
        refused=_not_authorized_error,
    )
    monkeypatch.setattr(mod, "REPORTS_BUCKET", "reports-test")
    monkeypatch.setattr(mod, "METADATA_TABLE", "")

    def put_object(**kwargs):
        h.calls.append(("put_object", {k: v for k, v in kwargs.items() if k != "Body"}))
        return {}

    def get_object(**kwargs):
        h.calls.append(("get_object", kwargs))
        raise AssertionError("create mode should not read from S3")

    monkeypatch.setattr(
        mod,
        "s3_client",
        SimpleNamespace(
            put_object=put_object,
            get_object=get_object,
            generate_presigned_url=lambda *a, **k: "https://example.invalid/w",
        ),
    )
    h.keyed_on = lambda calls: [
        kwargs["Metadata"].get("user_id")
        for name, kwargs in calls
        if name == "put_object" and kwargs["Key"].endswith("index.html")
    ]
    return h


TOOLS = {
    "kb_search": _arm_kb_search,
    "recall_memories": _arm_recall_memories,
    "analyze_patterns": _arm_analyze_patterns,
    "image_history": _arm_image_history,
    "open_account": _arm_open_account,
    "image_generate": _arm_image_generate,
    "pdf_generator": _arm_pdf_generator,
    "website_generator": _arm_website_generator,
}


@pytest.fixture(params=sorted(TOOLS))
def tool(request, load_tool, monkeypatch):
    name = request.param
    return TOOLS[name](load_tool, monkeypatch)


def test_user_id_argument_without_identity_is_refused_and_touches_nothing(tool, verified_caller):
    event = {**tool.event(), "user_id": OTHER}

    resp = tool.module.handler(event, verified_caller(tool.name))

    assert tool.refused(resp), resp
    assert tool.calls == []


def test_verified_caller_is_used_as_the_key(tool, verified_caller):
    resp = tool.module.handler(tool.event(), verified_caller(tool.name, CALLER))

    assert not tool.refused(resp), resp
    keys = tool.keyed_on(tool.calls)
    assert keys, f"{tool.name} made no keyed read or write: {tool.calls!r}"
    assert set(keys) == {CALLER}


def test_user_id_argument_is_ignored_for_a_verified_caller(tool, verified_caller):
    event = {**tool.event(), "user_id": OTHER}

    resp = tool.module.handler(event, verified_caller(tool.name, CALLER))

    assert not tool.refused(resp), resp
    keys = tool.keyed_on(tool.calls)
    assert keys and set(keys) == {CALLER}
    assert OTHER not in repr(tool.calls)
    assert OTHER not in json.dumps(resp)


def _schemas_declaring_user_id(node, path=""):
    """Yield the JSON paths of any `user_id` property or required entry."""
    if isinstance(node, dict):
        if "user_id" in (node.get("properties") or {}):
            yield f"{path}/properties/user_id"
        if "user_id" in (node.get("required") or []):
            yield f"{path}/required"
        for key, value in node.items():
            yield from _schemas_declaring_user_id(value, f"{path}/{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _schemas_declaring_user_id(value, f"{path}/{i}")


def test_no_tool_schema_declares_user_id():
    """The model must not be offered an identity argument on any tool."""
    specs = sorted(GATEWAY_TOOLS.glob("*/tool_spec.json"))
    assert specs

    offenders = [
        f"{spec.parent.name}{p}" for spec in specs for p in _schemas_declaring_user_id(json.loads(spec.read_text()))
    ]

    assert offenders == []
