"""Test Linux setup without downloading packages, launching a GUI or touching real user files."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux desktop launcher")


def test_reset_only_rebuilds_the_launchers_own_environment(tmp_path):
    root = Path(__file__).resolve().parents[1]
    project = tmp_path / "source tree"
    project.mkdir()
    for name in ("spinslicer.sh", "requirements.txt"):
        shutil.copy(root / name, project)
    dev = project / ".venv"
    dev.mkdir()
    marker = dev / "do-not-remove"
    marker.write_text("developer environment")
    tools = tmp_path / "commands"
    tools.mkdir()
    for name in ("readlink", "cut", "sha256sum", "mkdir", "grep", "date", "chmod", "cp",
                 "mktemp", "mv", "rm", "touch", "dirname", "cat"):
        (tools / name).symlink_to(shutil.which(name))
    # Keep PATH isolated from real interpreters, package managers and desktop apps.
    base = tools / "python3.12"
    base.write_text("""#!/bin/bash
set -eu
if [[ $1 == -m && $2 == venv ]]; then
    [[ -z "${FAIL_SETUP:-}" ]] || exit 1
    dst=${!#}
    mkdir -p "$dst/bin"
    cp "$0" "$dst/bin/python"
    echo "$dst" >> "$HOME/created"
elif [[ $1 == */SpinSlicer.py ]]; then
    echo "$0" >> "$HOME/launched"
fi
""")
    base.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": str(tools), "LANG": "C", "XDG_CACHE_HOME": str(tmp_path / "cache")}

    def run(*args):
        subprocess.run(["/bin/bash", str(project / "spinslicer.sh"), *args],
                       cwd=project, env=env, check=True, timeout=15)
        assert marker.exists() and marker.read_text() == "developer environment"

    run("--reset")
    run()
    failed = subprocess.run(["/bin/bash", str(project / "spinslicer.sh"), "--reset"], cwd=project,
                            env=env | {"FAIL_SETUP": "1"}, timeout=15)
    assert failed.returncode == 1
    run()
    run("--reset")
    created = (tmp_path / "created").read_text().splitlines()
    launched = (tmp_path / "launched").read_text().splitlines()
    assert len(created) == 2 and len(launched) == 4
    assert all(Path(path).is_relative_to(env["XDG_CACHE_HOME"]) for path in created)
    assert launched == [os.path.join(created[0], "bin/python")] * 3 + [os.path.join(created[1], "bin/python")]
    assert Path(launched[-1]).exists()
    assert not Path(created[0]).exists()
