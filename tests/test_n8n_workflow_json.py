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

# The producer's real field set -- the union of `build_webhook_payload`'s
# completion-event dict and `build_drift_alert_payload`'s drift-event dict
# (both in src/realtime/publisher.py, D-12/11-10). Kept as a literal here,
# but cross-checked against the producer's own source text below -- a
# rename on either side breaks this test rather than silently breaking the
# demo.
PRODUCER_FIELDS = {
    # build_webhook_payload (completion event -- carries no `event` field)
    "job_id",
    "status",
    "counts",
    "reported_vs_collected",
    "engine",
    "duration",
    # build_drift_alert_payload (drift event, D-09/D-10/D-12)
    "event",
    "run_at",
    "exit_code",
    "failed_checks",
    "absent_fields",
    "affected_count",
    "pinned_count",
    "affected_case_ids",
}

# Matches an n8n expression's field reference off the incoming webhook body,
# e.g. "={{$json.body.job_id}}" -> "job_id", "={{$json.body.counts}}" -> "counts".
_BODY_FIELD_REF = re.compile(r"\$json\.body\.(\w+)")

# Matches a sub-key dereference beneath a specific top-level field, e.g.
# "$json.body.counts.done" -- the exact producer-shape mistake 06-RESEARCH.md's
# Pattern 7 sketch makes and this plan must not repeat.
_NESTED_DEREF = re.compile(r"\$json\.body\.(counts|reported_vs_collected)\.\w+")

# Matches a sub-key dereference or an array-index dereference beneath one of
# the three drift-payload fields that arrive as JSON ARRAY STRINGS, not
# arrays (D-12/11-10) -- e.g. "$json.body.affected_case_ids.length" or
# "$json.body.absent_fields[0]" both resolve to undefined against this
# producer, the same class of mistake _NESTED_DEREF guards against above.
_DRIFT_LIST_DEREF = re.compile(
    r"\$json\.body\.(affected_case_ids|absent_fields|failed_checks)(?:\.\w+|\[\d+\])"
)


def _load_workflow() -> dict:
    return json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _targets(connections: dict, source_name: str) -> list[str]:
    """Every node name a given node's `main` output(s) connect to, flattened
    across all output indices -- shared by the ordering and gate-routing
    tests below so both walk the same connections graph the same way."""
    return [
        target["node"]
        for group in connections.get(source_name, {}).get("main", [])
        for target in group
    ]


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
    """WBHK-04/D-17, extended by D-12 (11-10): a `n8n-nodes-base.code` node
    named "Verify Signature" must sit strictly between the Webhook trigger
    and the "Check Event Type" discriminator gate -- Webhook -> Verify
    Signature -> Check Event Type -- so no unverified payload ever reaches
    a routing decision, let alone the Set node(s) downstream of it. The gate
    sits strictly AFTER verification, never before it: event-type routing is
    a display concern, not a trust boundary, so it can never be reached
    without first passing signature verification (T-11-31)."""
    workflow = _load_workflow()
    nodes_by_name = {n["name"]: n for n in workflow["nodes"]}
    assert "Verify Signature" in nodes_by_name, "expected a node named 'Verify Signature'"
    assert nodes_by_name["Verify Signature"]["type"] == "n8n-nodes-base.code"

    connections = workflow["connections"]

    assert _targets(connections, "Webhook") == [
        "Verify Signature"
    ], "Webhook must connect only to Verify Signature"
    assert _targets(connections, "Verify Signature") == [
        "Check Event Type"
    ], "Verify Signature must connect only to Check Event Type"


def test_event_type_gate_routes_both_branches():
    """D-12 (11-10): the "Check Event Type" gate must exist downstream of
    "Verify Signature", target exactly "Surface Drift Alert" and "Surface
    Run Summary" (one branch each), and both surface nodes must be
    reachable from "Webhook" only through "Verify Signature" then "Check
    Event Type" -- walking the connections graph rather than pattern-
    matching node names, so a future rewire that bypasses verification
    fails this test loudly instead of silently (T-11-31)."""
    workflow = _load_workflow()
    nodes_by_name = {n["name"]: n for n in workflow["nodes"]}
    connections = workflow["connections"]

    assert "Check Event Type" in nodes_by_name, "expected a node named 'Check Event Type'"

    assert set(_targets(connections, "Check Event Type")) == {
        "Surface Drift Alert",
        "Surface Run Summary",
    }, "Check Event Type must target exactly Surface Drift Alert and Surface Run Summary"

    # Graph walk: every path from Webhook to either surface node must pass
    # through Verify Signature then Check Event Type -- no edge bypasses
    # verification or the gate. At a branching node (Check Event Type has
    # two outputs), the walk follows the branch whose target IS the surface
    # node being sought, rather than requiring every node to have exactly
    # one output -- a single unexplained multi-target hop that does NOT
    # contain the surface node is still a hard failure below.
    for surface_node in ("Surface Drift Alert", "Surface Run Summary"):
        path = ["Webhook"]
        current = "Webhook"
        while current != surface_node:
            downstream = _targets(connections, current)
            if surface_node in downstream:
                current = surface_node
            elif len(downstream) == 1:
                current = downstream[0]
            else:
                raise AssertionError(
                    f"no unambiguous path from {current!r} toward {surface_node!r}, "
                    f"found branches {downstream}"
                )
            path.append(current)
            assert len(path) <= len(nodes_by_name), f"cycle or dead end reaching {surface_node!r}"
        assert path == [
            "Webhook",
            "Verify Signature",
            "Check Event Type",
            surface_node,
        ], f"unexpected path to {surface_node!r}: {path}"


def test_drift_branch_does_not_dereference_a_stringified_list():
    """D-12 (11-10): no expression on the "Surface Drift Alert" node (or
    anywhere else in the workflow) may index into or dereference a sub-key
    of `affected_case_ids`, `absent_fields`, or `failed_checks` -- the exact
    class of expression that silently resolves to undefined against
    `build_drift_alert_payload`'s JSON-array-string wire shape
    (src/realtime/publisher.py) and would render an empty node mid-demo."""
    workflow = _load_workflow()
    raw = json.dumps(workflow)
    offenders = _DRIFT_LIST_DEREF.findall(raw)
    assert offenders == [], f"found sub-key/index dereference(s) of a stringified list field: {offenders}"
