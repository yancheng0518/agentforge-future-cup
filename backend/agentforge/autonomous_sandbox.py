"""Bounded multi-file Python workspace for the autonomous orchestration kernel.

The host only reads and writes source text. All acceptance and candidate Python
runs in Docker; the trusted unittest parent calls a separate candidate process.
This is an isolation boundary for accidental failures, not a proof against an
actively malicious candidate sharing the container's UID and process namespace.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
from tempfile import TemporaryDirectory
import time
import uuid

from .runtime import RuntimeErrorSafe

MAX_FILES = 32
MAX_FILE_BYTES = 65536
MAX_PROJECT_BYTES = 262144
# JSON may escape a byte of source as a six-byte Unicode escape.
MAX_CANDIDATE_SNAPSHOT_BYTES = MAX_PROJECT_BYTES * 6 + MAX_FILES * 256
RUNNER_FILES = ("runner.py", "bridge.py", "worker.py")
WEB_RUNNER_FILES = ("runner.py", "web_bridge.py", "serve.py")
WEB_SUFFIXES = {".html", ".css", ".js", ".json"}
RESERVED_ASSETS = {"package.json", "package-lock.json", "npm-shrinkwrap.json", "pipfile.lock"}
VALIDATION_OWNER_LABEL = "com.agentforge.autonomous-validation"
VALIDATION_CLEANUP_TIMEOUT = 5


class SandboxIntegrityError(RuntimeErrorSafe):
    """Candidate state could not be restored; this run must stop permanently."""


class SandboxApplyEvidenceError(SandboxIntegrityError):
    """Source writes finished but their application receipt did not complete."""

    def __init__(self, patch_application):
        super().__init__("候选源文件已写入，应用凭证未获确认；停止本次运行。")
        self.patch_application = patch_application


class VerificationCancelled(asyncio.CancelledError):
    def __init__(self, result, *, receipt_id=None):
        super().__init__("Validation cancelled")
        self.cleanup = result.get("cleanup")
        self.result_record = result.get("result_record")
        self.receipt_id = receipt_id


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _changed_file_digests(before, after, write_paths):
    return [{"path": path, "sha256": _digest(after[path])} for path in sorted(write_paths)
            if path in after and after[path] != before.get(path)]


def _path(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 160:
        raise RuntimeErrorSafe("候选文件路径无效。")
    parts = value.split("/")
    python = value.endswith(".py")
    suffix = PurePosixPath(value).suffix
    valid_part = (all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part[:-3] if index == len(parts) - 1 else part)
                      for index, part in enumerate(parts)) if python else
                  all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", part) for part in parts[:-1])
                  and bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", parts[-1])))
    if ("\\" in value or (not python and suffix not in WEB_SUFFIXES) or len(parts) > 8 or not valid_part
            or parts[-1].casefold() in RESERVED_ASSETS
            or any(part.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))} for part in parts)):
        raise RuntimeErrorSafe("候选路径仅支持项目内 Python 模块与 HTML/CSS/JS/JSON 文本资源，不接受依赖清单。")
    return str(PurePosixPath(value))


def _sources(value, *, allow_empty=False):
    if not isinstance(value, dict) or not (0 if allow_empty else 1) <= len(value) <= MAX_FILES:
        raise RuntimeErrorSafe("候选项目需要 1 至 32 个受控源文件。")
    result, normalized = {}, set()
    for name, content in value.items():
        name = _path(name)
        if name.casefold() in normalized:
            raise RuntimeErrorSafe("候选文件存在大小写冲突。")
        normalized.add(name.casefold())
        if not isinstance(content, str) or "\x00" in content or len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise RuntimeErrorSafe("候选源文件必须是最多 64 KiB 的 UTF-8 文本。")
        result[name] = content
    if sum(len(text.encode("utf-8")) for text in result.values()) > MAX_PROJECT_BYTES:
        raise RuntimeErrorSafe("候选项目超过 256 KiB 限制。")
    # Windows cannot distinguish package directories that differ only in case.
    directories = {}
    for name in result:
        for parent in PurePosixPath(name).parents:
            key = str(parent).casefold()
            if key in directories and directories[key] != str(parent):
                raise RuntimeErrorSafe("候选目录存在大小写冲突。")
            directories[key] = str(parent)
    return dict(sorted(result.items()))


def read_candidate_snapshot(path: Path, identity: str) -> dict[str, str]:
    """Check an immutable candidate blob after the caller validates containment."""
    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("invalid candidate snapshot identity")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("candidate snapshot is not a regular file")
    with path.open("rb") as stream:
        contents = stream.read(MAX_CANDIDATE_SNAPSHOT_BYTES + 1)
    if len(contents) > MAX_CANDIDATE_SNAPSHOT_BYTES or hashlib.sha256(contents).hexdigest() != identity:
        raise ValueError("candidate snapshot fingerprint mismatch")
    sources = _sources(json.loads(contents.decode("utf-8")))
    if contents != _json(sources).encode("utf-8"):
        raise ValueError("non-canonical candidate snapshot")
    return sources


def validate_bundle(bundle):
    """Validate and detach a trusted input bundle; no Python is executed."""
    if not isinstance(bundle, dict) or set(bundle) != {"requirement", "files", "acceptance", "provenance"}:
        raise RuntimeErrorSafe("任务包需要且仅接受 requirement/files/acceptance/provenance。")
    requirement, acceptance, provenance = bundle["requirement"], bundle["acceptance"], bundle["provenance"]
    if not isinstance(requirement, str) or not 1 <= len(requirement.strip()) <= 16000:
        raise RuntimeErrorSafe("需求必须为 1 至 16000 字符。")
    if not isinstance(acceptance, str) or not acceptance.strip() or "\x00" in acceptance or len(acceptance.encode("utf-8")) > 65536:
        raise RuntimeErrorSafe("独立验收必须为最多 64 KiB 的 Python unittest 文本。")
    if not isinstance(provenance, dict) or provenance.get("kind") not in ("natural", "seeded_defect"):
        raise RuntimeErrorSafe("任务包必须声明 natural 或 seeded_defect 来源。")
    try:
        if len(_json(provenance)) > 8000:
            raise ValueError()
        provenance = json.loads(_json(provenance))
    except (TypeError, ValueError):
        raise RuntimeErrorSafe("任务来源需要有效且不超过 8000 字符的 JSON。") from None
    return {"requirement": requirement, "files": _sources(bundle["files"]), "acceptance": acceptance, "provenance": provenance}


class AutonomousSandbox:
    validate_bundle = staticmethod(validate_bundle)

    def __init__(self, runtime, store=None):
        self.runtime = runtime
        self.store = store

    def _ownership_filter(self):
        scope = _digest(os.path.normcase(str(self.runtime.data_dir.resolve())))
        return f"{VALIDATION_OWNER_LABEL}={scope}"

    async def _cleanup_command(self, *args):
        try:
            return await self.runtime._command(self.runtime._docker_command(*args),
                                               timeout=VALIDATION_CLEANUP_TIMEOUT)
        except (OSError, RuntimeErrorSafe):
            return None

    async def _owned_validation_containers(self, name=None):
        filters = ["--filter", "label=" + self._ownership_filter()]
        if name:
            filters += ["--filter", f"name=^/{name}$"]
        response = await self._cleanup_command("container", "ls", "--all", "--no-trunc", "--quiet", *filters)
        if response is None or response[0] != 0:
            return None
        identities = response[1].split()
        if len(identities) > 128 or any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in identities):
            return None
        return identities

    async def _cleanup_validation_containers(self, name=None):
        identities = await self._owned_validation_containers(name)
        if identities is None:
            return {"status": "unknown", "reason": "enumeration_unconfirmed"}
        if not identities:
            return {"status": "confirmed_absent", "observed_before": 0, "observed_after": 0}

        removal = await self._cleanup_command("rm", "-f", *identities)
        checked = await self._owned_validation_containers(name)
        outcome = {"observed_before": len(identities),
                   "removal_confirmed": removal is not None and removal[0] == 0}
        if checked is None:
            return {**outcome, "status": "unknown", "reason": "recheck_unconfirmed"}
        if checked:
            return {**outcome, "status": "unknown", "reason": "owned_containers_remaining",
                    "observed_after": len(checked)}
        return {**outcome, "status": "confirmed_absent", "observed_after": 0}

    async def reconcile_validation_containers(self, phase):
        """Sweep only after all work stops or before an application takes work."""
        base = self.runtime.data_dir
        evidence = base / "validation-cleanup"
        marker = evidence / "launched"
        if not marker.exists():
            return
        self._check(marker, base)
        result = await self._cleanup_validation_containers()
        latest = evidence / f"{phase}.json"
        if latest.exists():
            previous = _json(json.loads(self._read_text(latest, base)))
            # Older installs only had the latest file. Archive that receipt
            # before it can be replaced, including after an interrupted upgrade.
            self._archive_cleanup_receipt(latest, previous, base)
        record = _json({"phase": phase, "at_unix_ns": time.time_ns(),
                        "receipt_id": uuid.uuid4().hex, **result})
        self._archive_cleanup_receipt(latest, record, base)
        self._write(latest, record, base)
        return result

    def _archive_cleanup_receipt(self, latest, payload, base):
        archived = latest.with_name(f"{latest.stem}-receipt-{_digest(payload)}.json")
        if not archived.exists():
            self._write(archived, payload, base)

    def _base(self, run_id):
        base = self.runtime._run_dir(run_id)
        # Reject reparse points before resolving subordinate paths.
        for path in (base, base / "candidate", base / "trusted", base / "runner", base / "evidence"):
            self._check(path, base)
        return base

    @staticmethod
    def _check(path, base):
        if not path.resolve().is_relative_to(base.resolve()):
            raise RuntimeErrorSafe("任务文件路径越出隔离工作区。")
        for item in (path, *path.parents):
            if item.is_symlink() or (hasattr(item, "is_junction") and item.is_junction()):
                raise RuntimeErrorSafe("隔离工作区不允许符号链接或目录联接。")
            if item == base:
                break
        if path.is_file() and path.stat().st_nlink > 1:
            raise RuntimeErrorSafe("隔离工作区不允许硬链接。")

    def _read_text(self, path, base):
        self._check(path, base)
        return path.read_text(encoding="utf-8")

    def _write(self, path, text, base):
        self._check(path, base)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            temp.write_text(text, encoding="utf-8", newline="")
            os.replace(temp, path)
        finally:
            if temp.exists():
                temp.unlink()

    def _manifest(self, run_id):
        base = self._base(run_id)
        manifest = json.loads(self._read_text(base / "autonomous_manifest.json", base))
        frozen = json.loads(self._read_text(base / "bundle.json", base))
        if _digest(_json(frozen)) != manifest["bundle_sha256"]:
            raise RuntimeErrorSafe("冻结任务包已变化；停止运行。")
        web = frozen.get("provenance", {}).get("web")
        if web is not None:
            from .web_config import validate_web_config
            web = validate_web_config(web, frozen["files"])
            if manifest.get("web") != web or manifest.get("web_runtime_sha256") != _digest(_json(web)):
                raise RuntimeErrorSafe("冻结 Web 依赖或运行配置变化；停止运行。")
        elif "web" in manifest or "web_runtime_sha256" in manifest:
            raise RuntimeErrorSafe("运行清单的 Web 配置与冻结项目不一致。")
        if _digest(self._read_text(base / "trusted" / "test_acceptance.py", base)) != manifest["acceptance_sha256"]:
            raise RuntimeErrorSafe("冻结独立验收已变化；停止运行。")
        for filename, expected in manifest["runner_sha256"].items():
            if _digest(self._read_text(base / "runner" / filename, base)) != expected:
                raise RuntimeErrorSafe("冻结隔离执行器已变化；停止运行。")
        return manifest

    async def prepare(self, run_id, bundle):
        bundle = validate_bundle(bundle)
        base = self._base(run_id)
        if (base / "autonomous_manifest.json").exists():
            manifest = self._manifest(run_id)
            if manifest["bundle_sha256"] != _digest(_json(bundle)):
                raise RuntimeErrorSafe("已冻结的运行不能更换任务包。")
            return manifest
        if (base / "candidate").exists():
            raise RuntimeErrorSafe("候选目录已存在但缺少自主运行清单；拒绝覆盖。")
        web = bundle.get("provenance", {}).get("web")
        if web is not None:
            from .web_config import validate_web_config
            web = validate_web_config(web, bundle["files"])
        runner = self.runtime.root / "sandbox" / ("web" if web is not None else "autonomous")
        runner_sources = {name: (runner / name).read_text(encoding="utf-8") for name in (WEB_RUNNER_FILES if web is not None else RUNNER_FILES)}
        manifest = {"schema": "autonomous-python-v1", "bundle_sha256": _digest(_json(bundle)),
                    "acceptance_sha256": _digest(bundle["acceptance"]),
                    "runner_sha256": {name: _digest(source) for name, source in runner_sources.items()},
                    "baseline_sha256": _digest(_json(bundle["files"])), "provenance": bundle["provenance"]}
        if web is not None:
            manifest.update(schema="autonomous-python-web-v1", web=web, web_runtime_sha256=_digest(_json(web)))
        self._write(base / "bundle.json", _json(bundle), base)
        self._write(base / "trusted" / "test_acceptance.py", bundle["acceptance"], base)
        for name, content in bundle["files"].items():
            self._write(base / "candidate" / name, content, base)
        for name, content in runner_sources.items():
            self._write(base / "runner" / name, content, base)
        self._write(base / "autonomous_manifest.json", _json(manifest), base)
        await self._snapshot(run_id, "prepared")
        return manifest

    def _candidate_snapshot_id(self, run_id):
        record = self.store.run(run_id) if self.store is not None else None
        identity = (record or {}).get("candidate_snapshot_sha256")
        if identity is not None and (not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity)):
            raise SandboxIntegrityError("数据库中的候选快照指纹无效。")
        return identity

    def _candidate_snapshot_path(self, base, identity):
        path = base / "candidate_snapshots" / f"{identity}.json"
        self._check(path, base)
        return path

    def _read_candidate_snapshot(self, base, identity):
        try:
            path = self._candidate_snapshot_path(base, identity)
            return read_candidate_snapshot(path, identity)
        except (OSError, ValueError, RuntimeErrorSafe) as exc:
            raise SandboxIntegrityError("无法确认数据库所指候选快照；停止本次运行。") from exc

    def _read_candidate(self, base, identity):
        if identity is not None:
            return self._read_candidate_snapshot(base, identity)
        candidate = base / "candidate"
        sources = {}
        for path in candidate.rglob("*"):
            self._check(path, base)
            if path.is_file():
                if path.stat().st_size > MAX_FILE_BYTES:
                    raise RuntimeErrorSafe("候选源文件超过 64 KiB 限制。")
                sources[path.relative_to(candidate).as_posix()] = self._read_text(path, base)
        return _sources(sources)

    async def read(self, run_id):
        base = self._base(run_id)
        self._manifest(run_id)
        return self._read_candidate(base, self._candidate_snapshot_id(run_id))

    async def fingerprint(self, run_id):
        return _digest(_json(await self.read(run_id)))

    async def _validation_image(self, manifest, frozen_image=None, *, timeout=15):
        web = manifest.get("web")
        selected = frozen_image or (web["image_id"] if web is not None else self.runtime.settings["image"])
        if web is not None and selected != web["image_id"]:
            raise RuntimeErrorSafe("Web 依赖镜像 ID 与冻结配置不符；未执行候选代码。")
        code, image_id, _ = await self.runtime._command(
            self.runtime._docker_command("image", "inspect", "--format", "{{.Id}}", selected), timeout=timeout)
        image_id = image_id.strip()
        if code or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
            raise RuntimeErrorSafe("无法冻结 Docker 镜像 ID；未执行候选代码。")
        if (frozen_image or web is not None) and image_id != selected:
            raise RuntimeErrorSafe("Docker 镜像 ID 与冻结验收环境不符；未执行候选代码。")
        return image_id

    async def validation_identity(self, run_id, frozen_image=None):
        """Recheck the current candidate and all reusable verification inputs."""
        manifest = self._manifest(run_id)
        image = await self._validation_image(manifest, frozen_image)
        identity = {"candidate_sha256": await self.fingerprint(run_id),
                    "suite_sha256": manifest["acceptance_sha256"],
                    "runner_sha256": _digest(_json(manifest["runner_sha256"])),
                    "image": image, "verification_kind": "python"}
        if web := manifest.get("web"):
            identity.update(verification_kind="http", web_runtime_sha256=manifest["web_runtime_sha256"],
                            dependency_id=web["dependency_id"], lock_sha256=web["lock_sha256"])
        return identity

    async def _snapshot(self, run_id, action, extra=None, *, sources=None):
        if sources is None:
            sources = await self.read(run_id)
        record = {"action": action, "candidate_sha256": _digest(_json(sources)), "files": sources, **(extra or {})}
        base = self._base(run_id)
        name = f"{time.time_ns()}-{action}-{uuid.uuid4().hex[:8]}.json"
        self._write(base / "evidence" / name, _json(record), base)
        return {"candidate_sha256": record["candidate_sha256"], "snapshot": "evidence/" + name}

    @staticmethod
    def _validated_patch(files, allowed_paths):
        files = _sources(files, allow_empty=True)
        if not isinstance(allowed_paths, list) or len(allowed_paths) > MAX_FILES:
            raise RuntimeErrorSafe("子任务必须声明有界写入范围。")
        allowed = {_path(path) for path in allowed_paths}
        if not set(files).issubset(allowed):
            raise RuntimeErrorSafe("子 Agent 请求修改授权范围之外的文件。")
        return files

    async def stage_candidate(self, run_id, files, allowed_paths):
        """Write the immutable candidate before the caller publishes its pointer."""
        if self.store is None:
            raise SandboxIntegrityError("候选快照需要绑定运行数据库。")
        files = self._validated_patch(files, allowed_paths)
        # Match the observed source in the former on-disk workspace, whose
        # read_text calls normalized CRLF and CR. Published project runners
        # also compare against that normalized representation.
        files = {path: text.replace("\r\n", "\n").replace("\r", "\n") for path, text in files.items()}
        before = await self.read(run_id)
        after = _sources({**before, **files})
        contents = _json(after).encode("utf-8")
        identity = hashlib.sha256(contents).hexdigest()
        base = self._base(run_id)
        path = self._candidate_snapshot_path(base, identity)
        if path.exists():
            self._read_candidate_snapshot(base, identity)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
            try:
                with temporary.open("xb") as stream:
                    stream.write(contents)
                    stream.flush()
                    os.fsync(stream.fileno())
                self._check(path, base)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        if os.name != "nt":
            # Sync the directory entry even when reusing a blob left by a
            # process interrupted after the rename but before directory sync.
            for directory in (path.parent, base):
                descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        return {"before_sha256": _digest(_json(before)), "candidate_sha256": identity,
                "changed_files": _changed_file_digests(before, after, files),
                "snapshot": f"candidate_snapshots/{identity}.json"}

    async def apply(self, run_id, files, allowed_paths):
        if self._candidate_snapshot_id(run_id) is not None:
            raise SandboxIntegrityError("候选快照必须通过事务提交更新。")
        files = self._validated_patch(files, allowed_paths)
        before = await self.read(run_id)
        _sources({**before, **files})
        base = self._base(run_id)
        for path in files:
            self._check(base / "candidate" / path, base)
        before_record = await self._snapshot(run_id, "apply-before", {"requested_paths": sorted(files)})
        try:
            for path, content in files.items():
                self._write(base / "candidate" / path, content, base)
        except (Exception, asyncio.CancelledError) as exc:
            restored = True
            for path in files:
                try:
                    target = base / "candidate" / path
                    self._check(target, base)
                    if path in before:
                        self._write(target, before[path], base)
                    elif target.exists():
                        target.unlink()
                except Exception:
                    restored = False
            try:
                await self._snapshot(run_id, "apply-failed", {"rollback_completed": restored, "before_snapshot": before_record["snapshot"]})
            except (Exception, asyncio.CancelledError):
                restored = False
            if restored and isinstance(exc, asyncio.CancelledError):
                raise
            reason = "已恢复修改前候选。" if restored else "回滚未获确认；该运行必须停止并保留现场。"
            error_type = RuntimeErrorSafe if restored else SandboxIntegrityError
            raise error_type("子任务多文件写入失败；" + reason) from None
        before_sha256 = before_record["candidate_sha256"]
        after = None
        try:
            after = await self.read(run_id)
            changed_files = _changed_file_digests(before, after, files)
            applied = await self._snapshot(run_id, "applied", {"changed_paths": [item["path"] for item in changed_files],
                                                               "before_sha256": before_sha256}, sources=after)
            return {**applied, "before_sha256": before_sha256, "changed_files": changed_files}
        except (Exception, asyncio.CancelledError):
            if after == before or (after is None and not files):
                raise
            # Each source write returned normally. When rereading fails, record those writes
            # without claiming an observed fingerprint for the whole candidate.
            observed = files if after is None else after
            patch = {"state": "applied_evidence_unconfirmed", "before_candidate_sha256": before_sha256,
                     "candidate_sha256": _digest(_json(after)) if after is not None else None,
                     "files": _changed_file_digests(before, observed, files)}
            raise SandboxApplyEvidenceError(patch) from None

    def _stage_verification(self, stage, base, manifest, sources, suite_directory, result=None):
        """Mount only the bytes hashed for this execution, apart from the live workspace."""
        candidate, trusted, runner = (stage / name for name in ("candidate", "trusted", "runner"))
        for directory in (candidate, trusted, runner):
            directory.mkdir(mode=0o755)
        for name, content in sources.items():
            target = candidate / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="")
        private_suite = Path(suite_directory) if suite_directory is not None else base / "trusted"
        suite_file = private_suite / "test_acceptance.py"
        self._check(suite_file, private_suite)
        with suite_file.open("rb") as stream:
            suite = stream.read(MAX_FILE_BYTES + 1)
        if not suite or len(suite) > MAX_FILE_BYTES:
            raise RuntimeErrorSafe("冻结套件大小无效。")
        suite_hash = hashlib.sha256(suite).hexdigest()
        if suite_directory is None and suite_hash != manifest["acceptance_sha256"]:
            raise RuntimeErrorSafe("验证准备时发现冻结验收改变。")
        (trusted / "test_acceptance.py").write_bytes(suite)
        if result is not None:
            result.update(acceptance_sha256=suite_hash, suite_sha256=suite_hash,
                          runner_sha256=_digest(_json(manifest["runner_sha256"])))
        for name, expected in manifest["runner_sha256"].items():
            source = self._read_text(base / "runner" / name, base)
            if _digest(source) != expected:
                raise RuntimeErrorSafe("验证准备时发现冻结运行器改变。")
            (runner / name).write_text(source, encoding="utf-8", newline="")
        suite_mount = ((trusted, "/trusted") if suite_directory is None else
                       (trusted / "test_acceptance.py", "/root/.agentforge-private-suite.py"))
        return ((candidate, "/candidate"), suite_mount, (runner, "/runner"))

    async def test(self, run_id, *, verification_role=None, suite_directory=None, frozen_image=None,
                   nonce=None, command_timeout=40, save_private=None):
        started = time.monotonic()
        paired = verification_role is not None
        stage_sources = None
        if paired:
            if (verification_role not in ("ai_frozen", "maintainer")
                    or (verification_role == "maintainer") != (suite_directory is not None)
                    or not re.fullmatch(r"sha256:[a-f0-9]{64}", frozen_image or "")
                    or not re.fullmatch(r"[a-f0-9]{32}", nonce or "")
                    or type(command_timeout) not in (int, float) or not math.isfinite(command_timeout)
                    or command_timeout <= 0 or not callable(save_private)):
                raise SandboxIntegrityError("双套件验证调用参数无效。")
            deadline = started + min(40, command_timeout)
        else:
            if save_private is not None or suite_directory is not None or nonce is not None or frozen_image is not None:
                raise SandboxIntegrityError("独立验证角色缺失。")
            manifest = self._manifest(run_id)
            identity = self._candidate_snapshot_id(run_id)
            sources = self._read_candidate(self._base(run_id), identity)
            if identity is not None:
                stage_sources = sources
            snapshot = await self._snapshot(run_id, "validation-start", sources=sources)
            health = await self.runtime.health()
            nonce = uuid.uuid4().hex
        result = {"status": "blocked", "exit_code": None, "isolated": False, "stdout": "", "stderr": "",
                  "test_count": 0, "image": None, "container_invoked": False, "reason": ""}
        if paired:
            result.update(verification_role=verification_role, verification_kind="python")
        name = "agentforge-auto-" + uuid.uuid4().hex[:16]
        cancelled = False
        stage = None
        receipt_id = None
        try:
            if paired:
                manifest = self._manifest(run_id)
                stage_sources = await self.read(run_id)
                snapshot = await self._snapshot(run_id, "validation-start", sources=stage_sources)
                health = await self.runtime.health()
            result.update(candidate_sha256=snapshot["candidate_sha256"], hash=snapshot["candidate_sha256"],
                          acceptance_sha256=manifest["acceptance_sha256"], runner_sha256=manifest["runner_sha256"],
                          snapshot=snapshot["snapshot"])
            web = manifest.get("web")
            if web is not None:
                result.update(web_runtime_sha256=manifest["web_runtime_sha256"], dependency_id=web["dependency_id"],
                              lock_sha256=web["lock_sha256"], entrypoint=web["entrypoint"], verification_kind="http")
            if not health["sandbox"]["available"]:
                if paired:
                    result["reason_code"] = "runtime_unavailable"
                raise RuntimeErrorSafe(health["sandbox"]["reason"])
            base = self._base(run_id)
            mounts = ((base / "candidate", "/candidate"), (base / "trusted", "/trusted"), (base / "runner", "/runner"))
            if stage_sources is not None:
                stage = TemporaryDirectory(prefix="agentforge-validation-")
                mounts = self._stage_verification(Path(stage.name), base, manifest, stage_sources, suite_directory,
                                                  result if paired else None)
            image_id = await self._validation_image(manifest, frozen_image)
            result["image"] = image_id
            user = ["--user", "65534:65534"]
            if verification_role == "maintainer":
                # Only the trusted suite loader gets to switch candidate subprocesses
                # to an unprivileged identity. Docker's host and network limits remain.
                user = ["--user", "0:0", "--cap-add", "SETUID", "--cap-add", "SETGID",
                        "--cap-add", "KILL"]
            args = self.runtime._docker_command("run", "--rm", "--name", name, "--pull=never",
                       "--label", self._ownership_filter(), "--network", "none", "--read-only", "--cap-drop", "ALL",
                       "--security-opt", "no-new-privileges", "--memory", "128m", "--memory-swap", "128m", "--cpus", "1", "--pids-limit", "64",
                       *user, "--workdir", "/tmp", "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m")
            if web is not None:
                args.extend(["--tmpfs", "/data:rw,noexec,nosuid,size=1m,mode=1777", "--env", "AGENTFORGE_DATA_DIR=/data"])
            for source, target in mounts:
                mount = await self.runtime._mount_path(source)
                if "," in mount:
                    raise RuntimeErrorSafe("Docker 挂载路径含不支持的逗号。")
                args.extend(["--mount", f"type=bind,source={mount},target={target},readonly"])
            args.extend([image_id, "python", "-I", "-B", "/runner/runner.py", nonce])
            if web is not None:
                args.append(web["entrypoint"])
            timeout = 40
            if paired:
                args.append(verification_role)
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    result["reason_code"] = "wall_budget_exhausted"
                    raise RuntimeErrorSafe("剩余运行时限不足，未启动验证容器。")
            marker = self.runtime.data_dir / "validation-cleanup" / "launched"
            self._check(marker, self.runtime.data_dir)
            if not marker.exists():
                self._write(marker, "v1\n", self.runtime.data_dir)
            result["container_invoked"] = True
            code, out, err = await self.runtime._command(args, timeout=timeout)
            result.update(exit_code=code, stdout=out, stderr=err, isolated=code not in (125, 126, 127), status="failed")
            prefix = "AGENTFORGE_AUTONOMOUS="
            attestations = []
            for line in out.splitlines():
                if line.startswith(prefix):
                    try:
                        attestations.append(json.loads(line[len(prefix):]))
                    except ValueError:
                        if paired:
                            attestations.append(None)
            attestation = attestations[0] if len(attestations) == 1 else {}
            if not isinstance(attestation, dict):
                attestation = {}
            count = attestation.get("tests")
            valid_web_receipt = web is None or (
                attestation.get("verification_kind") == "http"
                and type(attestation.get("http_requests")) is int and 0 <= attestation["http_requests"] <= 64
                and "startup_error" in attestation and "server_exit_code" in attestation
                and (attestation.get("passed") is not True or (
                    attestation["http_requests"] > 0 and attestation["startup_error"] is None
                    and attestation["server_exit_code"] is None)))
            if paired and web is not None and valid_web_receipt:
                valid_web_receipt = (attestation["http_requests"] > 0 and attestation["startup_error"] is None
                                     and attestation["server_exit_code"] is None)
            if (attestation.get("nonce") == nonce and type(count) is int and count > 0
                    and type(attestation.get("discovered")) is int and attestation["discovered"] == count
                    and type(attestation.get("passed")) is bool and valid_web_receipt
                    and (not paired or attestation.get("verification_role") == verification_role)):
                result["test_count"] = count
                result["attestation"] = attestation
                if code == 0 and attestation["passed"]:
                    result["status"] = "passed"
                elif not (code == 1 and attestation["passed"] is False):
                    result.update(status="blocked", isolated=False, reason="验收回执与容器退出状态矛盾。")
            if not result["isolated"]:
                result.update(status="blocked", reason="容器启动失败；未完成隔离验收。")
                if paired:
                    result["reason_code"] = "runtime_failure"
            elif not result.get("attestation"):
                result.update(status="blocked", isolated=False, reason="独立验收缺少有效且非空的完整测试回执。")
                if paired:
                    result["reason_code"] = "evidence_mismatch"
            # A host-side edit during the container run invalidates the result.
            if await self.fingerprint(run_id) != result["candidate_sha256"]:
                result.update(status="blocked", reason="候选在验证期间变化；本次结果不能用于完成判定。")
                if paired:
                    result["reason_code"] = "candidate_changed"
        except TimeoutError:
            result.update(status="blocked", isolated=False, completion_unknown=bool(result["container_invoked"]),
                          reason="Docker 命令超时；隔离验收执行状态未获完整确认。")
            if paired:
                result["reason_code"] = "runtime_timeout"
        except asyncio.CancelledError:
            cancelled = True
        except (OSError, RuntimeErrorSafe) as exc:
            result.update(status="blocked", reason=str(exc))
            if paired:
                result.setdefault("reason_code", "runtime_failure")
        finally:
            if result["container_invoked"]:
                cleanup = asyncio.create_task(self._cleanup_validation_containers(name))
                try:
                    result["cleanup"] = await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
                    # The owning engine sends a single cancellation to verification.
                    result["cleanup"] = await asyncio.shield(cleanup)
            if cancelled:
                result.update(status="blocked", isolated=False, completion_unknown=True,
                              reason="隔离验收被取消；执行是否完成未知。")
            elif result.get("cleanup", {}).get("status") == "unknown" and result["status"] == "passed":
                result.update(status="blocked", reason="隔离测试已通过，但容器清理未获确认。")
            if stage is not None:
                try:
                    stage.cleanup()
                except OSError:
                    result.update(status="blocked", reason_code="staging_cleanup_failed")
            if paired:
                if cancelled:
                    result["reason_code"] = "cancelled"
                elif result.get("cleanup", {}).get("status") == "unknown":
                    result.update(status="blocked", reason_code="cleanup_unconfirmed")
                receipt_id = self._save_private_result(result, started, save_private)
            else:
                await self._save_result(run_id, result, started)
        if cancelled:
            raise VerificationCancelled(result, receipt_id=receipt_id)
        return receipt_id if paired else result

    @staticmethod
    def _save_private_result(result, started, save_private):
        result["duration_ms"] = round((time.monotonic() - started) * 1000)
        try:
            receipt_id = save_private(result)
            if not isinstance(receipt_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", receipt_id):
                raise ValueError()
        except (Exception, asyncio.CancelledError):
            raise SandboxIntegrityError("无法安全持久化双套件验收回执。") from None
        return receipt_id

    async def _save_result(self, run_id, result, started):
        result["duration_ms"] = round((time.monotonic() - started) * 1000)
        base = self._base(run_id)
        filename = f"{time.time_ns()}-validation-result-{uuid.uuid4().hex[:8]}.json"
        result["result_record"] = "evidence/" + filename
        self._write(base / "evidence" / filename, _json(result), base)
