"""Persist the finals team queue. The Codex lead dispatches returned claims."""

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
MAX_PARALLEL = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1, started INTEGER NOT NULL DEFAULT 0,
    token TEXT, candidate TEXT, reason TEXT, resume_state TEXT, authorization TEXT
);
CREATE TABLE IF NOT EXISTS claims (
    token TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    revision INTEGER NOT NULL, phase TEXT NOT NULL, role TEXT NOT NULL,
    session TEXT NOT NULL, receipt TEXT
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL, payload TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def nonempty(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be nonempty text")
    return value.strip()


def strings(value, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    return [nonempty(item, field) for item in value]


def integer(value, field, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{field} must be an integer from {minimum} to {maximum}")
    return value


def workspace_path(value):
    path = value.replace("\\", "/")
    parts = path.split("/")
    if any(not part or part in {".", ".."} or part.endswith((".", " ")) for part in parts):
        raise ValueError(f"write path must be a normalized workspace-relative path: {value}")
    if any(character in path for character in ':*?<>|"\x00'):
        raise ValueError(f"write path cannot contain a drive or wildcard: {value}")
    return path


def task_spec(body, *, historical=False):
    fields = {"id", "title", "owner", "reviewer", "depends_on", "write_paths", "acceptance",
              "priority", "max_revisions", "approval", "initial_evidence"}
    if not isinstance(body, dict) or not body.keys() <= fields:
        raise ValueError("invalid task fields")
    task = {field: nonempty(body.get(field), field) for field in ("id", "title", "owner", "reviewer")}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", task["id"]):
        raise ValueError("invalid task id")
    if task["owner"].casefold() == task["reviewer"].casefold():
        raise ValueError("the owner and independent reviewer must differ")
    task["depends_on"] = list(dict.fromkeys(strings(body.get("depends_on"), "depends_on")))
    task["write_paths"] = [workspace_path(path) for path in strings(body.get("write_paths"), "write_paths")]
    task["acceptance"] = strings(body.get("acceptance"), "acceptance")
    if not task["acceptance"]:
        raise ValueError("at least one acceptance criterion is required")
    task["priority"] = integer(body.get("priority", 2), "priority", 0, 3)
    task["max_revisions"] = integer(body.get("max_revisions", 3), "max_revisions", 1, 3)
    if "approval" in body:
        task["approval"] = nonempty(body["approval"], "approval")
    if "initial_evidence" in body:
        if not historical or "approval" in task:
            raise ValueError("historical proof only belongs in the initial manifest without an approval gate")
        task["initial_evidence"] = strings(body["initial_evidence"], "initial_evidence")
        if not task["initial_evidence"]:
            raise ValueError("historical proof requires evidence")
    return task


def validate_graph(specs):
    remaining = {spec["id"]: set(spec["depends_on"]) for spec in specs}
    if len(remaining) != len(specs):
        raise ValueError("duplicate task id")
    unknown = set().union(*remaining.values()) - remaining.keys()
    if unknown:
        raise ValueError(f"unknown dependencies: {', '.join(sorted(unknown))}")
    resolved = set()
    while remaining:
        batch = {task_id for task_id, dependencies in remaining.items() if dependencies <= resolved}
        if not batch:
            raise ValueError("task dependencies contain a cycle")
        resolved.update(batch)
        for task_id in batch:
            del remaining[task_id]


def conflicts(left, right):
    for left_path in left:
        for right_path in right:
            a, b = left_path.casefold(), right_path.casefold()
            if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                return True
    return False


class Workflow:
    def __init__(self, db):
        self.db = db
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")

    def event(self, task_id, kind, **payload):
        self.db.execute("INSERT INTO events(task_id,kind,payload) VALUES (?,?,?)",
                        (task_id, kind, encode(payload)))

    def specs(self):
        return [json.loads(row["spec"]) for row in self.db.execute("SELECT spec FROM tasks ORDER BY rowid")]

    def insert(self, spec):
        historical = spec.get("initial_evidence")
        self.db.execute("INSERT INTO tasks(id,spec,state) VALUES (?,?,?)",
                        (spec["id"], encode(spec), "passed" if historical else "pending"))
        if historical:
            self.event(spec["id"], "historical_pass", evidence=historical)
        else:
            self.event(spec["id"], "added", spec=spec)

    def init(self, manifest):
        if not isinstance(manifest, dict) or not isinstance(manifest.get("tasks"), list):
            raise ValueError("manifest must contain a tasks list")
        specs = [task_spec(task, historical=True) for task in manifest["tasks"]]
        validate_graph(specs)
        imported = {spec["id"]: spec for spec in specs}
        for spec in specs:
            if spec.get("initial_evidence") and any(
                not imported[dependency].get("initial_evidence") for dependency in spec["depends_on"]
            ):
                raise ValueError(f"historical task has an open dependency: {spec['id']}")
        self.db.executescript(SCHEMA)
        self.db.execute("BEGIN IMMEDIATE")
        current = {spec["id"]: spec for spec in self.specs()}
        if current:
            for spec in specs:
                if current.get(spec["id"]) != spec:
                    raise ValueError("the current queue differs from the manifest; use add for new work")
            return {"initialized": False, **self.status()}
        for spec in specs:
            self.insert(spec)
        return {"initialized": True, **self.status()}

    def add(self, body):
        spec = task_spec(body)
        self.db.execute("BEGIN IMMEDIATE")
        current = self.specs()
        if spec in current:
            return {"added": False, **self.status()}
        validate_graph(current + [spec])
        self.insert(spec)
        return {"added": True, **self.status()}

    def items(self):
        rows = self.db.execute("""
            SELECT t.*, c.session, c.phase AS active_phase, c.role AS active_role
            FROM tasks t LEFT JOIN claims c ON c.token=t.token ORDER BY t.rowid
        """)
        return [{**json.loads(row["spec"]), "state": row["state"], "revision": row["revision"],
                 "candidate": row["candidate"], "claim": row["token"], "session": row["session"],
                 "active_phase": row["active_phase"], "active_role": row["active_role"],
                 "reason": row["reason"], "authorized": bool(row["authorization"]),
                 "started": bool(row["started"])} for row in rows]

    def ready(self, items):
        passed = {item["id"] for item in items if item["state"] == "passed"}
        held = [item for item in items if item["started"] and item["state"] not in {"passed", "closed"}]
        ready = []
        for item in items:
            if item["state"] not in {"pending", "awaiting_review"}:
                continue
            if not set(item["depends_on"]) <= passed or item.get("approval") and not item["authorized"]:
                continue
            if any(other["id"] != item["id"] and conflicts(item["write_paths"], other["write_paths"])
                   for other in held):
                continue
            reviewing = item["state"] == "awaiting_review"
            ready.append({**item, "phase": "review" if reviewing else "work",
                          "role": item["reviewer"] if reviewing else item["owner"]})
        return sorted(ready, key=lambda item: (item["phase"] != "review", item["priority"], item["id"]))

    def status(self):
        items = self.items()
        active = sum(item["claim"] is not None for item in items)
        return {"tasks": items, "ready": self.ready(items), "slots_available": MAX_PARALLEL - active}

    def reports(self, task_id):
        rows = self.db.execute(
            "SELECT payload FROM events WHERE task_id=? AND kind='report' ORDER BY seq DESC",
            (task_id,),
        )
        return (json.loads(row["payload"]) for row in rows)

    def claim(self, session, limit, task_ids=()):
        session = nonempty(session, "session")
        self.db.execute("BEGIN IMMEDIATE")
        claimed = []
        state = self.status()
        task_ids = set(task_ids)
        if task_ids - {item["id"] for item in state["tasks"]}:
            raise ValueError("unknown task in requested scope")
        while len(claimed) < limit and state["slots_available"]:
            item = next((item for item in state["ready"] if not task_ids or item["id"] in task_ids), None)
            if item is None:
                break
            token = uuid4().hex
            phase, role = item["phase"], item["role"]
            self.db.execute("INSERT INTO claims VALUES (?,?,?,?,?,?,NULL)",
                            (token, item["id"], item["revision"], phase, role, session))
            new_state = "in_review" if phase == "review" else "in_progress"
            self.db.execute("UPDATE tasks SET state=?, token=?, started=1 WHERE id=?",
                            (new_state, token, item["id"]))
            self.event(item["id"], "claimed", token=token, phase=phase, role=role,
                       session=session, revision=item["revision"])
            reports = list(self.reports(item["id"]))
            claimed.append({**item, "state": new_state, "token": token, "claim": token, "session": session,
                            "active_role": role, "active_phase": phase, "started": True,
                            "feedback": reports[0] if reports else None,
                            "previous_rework": next((report for report in reports if report["outcome"] == "rework"), None)})
            state = self.status()
        return {"claimed": claimed, "ready": state["ready"], "slots_available": state["slots_available"]}

    def request(self, token):
        row = self.db.execute("""
            SELECT c.*, t.token AS active_token, t.candidate, t.state, t.spec
            FROM claims c JOIN tasks t ON c.task_id=t.id WHERE c.token=?
        """, (token,)).fetchone()
        if row is None:
            raise ValueError("unknown claim token")
        return row

    def report(self, token, body):
        fields = {"actor", "outcome", "summary", "evidence", "candidate", "issue", "followups"}
        if not isinstance(body, dict) or not body.keys() <= fields:
            raise ValueError("invalid receipt fields")
        receipt = {field: nonempty(body.get(field), field) for field in ("actor", "outcome", "summary")}
        receipt["evidence"] = strings(body.get("evidence", []), "evidence")
        if "followups" in body:
            receipt["followups"] = strings(body["followups"], "followups")
        for field in ("candidate", "issue"):
            if field in body:
                receipt[field] = nonempty(body[field], field)
        self.db.execute("BEGIN IMMEDIATE")
        claim = self.request(token)
        serialized = encode(receipt)
        if claim["receipt"] is not None:
            if claim["receipt"] != serialized:
                raise ValueError("this claim already has a different receipt")
            return {"replayed": True, **self.status()}
        if claim["active_token"] != token:
            raise ValueError("this claim is no longer active")
        if receipt["actor"] != claim["role"]:
            raise ValueError("receipt actor must match the assigned role")
        outcome, phase = receipt["outcome"], claim["phase"]
        allowed = {"pass", "rework", "blocked"} if phase == "review" else {"submit", "blocked"}
        if outcome not in allowed:
            raise ValueError(f"invalid outcome for {phase}")
        candidate = receipt.get("candidate")
        if outcome != "blocked" and (not candidate or not receipt["evidence"]):
            raise ValueError("submission and review require a candidate and evidence")
        if phase == "review" and candidate != claim["candidate"]:
            raise ValueError("review candidate differs from the submitted candidate")

        task_id, revision = claim["task_id"], claim["revision"]
        state = {"submit": "awaiting_review", "pass": "passed", "rework": "pending", "blocked": "blocked"}[outcome]
        reason = resume_state = None
        if outcome == "blocked":
            reason = receipt["summary"]
            resume_state = "awaiting_review" if phase == "review" else "pending"
        if outcome == "rework":
            issue = nonempty(receipt.get("issue"), "issue")
            spec = json.loads(claim["spec"])
            unchanged = any(previous["outcome"] == "rework" and previous["candidate"] == candidate
                            and previous["issue"].casefold() == issue.casefold() for previous in self.reports(task_id))
            if unchanged or revision >= spec["max_revisions"]:
                state = "escalated"
                reason = "same finding on unchanged candidate" if unchanged else "revision limit reached"
            else:
                revision += 1
        if outcome != "submit":
            candidate = claim["candidate"]
        self.db.execute("UPDATE claims SET receipt=? WHERE token=?", (serialized, token))
        self.db.execute("""
            UPDATE tasks SET state=?, revision=?, token=NULL, candidate=?, reason=?, resume_state=? WHERE id=?
        """, (state, revision, candidate, reason, resume_state, task_id))
        self.event(task_id, "report", **receipt, token=token, revision=claim["revision"], result=state)
        return {"replayed": False, **self.status()}

    def recover(self, token, reason):
        reason = nonempty(reason, "reason")
        self.db.execute("BEGIN IMMEDIATE")
        claim = self.request(token)
        if claim["active_token"] != token:
            raise ValueError("this claim is no longer active")
        state = "awaiting_review" if claim["phase"] == "review" else "pending"
        self.db.execute("UPDATE tasks SET state=?, token=NULL WHERE id=?", (state, claim["task_id"]))
        self.event(claim["task_id"], "claim_recovered", token=token, reason=reason, revision=claim["revision"])
        return self.status()

    def resume(self, task_id, reason):
        reason = nonempty(reason, "reason")
        self.db.execute("BEGIN IMMEDIATE")
        updated = self.db.execute("""
            UPDATE tasks SET state=resume_state, resume_state=NULL, reason=NULL WHERE id=? AND state='blocked'
        """, (task_id,))
        if updated.rowcount != 1:
            raise ValueError("only a blocked task can resume")
        self.event(task_id, "resumed", reason=reason)
        return self.status()

    def close(self, task_id, reason):
        reason = nonempty(reason, "reason")
        self.db.execute("BEGIN IMMEDIATE")
        updated = self.db.execute("""
            UPDATE tasks SET state='closed', resume_state=NULL, reason=?
            WHERE id=? AND state IN ('blocked', 'escalated') AND token IS NULL
        """, (reason, task_id))
        if updated.rowcount != 1:
            raise ValueError("only a stopped, blocked or escalated task can be closed")
        self.event(task_id, "closed", reason=reason)
        return self.status()

    def authorize(self, task_id, reason):
        reason = nonempty(reason, "reason")
        self.db.execute("BEGIN IMMEDIATE")
        row = self.db.execute("SELECT spec,authorization FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None or "approval" not in json.loads(row["spec"]):
            raise ValueError("unknown task or no approval gate")
        if row["authorization"] is None:
            self.db.execute("UPDATE tasks SET authorization=? WHERE id=?", (reason, task_id))
            self.event(task_id, "authorized", reason=reason)
        elif row["authorization"] != reason:
            raise ValueError("this task already has an authorization record")
        return self.status()

    def history(self, task_id=None):
        query = "SELECT * FROM events"
        params = ()
        if task_id is not None:
            query += " WHERE task_id=?"
            params = (task_id,)
        return {"events": [{**dict(row), "payload": json.loads(row["payload"])}
                           for row in self.db.execute(query + " ORDER BY seq", params)]}


def read_json(path):
    if path == "-":
        return json.load(sys.stdin)
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / ".agentforge/finals/workflow.sqlite3")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init").add_argument("--manifest", default=ROOT / ".codex/finals-work-items.json")
    commands.add_parser("status")
    commands.add_parser("history").add_argument("--task")
    claim = commands.add_parser("claim")
    claim.add_argument("--session", required=True)
    claim.add_argument("--limit", type=int, choices=range(1, MAX_PARALLEL + 1), default=MAX_PARALLEL)
    claim.add_argument("--task", action="append", default=[], help="restrict this claim to the named task(s)")
    report = commands.add_parser("report")
    report.add_argument("--claim", required=True)
    report.add_argument("--file", required=True)
    recovery = commands.add_parser("recover")
    recovery.add_argument("--claim", required=True)
    recovery.add_argument("--reason", required=True)
    for name in ("resume", "authorize", "close"):
        command = commands.add_parser(name)
        command.add_argument("task")
        command.add_argument("--reason", required=True)
    commands.add_parser("add").add_argument("--file", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            args.db.parent.mkdir(parents=True, exist_ok=True)
        elif not args.db.is_file():
            raise ValueError("workflow database does not exist; run init first")
        with closing(sqlite3.connect(args.db, timeout=15)) as db, db:
            workflow = Workflow(db)
            match args.command:
                case "init": result = workflow.init(read_json(args.manifest))
                case "status": result = workflow.status()
                case "history": result = workflow.history(args.task)
                case "claim": result = workflow.claim(args.session, args.limit, args.task)
                case "report": result = workflow.report(args.claim, read_json(args.file))
                case "recover": result = workflow.recover(args.claim, args.reason)
                case "resume": result = workflow.resume(args.task, args.reason)
                case "authorize": result = workflow.authorize(args.task, args.reason)
                case "close": result = workflow.close(args.task, args.reason)
                case "add": result = workflow.add(read_json(args.file))
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(encode(result))
    return 0


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8-sig")
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
