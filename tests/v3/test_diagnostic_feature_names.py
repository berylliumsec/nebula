"""Every literal diagnostics feature in Core names a registered log.

An unregistered feature makes the recorder raise ``ValueError`` once a
diagnostics owner is installed, as in every Core worker. In an ``except``
handler that turns a logged fallback into a failure of its own.
"""

from __future__ import annotations

import ast
from pathlib import Path

from nebula.v3.diagnostics import FEATURE_FILES

SOURCE = Path(__file__).resolve().parents[2] / "src" / "nebula"

# Recorder -> position of its feature argument.
_RECORDERS = {
    "record_caught_exception": 0,
    "record_diagnostic": 1,
    "create_diagnostic_task": None,
}


def _registered(value: str) -> bool:
    return value.strip().lower().replace("_", "-") in FEATURE_FILES


def _literal_features(tree: ast.AST):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name not in _RECORDERS:
            continue
        candidates = [kw.value for kw in node.keywords if kw.arg == "feature"]
        position = _RECORDERS[name]
        if position is not None and len(node.args) > position:
            candidates.append(node.args[position])
        for value in candidates:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                yield node.lineno, value.value


def test_every_literal_diagnostics_feature_is_registered():
    unregistered = [
        f"{path.relative_to(SOURCE)}:{line} {feature!r}"
        for path in sorted(SOURCE.rglob("*.py"))
        for line, feature in _literal_features(ast.parse(path.read_text()))
        if not _registered(feature)
    ]
    assert unregistered == []
