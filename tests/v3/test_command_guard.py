import asyncio
import json
import stat
from pathlib import Path

import pytest

from nebula.v3.command_guard import GUARD_ENV, command_guard_refusal, guard_path


def _guard(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "guard"
    script.write_text("#!/usr/bin/env python3\nimport json, sys\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _refusal(command: str, cwd: str = "/work") -> str | None:
    return asyncio.run(command_guard_refusal(command, cwd))


def test_exit_two_refuses_with_guard_reason(tmp_path, monkeypatch):
    script = _guard(
        tmp_path,
        "p = json.load(sys.stdin)\n"
        "assert p['tool_name'] == 'Bash' and p['cwd'] == '/work'\n"
        "if p['tool_input']['command'].startswith('rm '):\n"
        "    print('no deletes here', file=sys.stderr)\n"
        "    sys.exit(2)\n",
    )
    monkeypatch.setenv(GUARD_ENV, str(script))
    assert _refusal("rm -rf data") == "no deletes here"
    assert _refusal("ls") is None


def test_silent_refusal_gets_generic_reason(tmp_path, monkeypatch):
    monkeypatch.setenv(GUARD_ENV, str(_guard(tmp_path, "sys.exit(2)\n")))
    assert _refusal("rm x") == "Refused by the host's command guard."


@pytest.mark.parametrize("body", ["raise RuntimeError('boom')\n", "sys.exit(1)\n"])
def test_broken_guard_allows(tmp_path, monkeypatch, body):
    monkeypatch.setenv(GUARD_ENV, str(_guard(tmp_path, body)))
    assert _refusal("rm x") is None


def test_unrunnable_guard_allows(tmp_path, monkeypatch):
    monkeypatch.setenv(GUARD_ENV, str(tmp_path / "absent"))
    assert _refusal("rm x") is None


def test_off_unless_configured(tmp_path, monkeypatch):
    monkeypatch.delenv(GUARD_ENV, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert guard_path() is None
    assert _refusal("rm x") is None
    monkeypatch.setenv(GUARD_ENV, "")
    assert guard_path() is None


def test_default_config_location(tmp_path, monkeypatch):
    monkeypatch.delenv(GUARD_ENV, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "nebula").mkdir()
    script = _guard(tmp_path / "nebula", "sys.exit(2)\n")
    script.rename(tmp_path / "nebula" / "command-guard")
    assert guard_path() == tmp_path / "nebula" / "command-guard"
    assert _refusal("rm x") == "Refused by the host's command guard."
