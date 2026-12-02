"""Byte-preserving local workspaces, isolated candidates and recoverable delivery.

This module never imports project code. Source directories are read-only until an
explicit, fingerprint-checked apply. Legacy snapshot stores are not modified.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import difflib
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import subprocess
import threading
from uuid import uuid4


DEFAULT_EXCLUSIONS = ["node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
                      ".mypy_cache", ".ruff_cache", "dist", "build", "coverage", ".next", ".npm-cache"]
INTERNAL_EXCLUSIONS = {".git", ".agentforge", ".env", ".env.local", ".env.production"}
MAX_FILES = 100000
MAX_BYTES = 2 * 1024 ** 3
MAX_TOOL_BYTES = 2 * 1024 ** 2
MAX_READ_RESPONSE_BYTES = 16000
_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.I)


class WorkspaceError(ValueError):
    def __init__(self, code, message, status=422, details=None):
        super().__init__(message)
        self.code, self.status, self.details = code, status, details or {}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _fingerprint(manifest):
    return _hash(_json({path: value["sha256"] for path, value in sorted(manifest.items())}).encode())


def _link(path):
    try:
        info = path.lstat()
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    except FileNotFoundError:
        return False


def _relative(value, *, empty=False):
    if not isinstance(value, str) or "\x00" in value:
        raise WorkspaceError("invalid_path", "路径必须为相对文本路径。")
    value = value.replace("\\", "/")
    if empty and value in ("", "."):
        return ""
    parts = value.split("/")
    if (not value or value.startswith("/") or any(p in ("", ".", "..") or ":" in p
            or p.endswith((".", " ")) or _RESERVED.fullmatch(p) for p in parts)):
        raise WorkspaceError("invalid_path", "路径越界、保留名称或路径段无效。")
    return PurePosixPath(value).as_posix()


def _inside(path, root):
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def _safe(root, relative="", *, must_exist=False):
    relative = _relative(relative, empty=True)
    if _link(root):
        raise WorkspaceError("link_boundary", "工作区根不能是符号链接或 junction。", 409)
    current = root
    for part in PurePosixPath(relative).parts:
        current = current / part
        if _link(current):
            raise WorkspaceError("link_boundary", "不能访问符号链接或 junction 的目标。", 409,
                                 {"path": relative})
    if not _inside(current, root):
        raise WorkspaceError("path_escape", "路径超出工作区。", 409)
    if must_exist and not current.exists():
        raise WorkspaceError("file_missing", "文件或目录不存在。", 404, {"path": relative})
    return current


def _atomic_write(path: Path, data: bytes, mode: int | None = None):
    """Single-file replace boundary, deliberately injectable by independent QA."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(".agentforge-" + uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temporary, stat.S_IMODE(mode))
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(_json(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _decode(data):
    if data.startswith(b"\xff\xfe"):
        encoding = "utf-16-le"
    elif data.startswith(b"\xfe\xff"):
        encoding = "utf-16-be"
    elif data.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    elif b"\x00" in data:
        return None, None
    else:
        encoding = "utf-8"
    try:
        payload = data[2:] if encoding in ("utf-16-le", "utf-16-be") else data
        text = payload.decode(encoding)
    except UnicodeError:
        try:
            encoding, text = "gb18030", data.decode("gb18030")
        except UnicodeError:
            return None, None
    if any(ord(c) < 32 and c not in "\r\n\t\f\b" for c in text):
        return None, None
    return text, encoding


def _metadata(data, mode):
    text, encoding = _decode(data)
    return {"sha256": _hash(data), "size": len(data), "binary": text is None,
            "encoding": encoding, "newline": "\r\n" if text is not None and "\r\n" in text else "\n",
            "mode": stat.S_IMODE(mode)}


def _rules(value):
    if not isinstance(value, list) or len(value) > 100 or any(
            not isinstance(item, str) or not item or len(item) > 300 or "\x00" in item for item in value):
        raise WorkspaceError("invalid_rules", "排除规则必须为最多 100 个非空字符串。")
    return list(dict.fromkeys(value))


class LocalWorkspaceStore:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).absolute()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if _link(self.data_dir):
            raise WorkspaceError("link_boundary", "运行数据目录不能是链接。", 409)
        self.path = self.data_dir / "local-workspaces.sqlite3"
        self._lock = threading.RLock()
        with self._db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise WorkspaceError("schema_too_new", "本地工作区数据库版本高于当前软件。", 409)
            db.executescript("""
                CREATE TABLE IF NOT EXISTS local_workspaces(id TEXT PRIMARY KEY, real_root TEXT UNIQUE, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS local_runs(id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, request_key TEXT, body TEXT NOT NULL,
                    UNIQUE(workspace_id,request_key));
                CREATE TABLE IF NOT EXISTS local_events(id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL,body TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS local_events_run ON local_events(run_id,id);
                PRAGMA user_version=1;
            """)

    @contextmanager
    def _db(self):
        connection = sqlite3.connect(self.path, timeout=15)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _root(self, workspace):
        root = Path(workspace["root"])
        if not root.is_dir():
            raise WorkspaceError("workspace_missing", "关联目录不存在或已经移动。", 409)
        if _link(root) or os.path.normcase(str(root.resolve())) != workspace["real_root"]:
            raise WorkspaceError("workspace_changed", "关联目录的真实位置已经变化。", 409)
        return _safe(root, must_exist=True)

    def _excluded(self, relative, workspace):
        parts = PurePosixPath(relative).parts
        if any(part.casefold() in INTERNAL_EXCLUSIONS or part.casefold().startswith(".env.")
               and part.casefold() not in (".env.example", ".env.sample", ".env.template") for part in parts):
            return True
        candidate = Path(workspace["root"]) / relative
        if _inside(candidate, self.data_dir):
            return True
        if any(relative == ignored.rstrip("/") or relative.startswith(ignored.rstrip("/") + "/")
               for ignored in workspace.get("git_ignored", [])):
            return True
        return any(fnmatch.fnmatchcase(relative.casefold(), rule.casefold())
                   or any(fnmatch.fnmatchcase(part.casefold(), rule.casefold()) for part in parts)
                   for rule in workspace["exclusions"])

    def register(self, path, name=None, exclusions=None):
        if not isinstance(path, str) or not path.strip() or not Path(path).is_absolute():
            raise WorkspaceError("invalid_root", "请提供本机绝对目录路径。")
        root = Path(path).absolute()
        if not root.is_dir():
            raise WorkspaceError("workspace_missing", "目录不存在或不可访问。", 422)
        # Ancestor reparse points are rejected as well as a linked leaf root.
        for ancestor in (root, *root.parents):
            if _link(ancestor):
                raise WorkspaceError("link_boundary", "目录路径不能经过符号链接或 junction。", 409)
        real = os.path.normcase(str(root.resolve()))
        try:
            with os.scandir(root):
                pass
        except OSError:
            raise WorkspaceError("workspace_inaccessible", "没有读取目录的权限。", 422) from None
        if name is not None and (not isinstance(name, str) or not name.strip() or len(name) > 120):
            raise WorkspaceError("invalid_name", "项目名称应为 1 至 120 字符。")
        with self._lock, self._db() as db:
            prior = db.execute("SELECT body FROM local_workspaces WHERE real_root=?", (real,)).fetchone()
            if prior:
                value = json.loads(prior[0])
                value["last_opened_at"] = _now()
                db.execute("UPDATE local_workspaces SET body=? WHERE id=?", (_json(value), value["id"]))
                return value
            value = {"id": uuid4().hex, "root": str(root), "real_root": real, "name": name or root.name or str(root),
                     "kind": "git" if self._git_root(root) else "directory", "exclusions": _rules(
                         DEFAULT_EXCLUSIONS if exclusions is None else exclusions),
                     "created_at": _now(), "last_opened_at": _now(), "available": True, "schema_version": 1}
            db.execute("INSERT INTO local_workspaces VALUES(?,?,?)", (value["id"], real, _json(value)))
            return value

    @staticmethod
    def _git_root(root):
        try:
            result = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root), "rev-parse", "--show-toplevel"],
                                    capture_output=True, timeout=5, encoding="utf-8", errors="replace")
            return result.returncode == 0 and Path(result.stdout.strip()).resolve() == root.resolve()
        except (OSError, subprocess.TimeoutExpired):
            return False

    def get_workspace(self, workspace_id):
        with self._db() as db:
            row = db.execute("SELECT body FROM local_workspaces WHERE id=?", (workspace_id,)).fetchone()
        if not row:
            raise WorkspaceError("workspace_not_found", "本地项目不存在。", 404)
        value = json.loads(row[0])
        try:
            root = self._root(value)
            value["available"] = True
            value["git_ignored"] = self._git_ignored(root) if value["kind"] == "git" else []
        except WorkspaceError as exc:
            value.update(available=False, unavailable_reason=exc.code)
        return value

    @staticmethod
    def _git_ignored(root):
        try:
            result = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root), "ls-files", "--others", "--ignored",
                                     "--exclude-standard", "--directory", "-z"], capture_output=True,
                                    timeout=10, encoding="utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired):
            raise WorkspaceError("git_unavailable", "无法读取 Git 忽略规则。", 409) from None
        if result.returncode:
            raise WorkspaceError("git_failed", "无法读取 Git 忽略规则。", 409)
        return [path for path in result.stdout.split("\x00") if path]

    def list_workspaces(self):
        with self._db() as db:
            ids = [row[0] for row in db.execute("SELECT id FROM local_workspaces")]
        return sorted([self.get_workspace(identity) for identity in ids],
                      key=lambda item: item["last_opened_at"], reverse=True)

    def update_rules(self, workspace_id, exclusions):
        value = self.get_workspace(workspace_id)
        value["exclusions"] = _rules(exclusions)
        with self._lock, self._db() as db:
            db.execute("UPDATE local_workspaces SET body=? WHERE id=?", (_json(value), workspace_id))
        return value

    def _walk(self, workspace, root=None):
        root = root or self._root(workspace)
        stack, skipped, paths = [""], [], []
        while stack:
            relative = stack.pop()
            directory = _safe(root, relative, must_exist=True)
            try:
                entries = sorted(os.scandir(directory), key=lambda item: item.name.casefold())
            except OSError:
                raise WorkspaceError("workspace_inaccessible", "目录扫描失败。", 409,
                                     {"path": relative}) from None
            for entry in entries:
                path = (PurePosixPath(relative) / entry.name).as_posix()
                if self._excluded(path, workspace):
                    skipped.append({"path": path, "reason": "excluded"})
                elif _link(Path(entry.path)):
                    skipped.append({"path": path, "reason": "link"})
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    paths.append(path)
                    if len(paths) > MAX_FILES:
                        raise WorkspaceError("workspace_limit", "目录超过 100000 文件扫描预算。", 409)
                else:
                    skipped.append({"path": path, "reason": "special_file"})
        return sorted(paths), skipped

    @staticmethod
    def _page(cursor, limit, maximum=500):
        try:
            if isinstance(cursor, bool) or isinstance(limit, bool):
                raise ValueError
            cursor, limit = int(cursor or 0), int(limit)
        except (TypeError, ValueError):
            raise WorkspaceError("invalid_pagination", "分页参数无效。") from None
        if cursor < 0 or not 1 <= limit <= maximum:
            raise WorkspaceError("invalid_pagination", "分页范围无效。")
        return cursor, limit

    def tree(self, workspace_id, path="", cursor=0, limit=200, run_id=None):
        workspace = self.get_workspace(workspace_id)
        if run_id:
            run = self.get_run(run_id)
            if run["workspace_id"] != workspace_id:
                raise WorkspaceError("workspace_mismatch", "候选不属于此项目。", 409)
            workspace = self._run_workspace(run)
            root = self.candidate_dir(run_id)
        else:
            root = self._root(workspace)
        path = _relative(path, empty=True)
        if path and self._excluded(path, workspace):
            raise WorkspaceError("excluded_path", "该目录已被排除。", 409)
        directory = _safe(root, path, must_exist=True)
        if not directory.is_dir():
            raise WorkspaceError("not_directory", "路径不是目录。")
        cursor, limit = self._page(cursor, limit)
        entries, skipped = [], []
        try:
            for item in sorted(os.scandir(directory), key=lambda entry: entry.name.casefold()):
                relative = (PurePosixPath(path) / item.name).as_posix()
                if self._excluded(relative, workspace):
                    skipped.append({"path": relative, "reason": "excluded"})
                    continue
                is_link = _link(Path(item.path))
                entries.append({"path": relative, "name": item.name,
                                "type": "link" if is_link else "directory" if item.is_dir(follow_symlinks=False) else "file",
                                "size": item.stat(follow_symlinks=False).st_size})
        except OSError:
            raise WorkspaceError("workspace_inaccessible", "无法读取目录。", 409) from None
        return {"entries": entries[cursor:cursor + limit], "next_cursor": cursor + limit if cursor + limit < len(entries) else None,
                "truncated": cursor + limit < len(entries), "exclusions": workspace["exclusions"],
                "internal_exclusions": sorted(INTERNAL_EXCLUSIONS), "skipped": skipped}

    def read_file(self, workspace_id, path, start_line=1, end_line=200, run_id=None, start_column=0):
        workspace = self.get_workspace(workspace_id)
        if run_id:
            run = self.get_run(run_id)
            if run["workspace_id"] != workspace_id:
                raise WorkspaceError("workspace_mismatch", "候选不属于此项目。", 409)
            root = self.candidate_dir(run_id)
            workspace = self._run_workspace(run)
        else:
            root = self._root(workspace)
        path = _relative(path)
        if self._excluded(path, workspace):
            raise WorkspaceError("excluded_path", "文件已被排除。", 409)
        source = _safe(root, path, must_exist=True)
        if not source.is_file():
            raise WorkspaceError("not_file", "路径不是普通文件。")
        if type(start_line) is not int or type(end_line) is not int or not 1 <= start_line <= end_line or end_line - start_line >= 400:
            raise WorkspaceError("invalid_lines", "一次最多读取 400 行，行号从 1 开始。")
        if type(start_column) is not int or start_column < 0:
            raise WorkspaceError("invalid_column", "起始列应为非负整数。")
        try:
            data = source.read_bytes()
        except OSError:
            raise WorkspaceError("file_inaccessible", "文件无法读取。", 409) from None
        metadata = _metadata(data, source.stat().st_mode)
        text, _ = _decode(data)
        result = {"path": path, **metadata, "content": "", "start_line": start_line, "end_line": 0,
                  "total_lines": 0, "truncated": False, "next_start_line": None,
                  "start_column": start_column, "next_start_column": 0, "executed_code": False}
        if text is None:
            return result
        lines = text.splitlines()
        selected = lines[start_line - 1:end_line]
        if selected:
            selected[0] = selected[0][start_column:]
        content = "\n".join(selected)
        encoded = content.encode("utf-8")
        fragment = encoded[:MAX_READ_RESPONSE_BYTES].decode("utf-8", errors="ignore")
        result.update(content=fragment,
                      end_line=min(end_line, len(lines)), total_lines=len(lines),
                      truncated=end_line < len(lines) or len(encoded) > MAX_READ_RESPONSE_BYTES,
                      next_start_line=end_line + 1 if end_line < len(lines) else None)
        if len(encoded) > MAX_READ_RESPONSE_BYTES:
            newlines = fragment.count("\n")
            result.update(end_line=start_line + newlines, next_start_line=start_line + newlines,
                          next_start_column=(start_column if not newlines else 0) + len(fragment.rsplit("\n", 1)[-1]),
                          truncation_reason="response_bytes")
        elif result["truncated"]:
            result["truncation_reason"] = "line_range"
        return result

    def search(self, workspace_id, query, mode="content", path="", cursor=0, limit=50, run_id=None):
        if not isinstance(query, str) or not 1 <= len(query) <= 200 or mode not in ("content", "filename"):
            raise WorkspaceError("invalid_search", "搜索需要 1 至 200 字符和 content/filename 模式。")
        workspace = self.get_workspace(workspace_id)
        if run_id:
            run = self.get_run(run_id)
            if run["workspace_id"] != workspace_id:
                raise WorkspaceError("workspace_mismatch", "候选不属于此项目。", 409)
            root = self.candidate_dir(run_id)
            workspace = self._run_workspace(run)
        else:
            root = self._root(workspace)
        prefix = _relative(path, empty=True)
        cursor, limit = self._page(cursor, limit, 200)
        paths, skipped = self._walk(workspace, root)
        matches, index = [], 0
        found_more = False
        for relative in paths:
            if prefix and relative != prefix and not relative.startswith(prefix + "/"):
                continue
            if mode == "filename":
                rows = [(None, relative)] if query.casefold() in relative.casefold() else []
            else:
                source = _safe(root, relative, must_exist=True)
                if source.stat().st_size > MAX_TOOL_BYTES:
                    skipped.append({"path": relative, "reason": "search_file_budget"})
                    continue
                text, _ = _decode(source.read_bytes())
                rows = [(number, line[:500]) for number, line in enumerate((text or "").splitlines(), 1)
                        if query.casefold() in line.casefold()]
            for line, content in rows:
                if index >= cursor:
                    if len(matches) == limit:
                        found_more = True
                        break
                    matches.append({"path": relative, "line": line, "text": content})
                index += 1
            if found_more:
                break
        return {"matches": matches, "truncated": found_more, "next_cursor": cursor + limit if found_more else None,
                "skipped": skipped, "executed_code": False}

    def git_status(self, workspace_id, include_diff=False):
        """Bounded metadata only; project source requires a named git_diff page."""
        if include_diff is not False:
            raise WorkspaceError("diff_requires_path", "请使用 git_diff 指定单个文件和分页范围。")
        workspace = self.get_workspace(workspace_id)
        root = self._root(workspace)
        if not self._git_root(root):
            return {"kind": "directory", "status": "", "head": None, "diff": "", "truncated": False,
                    "source": "original_git", "metadata_only": True}
        result = {"kind": "git", "truncated": False, "diff": "", "source": "original_git", "metadata_only": True}
        prefix = ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-C", str(root)]
        for key, argv in (("status", ["status", "--porcelain=v1", "--untracked-files=all"]),
                          ("head", ["rev-parse", "--verify", "HEAD"])):
            try:
                value = subprocess.run([*prefix, *argv], capture_output=True,
                                       timeout=10, encoding="utf-8", errors="replace")
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise WorkspaceError("git_unavailable", "Git 查询失败：" + type(exc).__name__, 409) from None
            if value.returncode and key != "head":
                raise WorkspaceError("git_failed", "Git 查询失败。", 409, {"command": argv, "exit_code": value.returncode})
            if key == "head":
                result["head"] = value.stdout.strip() if value.returncode == 0 else None
            else:
                encoded = value.stdout.encode("utf-8")
                result["status"] = encoded[:MAX_READ_RESPONSE_BYTES].decode("utf-8", errors="ignore").rstrip()
                result["truncated"] = len(encoded) > MAX_READ_RESPONSE_BYTES
                result["status_bytes_total"] = len(encoded)
        return result

    def git_diff(self, workspace_id, path, cursor=0, limit=12000):
        """Original Git HEAD-to-worktree diff for exactly one literal path.

        Cursor/limit count Unicode characters. A page is additionally capped at
        16000 UTF-8 bytes and next_cursor uses the actual returned character count.
        """
        workspace = self.get_workspace(workspace_id)
        root = self._root(workspace)
        path = _relative(path)
        if self._excluded(path, workspace):
            raise WorkspaceError("excluded_path", "不能读取排除文件的 Git 差异。", 409)
        target = _safe(root, path)
        if target.exists() and not target.is_file():
            raise WorkspaceError("not_file", "Git 差异需要单个文件路径。")
        cursor, limit = self._page(cursor, limit, MAX_READ_RESPONSE_BYTES)
        if not self._git_root(root):
            raise WorkspaceError("not_git", "该工作区不是 Git 项目。", 409)
        prefix = ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-C", str(root)]
        try:
            head = subprocess.run([*prefix, "rev-parse", "--verify", "HEAD"], capture_output=True,
                                  timeout=10, encoding="utf-8", errors="replace")
            base = "HEAD" if head.returncode == 0 else "index"
            arguments = [*prefix, "diff", "--no-ext-diff", "--no-textconv"]
            if base == "HEAD":
                arguments.append("HEAD")
            value = subprocess.run([*arguments, "--", path], capture_output=True,
                                   timeout=15, encoding="utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkspaceError("git_unavailable", "Git 差异查询失败：" + type(exc).__name__, 409) from None
        if value.returncode:
            raise WorkspaceError("git_failed", "Git 差异查询失败。", 409, {"exit_code": value.returncode})
        text = value.stdout
        fragment = text[cursor:cursor + limit].encode("utf-8")[:MAX_READ_RESPONSE_BYTES].decode("utf-8", errors="ignore")
        end = cursor + len(fragment)
        return {"kind": "git", "source": "original_git", "path": path, "base": base,
                "diff": fragment, "start_cursor": cursor, "end_cursor": end,
                "next_cursor": end if end < len(text) else None, "truncated": end < len(text),
                "total_characters": len(text), "diff_sha256": _hash(text.encode("utf-8")),
                "head": head.stdout.strip() if head.returncode == 0 else None,
                "encoding": "utf-8", "decoding_policy": "replace"}

    def _manifest(self, workspace, root):
        paths, skipped = self._walk(workspace, root)
        manifest, total, seen = {}, 0, set()
        for relative in paths:
            if relative.casefold() in seen:
                raise WorkspaceError("case_collision", "目录中存在大小写碰撞。", 409)
            seen.add(relative.casefold())
            source = _safe(root, relative, must_exist=True)
            data = source.read_bytes()
            total += len(data)
            if total > MAX_BYTES:
                raise WorkspaceError("workspace_limit", "候选超过 2 GiB 字节预算。", 409)
            manifest[relative] = _metadata(data, source.stat().st_mode)
        return manifest, skipped

    def create_run(self, workspace_id, requirement, idempotency_key=None, *, run_id=None, **fields):
        if not isinstance(requirement, str) or not 1 <= len(requirement.strip()) <= 8000:
            raise WorkspaceError("invalid_requirement", "需求应为 1 至 8000 字符。")
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 100):
            raise WorkspaceError("invalid_idempotency_key", "请求幂等键应为 1 至 100 字符。")
        if run_id is not None and (not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id)):
            raise WorkspaceError("invalid_run_id", "内部运行身份无效。")
        with self._lock:
            workspace = self.get_workspace(workspace_id)
            source = self._root(workspace)
            if idempotency_key:
                with self._db() as db:
                    prior = db.execute("SELECT body FROM local_runs WHERE workspace_id=? AND request_key=?",
                                       (workspace_id, idempotency_key)).fetchone()
                if prior:
                    run = json.loads(prior[0])
                    if run["requirement"] != requirement.strip():
                        raise WorkspaceError("idempotency_conflict", "此请求键已用于其他需求。", 409)
                    return run
            identity = run_id or uuid4().hex
            base = self.data_dir / "local-runs" / identity
            with self._db() as db:
                prior_identity = db.execute("SELECT id FROM local_runs WHERE id=?", (identity,)).fetchone()
            if prior_identity or base.exists():
                raise WorkspaceError("run_identity_conflict", "运行身份或候选目录已存在，未覆盖。", 409)
            candidate, baseline = base / "candidate", base / "baseline"
            candidate.mkdir(parents=True)
            baseline.mkdir()
            run = {"id": identity, "workspace_id": workspace_id, "root": str(source), "candidate_path": str(candidate),
                   "baseline_path": str(baseline), "requirement": requirement.strip(), "status": "preparing",
                   "created_at": _now(), "updated_at": _now(), "tasks": [], "commands": [], "messages": [],
                   "model_calls": [], "unknown_settlement": False, "allow_commands": False,
                   "verified_fingerprint": None, "applied": False, "baseline_ready": False, "schema_version": 1,
                   "exclusions": workspace["exclusions"], "git_ignored": workspace.get("git_ignored", []), **fields}
            # Identity and owned paths cannot be supplied by the caller.
            run.update(id=identity, workspace_id=workspace_id, root=str(source), candidate_path=str(candidate), baseline_path=str(baseline))
            with self._db() as db:
                db.execute("INSERT INTO local_runs VALUES(?,?,?,?)", (identity, workspace_id, idempotency_key, _json(run)))
            self.event(identity, "created", "已保存需求，准备独立候选")
            try:
                manifest, skipped = self._manifest(workspace, source)
                for relative, meta in manifest.items():
                    original = _safe(source, relative, must_exist=True)
                    data = original.read_bytes()
                    if _hash(data) != meta["sha256"]:
                        raise WorkspaceError("baseline_changed", "复制过程中原文件发生变化。", 409, {"path": relative})
                    _atomic_write(_safe(candidate, relative), data, meta["mode"])
                    _atomic_write(_safe(baseline, relative), data, meta["mode"])
                current, _ = self._manifest(workspace, source)
                if _fingerprint(current) != _fingerprint(manifest):
                    raise WorkspaceError("baseline_changed", "建立候选时原目录发生变化。", 409)
                fingerprint = _fingerprint(manifest)
                run = self.update_run(identity, status="queued", baseline_ready=True, baseline_manifest=manifest, fingerprint=fingerprint,
                                      baseline_fingerprint=fingerprint, baseline_git=self.git_status(workspace_id), skipped=skipped)
                self.event(identity, "workspace_baseline", "已冻结真实目录字节基线", fingerprint=fingerprint,
                           file_count=len(manifest), skipped=skipped)
                return run
            except BaseException as exc:
                self.update_run(identity, status="failed", error=type(exc).__name__ + ": " + str(exc))
                self.event(identity, "error", "候选建立失败，未发送模型请求", error_type=type(exc).__name__)
                raise

    def find_run(self, workspace_id, idempotency_key):
        """Read-only replay lookup; callers perform this before capacity admission."""
        with self._db() as db:
            row = db.execute("SELECT body FROM local_runs WHERE workspace_id=? AND request_key=?",
                             (workspace_id, idempotency_key)).fetchone()
        return json.loads(row[0]) if row else None

    def get_run(self, run_id):
        with self._db() as db:
            row = db.execute("SELECT body FROM local_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise WorkspaceError("run_not_found", "本地运行不存在。", 404)
        return json.loads(row[0])

    def list_runs(self, workspace_id=None):
        with self._db() as db:
            rows = db.execute("SELECT body FROM local_runs" + (" WHERE workspace_id=?" if workspace_id else ""),
                              (workspace_id,) if workspace_id else ()).fetchall()
        return sorted([json.loads(row[0]) for row in rows], key=lambda run: run["created_at"], reverse=True)

    def update_run(self, run_id, **fields):
        with self._lock, self._db() as db:
            row = db.execute("SELECT body FROM local_runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise WorkspaceError("run_not_found", "本地运行不存在。", 404)
            run = json.loads(row[0])
            if any(key in fields and fields[key] != run.get(key) for key in ("id", "workspace_id", "root", "candidate_path", "baseline_path")):
                raise WorkspaceError("immutable_identity", "不能修改运行身份或工作目录。", 409)
            run.update(fields, updated_at=_now())
            db.execute("UPDATE local_runs SET body=? WHERE id=?", (_json(run), run_id))
            return run

    def event(self, run_id, type, message="", agent_id=None, task_id=None, **data):
        self.get_run(run_id)
        nested = data.pop("data", None)
        if isinstance(nested, dict):
            data = {**nested, **data}
        value = {"run_id": run_id, "type": type, "message": message, "agent_id": agent_id,
                 "task_id": task_id, "node_id": task_id or agent_id, "data": {"schema": "local-workspace-event@1", **data},
                 "timestamp": _now()}
        with self._lock, self._db() as db:
            cursor = db.execute("INSERT INTO local_events(run_id,body) VALUES(?,?)", (run_id, _json(value)))
            value["id"] = cursor.lastrowid
        return value

    def events(self, run_id, after=0):
        self.get_run(run_id)
        with self._db() as db:
            rows = db.execute("SELECT id,body FROM local_events WHERE run_id=? AND id>? ORDER BY id", (run_id, after)).fetchall()
        return [{**json.loads(body), "id": identity} for identity, body in rows]

    def candidate_dir(self, run_id):
        run = self.get_run(run_id)
        expected = self.data_dir / "local-runs" / run_id / "candidate"
        if Path(run["candidate_path"]).absolute() != expected.absolute() or not _inside(expected, self.data_dir):
            raise WorkspaceError("candidate_boundary", "候选路径无效。", 409)
        return _safe(self.data_dir, expected.relative_to(self.data_dir).as_posix(), must_exist=True)

    def _run_workspace(self, run):
        workspace = self.get_workspace(run["workspace_id"])
        return {**workspace, "exclusions": run["exclusions"], "git_ignored": run.get("git_ignored", [])}

    def change(self, run_id, operations, agent_id="main", task_id=None):
        if not isinstance(operations, list) or not 1 <= len(operations) <= 100:
            raise WorkspaceError("invalid_operations", "修改需要 1 至 100 个操作。")
        with self._lock:
            run = self.get_run(run_id)
            if run.get("applied") or run.get("application", {}).get("state") in ("writing", "needs_recovery"):
                raise WorkspaceError("run_immutable", "已应用或待恢复的候选不能修改。", 409)
            root = self.candidate_dir(run_id)
            workspace = self._run_workspace(run)
            manifest, _ = self._manifest(workspace, root)
            virtual, originals, affected = {}, {}, set()

            def read(relative):
                if relative not in virtual:
                    file = _safe(root, relative)
                    virtual[relative] = file.read_bytes() if file.is_file() else None
                    originals[relative] = virtual[relative]
                return virtual[relative]

            for operation in operations:
                if not isinstance(operation, dict):
                    raise WorkspaceError("invalid_operation", "修改操作应为对象。")
                kind = operation.get("type", operation.get("op"))
                path = _relative(operation.get("path"))
                if self._excluded(path, workspace):
                    raise WorkspaceError("excluded_path", "不能修改排除路径。", 409)
                previous = read(path)
                if operation.get("expected_sha256") is not None and operation["expected_sha256"] != (_hash(previous) if previous is not None else None):
                    raise WorkspaceError("candidate_conflict", "修改前字节哈希不一致。", 409, {"path": path})
                if kind == "create":
                    if previous is not None or _safe(root, path).exists():
                        raise WorkspaceError("file_exists", "新增文件已存在。", 409, {"path": path})
                    virtual[path] = self._content(operation, None, None)
                elif kind == "edit":
                    if previous is None:
                        raise WorkspaceError("file_missing", "待编辑文件不存在。", 404)
                    text, encoding = _decode(previous)
                    if text is None:
                        raise WorkspaceError("binary_edit", "二进制或未知编码文件不能使用文本编辑。")
                    virtual[path] = self._content(operation, text, encoding)
                elif kind == "delete":
                    if previous is None:
                        raise WorkspaceError("file_missing", "待删除文件不存在。", 404)
                    virtual[path] = None
                elif kind == "rename":
                    target = _relative(operation.get("new_path"))
                    if self._excluded(target, workspace):
                        raise WorkspaceError("excluded_path", "不能重命名到排除路径。", 409)
                    if previous is None or read(target) is not None or _safe(root, target).exists():
                        raise WorkspaceError("rename_conflict", "重命名源缺失或目标已存在。", 409)
                    virtual[target], virtual[path] = previous, None
                    affected.add(target)
                else:
                    raise WorkspaceError("invalid_operation", "支持 create/edit/delete/rename。")
                affected.add(path)
            keys = {path.casefold(): path for path in manifest if path not in affected}
            for path, value in virtual.items():
                if value is not None:
                    if path.casefold() in keys and keys[path.casefold()] != path:
                        raise WorkspaceError("case_collision", "修改产生大小写碰撞。", 409)
                    keys[path.casefold()] = path
            operation_id = uuid4().hex
            self.event(run_id, "patch_prepared", "已记录候选修改计划", agent_id, task_id,
                       operation_id=operation_id, operations=operations, paths=sorted(affected))
            self.update_run(run_id, verified_fingerprint=None, review=None)
            written = []
            try:
                for path in sorted(affected):
                    target = _safe(root, path)
                    if virtual[path] is None:
                        if target.exists():
                            target.unlink()
                    else:
                        _atomic_write(target, virtual[path], manifest.get(path, {}).get("mode"))
                    written.append(path)
            except BaseException as exc:
                for path in reversed(written):
                    target = _safe(root, path)
                    if originals.get(path) is None:
                        if target.exists():
                            target.unlink()
                    else:
                        _atomic_write(target, originals[path], manifest.get(path, {}).get("mode"))
                self.event(run_id, "patch_failed", "候选修改失败，已还原完成的文件", agent_id, task_id,
                           operation_id=operation_id, error_type=type(exc).__name__)
                raise
            result = self.diff(run_id)
            self.update_run(run_id, fingerprint=result["fingerprint"], verified_fingerprint=None, review=None)
            self.event(run_id, "patch_applied", "已修改独立候选", agent_id, task_id,
                       operation_id=operation_id, operations=operations, paths=sorted(affected), fingerprint=result["fingerprint"])
            return {**result, "operation_id": operation_id}

    @staticmethod
    def _content(operation, previous, encoding):
        if "old_text" in operation or "new_text" in operation:
            old, new = operation.get("old_text"), operation.get("new_text")
            if previous is None or not isinstance(old, str) or not old or not isinstance(new, str):
                raise WorkspaceError("invalid_patch", "局部补丁需要非空 old_text 和 new_text。")
            newline = "\r\n" if "\r\n" in previous else "\n"
            old = old.replace("\r\n", "\n").replace("\n", newline)
            new = new.replace("\r\n", "\n").replace("\n", newline)
            if previous.count(old) != 1:
                raise WorkspaceError("patch_ambiguous", "局部补丁必须唯一匹配当前内容。", 409)
            content = previous.replace(old, new, 1)
        else:
            content = operation.get("content")
            if not isinstance(content, str):
                raise WorkspaceError("invalid_content", "文本修改需要 content 字符串。")
            if previous is not None and "\r\n" in previous:
                content = content.replace("\r\n", "\n").replace("\n", "\r\n")
        try:
            encoded = content.encode(encoding or "utf-8")
            if encoding == "utf-16-le":
                return b"\xff\xfe" + encoded
            if encoding == "utf-16-be":
                return b"\xfe\xff" + encoded
            return encoded
        except UnicodeError:
            raise WorkspaceError("encoding_error", "新内容不能用原文件编码保存。") from None

    def diff(self, run_id):
        run = self.get_run(run_id)
        workspace = self._run_workspace(run)
        candidate = self.candidate_dir(run_id)
        manifest, skipped = self._manifest(workspace, candidate)
        baseline = run.get("baseline_manifest", {})
        changes = []
        for path in sorted(set(manifest) | set(baseline)):
            before, after = baseline.get(path), manifest.get(path)
            if (before or {}).get("sha256") == (after or {}).get("sha256"):
                continue
            old_data = _safe(Path(run["baseline_path"]), path).read_bytes() if before else b""
            new_data = _safe(candidate, path).read_bytes() if after else b""
            old_text, _ = _decode(old_data)
            new_text, _ = _decode(new_data)
            binary = old_text is None or new_text is None
            patch = "" if binary else "".join(difflib.unified_diff((old_text or "").splitlines(True),
                       (new_text or "").splitlines(True), fromfile="a/" + path, tofile="b/" + path))
            changes.append({"path": path, "kind": "create" if not before else "delete" if not after else "edit",
                            "binary": binary, "diff": patch[:200000], "truncated": len(patch) > 200000,
                            "before_sha256": (before or {}).get("sha256"), "after_sha256": (after or {}).get("sha256"),
                            "encoding": (after or before)["encoding"]})
        return {"changes": changes, "fingerprint": _fingerprint(manifest), "file_count": len(manifest), "skipped": skipped}

    def _journal_path(self, run_id):
        return self.candidate_dir(run_id).parent / "application.json"

    def _save_journal(self, run_id, journal):
        _atomic_json(self._journal_path(run_id), journal)
        self.update_run(run_id, application=journal)

    def apply(self, run_id, confirmed, expected_fingerprint, idempotency_key):
        with self._lock:
            run = self.get_run(run_id)
            prior = run.get("application", {})
            if run.get("applied"):
                if prior.get("idempotency_key") == idempotency_key and prior.get("fingerprint") == expected_fingerprint:
                    return {**prior["receipt"], "idempotent": True}
                raise WorkspaceError("already_applied", "候选已经应用，不能重复提交。", 409)
            if confirmed is not True or not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 100:
                raise WorkspaceError("confirmation_required", "应用需要明确确认和幂等键。")
            if prior.get("state") in ("prepared", "writing", "rollback_pending", "needs_recovery"):
                raise WorkspaceError("application_recovery_required", "上一应用尚未结算，必须先恢复。", 409)
            delta = self.diff(run_id)
            matching_commands = [command for command in run.get("commands", [])
                                 if command.get("candidate_fingerprint") == delta["fingerprint"]]
            if (run.get("status") != "needs_review" or run.get("verified_fingerprint") != delta["fingerprint"]
                    or expected_fingerprint != delta["fingerprint"] or run.get("unknown_settlement")
                    or not matching_commands or matching_commands[-1].get("status") != "passed"
                    or any(command.get("status") in ("running", "interrupted") for command in run.get("commands", []))
                    or (run.get("review") or {}).get("passed") is not True
                    or (run.get("review") or {}).get("fingerprint") != delta["fingerprint"]):
                raise WorkspaceError("verification_required", "当前候选需要真实测试、审查及明确的资源结算。", 409)
            workspace = self.get_workspace(run["workspace_id"])
            root = self._root(workspace)
            conflicts = []
            for change in delta["changes"]:
                target = _safe(root, change["path"])
                current = _hash(target.read_bytes()) if target.is_file() else None
                if current != change["before_sha256"] or target.exists() and not target.is_file():
                    conflicts.append({"path": change["path"], "expected_sha256": change["before_sha256"], "actual_sha256": current})
            if conflicts:
                self.event(run_id, "apply_conflict", "原目录已经变化，保留候选", conflicts=conflicts)
                raise WorkspaceError("source_conflict", "原目录有变化，未应用任何文件。", 409, {"conflicts": conflicts})
            journal = {"id": uuid4().hex, "state": "prepared", "idempotency_key": idempotency_key,
                       "fingerprint": delta["fingerprint"], "changes": delta["changes"], "written": [], "created_at": _now()}
            self._save_journal(run_id, journal)
            self.event(run_id, "apply_prepared", "已保存逐文件应用计划", application_id=journal["id"])
            try:
                journal["state"] = "writing"
                self._save_journal(run_id, journal)
                for change in delta["changes"]:
                    target = _safe(root, change["path"])
                    current = _hash(target.read_bytes()) if target.is_file() else None
                    if current != change["before_sha256"]:
                        raise WorkspaceError("source_conflict", "应用过程中原文件发生变化。", 409, {"path": change["path"]})
                    if change["kind"] == "delete":
                        target.unlink()
                    else:
                        source = _safe(self.candidate_dir(run_id), change["path"], must_exist=True)
                        data = source.read_bytes()
                        if _hash(data) != change["after_sha256"]:
                            raise WorkspaceError("candidate_conflict", "应用过程中候选发生变化。", 409)
                        _atomic_write(target, data, run["baseline_manifest"].get(change["path"], {}).get("mode"))
                    journal["written"].append(change["path"])
                    self._save_journal(run_id, journal)
            except BaseException as exc:
                journal.update(state="rollback_pending", error=type(exc).__name__ + ": " + str(exc))
                self._save_journal(run_id, journal)
                recovered = self._rollback(run_id, journal)
                self.event(run_id, "apply_failed", "应用失败，已记录恢复状态", state=recovered["state"], error=journal["error"])
                raise WorkspaceError("apply_failed", "应用失败；" + ("已恢复原文件。" if recovered["state"] == "rolled_back" else "存在恢复冲突，请保留候选与日志。"),
                                     409, {"application": recovered}) from exc
            receipt = {"status": "applied", "run_id": run_id, "application_id": journal["id"],
                       "fingerprint": delta["fingerprint"], "idempotent": False, "changes": [item["path"] for item in delta["changes"]]}
            journal.update(state="committed", receipt=receipt, completed_at=_now())
            self._save_journal(run_id, journal)
            self.update_run(run_id, applied=True, status="applied", applied_at=_now())
            self.event(run_id, "apply_committed", "候选已应用到原目录", data=receipt)
            return receipt

    def _rollback(self, run_id, journal):
        run = self.get_run(run_id)
        root = self._root(self.get_workspace(run["workspace_id"]))
        conflicts = []
        # Inspect every planned file: a process may die between replace and journal update.
        for change in reversed(journal["changes"]):
            try:
                target = _safe(root, change["path"])
                current = _hash(target.read_bytes()) if target.is_file() else None
                if current == change["before_sha256"]:
                    continue
                if current != change["after_sha256"]:
                    conflicts.append(change["path"])
                    continue
                if change["before_sha256"] is None:
                    if target.exists():
                        target.unlink()
                else:
                    original = _safe(Path(run["baseline_path"]), change["path"], must_exist=True)
                    data = original.read_bytes()
                    if _hash(data) != change["before_sha256"]:
                        conflicts.append(change["path"])
                        continue
                    _atomic_write(target, data, run["baseline_manifest"][change["path"]]["mode"])
            except (OSError, WorkspaceError):
                conflicts.append(change["path"])
        journal.update(state="needs_recovery" if conflicts else "rolled_back", conflicts=conflicts, recovered_at=_now())
        self._save_journal(run_id, journal)
        return journal

    def recover(self):
        results = []
        with self._lock:
            for run in self.list_runs():
                if run["status"] == "preparing":
                    self.update_run(run["id"], status="failed", baseline_ready=False,
                                    summary="建立目录基线时程序中断，未发送模型请求；请新建任务。")
                    self.event(run["id"], "baseline_interrupted", "基线复制中断，部分候选不能作为完整基线")
                try:
                    journal_path = self._journal_path(run["id"])
                except WorkspaceError:
                    self.update_run(run["id"], status="failed", baseline_ready=False,
                                    summary="候选目录缺失或真实路径发生变化，已保留运行记录。")
                    results.append({"run_id": run["id"], "state": "candidate_missing"})
                    continue
                if not journal_path.exists():
                    continue
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
                if journal["state"] == "committed":
                    self.update_run(run["id"], application=journal, applied=True, status="applied")
                elif journal["state"] in ("prepared", "writing", "rollback_pending", "needs_recovery"):
                    try:
                        journal = self._rollback(run["id"], journal)
                    except WorkspaceError as exc:
                        journal.update(state="needs_recovery", error=exc.code)
                        self._save_journal(run["id"], journal)
                    self.event(run["id"], "apply_recovery", "已复核中断的应用日志", state=journal["state"])
                results.append({"run_id": run["id"], "state": journal["state"]})
        return results
