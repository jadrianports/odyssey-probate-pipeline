"""Schema-shape gate for the committed n8n workflow JSON (OPS-09, D-31).

Two independent contracts pin this file down, neither of which n8n itself
enforces at import time:

1. n8n's own importer requirements (Pattern 7 / Pitfall 5 in
   06-RESEARCH.md) -- the top-level keys the UI's "Import from File" and
   `n8n import:workflow` both expect, a `connections` object keyed by node
   `name` (not `id`), and a Webhook trigger wired to a real downstream node.
2. This project's actual payload contract -- `build_webhook_payload()` in
   `src/realtime/publisher.py` is the only source of truth for what field
   names the workflow may reference, and `xadd_webhook_event` stringifies
   every value before it reaches the Stream, so no expression may dereference
   a sub-key of `counts` or `reported_vs_collected` (they arrive as flat
   strings, not nested objects).

Infra-free static gate, no `requires_postgres` / `requires_redis` marker --
mirrors `tests/test_no_silent_except.py`'s module-level-constants, plain-assert
style.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

WORKFLOW_PATH = Path(__file__).parent.parent / "n8n" / "odyssey-completion-webhook.json"
PUBLISHER_SRC_PATH = Path(__file__).parent.parent / "src" / "realtime" / "publisher.py"

# The producer's real field set (`build_webhook_payload`'s returned dict).
# Kept as a literal here, but cross-checked against the producer's own
# source text below -- a rename on either side breaks this test rather than
# silently breaking the demo.
PRODUCER_FIELDS = {"job_id", "status", "counts", "reported_vs_collected", "engine", "duration"}

# Matches an n8n expression's field reference off the incoming webhook body,
# e.g. "={{$json.body.job_id}}" -> "job_id", "={{$json.body.counts}}" -> "counts".
_BODY_FIELD_REF = re.compile(r"\$json\.body\.(\w+)")

# Matches a sub-key dereference beneath a specific top-level field, e.g.
# "$json.body.counts.done" -- the exact producer-shape mistake 06-RESEARCH.md's
# Pattern 7 sketch makes and this plan must not repeat.
_NESTED_DEREF = re.compile(r"\$json\.body\.(counts|reported_vs_collected)\.\w+")


def _load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def test_workflow_file_parses_and_has_n8n_required_top_level_keys():
    workflow = _load_workflow()
    for key in ("name", "nodes", "connections", "id", "meta", "versionId", "settings"):
        assert key in workflow, f"missing n8n-required top-level key: {key}"


def test_workflow_imports_deactivated():
    workflow = _load_workflow()
    assert workflow["active"] is False


def test_workflow_has_exactly_one_post_webhook_trigger_with_a_path():
    workflow = _load_workflow()
    webhook_nodes = [n for n in workflow["nodes"] if n["type"] == "n8n-nodes-base.webhook"]
    assert len(webhook_nodes) == 1, "expected exactly one n8n-nodes-base.webhook node"
    webhook = webhook_nodes[0]
    assert webhook["parameters"]["httpMethod"] == "POST"
    assert webhook["parameters"]["path"], "webhook node's parameters.path must be non-empty"


def test_connections_keys_and_targets_are_all_real_node_names():
    """Pitfall 5's silent-disconnection guard: `connections` is keyed by node
    `name`, not `id`. A key or a downstream `node` reference that doesn't
    match any node's `name` imports cleanly but shows an orphaned trigger."""
    workflow = _load_workflow()
    node_names = {n["name"] for n in workflow["nodes"]}
    assert node_names, "workflow has no nodes"

    connections = workflow["connections"]
    assert connections, "workflow has no connections -- trigger would be orphaned"

    for source_name, outputs in connections.items():
        assert source_name in node_names, f"connections key {source_name!r} is not a node name"
        for group in outputs.get("main", []):
            for target in group:
                assert (
                    target["node"] in node_names
                ), f"connections target {target['node']!r} is not a node name"


def _referenced_body_fields(workflow: dict) -> set[str]:
    """Every `$json.body.<field>` reference across all node parameters."""
    raw = json.dumps(workflow)
    return set(_BODY_FIELD_REF.findall(raw))


