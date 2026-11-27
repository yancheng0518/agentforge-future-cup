"""Host-only verification evidence and the completion decision."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from .runtime import RuntimeErrorSafe
from .web_config import web_runtime_sha256

ROLES = ("ai_frozen", "maintainer")
ENVIRONMENT_KEYS = ("image", "verification_kind", "web_runtime_sha256", "dependency_id", "lock_sha256")
SHA = re.compile(r"[0-9a-f]{64}")
IDENTITY = re.compile(r"[A-Za-z0-9_-]{1,100}")
OPAQUE_ID = re.compile(r"[0-9a-f]{32}")
COUNT_FIELDS = ("discovered", "tests", "failures", "errors", "skipped", "expected_failures")
POLICY_FIELDS = {"required", "project_id", "baseline_revision_id", "baseline_sha256", "suite_id", "version",
                 "sha256", "expected_test_count", "runner_sha256", *ENVIRONMENT_KEYS}


class VerificationEvidenceError(RuntimeErrorSafe):
    """Only stable codes cross the private evidence boundary."""


def digest(value):
    if isinstance(value, str):
        content = value
    else:
        content = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def environment_of(value):
    return {key: value[key] for key in ENVIRONMENT_KEYS if key in value}


class MaintainerStore:
    """Private directory owned by the host; callers must never expose its contents."""

    def __init__(self, root, project_store=None):
        self.root = Path(root).absolute()
        self.project_store = project_store

    def _path(self, *parts):
        current = self.root
        for name in ("", *parts):
            current = current / name
            if (current.is_symlink() or getattr(current, "is_junction", lambda: False)()
                    or (current.is_file() and current.stat().st_nlink != 1)):
                raise VerificationEvidenceError("private_evidence_path_invalid")
        return current

    def _read(self, *parts):
        try:
            return self._path(*parts).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise VerificationEvidenceError("private_evidence_unavailable") from None

    def _write(self, parts, value):
        path = self._path(*parts)
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
            try:
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
                    stream.write(value)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        except OSError:
            raise VerificationEvidenceError("private_evidence_unavailable") from None

    @staticmethod
    def _identity(value):
        if not isinstance(value, str) or not IDENTITY.fullmatch(value):
            raise VerificationEvidenceError("maintenance_policy_invalid")
        return value

    def require(self, project_id):
        """Host install hook. A required project does not fall back when its suite disappears."""
        project_id = self._identity(project_id)
        if self.project_store is not None:
            self.project_store.require_maintainer_suite(project_id)
        else:
            self._write(("required", project_id), "v1\n")

    def install(self, revision, *, suite_id, version, source, expected_test_count,
                runner_sha256, image, repair=None):
        project_id = self._identity(revision["project_id"])
        revision_id = self._identity(revision["id"])
        self._identity(suite_id)
        if (type(version) is not int or version < 1 or type(expected_test_count) is not int
                or not 1 <= expected_test_count <= 1024 or not isinstance(source, str) or not source.strip()
                or "\x00" in source or len(source.encode("utf-8")) > 65536
                or not isinstance(runner_sha256, str) or not SHA.fullmatch(runner_sha256)
                or not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)):
            raise VerificationEvidenceError("maintenance_policy_invalid")
        if repair is not None:
            self._check_repair(repair)
        source = source.replace("\r\n", "\n").replace("\r", "\n")
        web = revision.get("web")
        environment = {"image": image, "verification_kind": "http" if web else "python"}
        if web:
            if image != web["image_id"]:
                raise VerificationEvidenceError("maintenance_environment_mismatch")
            environment.update(web_runtime_sha256=web_runtime_sha256(web), dependency_id=web["dependency_id"],
                               lock_sha256=web["lock_sha256"])
        policy = {"required": True, "project_id": project_id, "baseline_revision_id": revision_id,
                  "baseline_sha256": revision["source_sha256"], "suite_id": suite_id, "version": version,
                  "sha256": digest(source), "expected_test_count": expected_test_count,
                  "runner_sha256": runner_sha256, **environment}
        if repair is not None:
            policy["repair_sha256"] = digest(repair)
        binding = digest(policy)
        self.require(project_id)
        suite = ("suites", binding, "trusted", "test_acceptance.py")
        if not self._path(*suite).exists():
            self._write(suite, source)
        if repair is not None:
            self._write(("suites", binding, "repair.json"), json.dumps(repair, ensure_ascii=False))
        self._write(("bindings", project_id, revision_id + ".json"), json.dumps(policy, ensure_ascii=False))
        return policy

    @staticmethod
    def _check_repair(repair):
        from .autonomous_sandbox import _path
        if (not isinstance(repair, dict) or set(repair) != {"actual", "expected", "write_paths"}
                or not all(isinstance(repair[key], str) and 1 <= len(repair[key].strip()) <= 400
                           for key in ("actual", "expected"))
                or not isinstance(repair["write_paths"], list) or not 1 <= len(repair["write_paths"]) <= 32):
            raise VerificationEvidenceError("maintenance_repair_invalid")
        try:
            if len({_path(path) for path in repair["write_paths"]}) != len(repair["write_paths"]):
                raise VerificationEvidenceError("maintenance_repair_invalid")
        except RuntimeErrorSafe:
            raise VerificationEvidenceError("maintenance_repair_invalid") from None

    def _binding(self, project, revision):
        try:
            value = json.loads(self._read("bindings", self._identity(project), self._identity(revision) + ".json"))
        except (ValueError, TypeError):
            raise VerificationEvidenceError("maintenance_policy_invalid") from None
        if (not isinstance(value, dict) or set(value) - POLICY_FIELDS - {"repair_sha256"}
                or value.get("required") is not True or value.get("project_id") != project
                or value.get("baseline_revision_id") != revision
                or not isinstance(value.get("suite_id"), str) or not IDENTITY.fullmatch(value["suite_id"])
                or type(value.get("version")) is not int or value["version"] < 1
                or type(value.get("expected_test_count")) is not int or not 1 <= value["expected_test_count"] <= 1024
                or not isinstance(value.get("image"), str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value["image"])
                or value.get("verification_kind") not in ("python", "http")):
            raise VerificationEvidenceError("maintenance_policy_invalid")
        hashes = ("sha256", "baseline_sha256", "runner_sha256")
        if "repair_sha256" in value:
            hashes += ("repair_sha256",)
        if value["verification_kind"] == "http":
            hashes += ("web_runtime_sha256", "dependency_id", "lock_sha256")
        elif any(key in value for key in ENVIRONMENT_KEYS[2:]):
            raise VerificationEvidenceError("maintenance_policy_invalid")
        if any(not isinstance(value.get(key), str) or not SHA.fullmatch(value[key]) for key in hashes):
            raise VerificationEvidenceError("maintenance_policy_invalid")
        return value

    def freeze(self, revision):
        """Freeze applicability at creation, with no private source or path in the run."""
        project, version = revision["project_id"], revision["id"]
        try:
            registered = self.project_store is not None and self.project_store.maintainer_suite_required(project)
            if not (registered or self._path("required", self._identity(project)).exists()
                    or self._path("bindings", project).exists()):
                return {"required": False}
            policy = self._binding(project, version)
            self.open_suite(policy)
            if policy["baseline_sha256"] != revision["source_sha256"]:
                raise VerificationEvidenceError("maintenance_baseline_mismatch")
            return policy
        except (VerificationEvidenceError, KeyError, OSError):
            return {"required": True, "configuration_error": "maintenance_policy_unavailable"}

    def open_suite(self, policy):
        if not policy.get("required") or policy.get("configuration_error"):
            raise VerificationEvidenceError("maintenance_policy_unavailable")
        try:
            if self._binding(policy["project_id"], policy["baseline_revision_id"]) != policy:
                raise VerificationEvidenceError("maintenance_policy_changed")
            parts = ("suites", digest(policy), "trusted", "test_acceptance.py")
            if not SHA.fullmatch(policy["sha256"]) or digest(self._read(*parts)) != policy["sha256"]:
                raise VerificationEvidenceError("maintenance_suite_changed")
            return self._path(*parts).parent
        except (KeyError, TypeError):
            raise VerificationEvidenceError("maintenance_policy_invalid") from None

    def approved_repair(self, policy):
        if "repair_sha256" not in policy:
            return None
        try:
            data = json.loads(self._read("suites", digest(policy), "repair.json"))
        except (TypeError, ValueError):
            raise VerificationEvidenceError("maintenance_repair_invalid") from None
        self._check_repair(data)
        if digest(data) != policy["repair_sha256"]:
            raise VerificationEvidenceError("maintenance_repair_changed")
        return data

    def save_raw(self, envelope, nonce, result):
        """Return random, host-only lookup ID; never return a file name or raw output."""
        identity = uuid4().hex
        record = {"receipt_id": identity, "envelope": envelope, "nonce": nonce, "result": result}
        self._write(("receipts", identity + ".json"), json.dumps(record, ensure_ascii=False))
        return identity

    def read_receipt(self, identity):
        if not isinstance(identity, str) or not OPAQUE_ID.fullmatch(identity):
            raise VerificationEvidenceError("receipt_id_invalid")
        try:
            value = json.loads(self._read("receipts", identity + ".json"))
        except (TypeError, ValueError):
            raise VerificationEvidenceError("receipt_invalid") from None
        if not isinstance(value, dict) or value.get("receipt_id") != identity:
            raise VerificationEvidenceError("receipt_invalid")
        return value


def verification_context(candidate, policy):
    return digest({"candidate_sha256": candidate["candidate_sha256"], "environment": environment_of(candidate),
                   "runner_sha256": candidate["runner_sha256"], "suite_sha256": candidate["suite_sha256"],
                   "maintainer_policy": policy})


def expected_envelope(run, candidate, policy, role, sequence):
    return {
        "run_id": run["id"], "sequence": sequence, "verification_role": role,
        "candidate_sha256": candidate["candidate_sha256"],
        "suite_sha256": policy["sha256"] if role == "maintainer" else candidate["suite_sha256"],
        "baseline_revision_id": run["base_revision_id"], "baseline_sha256": run["project_context"]["source_sha256"],
        "runner_sha256": candidate["runner_sha256"], **environment_of(candidate),
        "expected_test_count": (policy["expected_test_count"] if role == "maintainer"
                                else (run.get("acceptance_manifest") or {}).get("total_test_count")),
    }


def receipt_status(record, expected):
    if not isinstance(record, dict) or record.get("envelope") != expected:
        return "blocked", "receipt_identity_mismatch"
    raw = record.get("result")
    if not isinstance(raw, dict):
        return "blocked", "receipt_invalid"
    if raw.get("status") == "not_executed" or raw.get("reason_code") == "wall_budget_exhausted":
        return "not_executed", "budget_exhausted"
    if raw.get("status") == "blocked":
        if raw.get("reason_code") in ("evidence_mismatch", "candidate_changed"):
            return "blocked", raw["reason_code"]
        return "blocked", "environment_failure"
    attestation = raw.get("attestation")
    if not isinstance(attestation, dict):
        return "blocked", "receipt_invalid"
    match_fields = ("verification_role", "candidate_sha256", "suite_sha256", "runner_sha256", *ENVIRONMENT_KEYS)
    if (not isinstance(record.get("nonce"), str) or not OPAQUE_ID.fullmatch(record["nonce"])
            or attestation.get("nonce") != record["nonce"]
            or attestation.get("verification_role") != expected["verification_role"]
            or any(raw.get(key) != expected.get(key) for key in match_fields)):
        return "blocked", "receipt_identity_mismatch"
    count = attestation.get("tests")
    # unittest counts test methods, while failures and errors count occurrences.
    # Multiple subTests may fail during a single method execution.
    if (any(type(attestation.get(key)) is not int or attestation[key] < 0 for key in COUNT_FIELDS)
            or count <= 0 or count != raw.get("test_count") or count != attestation["discovered"]
            or (expected["expected_test_count"] is not None and count != expected["expected_test_count"])
            or attestation["skipped"] or attestation["expected_failures"]):
        return "blocked", "receipt_count_mismatch"
    if (expected["verification_kind"] == "http"
            and (attestation.get("verification_kind") != "http"
                 or type(attestation.get("http_requests")) is not int or not 0 < attestation["http_requests"] <= 64
                 or attestation.get("startup_error") is not None or attestation.get("server_exit_code") is not None)):
        return "blocked", "environment_failure"
    cleanup = raw.get("cleanup")
    if (raw.get("isolated") is not True or raw.get("container_invoked") is not True
            or not isinstance(cleanup, dict) or cleanup.get("status") != "confirmed_absent"):
        return "blocked", "environment_failure"
    passed = raw.get("status") == "passed" and type(raw.get("exit_code")) is int and raw["exit_code"] == 0
    failed = raw.get("status") == "failed" and type(raw.get("exit_code")) is int and raw["exit_code"] == 1
    if passed and attestation.get("passed") is True and attestation["failures"] == attestation["errors"] == 0:
        return "passed", "passed"
    if failed and attestation.get("passed") is False and (attestation["failures"] or attestation["errors"]):
        return "failed", "suite_execution_error" if attestation["errors"] else "business_assertion"
    return "blocked", "receipt_status_mismatch"


def public_receipt(record, expected):
    status, reason = receipt_status(record, expected)
    raw = record.get("result") if isinstance(record.get("result"), dict) else {}
    attestation = raw.get("attestation") if isinstance(raw.get("attestation"), dict) else {}
    # Explicit allowlist. Raw text, filesystem locations, nonce and exceptions never enter the run.
    types = {"test_count": int, "exit_code": int, "isolated": bool,
             "container_invoked": bool, "duration_ms": int}
    summary = {key: raw[key] for key, kind in types.items() if type(raw.get(key)) is kind}
    summary.update({key: attestation[key] for key in COUNT_FIELDS if type(attestation.get(key)) is int})
    return {**expected, **summary, "receipt_id": record["receipt_id"], "status": status, "reason": reason,
            "acceptance_sha256": expected["suite_sha256"]}


def completion_gate(run, candidate, policy, receipts, review):
    """Use one current candidate and one complete verification sequence."""
    current = candidate["candidate_sha256"]
    sequence = len(run.get("verifications", []))
    result = {"status": "blocked", "reason": "verification_missing", "candidate_sha256": current,
              "sequence": sequence or None, "receipt_ids": {}, "failure_category": "evidence_mismatch",
              "disagreement": False}
    if policy.get("required"):
        if policy.get("configuration_error") or "runner_sha256" not in candidate:
            return {**result, "reason": "maintenance_policy_unavailable", "failure_category": "integrity_failure"}
        if (policy.get("project_id") != run.get("project_id")
                or policy.get("baseline_revision_id") != run.get("base_revision_id")
                or policy.get("baseline_sha256") != run.get("project_context", {}).get("source_sha256")
                or policy["runner_sha256"] != candidate["runner_sha256"]
                or environment_of(policy) != environment_of(candidate)):
            return {**result, "reason": "maintenance_environment_mismatch", "failure_category": "integrity_failure"}
        if not sequence or set(receipts) != set(ROLES):
            return result
        if any(not isinstance(record, dict) or not isinstance(record.get("receipt_id"), str)
               or not OPAQUE_ID.fullmatch(record["receipt_id"]) for record in receipts.values()):
            return {**result, "reason": "receipt_invalid"}
        result["receipt_ids"] = {role: receipts[role]["receipt_id"] for role in ROLES}
        nonces = [receipts[role].get("nonce") for role in ROLES]
        if (len(set(result["receipt_ids"].values())) != len(ROLES) or not all(isinstance(nonce, str) for nonce in nonces)
                or len(set(nonces)) != len(ROLES)):
            return {**result, "reason": "receipt_replayed"}
        dispositions = {role: receipt_status(receipts[role], expected_envelope(run, candidate, policy, role, sequence))
                        for role in ROLES}
        for status, reason in dispositions.values():
            if status in ("blocked", "not_executed"):
                category = reason if reason in ("budget_exhausted", "environment_failure") else "evidence_mismatch"
                return {**result, "reason": reason, "failure_category": category}
            if reason == "suite_execution_error":
                return {**result, "reason": reason, "failure_category": "environment_failure"}
        failed = [role for role, (status, _) in dispositions.items() if status == "failed"]
        if failed:
            return {**result, "reason": "business_assertion", "failure_category": "business_assertion",
                    "failed_roles": failed, "disagreement": len(failed) == 1}
        review_context = verification_context(candidate, policy)
    else:
        if run.get("verified_hash") != current:
            return result
        if candidate.get("web_runtime_sha256") is not None and run.get("verified_runtime_sha256") != candidate["web_runtime_sha256"]:
            return {**result, "reason": "web_runtime_mismatch"}
        review_context = None
    if run.get("intake") or policy.get("required"):
        if (not review or review.get("candidate_hash") != current
                or (review_context is not None and review.get("verification_context_sha256") != review_context)
                or (candidate.get("web_runtime_sha256") is not None
                    and review.get("web_runtime_sha256") != candidate["web_runtime_sha256"])):
            return {**result, "status": "needs_review", "reason": "semantic_review_missing", "failure_category": None}
        if review.get("passed") is not True:
            return {**result, "reason": "semantic_review_rejected", "failure_category": "requirement_gap"}
    return {**result, "status": "passed", "reason": "passed", "failure_category": None}
