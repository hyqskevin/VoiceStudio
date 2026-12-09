"""The omnivoice agent skill's shell scripts must fail LOUDLY, never silently.

All of them run under ``set -euo pipefail``. With pipefail, a pipeline inside a
command substitution whose first command exits non-zero (``lsof`` when nothing
listens, ``grep`` with no match) aborts the whole script with status 1 and no
output. ``start-backend.sh`` hit exactly that on the *normal* path — port 3900
free — so it could never start the backend. The behavioural tests pin the fix;
the static guard covers the whole class in every skill script.
"""
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SKILLS = _ROOT / ".claude" / "skills"
_START = _SKILLS / "omnivoice" / "scripts" / "start-backend.sh"

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="POSIX shell scripts (macOS/Linux agent hosts)",
)


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _run_start(tmp_path: Path, *, lsof: str, ps: str = "exit 1", script: Path = _START, home=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _stub(bin_dir, "curl", "exit 7")  # backend never healthy
    _stub(bin_dir, "lsof", lsof)
    _stub(bin_dir, "ps", ps)
    _stub(bin_dir, "uv", "exit 1")  # uvicorn dies at once -> exit 5, no 60 s wait
    _stub(bin_dir, "sleep", "exit 0")
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(tmp_path / "home"),
    }
    if home is not None:
        env["OMNIVOICE_HOME"] = str(home)
    return subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=30
    )


def test_start_backend_proceeds_when_port_is_free(tmp_path):
    """lsof exits 1 with no output when nothing listens: must not abort silently."""
    home = tmp_path / "vs"
    home.mkdir()
    r = _run_start(tmp_path, lsof="exit 1", home=home)
    assert "starting backend" in r.stdout, (r.returncode, r.stdout, r.stderr)
    assert r.returncode == 5  # our stub uvicorn died -> the script's own diagnosis


def test_start_backend_reports_stale_listener(tmp_path):
    home = tmp_path / "vs"
    home.mkdir()
    r = _run_start(
        tmp_path, lsof="echo 4242", ps="echo 'uv run uvicorn main:app --port 3900'", home=home
    )
    assert r.returncode == 3
    assert "PID 4242" in r.stderr and "stale uvicorn" in r.stderr


def test_start_backend_defaults_to_enclosing_checkout(tmp_path):
    """Run from <repo>/.claude/skills/omnivoice/scripts with no OMNIVOICE_HOME."""
    repo = tmp_path / "checkout"
    scripts = repo / ".claude" / "skills" / "omnivoice" / "scripts"
    scripts.mkdir(parents=True)
    (repo / "backend").mkdir()
    (repo / "backend" / "main.py").write_text("")
    shutil.copy(_START, scripts / "start-backend.sh")
    r = _run_start(tmp_path, lsof="exit 1", script=scripts / "start-backend.sh")
    assert r.returncode == 5, (r.stdout, r.stderr)  # not 2 ("OMNIVOICE_HOME not found")
    assert (repo / "backend.log").exists()


_SUBST_WITH_PIPE = re.compile(r"\$\([^()]*\|[^()]*\)")


def test_no_unguarded_pipeline_substitutions_in_skill_scripts():
    """Class guard: under pipefail, `x=$(a | b)` needs `|| ...` so failure stays explicit."""
    offenders = []
    for sh in sorted(_SKILLS.rglob("*.sh")):
        text = sh.read_text()
        if "pipefail" not in text:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
            if not re.match(r"\s*(local\s+)?\w+=\"?\$\(", code):
                continue
            body = code.split("=", 1)[1]
            if _SUBST_WITH_PIPE.search(body.replace("||", "")) and "||" not in body:
                offenders.append(f"{sh.relative_to(_ROOT)}:{n}: {line.strip()}")
    assert not offenders, "add `|| true` (then check the value explicitly):\n" + "\n".join(offenders)