def test_every_referenced_field_is_a_real_producer_field():
    """The workflow may only reference field names `build_webhook_payload`
    actually returns. Cross-checked against the producer's own source text
    (not just this test's hardcoded PRODUCER_FIELDS mirror) so a producer
    rename on either side breaks this test rather than silently breaking the
    demo."""
    workflow = _load_workflow()
    referenced = _referenced_body_fields(workflow)
    assert referenced, "workflow references no $json.body.* fields"
    assert referenced <= PRODUCER_FIELDS, (
        f"workflow references field(s) not in the producer's payload: "
        f"{referenced - PRODUCER_FIELDS}"
    )

    publisher_source = PUBLISHER_SRC_PATH.read_text(encoding="utf-8")
    for field in PRODUCER_FIELDS:
        assert f'"{field}"' in publisher_source, (
            f"PRODUCER_FIELDS contains {field!r}, which no longer appears in "
            f"{PUBLISHER_SRC_PATH} -- the producer's payload shape changed; "
            f"update PRODUCER_FIELDS to match build_webhook_payload()"
        )


def test_no_expression_dereferences_a_subkey_of_a_stringified_field():
    """`xadd_webhook_event` stringifies every payload value before it reaches
    the Stream (`{k: str(v) for k, v in payload.items()}`), and
    `consume_webhooks` posts the Stream entry verbatim -- so `counts` and
    `reported_vs_collected` arrive as flat strings, never navigable objects.
    An expression like `$json.body.counts.done` evaluates to undefined
    against this producer and would be a silently wrong demo."""
    workflow = _load_workflow()
    raw = json.dumps(workflow)
    offenders = _NESTED_DEREF.findall(raw)
    assert offenders == [], f"found sub-key dereference(s) beneath a stringified field: {offenders}"


def test_workflow_has_a_schedule_trigger():
    """SCHD-01: exactly one Schedule Trigger node drives the scheduled
    POST /jobs branch, mirroring the single-Webhook-trigger assertion
    above."""
    workflow = _load_workflow()
    schedule_nodes = [n for n in workflow["nodes"] if n["type"] == "n8n-nodes-base.scheduleTrigger"]
    assert len(schedule_nodes) == 1, "expected exactly one n8n-nodes-base.scheduleTrigger node"


def test_webhook_node_captures_raw_body():
    """WBHK-04/D-20: the Webhook node must capture the exact signed bytes as
    a binary property (`options.rawBody: true`), not a re-serialized JSON
    body -- a parse-then-restringify round trip is not guaranteed
    byte-identical to what this project's consumer signed."""
    workflow = _load_workflow()
    webhook_nodes = [n for n in workflow["nodes"] if n["type"] == "n8n-nodes-base.webhook"]
    assert len(webhook_nodes) == 1, "expected exactly one n8n-nodes-base.webhook node"
    assert webhook_nodes[0]["parameters"]["options"]["rawBody"] is True


def test_verify_code_node_sits_between_webhook_and_set():
    """WBHK-04/D-17: a `n8n-nodes-base.code` node named "Verify Signature"
    must sit strictly between the Webhook trigger and the existing "Surface
    Run Summary" Set node -- Webhook -> Verify Signature -> Surface Run
    Summary -- so no unverified payload ever reaches the Set node's
    `$json.body.*` expressions."""
    workflow = _load_workflow()
    nodes_by_name = {n["name"]: n for n in workflow["nodes"]}
    assert "Verify Signature" in nodes_by_name, "expected a node named 'Verify Signature'"
    assert nodes_by_name["Verify Signature"]["type"] == "n8n-nodes-base.code"

    connections = workflow["connections"]

    def _targets(source_name: str) -> list[str]:
        return [
            target["node"]
            for group in connections.get(source_name, {}).get("main", [])
            for target in group
        ]

    assert _targets("Webhook") == ["Verify Signature"], "Webhook must connect only to Verify Signature"
    assert _targets("Verify Signature") == [
        "Surface Run Summary"
    ], "Verify Signature must connect only to Surface Run Summary"
