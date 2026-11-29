"""Host-validated scopes and artifact references for rolling project work."""
from __future__ import annotations

import hashlib
import re

from .autonomous_sandbox import _path
from .runtime import RuntimeErrorSafe


ROLLING_POLICY = "rolling-v1"
INTELLIGENT_COLLABORATION = "intelligent_collaboration"
SERIAL_FALLBACK = "serial_fallback"
CONTRACT_FIELDS = {"read_paths", "objective_ids", "consumes", "produces", "acceptance_refs", "followup_of"}
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,60}")


def _identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def _bounded_list(task, name):
    values = task.get(name, [])
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError(f"{name} must be a list with at most 32 items")
    return values


def _path_keys(paths):
    try:
        keys = {_path(path).casefold() for path in paths}
    except RuntimeErrorSafe as exc:
        raise ValueError(str(exc)) from None
    if len(keys) != len(paths):
        raise ValueError("Duplicate or case-aliased task path")
    return keys


def validate_task_contract(task):
    """Validate optional model fields without granting any permissions."""
    writes = _path_keys(_bounded_list(task, "write_paths"))
    if "read_paths" in task:
        _path_keys(_bounded_list(task, "read_paths"))
    if "followup_of" in task and not _identifier(task["followup_of"]):
        raise ValueError("followup_of must be an existing task id")
    for key in ("objective_ids", "acceptance_refs"):
        values = _bounded_list(task, key)
        if not all(_identifier(item) for item in values) or len(values) != len(set(values)):
            raise ValueError(f"{key} must contain unique bounded identifiers")
    produces = _bounded_list(task, "produces")
    for item in produces:
        if (not isinstance(item, dict) or not {"id", "path"} <= item.keys()
                or item.keys() - {"id", "path", "contract_version"} or not _identifier(item["id"])
                or not _identifier(item.get("contract_version", "1"))):
            raise ValueError("produces requires an artifact id, owned path and optional contract version")
        if not _path_keys([item["path"]]) <= writes:
            raise ValueError("Each artifact must use a declared write path")
    if len({item["id"] for item in produces}) != len(produces):
        raise ValueError("Artifact IDs must be unique within a task")
    consumes = _bounded_list(task, "consumes")
    for item in consumes:
        if (not isinstance(item, dict) or set(item) != {"task_id", "artifact_id"}
                or not all(_identifier(value) for value in item.values())
                or item["task_id"] not in task["depends_on"]):
            raise ValueError("A consumed artifact must reference a direct dependency and its artifact id")
    if len({(item["task_id"], item["artifact_id"]) for item in consumes}) != len(consumes):
        raise ValueError("Consumed artifact references must be unique")


def bind_reads(task, tasks_by_id):
    """Derive the read scope from declarations, write bases and input artifacts."""
    paths = None if "read_paths" not in task else set(task["read_paths"]) | set(task["write_paths"])
    for item in task.get("consumes", []):
        producer = tasks_by_id[item["task_id"]]
        artifact = next((output for output in producer.get("produces", []) if output["id"] == item["artifact_id"]), None)
        if artifact is None:
            raise ValueError("A consumed artifact must be declared by its producer")
        if paths is not None:
            paths.add(artifact["path"])
    return None if paths is None else sorted({path.casefold(): path for path in sorted(paths)}.values())


def input_scope(files, reads):
    """Missing declared paths are explicit preconditions as well."""
    by_key = {path.casefold(): (path, text) for path, text in files.items()}
    keys = sorted(by_key) if reads is None else sorted({path.casefold() for path in reads})
    manifest, projection = {}, {}
    for key in keys:
        present = by_key.get(key)
        if present is None:
            manifest[key] = None
        else:
            path, text = present
            manifest[key] = {"path": path, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
            projection[path] = text
    return manifest, projection


def artifact_inputs(task, tasks_by_id, manifest):
    inputs = []
    for item in task.get("consumes", []):
        verified = tasks_by_id[item["task_id"]].get("artifacts", {}).get(item["artifact_id"])
        scoped = manifest.get(verified["path"].casefold()) if verified else None
        if not scoped or scoped["sha256"] != verified["sha256"]:
            raise ValueError("A consumed artifact is missing or differs from the producer receipt")
        inputs.append({**item, **verified})
    return inputs
