import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

from ci_cd_deploy import _build_runtime_systemd_command, _build_runtime_verify_command
from scripts.xborder_release import archive, stage_engine, unpack
from src.valuation.runner import ExportRunner


def test_release_same_engine_and_immutable_files(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    entry = repo / "engine/xborder/__main__.py"
    entry.parent.mkdir(parents=True)
    entry.write_text("pass\n")
    (repo / "client.js").write_text("unused")
    for command in (
        "init",
        "add .",
        "-c user.name=test -c user.email=test@example.org commit -m test",
    ):
        subprocess.run(["git", *command.split()], cwd=repo, check=True)
    blob = archive(repo)
    digest = hashlib.sha256(blob).hexdigest()
    parent = tmp_path / "candidates"
    engine = unpack(blob, digest, parent)
    assert not (engine.parent / "client.js").exists()
    assert engine == unpack(blob, digest, parent)
    with pytest.raises(ValueError, match="摘要"):
        unpack(blob + b"!", digest, parent)
    (engine / "xborder/__main__.py").write_text("changed")
    with pytest.raises(ValueError, match="内容"):
        unpack(blob, digest, parent)
    entry.write_text("dirty")
    with pytest.raises(ValueError, match="未提交"):
        archive(repo)

    path = f"/opt/tek-xborder/{digest}/engine"

    def run(args, **kwargs):
        assert kwargs["input"] == blob and digest in args[-1]
        return subprocess.CompletedProcess(args, 0, (path + "\n").encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    assert stage_engine(blob, "/app", ["ssh"], repo) == path
    assert "Environment=TEK_XBORDER_ENGINE=" + path in _build_runtime_systemd_command(
        path
    )
    check = _build_runtime_verify_command(path)
    assert path in check and "TEK_XBORDER_ENGINE=" in check and "environ" in check
    monkeypatch.setenv("TEK_XBORDER_ENGINE", path)
    assert ExportRunner(Path(sys.executable), repo, tmp_path).engine == Path(path)
