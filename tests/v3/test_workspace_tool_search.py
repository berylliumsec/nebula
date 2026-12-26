import json
import os
from pathlib import Path

import pytest

from nebula.v3 import tool_results
from nebula.v3.tool_results import (
    ToolOutputAccessError,
    ToolOutputQueryError,
    WorkspaceOutputService,
)


def test_literal_regex_file_directory_and_sparse_large_workspace(tmp_path):
    for i in range(1200):
        (tmp_path / f"{i:04}.txt").write_text("ordinary line\n" * 8)
    (tmp_path / "1199.txt").write_text("needle value\n")
    service = WorkspaceOutputService(tmp_path, regex_seconds=0)
    result = service.search(query="needle")
    assert result["status"] == "complete"
    assert result["matches"][0]["path"] == "1199.txt"
    assert service.search(query="absent")["matches"] == []
    assert service.search(query="needle", path="1199.txt")["status"] == "complete"
    regex = WorkspaceOutputService(tmp_path).search(query=r"needle \w+", mode="regex")
    assert regex["matches"] == result["matches"]


def test_budget_exhaustion_preserves_results_and_excludes_generated_content(tmp_path):
    (tmp_path / "a.txt").write_text("needle\n")
    (tmp_path / "b.txt").write_text("x" * 10000)
    generated = tmp_path / "node_modules"
    generated.mkdir()
    (generated / "large.txt").write_text("needle\n" * 10000)
    partial = WorkspaceOutputService(tmp_path, max_bytes=64).search(query="needle")
    assert partial["incomplete"] and partial["matches"]
    assert "byte budget" in partial["reason"]
    assert "narrow" in partial["guidance"]
    complete = WorkspaceOutputService(tmp_path).search(query="needle")
    assert complete["status"] == "complete"
    assert len(complete["matches"]) == 1
    assert complete["skipped_directories"] == 1
    assert WorkspaceOutputService(tmp_path).search(query="needle", path="node_modules")[
        "matches"
    ]
    for options, reason in [
        ({"search_seconds": 0}, "time budget"),
        ({"max_files": 1}, "file budget"),
    ]:
        result = WorkspaceOutputService(tmp_path, **options).search(query="absent")
        assert result["status"] == "incomplete"
        assert reason in result["reason"]
    timeout = WorkspaceOutputService(tmp_path, regex_seconds=0).search(
        query="needle", mode="regex"
    )
    assert timeout["incomplete"] and "regular-expression" in timeout["reason"]


def test_search_pagination_missing_permissions_and_path_boundaries(
    tmp_path, monkeypatch
):
    (tmp_path / "a.txt").write_text("needle\n" * 3)
    service = WorkspaceOutputService(tmp_path)
    first = service.search(query="needle", match_limit=1)
    second = service.search(
        query="needle", match_limit=1, cursor=first["continuation_cursor"]
    )
    assert first["matches"][0]["line"] == 1
    assert second["matches"][0]["line"] == 2
    for path, message in [
        ("missing", "does not exist"),
        ("../outside", "rejected"),
        (str(tmp_path), "relative"),
    ]:
        with pytest.raises(ToolOutputAccessError, match=message):
            service.search(query="x", path=path)
    (tmp_path / "link").symlink_to(tmp_path / "a.txt")
    with pytest.raises(ToolOutputAccessError, match="symbolic"):
        service.search(query="needle", path="link")
    os.mkfifo(tmp_path / "fifo")
    with pytest.raises(ToolOutputAccessError, match="unsupported"):
        service.search(query="needle", path="fifo")
    original = Path.open

    def denied(path, *args, **kwargs):
        if path.name == "private.txt":
            raise PermissionError(13, "Permission denied", str(path))
        return original(path, *args, **kwargs)

    (tmp_path / "private.txt").write_text("secret")
    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(ToolOutputAccessError, match="inaccessible"):
        service.search(query="needle", path="private.txt")
    partial = service.search(query="needle")
    assert partial["unreadable_count"] == 1
    assert partial["incomplete"] and len(partial["matches"]) == 3


def test_read_reports_permission_denied_without_the_host_path(tmp_path, monkeypatch):
    (tmp_path / "private.txt").write_text("secret")
    service = WorkspaceOutputService(tmp_path)
    original = Path.open

    def denied(path, *args, **kwargs):
        if path.name == "private.txt":
            raise PermissionError(13, "Permission denied", str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied)
    with pytest.raises(ToolOutputAccessError, match="inaccessible") as caught:
        service.read(path="private.txt")
    assert str(tmp_path) not in str(caught.value)


def test_text_deep_inside_a_long_line_is_found_and_can_be_read(tmp_path):
    body = "x" * 100_000 + " needle=ß " + "y" * 60_000
    (tmp_path / "app.min.js").write_text("first\n" + body + "\nlast\n")
    service = WorkspaceOutputService(tmp_path)

    for query, mode, sensitive in (
        ("needle", "literal", True),
        ("NEEDLE", "literal", False),
        (r"needle=\S", "regex", True),
    ):
        result = service.search(query=query, mode=mode, case_sensitive=sensitive)
        assert result["status"] == "complete"
        [match] = result["matches"]
        shown = match["context"][-1]
        assert match["line"] == shown["line"] == 2
        assert "needle" in shown["text"] and shown["line_truncated"]
        assert body[shown["line_offset"] :].startswith(shown["text"][:-1])

    pages, position = [], {"starting_line": 2}
    while position is not None and position["starting_line"] == 2:
        page = service.read(path="app.min.js", line_count=1, **position)
        assert len(json.dumps(page, ensure_ascii=False).encode()) <= 8192
        pages.append(page["lines"][0]["text"])
        position = page["continuation"]
    assert "".join(pages) == body
    assert position == {"starting_line": 3}
    with pytest.raises(ToolOutputQueryError, match="past the end"):
        service.read(path="app.min.js", starting_line=1, line_offset=5)


def test_a_line_beyond_the_limit_is_not_reported_as_searched(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_results, "MAX_SEARCH_LINE_BYTES", 1000)
    (tmp_path / "huge.json").write_text("a" * 2000 + "needle\n")

    result = WorkspaceOutputService(tmp_path).search(query="needle")

    assert result["matches"] == [] and result["incomplete"]
    assert "line 1 of huge.json" in result["reason"]


def test_one_slow_line_does_not_end_a_regex_search(tmp_path):
    (tmp_path / "app.js").write_text("a" * 200_000 + " = load_x\nkey = load_other()\n")
    (tmp_path / "source.py").write_text("key = load_secret()\n")

    result = WorkspaceOutputService(tmp_path, regex_seconds=0.05).search(
        query=r"(\w+)\s*=\s*load_\w+\(", mode="regex"
    )

    assert [(item["path"], item["line"]) for item in result["matches"]] == [
        ("app.js", 2),
        ("source.py", 1),
    ]
    assert result["incomplete"]
    assert (
        "line 1 of app.js exceeded the regular-expression time limit"
        in result["reason"]
    )


def test_a_secret_that_the_line_limit_divides_is_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_results, "MAX_SEARCH_LINE_BYTES", 1000)
    (tmp_path / "huge.txt").write_text("a " * 494 + "sk-" + "Z" * 40 + "\n")

    page = WorkspaceOutputService(tmp_path).read(path="huge.txt")

    assert page["lines"][0]["line_truncated"]
    assert "sk-" not in page["lines"][0]["text"]
