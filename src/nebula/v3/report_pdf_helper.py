"""Render one report PDF in its own process, inside a protected memory group.

Core starts this helper through the host memory runner, so the PDF layout runs
under a kernel-enforced memory limit instead of in a Core thread. It reads one
JSON request on stdin and writes one JSON reply on stdout; it opens no store,
socket or Core service.
"""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any

# A report snapshot is plain text and references; anything larger is refused
# before it is parsed.
MAX_REQUEST_BYTES = 64 * 1024 * 1024


def helper_command() -> list[str]:
    """The helper's command line, for both a source and a frozen Core."""

    if getattr(sys, "frozen", False):
        # A frozen Core has no ``python -m``; its executable runs CLI commands.
        return [sys.executable, "report-pdf-helper"]
    return [sys.executable, "-m", "nebula.v3.report_pdf_helper"]


def helper_environment() -> dict[str, str]:
    """Run the helper from exactly the code this process imported.

    The runner starts it with an empty environment (``env -i``), so the package
    root and a locale are passed explicitly. A project worker's launcher puts
    its release on ``sys.path`` itself, so ``PYTHONPATH`` names that root.
    """

    import nebula

    environment = {
        "LANG": "C.UTF-8",
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONUNBUFFERED": "1",
    }
    if not getattr(sys, "frozen", False):
        environment["PYTHONPATH"] = str(
            Path(nebula.__file__).resolve().parent.parent
        )
    return environment


def encode_request(
    snapshot: dict[str, Any],
    font_root: str,
    font_hashes: tuple[tuple[str, str], ...],
) -> bytes:
    return json.dumps(
        {
            "snapshot": snapshot,
            "font_root": font_root,
            "font_hashes": [list(pair) for pair in font_hashes],
        },
        separators=(",", ":"),
    ).encode()


def decode_reply(stdout: bytes) -> tuple[bytes, list[str]]:
    """Return the PDF and warnings, or raise the helper's reported failure."""

    from .reporting import ReportRenderError

    try:
        reply = json.loads(stdout)
    except ValueError as error:
        raise ReportRenderError(
            "render_failed", "The PDF helper returned an unreadable reply"
        ) from error
    if not isinstance(reply, dict):
        raise ReportRenderError(
            "render_failed", "The PDF helper returned an unreadable reply"
        )
    if reply.get("ok") is not True:
        raise ReportRenderError(
            str(reply.get("code") or "render_failed"),
            str(reply.get("detail") or "The PDF helper could not render the report"),
        )
    warnings = reply.get("warnings")
    if not isinstance(warnings, list) or not all(isinstance(w, str) for w in warnings):
        raise ReportRenderError(
            "render_failed", "The PDF helper returned unreadable warnings"
        )
    pdf = base64.b64decode(reply.get("pdf") or "", validate=True)
    if not pdf.startswith(b"%PDF-"):
        raise ReportRenderError("render_failed", "The PDF helper returned no PDF")
    return pdf, warnings


def _render(request: dict[str, Any]) -> dict[str, Any]:
    from .reporting import ReportRenderError, render_pdf_snapshot

    try:
        pdf, warnings = render_pdf_snapshot(
            request["snapshot"],
            request["font_root"],
            tuple((str(key), str(value)) for key, value in request["font_hashes"]),
        )
    except ReportRenderError as error:
        return {"ok": False, "code": error.code, "detail": error.detail}
    return {
        "ok": True,
        "pdf": base64.b64encode(pdf).decode("ascii"),
        "warnings": warnings,
    }


def main() -> None:
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        reply: dict[str, Any] = {
            "ok": False,
            "code": "snapshot_too_large",
            "detail": "The report snapshot is too large to render",
        }
    else:
        reply = _render(json.loads(raw))
    sys.stdout.buffer.write(json.dumps(reply, separators=(",", ":")).encode())
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
