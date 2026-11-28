"""Prepare public native inputs and collect evidence from a caller-supplied API client.

There is no network client construction, model invocation, or submission in this module.
"""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from zipfile import ZipFile

from plan import SHA256, check, digest_json


ROLES = ("ai_frozen", "maintainer")
TERMINAL = {"succeeded", "failed", "blocked", "needs_human", "cancelled"}


def pick(data, *fields):
    return {field: data[field] for field in fields if field in data}


def import_payload(fixture, *, dependency_id=None, seed=None):
    """Return POST /api/projects/import body, never the private or future acceptance."""
    files = dict(fixture["base_files"])
    if seed is not None:
        check(seed["base_task"] == fixture["id"] and set(seed["candidate_patch"]) <= files.keys(), "Invalid failure seed")
        files.update(seed["candidate_patch"])
    payload = {"name": fixture["name"], "files": files, "acceptance": fixture.get("base_acceptance", "")}
    if fixture["kind"] == "web":
        check(isinstance(dependency_id, str) and SHA256.fullmatch(dependency_id), "Frozen Web dependency is required")
        payload["web"] = {"dependency_id": dependency_id, "entrypoint": fixture["web"]["entrypoint"]}
    return payload


def project_request(slot, fixture, revision, budget):
    """Produce a stable POST body for an isolated project and current revision."""
    if "base_version" in slot:
        check(revision["number"] == slot["base_version"], "Flask round has the wrong base version")
    intent = {"slot": slot["id"], "project": revision["project_id"], "base": revision["id"]}
    return {"base_revision_id": revision["id"], "requirement": fixture["requirement"], "budget": budget,
            "idempotency_key": "rebaseline-" + digest_json(intent)[:40]}


def request_payload(fixture, budget):
    check(fixture["kind"] == "standalone", "The isolated requirements route uses a standalone fixture")
    return {"requirement": fixture["requirement"], "budget": budget}


def bind_maintainer(store, revision, freeze, suite_source, *, repair=None):
    """Bind supplied private data to the actual revision, and return only policy identity."""
    source = suite_source.replace("\r\n", "\n").replace("\r", "\n")
    check(sha256(source.encode()).hexdigest() == freeze["suite_sha256"], "Maintainer suite differs from preregistration")
    actual = digest_json(revision["files"])
    check(actual == revision["source_sha256"], "Baseline revision hash does not match its files")
    if freeze.get("expected_baseline_sha256"):
        check(actual == freeze["expected_baseline_sha256"], "Baseline source differs from the frozen input")
    names = ("suite_id", "version", "expected_test_count", "runner_sha256", "image")
    fields = {name: freeze[name] for name in names}
    policy = store.install(revision, source=source, repair=repair, **fields)
    expected = {"required": True, "project_id": revision["project_id"], "baseline_revision_id": revision["id"],
                "baseline_sha256": actual, "sha256": freeze["suite_sha256"], **fields}
    check(all(policy[key] == value for key, value in expected.items()), "Installed policy does not bind the registered revision")
    return {**expected, **pick(policy, "verification_kind", "dependency_id", "lock_sha256", "web_runtime_sha256", "repair_sha256")}


def feedback_evidence(detail):
    """Summarize observed failure, feedback and candidate change without free-form text."""
    allow = {
        "verification": ("verification_role", "status", "sequence", "receipt_id", "candidate_sha256",
                         "suite_sha256", "test_count", "failures", "errors", "isolated", "container_invoked"),
        "completion_gate": ("stage", "status", "reason", "failure_category", "candidate_sha256", "sequence", "receipt_ids"),
        "repair_feedback": ("failure_category", "failed_receipt_id", "candidate_sha256", "repair_round", "template_id", "template_version"),
        "repair_candidate": ("failure_category", "failed_receipt_id", "candidate_sha256", "after_candidate_sha256", "repair_round",
                             "template_id", "template_version"),
        "repair_stopped": ("candidate_sha256", "repair_round", "reason"),
        "failure_classified": ("candidate_sha256", "status", "reason", "failure_category", "error_type"),
        "format_error": ("sequence", "role", "retry_scheduled"),
    }
    return [{**pick(event, "id", "type", "timestamp", "node_id"),
             "data": pick(event.get("data") or {}, *allow[event["type"]])}
            for event in detail["events"] if event["type"] in allow]


def observed_run(detail, run_id):
    run = detail["run"]
    check(run["id"] == run_id and run["status"] in TERMINAL, "No matching terminal run")
    signals = feedback_evidence(detail)
    metrics = pick(run.get("model_metrics") or {}, "model_calls", "tokens", "unknown_usage_calls", "in_flight", "contract_retries")
    return {**pick(run, "id", "project_id", "base_revision_id", "status", "execution_policy", "verified_hash"),
            "model_metrics": metrics, "feedback_trace": signals,
            "code_repair_rounds": sum(event["type"] == "repair_candidate" for event in signals),
            "format_errors": sum(event["type"] == "format_error" for event in signals)}


async def get_json(client, route):
    response = await client.get(route)
    if response.status_code != 200:
        raise ValueError(f"Expected an HTTP 200 evidence response, received {response.status_code}")
    return response.json()


