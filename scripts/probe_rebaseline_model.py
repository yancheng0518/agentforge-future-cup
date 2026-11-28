"""One registered DeepSeek identity probe through the production request path."""
import argparse
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / ".agentforge/finals/official-deepseek-rebaseline-20261128"
sys.path.insert(0, str(ROOT / "backend"))

from agentforge.autonomous_model import AutonomousModel
from agentforge.runtime import DEEPSEEK_BASE_URL, DEEPSEEK_MODEL, Runtime, RuntimeErrorSafe
from agentforge.storage import Store

PROBE_MESSAGE = "Return exactly one JSON object with agentforge_probe set to true."
PROBE_BUDGET = {"max_calls": 1, "max_tokens": 5000, "max_output_tokens": 256}


def git_head():
    return subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()


def write_once(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def validate_freeze(path):
    expected = (EVIDENCE / "freeze").resolve()
    if not path.resolve().is_relative_to(expected):
        raise ValueError("Runtime freeze must use the new evaluation evidence root")
    frozen = json.loads(path.read_text(encoding="utf-8"))
    if frozen["commit"] != git_head():
        raise ValueError("Runtime candidate HEAD differs from preregistration")
    files = frozen["files"]
    if not isinstance(files, dict) or len(files) < 2:
        raise ValueError("Runtime freeze has no file inventory")
    for relative, digest in files.items():
        member = (ROOT / relative).resolve()
        if not member.is_relative_to(ROOT) or not member.is_file() or sha256(member.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Frozen runtime file differs: {relative}")
    return frozen


def registration(freeze, frozen):
    return {
        "protocol": "official-identity-probe/v1",
        "commit": frozen["commit"],
        "freeze": freeze.relative_to(EVIDENCE).as_posix(),
        "freeze_sha256": sha256(freeze.read_bytes()).hexdigest(),
        "api_url": DEEPSEEK_BASE_URL + "/chat/completions",
        "requested_model": DEEPSEEK_MODEL,
        "budget": PROBE_BUDGET,
        "prompt_sha256": sha256(PROBE_MESSAGE.encode()).hexdigest(),
        "maximum_attempts": 1,
    }


async def execute(out, spec):
    runtime = Runtime(ROOT, out / "runtime")
    if not runtime.settings["api_key"]:
        raise RuntimeErrorSafe("DeepSeek official credential is unavailable")
    if (runtime.settings["base_url"], runtime.settings["model"]) != (DEEPSEEK_BASE_URL, DEEPSEEK_MODEL):
        raise RuntimeErrorSafe("Probe transport does not match the official preregistration")
    write_once(out / "started.json", {"utc": datetime.now(timezone.utc).isoformat(), "candidate": spec["commit"]})
    run = {"id": "official-probe", "status": "running", "mode": "live", "requirement": PROBE_MESSAGE,
           "budget": PROBE_BUDGET, "model_config": {"model": DEEPSEEK_MODEL, "base_url": DEEPSEEK_BASE_URL}}
    db = Store(out / "probe.sqlite3")
    db.create_run(run)
    adapter = AutonomousModel(runtime, db)
    recorded_failure = None
    passed = False
    try:
        _, _, record = await adapter._request(run, "probe", None, [{"role": "user", "content": PROBE_MESSAGE}], 0)
        parsed = json.loads(record.get("content") or "null")
        passed = (
            isinstance(parsed, dict) and parsed == {"agentforge_probe": True}
            and bool(record.get("response_model")) and record.get("provider_http_status") == 200
            and record.get("usage_known") is True and record.get("provider_send_observed") is True
        )
    except (ValueError, TypeError, RuntimeErrorSafe) as exc:
        recorded_failure = type(exc).__name__
    requests = sorted(runtime._run_dir(run["id"]).glob("model_requests/*.json"))
    evidence = {
        "status": "passed" if passed else "failed",
        "candidate": spec["commit"],
        "finished_utc": datetime.now(timezone.utc).isoformat(),
        "api_url": spec["api_url"], "requested_model": spec["requested_model"],
        "request_records": len(requests), "error_category": recorded_failure,
    }
    if len(requests) == 1:
        record = json.loads(requests[0].read_text(encoding="utf-8"))
        evidence.update({
            field: record.get(field) for field in
            ("response_model", "provider_http_status", "transport_state", "provider_send_observed",
             "provider_sent_at", "provider_finished_at", "provider_duration_ms", "usage", "usage_known")
        })
        evidence["ledger_sha256"] = sha256(requests[0].read_bytes()).hexdigest()
    write_once(out / "result.json", evidence)
    print(json.dumps(evidence, ensure_ascii=False))
    return 0 if passed else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("register", "execute"))
    parser.add_argument("--freeze", type=lambda value: Path(value).resolve(), required=True)
    parser.add_argument("--out", type=lambda value: Path(value).resolve(), required=True)
    parser.add_argument("--confirm")
    args = parser.parse_args()
    if not args.out.is_relative_to((EVIDENCE / "probe").resolve()):
        parser.error("Probe output must be inside the new evaluation's probe directory")
    frozen = validate_freeze(args.freeze)
    expected = registration(args.freeze, frozen)
    plan = args.out / "preregistration.json"
    if args.command == "register":
        args.out.mkdir(parents=True, exist_ok=True)
        write_once(plan, expected)
        print(sha256(plan.read_bytes()).hexdigest())
        return 0

    raw = plan.read_bytes()
    if args.confirm != sha256(raw).hexdigest() or json.loads(raw) != expected:
        parser.error("Preregistration seal or candidate does not match")
    if (args.out / "started.json").exists():
        parser.error("This probe instance already has a recorded first attempt")
    return asyncio.run(execute(args.out, expected))


if __name__ == "__main__":
    sys.exit(main())

