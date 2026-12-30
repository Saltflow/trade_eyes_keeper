"""Stage the committed XBorder engine for the existing TEK acceptance and release."""

from __future__ import annotations

import hashlib
import io
import os
import shlex
import subprocess
import tarfile
import tempfile
from pathlib import Path


def archive(repo: Path) -> bytes:
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], timeout=60)

    commit = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if git("status", "--porcelain", "--untracked-files=all", "--", "engine"):
        raise ValueError("XBorder engine 有未提交修改，不能把旧提交作为本次候选")
    return git("archive", "--format=tar.gz", commit, "engine")


def unpack(blob: bytes, expected: str, parent: Path) -> Path:
    """Materialize trusted git files, never overlay a running engine or follow links."""
    if hashlib.sha256(blob).hexdigest() != expected:
        raise ValueError("XBorder 传输摘要不符")
    parent.mkdir(parents=True, exist_ok=True)
    release = parent / expected
    with tempfile.TemporaryDirectory(dir=parent) as work:
        stage = Path(work) / "stage"
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            for member in tar:
                dest = stage / member.name
                if member.isdir():
                    continue
                if not member.isfile() or not dest.resolve().is_relative_to(
                    (stage / "engine").resolve()
                ):
                    raise ValueError("XBorder 归档包含非引擎文件或链接")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as stream:
                    stream.write(tar.extractfile(member).read())
        if not (stage / "engine/xborder/__main__.py").is_file():
            raise ValueError("XBorder 引擎入口缺失")
        if not release.exists():
            stage.rename(release)
        else:

            def files(base):
                return {
                    p.relative_to(base): p.read_bytes()
                    for p in base.rglob("*")
                    if p.is_file()
                }

            if (
                release.is_symlink()
                or any(p.is_symlink() for p in release.rglob("*"))
                or files(release) != files(stage)
            ):
                raise ValueError("XBorder 已暂存的内容不一致")
    return release / "engine"


def stage_engine(blob, remote, ssh, project):
    digest = hashlib.sha256(blob).hexdigest()
    path = f"/opt/tek-xborder/{digest}/engine"
    cmd = f"cd {shlex.quote(remote)} && python3 -B scripts/xborder_release.py {digest}"
    result = subprocess.run(
        [*ssh, cmd],
        input=blob,
        capture_output=True,
        timeout=150,
        cwd=project,
        check=False,
    )
    if result.returncode or result.stdout.decode().strip() != path:
        raise ValueError(
            "XBorder 暂存或能力检查失败 "
            + result.stderr.decode(errors="replace")[-300:]
        )
    return path


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.core.config_store import load_config
    from src.valuation.funds import GRID
    from src.valuation.runner import ExportRunner

    candidate = unpack(sys.stdin.buffer.read(), sys.argv[1], Path("/opt/tek-xborder"))
    settings = load_config()["interactive"]["feishu"]["assistant"]["valuation"]
    os.environ.pop("TEK_XBORDER_ENGINE", None)
    with tempfile.TemporaryDirectory() as tmp:
        runner = ExportRunner(Path(settings["python"]), candidate, Path(tmp))
        capabilities = runner.capabilities().get("capabilities", {})
        if (
            capabilities.get("scenario_grid") != GRID
            or capabilities.get("profile_envelope_sha256") is not True
        ):
            raise ValueError("XBorder 缺少情景结果或配方摘要能力")
    print(candidate)
