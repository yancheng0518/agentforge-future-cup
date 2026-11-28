"""Freeze tracked runtime and evaluation inputs from the current worktree."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
INPUTS = (
    ".env.example", ".codex/finals-rebaseline-work-items.json", "acceptance", "backend",
    "benchmarks/autonomous/rebaseline", "examples", "frontend", "knowledge",
    "pytest.ini", "sandbox", "scripts", "tests", "一键启动.ps1", "部署.ps1",
)
FREEZE_ROOT = ROOT / ".agentforge/finals/official-deepseek-rebaseline-20261128/freeze"


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    if not args.output.is_relative_to(FREEZE_ROOT.resolve()):
        parser.error("Freeze output must be within the new evaluation root")
    status = git("status", "--porcelain", "-z", "--untracked-files=all", "--", *INPUTS)
    if status:
        parser.error("Commit the evaluated files before freezing the candidate")
    names = git("ls-files", "-z", "--", *INPUTS).decode("utf-8").split("\0")
    files = {}
    for name in sorted(filter(None, names)):
        member = ROOT / name
        if member.is_symlink() or not member.is_file():
            parser.error(f"Frozen input is not a normal file: {name}")
        files[name] = sha256(member.read_bytes()).hexdigest()
    if not args.image.startswith("sha256:") or len(args.image) != 71:
        parser.error("A locked Docker image ID is required")
    value = {
        "format": 1,
        "commit": git("rev-parse", "HEAD").decode().strip(),
        "git_tree": git("rev-parse", "HEAD^{tree}").decode().strip(),
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "provider": {"base_url": "https://api.deepseek.com", "requested_model": "deepseek-flash"},
        "docker_image": args.image,
        "files_sha256": sha256(json.dumps(files, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest(),
        "files": files,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8", newline="\n") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
        file.write("\n")
    print(json.dumps({"commit": value["commit"], "files": len(files),
                      "manifest_sha256": sha256(args.output.read_bytes()).hexdigest()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

