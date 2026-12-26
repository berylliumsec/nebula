#!/usr/bin/env python3
"""Check an Apple notarization submission using credentials from 1Password.

Exits 0 only when Apple accepted the submission, 2 while it is in progress and
1 for every other result.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import pty
import re
import select
import shutil
import subprocess
import sys
import termios
import threading
import time


SUBMISSION_ID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
TEAM_ID = re.compile(r"^[A-Z0-9]{10}$")
PROMPT_SECONDS = 30
QUERY_SECONDS = 300


def parser() -> argparse.ArgumentParser:
    argument_parser = argparse.ArgumentParser(
        description=(
            "Query an Apple notarytool submission using APPLE_ID, "
            "APPLE_PASSWORD, and APPLE_TEAM_ID from 1Password."
        )
    )
    argument_parser.add_argument("submission_id", help="Apple submission UUID")
    argument_parser.add_argument(
        "--vault",
        help=(
            "1Password vault containing NEBULA_APPLE_ID, "
            "NEBULA_NOTARY_PASSWORD, and NEBULA_APPLE_TEAM_ID items"
        ),
    )
    argument_parser.add_argument("--apple-id-ref", help="APPLE_ID op:// reference")
    argument_parser.add_argument(
        "--apple-password-ref", help="APPLE_PASSWORD op:// reference"
    )
    argument_parser.add_argument("--team-id-ref", help="APPLE_TEAM_ID op:// reference")
    return argument_parser


def fail(message: str) -> None:
    raise SystemExit(message)


def read_secret(reference: str, label: str) -> str:
    try:
        result = subprocess.run(
            ["op", "read", reference],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() or "1Password CLI returned an error"
        fail(f"could not read {label} from 1Password: {detail}")
    value = result.stdout.strip()
    if not value:
        fail(f"1Password returned an empty {label}")
    return value


def references(arguments: argparse.Namespace) -> tuple[str, str, str]:
    explicit = (
        arguments.apple_id_ref,
        arguments.apple_password_ref,
        arguments.team_id_ref,
    )

    if arguments.vault:
        if any(explicit):
            fail("use either --vault or explicit references, not both")
        return (
            f"op://{arguments.vault}/NEBULA_APPLE_ID/password",
            f"op://{arguments.vault}/NEBULA_NOTARY_PASSWORD/password",
            f"op://{arguments.vault}/NEBULA_APPLE_TEAM_ID/password",
        )

    if not all(explicit):
        fail("provide --vault or all three explicit 1Password references")
    return explicit


def _own_terminal() -> None:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _read_terminal(terminal: int, received: list[bytes]) -> None:
    while True:
        try:
            data = os.read(terminal, 4096)
        except OSError:  # The command closed its terminal.
            return
        if not data:
            return
        received.append(data)


def run_with_password(command: list[str], password: str) -> tuple[int, str, str]:
    """Run ``command`` and answer its secure password prompt.

    Every local user can read process arguments. Without ``--password``
    notarytool asks on its terminal, so it gets a private one here. Returns
    the exit code, the output and what it wrote to the terminal afterwards.
    """
    terminal, child_terminal = pty.openpty()
    try:
        process = subprocess.Popen(
            command,
            stdin=child_terminal,
            stdout=subprocess.PIPE,
            stderr=child_terminal,
            text=True,
            start_new_session=True,
            preexec_fn=_own_terminal,
        )
    finally:
        os.close(child_terminal)
    try:
        prompt = ""
        deadline = time.monotonic() + PROMPT_SECONDS
        while "password" not in prompt.lower():
            ready, _, _ = select.select(
                [terminal], [], [], max(0, deadline - time.monotonic())
            )
            try:
                data = os.read(terminal, 4096) if ready else b""
            except OSError:  # The command closed its terminal.
                data = b""
            if not data:
                detail = prompt.strip() or "it printed nothing"
                fail(f"notarytool did not ask for the password: {detail}")
            prompt += data.decode(errors="replace")
        os.write(terminal, password.encode() + b"\n")
        # Errors go to the terminal, and an unread one can keep it from exiting.
        received: list[bytes] = []
        reader = threading.Thread(
            target=_read_terminal, args=(terminal, received), daemon=True
        )
        reader.start()
        try:
            output, _ = process.communicate(timeout=QUERY_SECONDS)
        except subprocess.TimeoutExpired:
            fail("notarytool did not answer in time")
        reader.join(timeout=5)
        messages = b"".join(received).decode(errors="replace").replace("\r\n", "\n")
        # A terminal that still echoed would repeat the password.
        return process.returncode, output, messages.replace(password, "[REDACTED]")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(terminal)


def main() -> int:
    arguments = parser().parse_args()

    if not SUBMISSION_ID.fullmatch(arguments.submission_id):
        fail(f"invalid Apple notarization submission ID: {arguments.submission_id}")
    if platform.system() != "Darwin":
        fail("Apple notarytool requires macOS with Xcode installed")
    for command in ("op", "xcrun"):
        if shutil.which(command) is None:
            fail(f"required command is unavailable: {command}")

    apple_id_ref, apple_password_ref, team_id_ref = references(arguments)
    apple_id = read_secret(apple_id_ref, "NEBULA_APPLE_ID")
    apple_password = read_secret(apple_password_ref, "NEBULA_NOTARY_PASSWORD")
    team_id = read_secret(team_id_ref, "NEBULA_APPLE_TEAM_ID")

    if not TEAM_ID.fullmatch(team_id):
        fail("APPLE_TEAM_ID must be exactly 10 uppercase letters or digits")

    returncode, output, messages = run_with_password(
        [
            "xcrun",
            "notarytool",
            "info",
            arguments.submission_id,
            "--apple-id",
            apple_id,
            "--team-id",
            team_id,
            "--output-format",
            "json",
        ],
        apple_password,
    )
    print(output.strip())
    if messages.strip():
        print(messages.strip(), file=sys.stderr)
    if returncode:
        return returncode
    try:
        status = json.loads(output)["status"]
    except (ValueError, KeyError, TypeError):
        fail("notarytool returned no submission status")
    if status == "Accepted":
        return 0
    print(f"Apple notarization is not accepted: {status}", file=sys.stderr)
    return 2 if status == "In Progress" else 1


if __name__ == "__main__":
    sys.exit(main())
