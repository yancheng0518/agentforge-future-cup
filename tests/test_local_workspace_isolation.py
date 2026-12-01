"""Native startup boundaries with captured commands; never changes WSL state."""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from agentforge.app import create_app
from agentforge.runtime import Runtime
from agentforge import runtime as runtime_module


@pytest.mark.parametrize("docker_available", [False, True])
def test_native_startup_and_health_never_probe_or_execute_wsl(tmp_path, monkeypatch, docker_available):
    async def scenario():
        commands, resolved = [], []
        monkeypatch.setenv("AGENTFORGE_DOCKER_BACKEND", "native")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "QA-FAKE-NEVER-SEND")
        real_which = runtime_module.shutil.which

        def which(name):
            resolved.append(name)
            if name in ("docker", "wsl"):
                return name  # Both exist in this substitute; native must choose only Docker.
            return real_which(name)

        async def command(self, arguments, timeout=8):
            commands.append(list(arguments))
            assert arguments[0] == "docker", arguments
            if arguments[1] == "info":
                return (0, "linux\n", "") if docker_available else (1, "", "QA simulated native Docker unavailable")
            if arguments[1:3] == ["image", "inspect"]:
                return 0, "sha256:" + "a" * 64, ""
            if arguments[1:3] == ["container", "ls"]:
                return 0, "", ""
            raise AssertionError("Unexpected native startup command: " + repr(arguments))

        monkeypatch.setattr(runtime_module.shutil, "which", which)
        monkeypatch.setattr(Runtime, "_command", command)
        post = Mock(side_effect=AssertionError("No model calls in startup acceptance"))
        monkeypatch.setattr(Runtime, "_post", post)
        data = tmp_path / "native-data"
        runtime = Runtime(tmp_path / "no-env-root", data)
        app = create_app(Path(__file__).resolve().parents[1], data, runtime)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            health = await client.get("/api/health")
            assert health.status_code == 200
            assert health.json()["sandbox"]["backend"] == "native"
            assert health.json()["sandbox"]["available"] is docker_available
            assert app.state.autonomous_engine.runtime.settings["docker_backend"] == "native"
            assert app.state.local_engine.runtime.settings["docker_backend"] == "native"
        assert commands and all(arguments[0] == "docker" for arguments in commands)
        assert "wsl" not in resolved
        post.assert_not_called()
    asyncio.run(scenario())
