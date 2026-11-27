"""Black-box checks for finals workflow dispatch, review and recovery."""
from concurrent.futures import ThreadPoolExecutor
from itertools import count
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier

import pytest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "finals_workflow.py"
OWNER = "finals-developer"
REVIEWER = "finals-qa-lead"
CANDIDATE_A = "a" * 40
CANDIDATE_B = "b" * 40
CANDIDATE_C = "c" * 40


def task(identity, *, depends_on=(), write_paths=(), **options):
    return {
        "id": identity,
        "title": f"Verify {identity}",
        "owner": OWNER,
        "reviewer": REVIEWER,
        "depends_on": list(depends_on),
        "write_paths": list(write_paths),
        "acceptance": ["Preserve existing behavior and record a reproducible result."],
        **options,
    }


def receipt(actor, outcome, candidate=None, issue=None):
    data = {
        "actor": actor,
        "outcome": outcome,
        "summary": f"Independent workflow fixture for {outcome}",
        "evidence": [f"proof/{outcome}.json"],
    }
    if candidate is not None:
        data["candidate"] = candidate
    if issue is not None:
        data["issue"] = issue
    return data


class WorkflowCli:
    def __init__(self, directory):
        self.directory = directory
        self.db = directory / "finals.sqlite3"
        self.payload_number = count(1)

    def run(self, *args, expect=0, io_encoding="utf-8"):
        result = subprocess.run(
            [sys.executable, str(CLI), "--db", str(self.db), *args],
            cwd=ROOT,
            env={**os.environ, "PYTHONIOENCODING": io_encoding, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        assert result.returncode == expect, (
            f"{args}: exit {result.returncode}, expected {expect}\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
        return json.loads(result.stdout) if expect == 0 else None

    def payload(self, data):
        path = self.directory / f"payload-{next(self.payload_number)}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def init(self, *tasks):
        self.run("init", "--manifest", self.payload({"tasks": list(tasks)}))

    def claim(self, session, limit=1):
        return self.run("claim", "--session", session, "--limit", str(limit))["claimed"]

    def report(self, claim, data, *, expect=0):
        return self.run("report", "--claim", claim["token"], "--file", self.payload(data), expect=expect)

    def status(self):
        return self.run("status")


@pytest.fixture
def workflow(tmp_path):
    return WorkflowCli(tmp_path)


def one_claim(workflow, session, identity, phase, revision):
    claims = workflow.claim(session)
    assert len(claims) == 1
    claim = claims[0]
    assert (claim["id"], claim["phase"], claim["revision"]) == (identity, phase, revision)
    assert claim["role"] == (OWNER if phase == "work" else REVIEWER)
    assert claim["token"]
    return claim


def assert_idempotent_report(workflow, claim, data):
    workflow.report(claim, data)
    after = workflow.status()
    history = workflow.run("history", "--task", claim["id"])
    workflow.report(claim, data)
    assert workflow.status() == after
    assert workflow.run("history", "--task", claim["id"]) == history


def test_approval_requires_independent_review_of_current_revision(workflow):
    workflow.init(task("BASE"), task("NEXT", depends_on=("BASE",)))
    work = one_claim(workflow, "worker-1", "BASE", "work", 1)
    submission = receipt(OWNER, "submit", CANDIDATE_A)
    workflow.report(work, receipt(REVIEWER, "submit", CANDIDATE_A), expect=2)
    workflow.report(work, receipt(OWNER, "submit"), expect=2)
    workflow.report(work, {**submission, "evidence": []}, expect=2)
    assert_idempotent_report(workflow, work, submission)
    workflow.report(work, {**submission, "evidence": ["proof/changed.json"]}, expect=2)

    review = one_claim(workflow, "review-1", "BASE", "review", 1)
    assert review["candidate"] == CANDIDATE_A
    assert workflow.claim("early-dependent") == []
    workflow.report(review, receipt(OWNER, "pass", CANDIDATE_A), expect=2)
    workflow.report(review, receipt(REVIEWER, "pass", CANDIDATE_B), expect=2)
    workflow.report(review, {**receipt(REVIEWER, "pass", CANDIDATE_A), "evidence": []}, expect=2)
    rejected = receipt(REVIEWER, "rework", CANDIDATE_A, "missing-proof")
    assert_idempotent_report(workflow, review, rejected)
    workflow.report(review, receipt(REVIEWER, "pass", CANDIDATE_A), expect=2)

    revised = one_claim(workflow, "worker-2", "BASE", "work", 2)
    assert revised["feedback"]["issue"] == "missing-proof"
    assert revised["token"] != work["token"]
    workflow.report(revised, receipt(OWNER, "submit", CANDIDATE_B))
    new_review = one_claim(workflow, "review-2", "BASE", "review", 2)
    assert new_review["candidate"] == CANDIDATE_B
    assert new_review["feedback"]["outcome"] == "submit"
    assert new_review["previous_rework"]["issue"] == "missing-proof"
    assert new_review["previous_rework"]["candidate"] == CANDIDATE_A
    workflow.report(new_review, receipt(REVIEWER, "pass", CANDIDATE_A), expect=2)
    assert workflow.claim("still-too-early") == []
    accepted = receipt(REVIEWER, "pass", CANDIDATE_B)
    assert_idempotent_report(workflow, new_review, accepted)
    history = json.dumps(workflow.run("history", "--task", "BASE"))
    assert CANDIDATE_A in history and CANDIDATE_B in history and "missing-proof" in history
    one_claim(workflow, "dependent-worker", "NEXT", "work", 1)


@pytest.mark.parametrize(("task_count", "claim_count"), [(1, 1), (7, 3)])
def test_concurrent_cli_sessions_respect_unique_claims_and_global_slots(workflow, task_count, claim_count):
    workflow.init(*(task(f"ITEM-{index}") for index in range(task_count)))
    barrier = Barrier(2, timeout=5)

    def contend(session):
        barrier.wait()
        return workflow.claim(session, limit=3)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(contend, "first")
        second = pool.submit(contend, "second")
        claims = first.result() + second.result()

    assert len(claims) == len({claim["id"] for claim in claims}) == claim_count
    assert len({claim["token"] for claim in claims}) == claim_count
    assert sum(item["claim"] is not None for item in workflow.status()["tasks"]) == claim_count
    assert workflow.claim("late") == []


@pytest.mark.parametrize(
    ("first_path", "second_path"),
    [
        pytest.param("backend/Core.py", "BACKEND/core.py", id="windows-case"),
        pytest.param("backend/core", "backend/core/routes.py", id="ancestor-path"),
    ],
)
def test_blocked_task_keeps_overlapping_write_paths_and_allows_independent_work(
    workflow, first_path, second_path
):
    workflow.init(
        task("FIRST", write_paths=(first_path,)),
        task("SECOND", write_paths=(second_path,)),
        task("FREE", write_paths=("frontend/src/view.ts",)),
    )
    claims = {claim["id"]: claim for claim in workflow.claim("parallel", limit=3)}
    assert len(claims) == 2 and "FREE" in claims
    (busy,) = set(claims) - {"FREE"}
    (collision,) = {"FIRST", "SECOND"} - {busy}
    workflow.report(claims[busy], receipt(OWNER, "blocked"))
    assert workflow.claim("collision-attempt") == []

    workflow.report(claims["FREE"], receipt(OWNER, "submit", CANDIDATE_A))
    review = one_claim(workflow, "free-review", "FREE", "review", 1)
    workflow.report(review, receipt(REVIEWER, "pass", CANDIDATE_A))
    assert workflow.claim("still-conflicts") == []

    workflow.run("resume", busy, "--reason", "Upstream input restored")
    resumed = one_claim(workflow, "resume-worker", busy, "work", 1)
    workflow.report(resumed, receipt(OWNER, "submit", CANDIDATE_B))
    review = one_claim(workflow, "busy-review", busy, "review", 1)
    assert workflow.claim("while-overlap-awaits-pass") == []
    workflow.report(review, receipt(REVIEWER, "pass", CANDIDATE_B))
    one_claim(workflow, "collision-now-ready", collision, "work", 1)


def test_recovery_requires_new_token_and_rejects_late_report(workflow):
    workflow.init(task("CRASH"), task("NEXT", depends_on=("CRASH",)))
    interrupted = one_claim(workflow, "interrupted", "CRASH", "work", 1)
    assert workflow.claim("another-process") == []
    workflow.run("recover", "--claim", interrupted["token"], "--reason", "Confirmed lost session")
    late = receipt(OWNER, "submit", CANDIDATE_A)
    workflow.report(interrupted, late, expect=2)

    assert [item["id"] for item in workflow.status()["ready"]] == ["CRASH"]
    fresh = one_claim(workflow, "fresh-session", "CRASH", "work", 1)
    assert fresh["token"] != interrupted["token"]
    workflow.report(interrupted, late, expect=2)
    assert workflow.claim("while-fresh-is-active") == []
    workflow.report(fresh, receipt(OWNER, "submit", CANDIDATE_B))
    interrupted_review = one_claim(workflow, "lost-review-session", "CRASH", "review", 1)
    workflow.run("recover", "--claim", interrupted_review["token"], "--reason", "Reviewer exited")
    review = one_claim(workflow, "review-after-recovery", "CRASH", "review", 1)
    assert review["token"] != interrupted_review["token"]
    assert review["candidate"] == CANDIDATE_B
    workflow.report(interrupted_review, receipt(REVIEWER, "pass", CANDIDATE_B), expect=2)
    workflow.report(review, receipt(REVIEWER, "pass", CANDIDATE_B))
    one_claim(workflow, "next-after-signoff", "NEXT", "work", 1)


@pytest.mark.parametrize(
    ("candidates", "issues"),
    [
        pytest.param([CANDIDATE_A, CANDIDATE_A], ["same", "same"], id="same-issue-and-candidate"),
        pytest.param([CANDIDATE_A, CANDIDATE_B, CANDIDATE_C], ["one", "two", "three"], id="revision-limit"),
    ],
)
def test_rework_escalates_without_dispatching_downstream(workflow, candidates, issues):
    workflow.init(task("BASE", max_revisions=3), task("NEXT", depends_on=("BASE",)))
    for revision, (candidate, issue) in enumerate(zip(candidates, issues, strict=True), 1):
        work = one_claim(workflow, f"work-{revision}", "BASE", "work", revision)
        workflow.report(work, receipt(OWNER, "submit", candidate))
        review = one_claim(workflow, f"review-{revision}", "BASE", "review", revision)
        workflow.report(review, receipt(REVIEWER, "rework", candidate, issue))

    state = next(item for item in workflow.status()["tasks"] if item["id"] == "BASE")
    assert state["state"] == "escalated"
    assert state["revision"] == len(candidates)
    assert workflow.claim("do-not-loop") == []


def test_add_rejects_missing_dependency_without_polluting_existing_queue(workflow):
    workflow.init(task("EXISTING"))
    bad_path = workflow.payload(task("ORPHAN", depends_on=("MISSING",)))
    workflow.run("add", "--file", bad_path, expect=2)
    assert [item["id"] for item in workflow.status()["tasks"]] == ["EXISTING"]
    one_claim(workflow, "original-still-ready", "EXISTING", "work", 1)


def test_authorization_gates_external_work_and_leaves_a_receipt(workflow):
    workflow.init(task("EXTERNAL", approval="Requires confirmation of evaluation budget"), task("LOCAL"))
    state = next(item for item in workflow.status()["tasks"] if item["id"] == "EXTERNAL")
    assert state["state"] == "pending"
    assert [item["id"] for item in workflow.status()["ready"]] == ["LOCAL"]
    one_claim(workflow, "independent-work", "LOCAL", "work", 1)
    assert workflow.claim("approval-missing") == []

    reason = "Evaluation budget was confirmed in the isolated fixture"
    workflow.run("authorize", "EXTERNAL", "--reason", reason)
    one_claim(workflow, "approved-work", "EXTERNAL", "work", 1)
    assert reason in json.dumps(workflow.run("history", "--task", "EXTERNAL"))


def test_init_replay_preserves_active_claims_and_added_tasks(workflow):
    baseline = task("DONE", initial_evidence=["proof/historical-release.json"])
    active = task("ACTIVE", depends_on=("DONE",))
    manifest = workflow.payload({"tasks": [baseline, active]})
    workflow.run("init", "--manifest", manifest)
    token = one_claim(workflow, "active-worker", "ACTIVE", "work", 1)["token"]
    workflow.run("add", "--file", workflow.payload(task("EXTENSION", depends_on=("ACTIVE",))))
    before = workflow.status()
    history = workflow.run("history")

    assert workflow.run("init", "--manifest", manifest)["initialized"] is False
    changed = workflow.payload({"tasks": [baseline, {**active, "write_paths": ["backend/changed.py"]}]})
    workflow.run("init", "--manifest", changed, expect=2)
    assert workflow.status() == before
    assert workflow.run("history") == history
    assert next(item for item in before["tasks"] if item["id"] == "ACTIVE")["claim"] == token
    assert workflow.claim("no-duplicate-after-init") == []


def test_claim_repeated_task_filter_never_claims_unlisted_ready_work(workflow):
    workflow.init(task("A-OTHER"), task("B-SELECTED"), task("C-SELECTED"),
                  task("WAIT", depends_on=("A-OTHER",)))
    withheld = workflow.run("claim", "--session", "withheld", "--task", "WAIT", "--limit", "3")
    assert withheld["claimed"] == []
    workflow.run("claim", "--session", "invalid", "--task", "B-SELECTED",
                 "--task", "UNKNOWN", expect=2)

    selected = workflow.run("claim", "--session", "scoped", "--limit", "3",
                            "--task", "B-SELECTED", "--task", "C-SELECTED")
    assert {claim["id"] for claim in selected["claimed"]} == {"B-SELECTED", "C-SELECTED"}
    assert [item["id"] for item in selected["ready"]] == ["A-OTHER"]
    one_claim(workflow, "remaining", "A-OTHER", "work", 1)


def test_close_stopped_tasks_releases_write_paths_without_passing_dependencies(workflow):
    workflow.init(
        task("ESCALATE", write_paths=("backend/escalated.py",), max_revisions=1),
        task("BLOCK", write_paths=("backend/blocked.py",)),
        task("OVERLAP-ESCALATE", write_paths=("backend/escalated.py",)),
        task("OVERLAP-BLOCK", write_paths=("backend/blocked.py",)),
        task("DEPENDS-ESCALATE", depends_on=("ESCALATE",)),
        task("DEPENDS-BLOCK", depends_on=("BLOCK",)),
    )
    reason = "Stop after independently reviewing this fixture"
    workflow.run("close", "ESCALATE", "--reason", reason, expect=2)
    initial = workflow.run("claim", "--session", "first", "--limit", "3",
                           "--task", "ESCALATE", "--task", "BLOCK")
    work = {claim["id"]: claim for claim in initial["claimed"]}
    assert set(work) == {"ESCALATE", "BLOCK"}
    workflow.run("close", "ESCALATE", "--reason", reason, expect=2)
    workflow.report(work["BLOCK"], receipt(OWNER, "blocked"))
    workflow.report(work["ESCALATE"], receipt(OWNER, "submit", CANDIDATE_A))
    review = one_claim(workflow, "review", "ESCALATE", "review", 1)
    workflow.report(review, receipt(REVIEWER, "rework", CANDIDATE_A, "failing-proof"))
    assert workflow.status()["ready"] == []

    for task_id, expected in (("ESCALATE", "escalated"), ("BLOCK", "blocked")):
        state = next(item["state"] for item in workflow.status()["tasks"] if item["id"] == task_id)
        assert state == expected
        closed = workflow.run("close", task_id, "--reason", reason)
        state = next(item["state"] for item in closed["tasks"] if item["id"] == task_id)
        assert state == "closed"
        events = workflow.run("history", "--task", task_id)["events"]
        assert events[-1]["kind"] == "closed" and events[-1]["payload"]["reason"] == reason

    unlocked = workflow.claim("paths-released", limit=3)
    assert {claim["id"] for claim in unlocked} == {"OVERLAP-ESCALATE", "OVERLAP-BLOCK"}
    assert workflow.claim("dependencies-not-passed") == []


def test_redirected_stdout_remains_utf8_under_gbk_environment(workflow):
    workflow.init(task("ENCODING"))
    work = one_claim(workflow, "encoding-worker", "ENCODING", "work", 1)
    candidate = "候选-𠮷-🙂"
    with pytest.raises(UnicodeEncodeError):
        candidate.encode("gbk")
    submission = workflow.payload(receipt(OWNER, "submit", candidate))
    reported = workflow.run("report", "--claim", work["token"], "--file", submission, io_encoding="gbk")
    assert reported["tasks"][0]["candidate"] == candidate
    assert workflow.run("status", io_encoding="gbk")["tasks"][0]["candidate"] == candidate