def linked_receipts(detail, publication):
    identities = publication.get("receipt_ids", {})
    check(set(identities) == set(ROLES) and len(set(identities.values())) == len(ROLES), "Independent receipt identities are incomplete")
    events = [event["data"] for event in detail["events"] if event["type"] == "verification"
              and (event.get("data") or {}).get("receipt_id") in identities.values()]
    check(len(events) == len(ROLES), "Both receipt events must be present exactly once")
    for event in events:
        role = event["verification_role"]
        check(identities.get(role) == event["receipt_id"] and event["status"] == "passed"
              and event["candidate_sha256"] == publication["source_sha256"]
              and event["sequence"] == publication["sequence"]
              and event.get("isolated") is True and event.get("container_invoked") is True,
              "Verification event does not bind to the saved candidate")
    return identities


def inspect_archive(content, revision):
    """Verify every saved source member and the revision metadata without extracting ZIPs."""
    with ZipFile(BytesIO(content)) as archive:
        names = archive.namelist()
        check(len(names) == len(set(names)), "Duplicate members in the saved ZIP")
        for name, source in revision["files"].items():
            check(archive.read(name) == source.encode(), "A ZIP source member differs from the saved revision")
        name = "PROJECT_REVISION.json"
        while name in revision["files"]:
            name = "_" + name
        expected_names = {*revision["files"], name, "RUNNING.txt"}
        if revision.get("web"):
            expected_names.update(("requirements.txt", "requirements.lock"))
        check(set(names) == expected_names, "Unexpected or missing member in the saved ZIP")
        metadata = json.loads(archive.read(name))
        check(all(metadata[key] == revision[key] for key in ("id", "parent_id", "project_id", "run_id", "source_sha256")),
              "The download metadata refers to a different version")
        if revision.get("web"):
            check(sha256(archive.read("requirements.lock")).hexdigest() == revision["web"]["lock_sha256"],
                  "Download does not contain the frozen Web lock")
    return {"sha256": sha256(content).hexdigest(), "bytes": len(content), "members": len(names)}


async def collect_project(client, slot, project_id, run_id, base_revision_id):
    detail = await get_json(client, f"/api/autonomous/runs/{run_id}")
    result = observed_run(detail, run_id)
    run = detail["run"]
    check(run.get("project_id") == project_id and run.get("base_revision_id") == base_revision_id,
          "Run does not belong to the submitted project version")
    publication = run.get("publication") or {}
    result.update(slot=slot["id"], saved=False, publication_status=publication.get("status"))
    if publication.get("status") != "saved":
        return result
    check(run["status"] == "succeeded", "A non-successful run claims a saved revision")
    events = [event for event in detail["events"] if event["type"] in {"project_revision", "project_revision.saved"}
              and (event.get("data") or {}).get("status") == "saved"
              and event["data"].get("revision_id") == publication["revision_id"]]
    check(len(events) == 1 and events[0]["data"]["source_sha256"] == publication["source_sha256"], "No uniquely bound save event")
    receipts = linked_receipts(detail, publication)
    revision_id = publication["revision_id"]
    route = f"/api/projects/{project_id}/revisions/{revision_id}"
    revision = await get_json(client, route)
    check(revision["id"] == revision_id and revision["parent_id"] == base_revision_id and revision["run_id"] == run_id
          and revision["project_id"] == project_id and revision["number"] == publication["number"], "Broken revision lineage")
    check(digest_json(revision["files"]) == revision["source_sha256"] == publication["source_sha256"] == run["verified_hash"],
          "Saved revision bytes differ from the verified candidate")
    if "saved_version" in slot:
        check(revision["number"] == slot["saved_version"], "Flask revision number differs from the registered round")
    download = await client.get(route + "/download")
    check(download.status_code == 200, "Version download failed")
    return {**result, "saved": True, "receipt_ids": receipts, "save_event_id": events[0]["id"],
            "saved_revision": pick(revision, "id", "number", "parent_id", "project_id", "source_sha256"),
            "download": inspect_archive(download.content, revision)}


def continuation_base(first_result, project):
    published = first_result.get("saved_revision") or {}
    check(first_result.get("saved") is True and published.get("number") == 2 and project["id"] == published.get("project_id")
          and project["head_revision_id"] == published.get("id"), "Round two must continue from the same saved V2")
    return published["id"]


async def collect_preview(client, preview_id, saved_revision):
    """Attach the preview's current state to a saved version, without starting it."""
    status = await get_json(client, f"/api/web/previews/{preview_id}")
    owner = status["owner"]
    check(status["id"] == preview_id and owner["kind"] == "project" and owner["project_id"] == saved_revision["project_id"]
          and owner["revision_id"] == saved_revision["id"] and status["source_sha256"] == saved_revision["source_sha256"],
          "Preview does not belong to the saved revision")
    return {**pick(status, "id", "status", "source_sha256", "image_id", "isolated", "container_invoked", "finished_at", "cleanup"),
            "revision_id": owner["revision_id"]}


async def collect_standalone(client, slot, run_id):
    route = f"/api/autonomous/runs/{run_id}"
    result = observed_run(await get_json(client, route), run_id)
    check(not result.get("project_id"), "The independent requirements run unexpectedly refers to a project")
    result.update(slot=slot["id"], saved=None, candidate_export_sha256=None)
    if result["status"] == "succeeded":
        candidate = await get_json(client, route + "/candidate")
        check(digest_json(candidate["files"]) == candidate["sha256"] == result["verified_hash"], "Standalone candidate is not verified")
        result["candidate_export_sha256"] = candidate["sha256"]
    return result
