import asyncio
from pathlib import Path

import pytest

from nebula.v3 import abb_tree_guard
from nebula.v3.abb_tree_guard import GUARD_ENV, abb_tree_refusal

REAL_GUARD = Path(abb_tree_guard.DEFAULT_GUARD)


def _guard(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "guard.py"
    script.write_text("import json, sys\n" + body)
    return script


def _refusal(command: str, cwd: str = "/tmp") -> str | None:
    return asyncio.run(abb_tree_refusal(command, cwd))


def test_exit_two_refuses_with_guard_reason(tmp_path, monkeypatch):
    script = _guard(
        tmp_path,
        "p = json.load(sys.stdin)['tool_input']\n"
        "if 'clone' in p['command'] and p['cwd'] == '/tmp':\n"
        "    print('blocked: use tools/agent/abb-publish-paths', file=sys.stderr)\n"
        "    sys.exit(2)\n",
    )
    monkeypatch.setenv(GUARD_ENV, str(script))
    assert _refusal("git clone x y") == "blocked: use tools/agent/abb-publish-paths"
    assert _refusal("ls") is None


def test_refusal_without_hint_gets_publish_hint(tmp_path, monkeypatch):
    script = _guard(tmp_path, "print('no', file=sys.stderr); sys.exit(2)\n")
    monkeypatch.setenv(GUARD_ENV, str(script))
    reason = _refusal("rm -rf x")
    assert reason.startswith("no\n") and "abb-publish-paths" in reason


@pytest.mark.parametrize(
    "body", ["raise RuntimeError('boom')\n", "sys.exit(1)\n"]
)
def test_broken_guard_allows(tmp_path, monkeypatch, body):
    monkeypatch.setenv(GUARD_ENV, str(_guard(tmp_path, body)))
    assert _refusal("git clone x y") is None


def test_missing_or_disabled_guard_allows(tmp_path, monkeypatch):
    monkeypatch.setenv(GUARD_ENV, str(tmp_path / "absent.py"))
    assert _refusal("git clone x y") is None
    monkeypatch.setenv(GUARD_ENV, "")
    assert _refusal("git clone x y") is None


@pytest.mark.skipif(not REAL_GUARD.is_file(), reason="ABB checkout not on this host")
def test_real_guard_refuses_abb_clone(monkeypatch):
    monkeypatch.delenv(GUARD_ENV, raising=False)
    reason = _refusal("git clone /home/agent/apple_bug_bounty_program /tmp/x")
    assert reason and "abb-publish-paths" in reason
    assert _refusal("ls /tmp") is None
