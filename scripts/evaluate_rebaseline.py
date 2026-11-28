"""Run the frozen scheduling comparison through the native project API.

Both arms use the rolling contract, scoped Workers and durable candidate commit.
Only the readiness release policy differs. The preflight never calls a model.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import io
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
from statistics import median
import sqlite3
import subprocess
import sys
import threading
import time
from types import MethodType
from unittest.mock import patch
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = ROOT / "benchmarks/autonomous/rebaseline/fixtures"
MASTER_PLAN = FIXTURE_ROOT.parent / "plan.py"
CASES = ("fast-follow-up", "independent-quote", "uneven-inventory")
CAMPAIGN_ROOT = ROOT / ".agentforge/finals/official-deepseek-rebaseline-20261128"
ENDPOINT = "https://api.deepseek.com"
MODEL = "deepseek-flash"
SIZE = re.compile(r"[a-zA-Z0-9._:/-]{1,128}\Z")
ROLE = ContextVar("rebaseline_role", default=None)
SLOT = ContextVar("rebaseline_slot", default=None)


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(value):
    return sha256(value).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("xb") as stream:
        stream.write(canonical(value) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def utc():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def exclusive(out):
    lock = out / "operator.lock"
    with lock.open("x", encoding="utf-8") as stream:
        stream.write(f"{os.getpid()}\n")
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def source_identity():
    source = [Path(__file__).resolve(), ROOT / "scripts/evaluate_rebaseline_fixture.py", MASTER_PLAN]
    for folder in ("backend/agentforge", "sandbox/autonomous"):
        source += list((ROOT / folder).glob("*.py"))
    files = {name.relative_to(ROOT).as_posix(): digest(name.read_bytes()) for name in sorted(source)}
    return {"sha256": digest(canonical(files)), "files": files}


def schedule(campaign):
    spec = spec_from_file_location("agentforge_rebaseline_master_plan", MASTER_PLAN)
    master = module_from_spec(spec)
    spec.loader.exec_module(master)
    phase = "pilot" if campaign == "pilot" else "rolling"
    slots = [{**slot, "case": slot["fixture"], "pair": slot["block"]}
             for slot in master.slots() if slot["phase"] == phase]
    require(len(slots) == (4 if phase == "pilot" else 24), "Master plan has an incompatible pair count")
    return slots


def candidate_freeze(path):
    require(path is not None and path.resolve(strict=True).is_relative_to((CAMPAIGN_ROOT / "freeze").resolve()),
            "Use the new campaign runtime freeze")
    frozen = read(path)
    commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    require(frozen["commit"] == commit and digest(canonical(frozen["files"])) == frozen["files_sha256"],
            "Runtime freeze does not match HEAD or its index")
    for relative, expected in frozen["files"].items():
        member = ROOT / relative
        require(not member.is_symlink() and member.resolve().is_relative_to(ROOT) and digest(member.read_bytes()) == expected,
                f"Runtime freeze differs at {relative}")
    require(all(frozen["files"].get(name) == checksum for name, checksum in source_identity()["files"].items()),
            "The fixed schedule adapter was not included in the runtime freeze")
    return {"commit": commit, "manifest_sha256": digest(path.read_bytes()), "files_sha256": frozen["files_sha256"],
            "docker_image": frozen["docker_image"]}


def identity_probe(path, runtime):
    require(path is not None and path.resolve(strict=True).is_relative_to((CAMPAIGN_ROOT / "probe").resolve()),
            "Use the new campaign official identity receipt")
    probe = read(path)
    reported = probe.get("response_model")
    require(probe.get("status") == "passed" and probe.get("candidate") == runtime["commit"]
            and probe.get("api_url") == ENDPOINT + "/chat/completions" and probe.get("requested_model") == MODEL
            and probe.get("provider_send_observed") is True and probe.get("provider_http_status") == 200
            and isinstance(reported, str) and SIZE.fullmatch(reported), "The approved official probe did not establish identity")
    return {"sha256": digest(path.read_bytes()), "reported_model": reported}


def fixture_path(case):
    require(case in CASES, "Unknown frozen task")
    return FIXTURE_ROOT / f"fixed-{case}.json"


def fixture_for(case):
    value = read(fixture_path(case))
    require(value.get("id") == case and isinstance(value["base_files"], dict) and value["graph"],
            "Public fixture identity or shape is invalid")
    require(isinstance(value["public_acceptance"], str), "Public acceptance must be source text")
    return value


def build_plan(args, out):
    require(args.campaign is not None, "Register requires --campaign")
    require(args.interval is not None and 0 < args.interval <= 60, "Freeze a positive --interval of at most 60 s")
    require(args.image is not None and re.fullmatch(r"sha256:[0-9a-f]{64}", args.image), "Freeze --image by full SHA256")
    require(1 <= args.provider_parallel <= 2, "Use one or two simultaneous provider requests")
    freeze = candidate_freeze(args.runtime_freeze)
    require(freeze["docker_image"] == args.image, "The tested Docker digest differs from the runtime freeze")
    probe = identity_probe(args.identity_receipt, freeze)
    fixtures = {}
    for slot in schedule(args.campaign):
        case = slot["case"]
        if case not in fixtures:
            fixture_for(case)
            fixtures[case] = digest(fixture_path(case).read_bytes())
    suites = maintainer_paths(args, fixtures)
    receipt = read(args.preflight_receipt)
    require(receipt.get("passed") is True and receipt.get("external_requests") == 0,
            "A passing zero-external-request preflight is required")
    require(receipt.get("source") == source_identity(), "Preflight source differs from this launcher")
    approvals = {}
    for case, (path, count) in suites.items():
        review = CAMPAIGN_ROOT / "qa" / f"{case}-prereg-review-current.json"
        check = read(review)
        require(check.get("fixture_id") == case and check.get("fixture_sha256") == fixtures[case]
                and check.get("expected_test_count") == count and check.get("suite_sha256") == digest(path.read_text(encoding="utf-8-sig").encode())
                and check.get("requires_per_slot_installation") is True,
                "Maintainer review does not bind the actual fixed fixture and test suite")
        approvals[case] = {"sha256": digest(review.read_bytes()), "baseline_sha256": check["baseline_sha256"]}
    return {
        "schema": "native-fixed-schedule-v1",
        "registered_utc": utc(), "campaign": args.campaign, "source": source_identity(), "runtime_freeze": freeze,
        "probe": probe, "maintainer_reviews": approvals,
        "route": "/api/projects/{project_id}/runs", "slots": schedule(args.campaign), "fixtures": fixtures,
        "private_maintainer": {case: {"sha256": digest(path.read_bytes()), "expected_count": count}
                               for case, (path, count) in suites.items()},
        "authority": {"model": MODEL, "reported_model": probe["reported_model"], "endpoint": ENDPOINT, "interval_s": args.interval,
                      "provider_parallel": args.provider_parallel, "temperature": 0.1},
        "environment": {"image": args.image, "docker_backend": args.docker_backend, "wsl_distro": args.wsl_distro},
        "budget": {"max_calls": 16, "max_output_tokens": 4096, "max_tokens": 240000,
                   "max_parallel": 2, "max_tasks": 8, "max_steps": 12, "max_verifications": 4,
                   "wall_seconds": 360},
        "max_batch_attempts": 16 * len(schedule(args.campaign)),
        "difference": "Wait for the first completion or all current Workers. Both native paths otherwise share the same rolling contract and commit path.",
        "intake": "The fixed public contract and graph are supplied locally. Workers and final semantic review use DeepSeek.",
        "worker_input": "Frozen task specification and owned base file inputs. Upstream implementations are not transmitted for these public fixed interface contracts.",
        "final_review_input": "The same review template assesses the respective complete candidate. Its input hash may differ when generated source differs.",
        "preflight_sha256": digest(args.preflight_receipt.read_bytes()),
    }


def maintainer_paths(args, cases):
    if len(cases) == 1:
        require(args.maintainer_suite and 1 <= args.maintainer_test_count <= 1024,
                "Pilot requires --maintainer-suite and --maintainer-test-count")
        paths = {next(iter(cases)): (args.maintainer_suite.resolve(strict=True), args.maintainer_test_count)}
    else:
        require(args.maintainer_manifest, "Formal requires --maintainer-manifest")
        paths = {case: (Path(spec["path"]).resolve(strict=True), spec["count"])
                 for case, spec in read(args.maintainer_manifest).items()}
        require(set(paths) == set(cases) and all(type(count) is int and 1 <= count <= 1024 for _, count in paths.values()),
                "Formal maintainer manifest must bind one valid suite per case")
    for path, _ in paths.values():
        require(not path.is_relative_to(FIXTURE_ROOT.resolve()) and path.is_file(),
                "Private acceptance must be a separate file")
    return paths


class Meter:
    def __init__(self, path, limit, parallel):
        self.path = path
        self.limit = limit
        self.parallel = threading.BoundedSemaphore(parallel)
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE attempts(id INTEGER PRIMARY KEY, slot TEXT, role TEXT, task TEXT, request_sha256 TEXT, body TEXT)")

    def enter(self, slot, role, task, payload):
        require(re.fullmatch(r"[a-z0-9-]+", slot) and role in {"worker", "final_review"}, "Unknown request attribution")
        require(payload.get("model") == MODEL and payload.get("temperature") == 0.1, "Model or temperature differs from registration")
        with sqlite3.connect(self.path, timeout=15) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = [json.loads(body) for body, in db.execute("SELECT body FROM attempts")]
            if len(rows) >= self.limit or any(row.get("halt") for row in rows):
                raise ValueError("The sealed provider ledger blocked additional sends")
            record = {"state": "reserved", "reserved_at": utc()}
            return db.execute("INSERT INTO attempts(slot,role,task,request_sha256,body) VALUES(?,?,?,?,?)",
                              (slot, role, task, digest(canonical(payload)), json.dumps(record))).lastrowid

    def finish(self, identity, record):
        with sqlite3.connect(self.path, timeout=15) as db:
            db.execute("UPDATE attempts SET body=? WHERE id=?", (json.dumps(record), identity))

    @classmethod
    def rows(cls, path):
        if not path.exists():
            return []
        with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as db:
            return [{"id": i, "slot": slot, "role": role, "task": task, "request_sha256": request, **json.loads(body)}
                    for i, slot, role, task, request, body in db.execute("SELECT * FROM attempts ORDER BY id")]


def native_api(work, plan, fixture, arm, meter=None):
    sys.path.insert(0, str(ROOT / "backend"))
    os.environ["AGENTFORGE_DATA_DIR"] = str(work / "module-import")
    from agentforge.runtime import (ModelRequestNotSent, ProviderHTTPError, RuntimeErrorSafe,
                                    model_request_boundary, provider_response_evidence)
    from agentforge.autonomous_model import (AutonomousModel, FINAL_REVIEW_PROMPT, WORKER_PROMPT,
                                             literal_order_facts, validate_review, validate_work)

    offline = meter is None
    if offline:
        with patch("agentforge.runtime._settings", return_value={"api_key": "", "timeout": 5, "model": MODEL,
                   "base_url": ENDPOINT, "key_source": "offline", "min_request_interval": 0,
                   "docker_backend": "native", "image": plan["environment"]["image"]}):
            from agentforge.app import create_app
            app = create_app(ROOT, work / "instance")
    else:
        from agentforge.app import create_app
        app = create_app(ROOT, work / "instance")
    engine = app.state.autonomous_engine
    runtime = engine.runtime
    runtime.settings.update(execution_policy="rolling", image=plan["environment"]["image"],
                            docker_backend=plan["environment"]["docker_backend"], wsl_distro=plan["environment"]["wsl_distro"])

    class FixedModel(AutonomousModel):
        def __init__(self):
            super().__init__(runtime, engine.store)
            self.local = []

        async def prepare(self, run, feedback=None):
            if feedback:
                raise ValueError("A frozen contract may not be rewritten")
            return {"status": "ready", "summary": "Fixed benchmark contract", "files": {}, "assumptions": [],
                    "specification": fixture["requirement"], "acceptance": fixture["public_acceptance"]}

        async def review_contract(self, run, proposed):
            return {"passed": True, "summary": "Preregistered public suite", "issues": []}

        async def decide(self, run, context):
            graph = run["task_graph"]
            if not graph:
                return {"action": "dispatch", "summary": "Install the frozen graph", "tasks": deepcopy(fixture["graph"])}
            if any(task["status"] != "succeeded" for task in graph):
                return {"action": "stop", "summary": "Keep the original unfinished trial"}
            if run.get("verified_hash") == context["candidate_hash"]:
                return {"action": "finish", "summary": "Review and finish the merged candidate"}
            if len(run["verifications"]) > 1:
                return {"action": "stop", "summary": "Keep the first candidate and its verification result"}
            return {"action": "verify", "summary": "Run both frozen suites"}

        async def work(self, run, task, context):
            canonical_task = next(item for item in fixture["graph"] if item["id"] == task["id"])
            expected = set(canonical_task["write_paths"])
            # Only frozen input source is represented in the Worker request. For these fixtures,
            # earlier generated modules are used via the fixed public interface in the assignment.
            projection = {name: fixture["base_files"][name] for name in sorted(expected) if name in fixture["base_files"]}
            actual_write_bases = {name: context["project"][name] for name in sorted(expected) if name in context["project"]}
            require(projection == actual_write_bases, "Worker write input no longer matches the frozen baseline")
            payload = {"assignment": canonical_task, "write_bases": projection, "public_contract": fixture["requirement"],
                       "public_acceptance": fixture["public_acceptance"]}
            token = ROLE.set(("worker", task["id"]))
            try:
                if offline:
                    from evaluate_rebaseline_fixture import OUTPUTS
                    start = time.monotonic()
                    self.local.append({"task": task["id"], "phase": "started", "time": start, "input_sha256": digest(canonical(payload))})
                    await asyncio.sleep(0.9 if task["id"] == "b" else 0.005)
                    self.local.append({"task": task["id"], "phase": "returned", "time": time.monotonic()})
                    return {"files": deepcopy(OUTPUTS[task["id"]]), "summary": "Offline Worker fixture"}
                def validator(value):
                    value = validate_work(value)
                    if set(value["files"]) != expected:
                        raise ValueError("Provide the complete assigned files and no other paths")
                    return value
                return await self._invoke(run, "worker", task["id"], WORKER_PROMPT, payload, validator)
            finally:
                ROLE.reset(token)

        async def review_final(self, run, context):
            if offline:
                return {"passed": True, "summary": "Offline final review fixture", "issues": []}
            token = ROLE.set(("final_review", None))
            try:
                fields = ("project", "original_requirement", "specification", "assumptions", "frozen_acceptance")
                candidate_context = {key: context[key] for key in fields if key in context}
                candidate_context["literal_order_facts"] = literal_order_facts(run["bundle"]["acceptance"])
                return await self._invoke(run, "final_review", None, FINAL_REVIEW_PROMPT, candidate_context, validate_review)
            finally:
                ROLE.reset(token)

    engine.model = FixedModel()
    if arm == "wave":
        engine._rolling = MethodType(wait_for_wave, engine)
    if offline:
        configure_offline(engine, plan)
    else:
        require(runtime.settings["base_url"] == ENDPOINT and runtime.settings["model"] == MODEL,
                "Production runtime differs from registered provider")
        require(runtime.settings["api_key"], "Configure the DeepSeek official API Key in the server environment")
        runtime.settings["min_request_interval"] = plan["authority"]["interval_s"]
        native_post = runtime._post

        def metered(payload):
            boundary = model_request_boundary.get()
            require(boundary is not None and ROLE.get() is not None and SLOT.get() is not None, "Unattributed model attempt")
            role, task = ROLE.get()
            while not meter.parallel.acquire(timeout=0.05):
                boundary.check()
            try:
                boundary.check()
                identity = meter.enter(SLOT.get(), role, task, payload)
                record = {"state": "not_sent"}
                try:
                    answer = native_post(payload)
                    evidence = provider_response_evidence(answer, runtime.settings["api_key"])
                    record = {"state": "responded", **evidence}
                    if evidence["response_model"] != plan["authority"]["reported_model"]:
                        record["halt"] = True
                        raise RuntimeErrorSafe("The provider response identity differs from the frozen model")
                    return answer
                except ProviderHTTPError as exc:
                    record.update(state="provider_rejected", status=exc.status, halt=exc.status in {401, 402, 403, 404})
                    raise
                except ModelRequestNotSent:
                    raise
                except Exception:
                    if record["state"] != "responded":
                        observed = boundary.timing()["provider_send_observed"]
                        if observed is not False:
                            record.update(state="completion_unknown", halt=True)
                    raise
                finally:
                    meter.finish(identity, {**record, **boundary.timing(), "settled_at": utc()})
            finally:
                meter.parallel.release()

        runtime._post = metered
    return app, engine


async def wait_for_wave(engine, run_id):
    """Comparator on the same lease, projection and durable commit implementation."""
    from agentforge.autonomous import FinishingBudgetReached, _accepts_work, finishing_reason

    active = {}
    budget_stop = None
    try:
        while True:
            run = engine.store.run(run_id)
            if not _accepts_work(run):
                raise asyncio.CancelledError()
            reason = budget_stop or finishing_reason(run, engine._seconds_left(run_id))
            retry = await engine._start_ready_rolling(run, active) if not reason else False
            if retry:
                continue
            if not active:
                if reason:
                    raise FinishingBudgetReached(str(reason))
                return
            done, _ = await asyncio.wait(active, return_when=asyncio.ALL_COMPLETED)
            for future in list(active):
                if future not in done:
                    continue
                task, reservation = active.pop(future)
                try:
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = exc
                    await engine._settle_rolling(run_id, task, result)
                    if isinstance(result, FinishingBudgetReached):
                        budget_stop = result
                finally:
                    engine.scheduler.release([reservation])
    finally:
        for future in active:
            future.cancel()
        try:
            if active:
                await asyncio.gather(*active, return_exceptions=True)
        finally:
            engine.scheduler.release_run(run_id)


def configure_offline(engine, plan):
    from agentforge.autonomous_sandbox import _digest, _json
    from agentforge.completion_gate import COUNT_FIELDS, expected_envelope
    from evaluate_rebaseline_fixture import BASE, OUTPUTS

    async def health():
        return {"model": {"configured": True}, "sandbox": {"available": True}}

    def forbidden(*args, **kwargs):
        raise AssertionError("The zero-model preflight may not call a model or subprocess")

    async def verification_identity(run_id, frozen_image):
        manifest = engine.sandbox._manifest(run_id)
        return {"candidate_sha256": await engine.sandbox.fingerprint(run_id), "suite_sha256": manifest["acceptance_sha256"],
                "runner_sha256": _digest(_json(manifest["runner_sha256"])), "image": frozen_image, "verification_kind": "python"}

    async def verify(run_id, *, verification_role, nonce, save_private, **kwargs):
        run = engine.store.run(run_id)
        candidate = await engine.sandbox.read(run_id)
        reference = {**BASE, **{name: code for item in OUTPUTS.values() for name, code in item.items()}}
        require(candidate in (BASE, reference), "The preflight received an unexpected local patch")
        passed = candidate == reference
        spec = expected_envelope(run, await verification_identity(run_id, plan["environment"]["image"]),
                                 run["verification_policy"], verification_role, len(run["verifications"]) + 1)
        count = spec["expected_test_count"]
        attestation = {key: 0 for key in COUNT_FIELDS}
        attestation.update(nonce=nonce, verification_role=verification_role, tests=count, discovered=count,
                           passed=passed, failures=0 if passed else count)
        return save_private({**spec, "test_count": count, "status": "passed" if passed else "failed",
                             "exit_code": 0 if passed else 1, "attestation": attestation,
                             "isolated": True, "container_invoked": True, "cleanup": {"status": "confirmed_absent"}})

    engine.runtime.health = health
    engine.runtime._post = forbidden
    engine.runtime._command = forbidden
    engine.sandbox.reconcile_validation_containers = lambda phase: asyncio.sleep(0)
    engine.sandbox.validation_identity = verification_identity
    engine.sandbox.test = verify


def runner_identity():
    from agentforge.autonomous_sandbox import RUNNER_FILES, _digest, _json
    runner = ROOT / "sandbox/autonomous"
    return _digest(_json({name: _digest((runner / name).read_text(encoding="utf-8")) for name in RUNNER_FILES}))


async def run_slot(plan, fixture, work, slot, suite, meter=None, mark_submitted=None):
    import httpx

    work.mkdir(exist_ok=False)
    app, engine = native_api(work, plan, fixture, slot["arm"], meter)
    started = 0.0
    row = {**slot, "started_at": utc(), "phase": "running", "saved": False}
    token = SLOT.set(slot["id"])
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            imported = await client.post("/api/projects/import", json={"name": fixture["name"], "files": fixture["base_files"]})
            require(imported.status_code == 201, f"Native import returned HTTP {imported.status_code}")
            project = imported.json()
            revision = app.state.project_store.revision(project["id"], project["head_revision_id"])
            require(revision and revision["files"] == fixture["base_files"], "Native baseline differs from the frozen project")
            source, expected_count = suite
            policy = app.state.maintainer_suites.install(revision, suite_id="fixed-dag-rebaseline", version=1, source=source,
                expected_test_count=expected_count, runner_sha256=runner_identity(), image=plan["environment"]["image"])
            require(app.state.maintainer_suites.freeze(revision) == policy, "Maintainer suite was not frozen")
            if meter is not None:
                require(policy["baseline_sha256"] == plan["maintainer_reviews"][slot["case"]]["baseline_sha256"],
                        "Imported baseline does not match the independent prereview")
            row.update(baseline_revision_id=revision["id"], project_id=project["id"], maintainer=policy)
            row["submitted_at"] = utc()
            if mark_submitted:
                mark_submitted(row)
            started = time.monotonic()
            result = await client.post(f"/api/projects/{project['id']}/runs", json={"requirement": fixture["requirement"],
                "base_revision_id": revision["id"], "idempotency_key": "rebaseline-" + slot["id"], "budget": plan["budget"]})
            row["http_status"] = result.status_code
            if result.status_code != 201:
                row.update(phase="terminal", native_status="api_rejected")
                return row
            run_id = result.json()["id"]
            row["run_id"] = run_id
            require(engine.store.run(run_id)["verification_policy"] == policy,
                    "The accepted slot did not freeze the installed maintainer policy")
            if mark_submitted:
                mark_submitted(row)
            await asyncio.wait_for(asyncio.shield(engine.tasks[run_id]), plan["budget"]["wall_seconds"] + 125)
            terminal = engine.store.run(run_id)
            require(terminal["verification_policy"] == policy, "The terminal slot changed the installed maintainer policy")
            pub = terminal.get("publication") or {}
            row.update(phase="terminal", native_status=terminal["status"], execution_policy=terminal.get("execution_policy"),
                       publication={key: pub[key] for key in ("status", "revision_id", "number", "source_sha256", "receipt_ids") if key in pub},
                       terminal_duration_s=round(time.monotonic() - started, 6),
                       metrics=terminal.get("model_metrics"), candidate_sha256=await engine.sandbox.fingerprint(run_id))
            allowed = {"dispatch", "task_result", "verification", "project_revision", "model_send_started", "model_send_finished", "format_error"}
            row["events"] = [project_event(event) for event in engine.store.events(run_id) if event["type"] in allowed]
            row["saved"] = checked_publication(row, terminal)
            if row["saved"]:
                saved = terminal["publication"]["revision_id"]
                witness = next(event for event in row["events"] if event["type"] == "project_revision"
                               and event["data"].get("status") == "saved" and event["data"].get("revision_id") == saved)
                row["saved_at"] = witness["time"]
                delta = (datetime.fromisoformat(witness["time"]) - datetime.fromisoformat(row["submitted_at"])).total_seconds()
                require(0 < delta <= row["terminal_duration_s"] + 0.25, "The native save clock is out of scope")
                row["duration_s"] = round(delta, 6)
                download = await client.get(f"/api/projects/{project['id']}/revisions/{saved}/download")
                require(download.status_code == 200, "Saved slot has no downloadable version")
                with ZipFile(io.BytesIO(download.content)) as archive:
                    files = await engine.sandbox.read(run_id)
                    names = [entry.filename for entry in archive.infolist()]
                    require(len(set(names)) == len(names) and set(names) == {*files, "PROJECT_REVISION.json", "RUNNING.txt"},
                            "The saved ZIP contains unexpected members")
                    actual = {name: archive.read(name).decode("utf-8") for name in sorted(files)}
                    manifest = json.loads(archive.read("PROJECT_REVISION.json"))
                require(actual == files and manifest["id"] == saved and manifest["project_id"] == project["id"]
                        and manifest["source_sha256"] == row["candidate_sha256"] and manifest["parent_id"] == revision["id"],
                        "Downloaded source or manifest differs from the saved candidate")
                (work / "saved-version.zip").write_bytes(download.content)
                row["version_zip_sha256"] = digest(download.content)
            if meter is not None:
                row["native_provider_records"] = native_provider_records(engine, run_id, meter, slot["id"])
            if meter is None:
                row["local_trace"] = engine.model.local
            return row
    finally:
        SLOT.reset(token)


def project_event(event):
    data = event.get("data", {})
    identity = ("task_id", "status", "reason", "assignment_id", "scheduled_at", "started_at", "worker_finished_at",
                "finished_at", "candidate_sha256", "receipt_id", "verification_role", "test_count", "sequence", "role",
                "provider_send_observed", "provider_sent_at", "provider_finished_at", "revision_id", "source_sha256")
    result = {"id": event["id"], "type": event["type"], "time": event.get("timestamp"), "node": event.get("node_id"),
            "data": {key: data[key] for key in identity if key in data},
            **({"tasks": [item["id"] for item in data.get("tasks", [])]} if event["type"] == "dispatch" else {})}
    ticket = data.get("ticket", {})
    if event["type"] == "task_result" and ticket:
        result["input_manifest_sha256"] = ticket.get("input_manifest_sha256")
        result["scoped_inputs"] = ticket.get("input_files")
        result["artifact_inputs"] = ticket.get("artifact_inputs")
    return result


def native_provider_records(engine, run_id, meter, slot):
    records = []
    provider_rows = [row for row in Meter.rows(meter.path) if row["slot"] == slot]
    responded = [row for row in provider_rows if row["state"] == "responded"]
    for path in sorted((engine.runtime._run_dir(run_id) / "model_requests").glob("*.json")):
        row = read(path)
        fields = ("sequence", "role", "task_id", "response_model", "response_id_sha256", "provider_http_status", "usage",
                  "usage_known", "provider_send_observed", "transport_state", "evidence_revision", "format_retry")
        record = {key: row[key] for key in fields if key in row}
        record["native_record_sha256"] = digest(path.read_bytes())
        record["request_sha256"] = digest(canonical(row["request"]))
        if row.get("response_model"):
            match = next((item for item in responded if item["role"] == record["role"]
                          and item["task"] == record.get("task_id") and item["request_sha256"] == record["request_sha256"]), None)
            require(match is not None and record["response_model"] == match["response_model"]
                    and record.get("response_id_sha256") == match.get("response_id_sha256")
                    and record.get("provider_http_status") == match.get("provider_http_status")
                    and record.get("usage", {}) == match["usage"], "Native and harness provider records disagree")
            responded.remove(match)
        records.append(record)
    require(not responded, "A provider response has no attributed native record")
    return records


def checked_publication(row, terminal):
    pub = terminal.get("publication") or {}
    if terminal["status"] != "succeeded" or pub.get("status") != "saved":
        return False
    if pub.get("source_sha256") != row["candidate_sha256"]:
        return False
    matching = [entry["data"] for entry in row["events"] if entry["type"] == "verification"
                and entry["data"].get("candidate_sha256") == row["candidate_sha256"] and entry["data"].get("status") == "passed"]
    saves = [event for event in row["events"] if event["type"] == "project_revision"
             and event["data"].get("status") == "saved" and event["data"].get("revision_id") == pub.get("revision_id")
             and event["data"].get("source_sha256") == row["candidate_sha256"]]
    accepted = set((pub.get("receipt_ids") or {}).values())
    return len(saves) == 1 and {entry["verification_role"] for entry in matching} == {"ai_frozen", "maintainer"} \
        and len({entry["sequence"] for entry in matching}) == 1 and accepted == {entry["receipt_id"] for entry in matching}


def initial_state(slots):
    return {"trials": [{**slot, "phase": "pending"} for slot in slots]}


def settle_summary(out, *, save=False):
    state = read(out / "state.json")
    ledger = Meter.rows(out / "provider-attempts.sqlite3")
    paired = {}
    for row in state["trials"]:
        if row.get("saved"):
            paired.setdefault((row["case"], row["pair"]), {})[row["arm"]] = row
    eligible = [rows for rows in paired.values() if set(rows) == {"wave", "rolling"}]
    pairs = [{"case": row["wave"]["case"], "pair": row["wave"]["pair"], "wave_s": row["wave"]["duration_s"],
              "rolling_s": row["rolling"]["duration_s"], "relative_gain": (row["wave"]["duration_s"] - row["rolling"]["duration_s"])
              / row["wave"]["duration_s"]} for row in eligible]
    raw_slots = {(row["case"], row["pair"]): {item["arm"]: item["id"] for item in state["trials"]
                 if item["case"] == row["case"] and item["pair"] == row["pair"]} for row in state["trials"]}
    checks = []
    for (case, pair), slot_ids in raw_slots.items():
        hashes = {arm: {worker: next(item["request_sha256"] for item in ledger if item["slot"] == slot and item["task"] == worker)
                        for worker in {row["task"] for row in ledger if row["slot"] == slot and row["role"] == "worker"}}
                  for arm, slot in slot_ids.items()}
        common = sorted(set(hashes["wave"]) & set(hashes["rolling"]))
        checks.append({"case": case, "pair": pair, "compared_tasks": common,
                       "same_initial_worker_payloads": bool(common) and hashes["wave"] == hashes["rolling"]})
    plan = read(out / "preregistration.json")
    median_gain = median([pair["relative_gain"] for pair in pairs]) if pairs else None
    wins = sum(pair["relative_gain"] > 0 for pair in pairs)
    expected_pairs = 2 if plan["campaign"] == "pilot" else 12
    complete_comparisons = len(checks) == expected_pairs and all(check["same_initial_worker_payloads"]
        and set(check["compared_tasks"]) == {node["id"] for node in fixture_for(check["case"])["graph"]} for check in checks)
    clean_ledger = bool(ledger) and all(row["state"] == "responded" and row["response_model"] == plan["probe"]["reported_model"]
        and row.get("provider_send_observed") is True and type(row.get("usage", {}).get("total_tokens")) is int for row in ledger)
    summary = {"candidate": plan["runtime_freeze"], "source_sha256": plan["source"]["sha256"], "planned": len(state["trials"]),
               "preregistration_sha256": digest((out / "preregistration.json").read_bytes()),
               "saved": sum(bool(slot.get("saved")) for slot in state["trials"]), "both_saved_pairs": pairs,
               "wins": wins, "median_relative_gain": median_gain,
               "pilot_gate_eligible": plan["campaign"] == "pilot" and len(pairs) == 2 and complete_comparisons and clean_ledger,
               "formal_speed_gate_eligible": plan["campaign"] == "formal" and len(pairs) == 12 and wins >= 10
                   and median_gain >= 0.10 and complete_comparisons and clean_ledger,
               "worker_prompt_checks": checks, "provider_attempts": len(ledger),
               "provider_request_hashes": [{key: attempt[key] for key in ("slot", "role", "task", "request_sha256", "state")} for attempt in ledger],
               "actual_provider_sends": sum(row.get("provider_send_observed") is True for row in ledger),
               "unknown_completion": sum(row["state"] in {"reserved", "completion_unknown"} for row in ledger),
               "provider_429": sum(row.get("status") == 429 for row in ledger),
               "known_total_tokens": sum(row.get("usage", {}).get("total_tokens", 0) for row in ledger),
               "trials": state["trials"]}
    if save:
        write(out / "summary.json", summary)
    return summary


async def preflight(out):
    from evaluate_rebaseline_fixture import FIXTURE

    plan = {"environment": {"image": "sha256:" + "1" * 64, "docker_backend": "native", "wsl_distro": "AgentForge"},
            "budget": {"max_parallel": 2, "wall_seconds": 40, "max_calls": 16, "max_verifications": 4}}
    results = {}
    for arm in ("wave", "rolling"):
        row = await run_slot(plan, FIXTURE, out / arm, {"id": "control-" + arm, "arm": arm, "case": "local", "pair": 1},
                             (FIXTURE["public_acceptance"], 4))
        require(row["saved"], f"The {arm} preflight must save through the native project gate, got {row.get('native_status')}")
        results[arm] = row
    traces = {arm: {(row["task"], row["phase"]): row for row in result["local_trace"]} for arm, result in results.items()}
    hashes = {arm: {task: row["input_sha256"] for (task, phase), row in rows.items() if phase == "started"} for arm, rows in traces.items()}
    before_root_return = {arm: rows[("c", "started")]["time"] < rows[("b", "returned")]["time"] for arm, rows in traces.items()}
    require(hashes["wave"] == hashes["rolling"], "Offline Worker input hashes diverged")
    require(before_root_return == {"wave": False, "rolling": True}, "The native barrier and incremental schedules were not distinguished")
    receipt = {"passed": True, "external_requests": 0, "docker_calls": 0, "source": source_identity(),
               "fixture_scope": "deterministic local worker and verification substitutes", "worker_hashes": hashes,
               "child_started_before_long_root_return": before_root_return,
               "saved": {arm: row["saved"] for arm, row in results.items()}}
    write(out / "preflight.json", receipt)
    return receipt


async def execute(args, out):
    preregistration = out / "preregistration.json"
    require(args.confirm == digest(preregistration.read_bytes()), "Pass the registered file SHA with --confirm")
    plan = read(preregistration)
    require(plan["source"] == source_identity(), "Execution source differs from registered source")
    require(plan["runtime_freeze"] == candidate_freeze(args.runtime_freeze)
            and plan["probe"] == identity_probe(args.identity_receipt, plan["runtime_freeze"]), "Freeze or provider probe changed")
    require(plan["slots"] == schedule(plan["campaign"]), "Master slot plan changed")
    require(os.getenv("AGENTFORGE_ROLLING_RANKING", "") != "elapsed", "Disable history-driven ranking for this comparison")
    suites = maintainer_paths(args, plan["fixtures"])
    for case, info in plan["private_maintainer"].items():
        path, count = suites[case]
        require(digest(path.read_bytes()) == info["sha256"] and count == info["expected_count"], "Maintainer binding changed")
        require(digest(fixture_path(case).read_bytes()) == plan["fixtures"][case], "Public fixture changed")
        review = CAMPAIGN_ROOT / "qa" / f"{case}-prereg-review-current.json"
        require(digest(review.read_bytes()) == plan["maintainer_reviews"][case]["sha256"], "Independent task prereview changed")
    marker = out / "execution-started.json"
    require(not marker.exists(), "Preserve the started campaign and review its ledger before any recovery")
    state = read(out / "state.json")
    require(state == initial_state(plan["slots"]), "Slot states changed since registration")
    write(marker, {"started_at": utc(), "preregistration_sha256": args.confirm})
    meter = Meter(out / "provider-attempts.sqlite3", plan["max_batch_attempts"], plan["authority"]["provider_parallel"])
    for index, slot in enumerate(plan["slots"]):
        def mark(row):
            state["trials"][index] = dict(row)
            write(out / "state.json", state)

        path, count = suites[slot["case"]]
        try:
            result = await run_slot(plan, fixture_for(slot["case"]), out / slot["id"], slot,
                                    (path.read_text(encoding="utf-8-sig"), count), meter, mark)
        except (Exception, asyncio.CancelledError) as state_error:
            mark({**state["trials"][index], "phase": "interrupted", "error_type": type(state_error).__name__})
            settle_summary(out, save=True)
            raise
        mark(result)
        summary = settle_summary(out, save=True)
        print(json.dumps({"slot": slot["id"], "native_status": result.get("native_status"), "saved": result["saved"],
                          "actual_provider_sends": summary["actual_provider_sends"]}), flush=True)
        if any(row.get("halt") for row in Meter.rows(meter.path)):
            break
    return settle_summary(out, save=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["preflight", "register", "execute", "report"])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--campaign", choices=["pilot", "formal"])
    parser.add_argument("--confirm")
    parser.add_argument("--interval", type=float)
    parser.add_argument("--provider-parallel", type=int, default=1)
    parser.add_argument("--image")
    parser.add_argument("--docker-backend", choices=["wsl", "native"], default="wsl")
    parser.add_argument("--wsl-distro", default="AgentForge")
    parser.add_argument("--maintainer-suite", type=Path)
    parser.add_argument("--maintainer-test-count", type=int)
    parser.add_argument("--maintainer-manifest", type=Path)
    parser.add_argument("--preflight-receipt", type=Path)
    parser.add_argument("--runtime-freeze", type=Path)
    parser.add_argument("--identity-receipt", type=Path)
    args = parser.parse_args()
    out = args.out.resolve()
    require(out.is_relative_to(CAMPAIGN_ROOT.resolve()) and out != CAMPAIGN_ROOT.resolve(), "Use a separate directory within the new campaign root")
    if args.action == "report":
        print(json.dumps(settle_summary(out), ensure_ascii=False))
        return
    if args.action in {"preflight", "register"}:
        out.mkdir(parents=True, exist_ok=False)
    with exclusive(out):
        if args.action == "preflight":
            print(json.dumps(asyncio.run(preflight(out)), ensure_ascii=False))
        elif args.action == "register":
            require(args.preflight_receipt is not None, "Register requires a zero-model preflight receipt")
            value = build_plan(args, out)
            path = out / "preregistration.json"
            write(path, value)
            write(out / "state.json", initial_state(value["slots"]))
            print(digest(path.read_bytes()))
        else:
            result = asyncio.run(execute(args, out))
            print(json.dumps({key: value for key, value in result.items() if key != "trials"}))


if __name__ == "__main__":
    main()
