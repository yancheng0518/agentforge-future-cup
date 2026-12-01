"""Real trusted-fixture host commands, process ownership and receipt safety.

No model calls. These are explicitly permitted maintainer-authored commands in
isolated fixture candidates, not a hostile-code sandbox evaluation.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agentforge.local_execution import LocalCommandRunner
from agentforge.local_workspace import WorkspaceError
from test_local_workspace_engine import environment


def pid_alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel.CloseHandle(handle)


@pytest.mark.parametrize("language", ["python", "node", "npm"])
def test_real_python_node_npm_commands_use_candidate_cwd_and_leave_no_owned_process(tmp_path, language):
    async def scenario():
        candidate = tmp_path / "candidate 中文 空格"
        candidate.mkdir()
        runner = LocalCommandRunner()
        if language == "python":
            code = "import json,os;from pathlib import Path;Path('created.txt').write_text('ok');print(json.dumps({'cwd':os.getcwd(),'pid':os.getpid()}))"
            argv = ["python", "-c", code]
        else:
            (candidate / "smoke.mjs").write_text("import fs from 'node:fs';fs.writeFileSync('created.txt','ok');console.log(JSON.stringify({cwd:process.cwd(),pid:process.pid}));", encoding="utf-8")
            (candidate / "package.json").write_text('{"type":"module","scripts":{"test":"node smoke.mjs"}}', encoding="utf-8")
            argv = ["node", "smoke.mjs"] if language == "node" else ["npm", "test"]
        result = await runner.execute("qa-" + language, candidate, argv, timeout=15)
        assert result["status"] == "passed", result
        assert result["exit_code"] == 0
        assert Path(result["cwd"]) == candidate
        assert (candidate / "created.txt").read_text() == "ok"
        output = result["output"]
        json_line = next(line[line.index("{"):] for line in output.splitlines() if '{"cwd"' in line)
        owned_pid = json.loads(json_line)["pid"]
        assert not pid_alive(owned_pid)
        assert not runner.processes and not runner.jobs
    asyncio.run(scenario())


def test_command_environment_drops_credentials_and_output_is_bounded(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setenv("DEEPSEEK_API_KEY", "QA-FAKE-CREDENTIAL-MUST-NOT-LEAK")
        monkeypatch.setenv("OPENAI_API_KEY", "QA-OTHER-FAKE-CREDENTIAL")
        monkeypatch.setenv("AGENTFORGE_DATA_DIR", "QA-OUTSIDE-DATA")
        runner = LocalCommandRunner()
        result = await runner.execute("qa-env", tmp_path, ["python", "-c",
            "import os,json;print(json.dumps({k:os.environ.get(k) for k in ('DEEPSEEK_API_KEY','OPENAI_API_KEY','AGENTFORGE_DATA_DIR')}));print('x'*70000)"], 10)
        assert result["status"] == "passed"
        assert '"DEEPSEEK_API_KEY": null' in result["output"]
        assert '"OPENAI_API_KEY": null' in result["output"]
        assert '"AGENTFORGE_DATA_DIR": null' in result["output"]
        assert "QA-FAKE-CREDENTIAL" not in result["output"]
        assert result["truncated"] is True and len(result["output"]) < 65000
        assert not runner.processes and not runner.jobs
    asyncio.run(scenario())


def test_missing_dependency_and_unsupported_command_are_real_failures(tmp_path):
    async def scenario():
        runner = LocalCommandRunner()
        result = await runner.execute("qa-missing", tmp_path,
                                      ["python", "-c", "import qa_nonexistent_dependency_agentforge_20261201"], 10)
        assert result["status"] == "failed" and result["exit_code"] != 0
        assert "ModuleNotFoundError" in result["output"]
        with pytest.raises(ValueError):
            await runner.execute("qa-shell", tmp_path, ["cmd", "/c", "echo unexpected"], 10)
        assert not runner.processes and not runner.jobs
    asyncio.run(scenario())


@pytest.mark.parametrize("parent_behavior", ["exit", "timeout"])
@pytest.mark.parametrize("stdout_behavior", ["inherit", "detach"])
def test_descendant_tree_is_closed_even_when_parent_exits_or_output_is_detached(tmp_path, parent_behavior, stdout_behavior):
    async def scenario():
        candidate = tmp_path / "owned-process-fixture"
        candidate.mkdir()
        (candidate / "grandchild.py").write_text("import os,time\nfrom pathlib import Path\nPath('grandchild.pid').write_text(str(os.getpid()))\ntime.sleep(30)\n", encoding="utf-8")
        (candidate / "child.py").write_text("import os,sys,time,subprocess\nfrom pathlib import Path\nPath('child.pid').write_text(str(os.getpid()))\noutput = subprocess.DEVNULL if sys.argv[1]=='detach' else None\nsubprocess.Popen([sys.executable,'grandchild.py'],stdout=output,stderr=output)\ntime.sleep(30)\n", encoding="utf-8")
        (candidate / "parent.py").write_text("import os,sys,time,subprocess\nfrom pathlib import Path\nPath('parent.pid').write_text(str(os.getpid()))\ntime.sleep(.1)\noutput = subprocess.DEVNULL if sys.argv[2]=='detach' else None\nsubprocess.Popen([sys.executable,'child.py',sys.argv[2]],stdout=output,stderr=output)\nfor _ in range(100):\n    if Path('grandchild.pid').exists(): break\n    time.sleep(.01)\nif sys.argv[1]=='timeout': time.sleep(30)\n", encoding="utf-8")
        runner = LocalCommandRunner()
        started = time.monotonic()
        owned = []
        try:
            result = await runner.execute("qa-owned", candidate,
                ["python", "parent.py", parent_behavior, stdout_behavior], timeout=2)
            owned = [int((candidate / (name + ".pid")).read_text()) for name in ("parent", "child", "grandchild")]
            assert len(set(owned)) == 3
            assert time.monotonic() - started < 10
            if parent_behavior == "timeout":
                assert result["status"] == "timed_out", result
            elif stdout_behavior == "detach":
                assert result["status"] == "passed", result
            for _ in range(40):
                if not any(pid_alive(pid) for pid in owned):
                    break
                await asyncio.sleep(.05)
            assert not any(pid_alive(pid) for pid in owned), {"owned": owned, "result": result}
            assert not runner.processes and not runner.jobs
            (candidate / "process-evidence.json").write_text(json.dumps(
                {"owned_pids": owned, "remaining_owned_pids": [], "result": result}, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            # Cleanup targets only the exact PIDs created by this fixture.
            if not owned:
                owned = [int(p.read_text()) for p in candidate.glob("*.pid")]
            for pid in owned:
                if pid_alive(pid) and os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
            await runner.terminate("qa-owned")
    asyncio.run(scenario())


def test_command_that_modifies_source_cannot_verify_the_new_candidate(tmp_path):
    async def scenario():
        source, store, run, runtime, engine = environment(tmp_path)
        store.update_run(run["id"], allow_commands=True)
        result = await engine.command(run["id"], ["python", "-c",
            "from pathlib import Path;Path('a.py').write_text('VALUE=999\\n',encoding='utf-8');print('changed')"], 10)
        assert result["status"] == "passed" and result["exit_code"] == 0
        assert result["before_fingerprint"] != result["after_fingerprint"]
        assert result["candidate_fingerprint"] is None and result["verification_eligible"] is False
        fingerprint = store.diff(run["id"])["fingerprint"]
        store.update_run(run["id"], status="needs_review", verified_fingerprint=fingerprint,
                         review={"passed": True, "fingerprint": fingerprint, "source": "QA substitute review"})
        with pytest.raises(WorkspaceError):
            store.apply(run["id"], True, fingerprint, "qa-mutating-command-apply")
        assert (source / "a.py").read_text().endswith("VALUE=1\n")
        runtime._post.assert_not_called()
    asyncio.run(scenario())
