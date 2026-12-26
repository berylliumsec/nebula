"""Operator scripts report their real result and never act on missing input."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load(path: str):
    spec = importlib.util.spec_from_file_location(Path(path).stem, SCRIPTS / path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Stands in for notarytool: asks for the password on its terminal only.
XCRUN = """#!{python}
import getpass, json, pathlib, sys
if "--password" not in sys.argv:
    assert getpass.getpass("Password: ") == "synthetic-password"
pathlib.Path({seen!r}).write_text(json.dumps(sys.argv))
print(json.dumps({{"id": "x", "status": {status!r}}}))
"""


@pytest.mark.parametrize(
    ("status", "code"),
    [("Accepted", 0), ("In Progress", 2), ("Invalid", 1), ("Rejected", 1)],
)
def test_notarization_check_hides_the_password_and_reports_the_status(
    tmp_path, monkeypatch, capfd, status, code
):
    script = load("check_apple_notarization.py")
    seen = tmp_path / "argv.json"
    tool = tmp_path / "xcrun"
    tool.write_text(XCRUN.format(python=sys.executable, seen=str(seen), status=status))
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(script.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(script.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        script,
        "read_secret",
        lambda reference, _label: {
            "id": "dev@example.test",
            "pw": "synthetic-password",
            "team": "ABCDE12345",
        }[reference],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["check", "00000000-0000-0000-0000-000000000000"]
        + ["--apple-id-ref=id", "--apple-password-ref=pw", "--team-id-ref=team"],
    )

    assert script.main() == code

    assert "synthetic-password" not in seen.read_text()
    captured = capfd.readouterr()
    assert status in captured.out
    assert "synthetic-password" not in captured.out + captured.err


def test_notarization_check_shows_the_tools_error_without_the_password():
    script = load("check_apple_notarization.py")
    # Asks without turning echo off, then fails with more than a terminal holds.
    tool = (
        "import sys; sys.stderr.write('Password: '); sys.stderr.flush(); input();"
        "sys.stderr.write('x' * 200000 + ' invalid credentials'); sys.exit(69)"
    )

    code, output, messages = script.run_with_password(
        [sys.executable, "-c", tool], "synthetic-password"
    )

    assert (code, output) == (69, "")
    assert messages.endswith("invalid credentials")
    assert "synthetic-password" not in messages


def test_empty_model_catalog_keeps_the_committed_table(tmp_path, monkeypatch):
    script = load("refresh_known_model_limits.py")
    output = tmp_path / "limits.py"
    output.write_text("kept")
    catalog = tmp_path / "catalog.json"
    monkeypatch.setattr(script, "OUTPUT", output)
    monkeypatch.setattr(sys, "argv", ["refresh", str(catalog)])

    catalog.write_text('{"data": []}')
    with pytest.raises(SystemExit, match="no usable models"):
        script.main()
    assert output.read_text() == "kept"

    catalog.write_text('{"data": [{"id": "openai/gpt-x", "context_length": 9000}]}')
    script.main()
    assert '"gpt-x": (9000, None)' in output.read_text()


@pytest.mark.parametrize(
    ("projects", "disrupt", "settled", "violations"),
    [
        (0, "exit 0", True, ["no projects: nothing was rehearsed"]),
        (1, "exit 7", True, ["disruption command exited 7"]),
        (1, "exit 0", False, ["chats had not settled after 900 seconds"]),
        (1, "exit 0", True, []),
    ],
)
def test_rehearsal_fails_when_it_proved_nothing(
    tmp_path, monkeypatch, projects, disrupt, settled, violations
):
    rehearse = load("deploy_rehearsal/rehearse.py")

    class Core:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, *_args, **_kwargs):
            return self

        def json(self):
            return [{"id": f"project-{index}"} for index in range(projects)]

    async def provider(_http):
        return "provider"

    async def stream(chat, *_):
        chat.first_token.set()

    async def enqueue(*_):
        pass

    async def wait_settled(*_):
        return settled

    monkeypatch.setattr(rehearse, "client", lambda timeout: Core())
    monkeypatch.setattr(rehearse, "ensure_provider", provider)
    monkeypatch.setattr(rehearse, "wait_settled", wait_settled)
    monkeypatch.setattr(
        rehearse, "verify", lambda *_: {"run": "x", "chats": [], "violations": []}
    )
    monkeypatch.setattr(rehearse, "STUB_LOG", tmp_path / "absent.jsonl")
    monkeypatch.setattr(rehearse.Chat, "run_first", stream)
    monkeypatch.setattr(rehearse.Chat, "enqueue", enqueue)
    out = tmp_path / "report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["rehearse", "--label=t", f"--out={out}", f"--disrupt={disrupt}"]
        + ["--disrupt-delay=0"],
    )

    code = asyncio.run(rehearse.main())

    assert json.loads(out.read_text())["violations"] == violations
    assert code == (1 if violations else 0)


def test_entity_lookup_benchmark_measures_a_migrated_copy(tmp_path):
    bench = load("benchmarks/entity_lookups.py")
    root = tmp_path / "bench"
    bench.seed(root, 30, 10)

    async def exercise():
        await bench.rehearse(root)
        names = ["artifact_hit", "artifact_miss", "recovery_candidates"]
        names += ["recovery_pass", "project_list"]
        # The baseline comes from an older checkout; any slow one will do.
        baseline = {name: {"median_ms": 1e9} for name in names}
        (root / "queries-before.json").write_text(json.dumps(baseline))
        await bench.measure(root, "after")

    asyncio.run(exercise())

    report = json.loads((root / "queries-after.json").read_text())
    assert report["artifact_hit"]["rows"] == 3
    assert report["recovery_candidates"]["rows"] == 3
    assert all(query["plan"] for query in report["queries"])


def test_no_fixture_or_benchmark_drops_its_async_functions():
    root = Path(__file__).parents[1]
    paths = [*root.glob("tests/v3/*_fixture.py"), *root.glob("scripts/**/*.py")]
    dropped = []
    for path in paths:
        tree = ast.parse(path.read_text())
        functions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        names = {f.name for f in functions if isinstance(f, ast.AsyncFunctionDef)}
        names -= {f.name for f in functions if isinstance(f, ast.FunctionDef)}
        for node in ast.walk(tree):
            # A bare call statement, or a thread given a coroutine function.
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                called = node.value.func
            elif isinstance(node, ast.keyword) and node.arg == "target":
                called = node.value
            else:
                continue
            if isinstance(called, ast.Name) and called.id in names:
                dropped.append(f"{path.relative_to(root)}:{node.value.lineno}")
    assert paths and dropped == []


def test_the_turn_status_benchmark_seeds_and_rejects_a_phase_without_work(tmp_path):
    script = SCRIPTS / "benchmarks/chat_turn_status_load.py"
    seed = [sys.executable, str(script), "seed", "--root", str(tmp_path)]
    seed += ["--turns", "12", "--interrupted", "4", "--active", "2"]
    # An unclosed store keeps the process alive after its work is done.
    subprocess.run(seed + ["--payload-chars", "10"], check=True, timeout=60)
    assert json.loads((tmp_path / "fixture.json").read_text())["active_routing"] == 6

    phase = {
        "paths": {"http": {"success": 3, "timeouts": 0}},
        "writers": {"turn_updates": 0, "events": 4},
        "event_loop_lag": {"samples": 9},
    }
    assert load("benchmarks/chat_turn_status_load.py")._unmeasured(phase) == [
        "turn_updates"
    ]
