from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from io import BytesIO
import time
import zipfile
from functools import wraps

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient
from pypdf import PdfReader

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import (
    AIWritingProvenance,
    Engagement,
    Observation,
    Report,
    ReportNoteTransform,
    ReportRender,
    ReportRenderStatus,
)
from nebula.v3.reporting import (
    ReportRenderError,
    ReportRenderService,
    _PdfRenderer,
)
from nebula.v3.storage import NebulaStore


@pytest.fixture(autouse=True)
def memory_managed_cpu_runner(monkeypatch):
    """Configure the protected CPU runner PDF work requires since 64e0379.

    Core holds every PDF render until a memory-managed CPU runner admits it
    (docs/design/memory-budgets.md). These tests cover rendering, export and
    download behind that admission, so the fixture supplies the runner and
    renders the saved snapshot off the event loop.
    """

    async def render(self, _render, snapshot):
        return await asyncio.to_thread(self._build_pdf, snapshot)

    monkeypatch.setattr(ReportRenderService, "_render_pdf_with_budget", render)


def async_test(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return wrapped


@async_test
async def test_pdf_is_valid_cached_and_warns_without_interpreting_content(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="PDF engagement"))
    observation = await store.create(
        Observation(
            engagement_id=engagement.id,
            observation_type="operator_note",
            title="Γειά — Привет — unsupported 💥",
            body=(
                "<img src='file:///etc/passwd'> "
                "<a href='https://example.invalid/track'>do not fetch</a>"
            ),
        )
    )
    report = await store.create(
        Report(
            engagement_id=engagement.id,
            title="Server-rendered report",
            executive_summary="Latin, Ελληνικά, Кириллица",
            observation_ids=[observation.id],
        )
    )
    service = ReportRenderService(store=store, artifact_store=artifacts)

    queued = await service.request_render(report.id, report_revision=report.revision)
    await service._tasks[queued.id]
    completed = await store.get(ReportRender, queued.id)

    assert completed.status == ReportRenderStatus.COMPLETED
    assert any("U+1F4A5" in warning for warning in completed.warnings)
    artifact, path = await service.pdf(completed.id)
    assert artifacts.verify(artifact)
    reader = PdfReader(path)
    assert len(reader.pages) >= 2
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Server-rendered report" in text
    assert "DRAFT" in text
    assert "file:///etc/passwd" in text
    assert "<img" in text

    cached = await service.request_render(report.id, report_revision=report.revision)
    assert cached.id == completed.id
    assert (await service.pdf(cached.id))[1].read_bytes() == path.read_bytes()


@async_test
async def test_pdf_requires_exact_saved_revision_and_valid_artifacts(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Revision checks"))
    report = await store.create(
        Report(
            engagement_id=engagement.id,
            title="Broken references",
            artifact_ids=["missing-artifact"],
        )
    )
    service = ReportRenderService(store=store, artifact_store=artifacts)

    with pytest.raises(ReportRenderError, match="save the report revision"):
        await service.request_render(report.id, report_revision=report.revision + 1)
    with pytest.raises(ReportRenderError, match="missing artifacts"):
        await service.request_render(report.id, report_revision=report.revision)


@async_test
async def test_pdf_uses_saved_report_local_note_transform(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Transformed notes"))
    observation = await store.create(
        Observation(
            engagement_id=engagement.id,
            observation_type="note",
            title="Working note",
            body="Raw shorthand that should not be rendered.",
        )
    )
    report = await store.create(
        Report(
            engagement_id=engagement.id,
            title="Transformed report",
            observation_ids=[observation.id],
            note_transforms=[
                ReportNoteTransform(
                    observation_id=observation.id,
                    source_revision=observation.revision,
                    title="Reviewed note section",
                    body="Polished operator-reviewed report prose.",
                    provenance=AIWritingProvenance(
                        provider_profile_id="provider-1",
                        model="model-1",
                        prompt_version="writing-transform/v1",
                        source_sha256="a" * 64,
                        instruction="Rewrite for the report.",
                    ),
                )
            ],
        )
    )
    service = ReportRenderService(store=store, artifact_store=artifacts)

    queued = await service.request_render(report.id, report_revision=report.revision)
    await service._tasks[queued.id]
    _artifact, path = await service.pdf(queued.id)
    text = "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)

    assert "Reviewed note section" in text
    assert "Polished operator-reviewed report prose." in text
    assert "Raw shorthand that should not be rendered." not in text


async def test_report_and_bundle_api_are_authenticated_and_sensitive_export_is_explicit(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="API report"))
    report = await store.create(Report(engagement_id=engagement.id, title="API PDF"))
    headers = {"Authorization": "Bearer test-token"}

    async with TestClient(
        create_app(store, artifact_store=artifacts, auth_token="test-token")
    ) as client:
        assert (
            await client.post(f"/api/v1/reports/{report.id}/renders")
        ).status_code == 401
        queued_response = await client.post(
            f"/api/v1/reports/{report.id}/renders",
            headers=headers,
            json={"report_revision": report.revision},
        )
        assert queued_response.status_code == 202
        render_id = queued_response.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            detail = await client.get(
                f"/api/v1/report-renders/{render_id}", headers=headers
            )
            if detail.json()["status"] in {"completed", "failed", "interrupted"}:
                break
            await asyncio.sleep(0.02)
        assert detail.json()["status"] == "completed"
        pdf = await client.get(
            f"/api/v1/report-renders/{render_id}/pdf", headers=headers
        )
        assert pdf.status_code == 200
        assert pdf.content.startswith(b"%PDF-")

        # The single-response route is gone: a whole bundle as one response
        # could not outlive a worker handoff.
        retired = await client.post(
            f"/api/v1/engagements/{engagement.id}/export-bundle", headers=headers
        )
        assert retired.status_code == 410
        exports = f"/api/v1/engagements/{engagement.id}/bundle-exports"
        refused = await client.post(exports, headers=headers, json={})
        assert refused.status_code == 428
        acknowledged = {**headers, "X-Nebula-Sensitive-Data-Acknowledged": "true"}
        started = await client.post(exports, headers=acknowledged, json={})
        assert started.status_code == 202
        export_id = started.json()["id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            detail = await client.get(f"{exports}/{export_id}", headers=headers)
            if detail.json()["status"] not in {"queued", "exporting"}:
                break
            await asyncio.sleep(0.1)
        assert detail.json()["status"] == "ready", detail.json()
        latest = await client.get(f"{exports}/latest", headers=headers)
        assert latest.json()["id"] == export_id
        assert (
            await client.get(f"{exports}/{export_id}/download", headers=headers)
        ).status_code == 428
        bundle = await client.get(
            f"{exports}/{export_id}/download", headers=acknowledged
        )
        assert bundle.status_code == 200
        assert bundle.headers["x-nebula-bundle-version"] == "3"
        bundle_path = tmp_path / "api.nebula.zip"
        bundle_path.write_bytes(bundle.content)
        with zipfile.ZipFile(bundle_path) as archive:
            assert "entities/report_renders.json" in archive.namelist()
            assert "operation_events.json" in archive.namelist()


def _probe_verify(artifacts: ArtifactStore, monkeypatch) -> list[bool]:
    """Record, per verify() call, whether it ran on a thread with a running loop."""

    on_loop: list[bool] = []
    original = artifacts.verify

    def verify(artifact):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return original(artifact)

    monkeypatch.setattr(artifacts, "verify", verify)
    return on_loop


@async_test
async def test_pdf_export_hashes_artifacts_off_the_event_loop(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Off-loop hashing"))
    attachment = await store.create(
        artifacts.put_bytes(
            b"capture bytes", engagement_id=engagement.id, filename="capture.bin"
        )
    )
    report = await store.create(
        Report(
            engagement_id=engagement.id,
            title="Hashed off the loop",
            artifact_ids=[attachment.id],
        )
    )
    service = ReportRenderService(store=store, artifact_store=artifacts)
    on_loop = _probe_verify(artifacts, monkeypatch)

    queued = await service.request_render(report.id, report_revision=report.revision)
    await service._tasks[queued.id]
    assert (
        await store.get(ReportRender, queued.id)
    ).status == ReportRenderStatus.COMPLETED
    cached = await service.request_render(report.id, report_revision=report.revision)
    assert cached.id == queued.id

    # The attachment is hashed for the snapshot and the cached PDF is re-verified.
    assert len(on_loop) >= 2
    assert not any(on_loop)


async def test_pdf_download_route_verifies_off_the_event_loop(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Off-loop download"))
    report = await store.create(Report(engagement_id=engagement.id, title="Downloaded"))
    on_loop = _probe_verify(artifacts, monkeypatch)
    headers = {"Authorization": "Bearer test-token"}

    async with TestClient(
        create_app(store, artifact_store=artifacts, auth_token="test-token")
    ) as client:
        queued = await client.post(
            f"/api/v1/reports/{report.id}/renders",
            headers=headers,
            json={"report_revision": report.revision},
        )
        assert queued.status_code == 202
        render_id = queued.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            detail = await client.get(
                f"/api/v1/report-renders/{render_id}", headers=headers
            )
            if detail.json()["status"] in {"completed", "failed", "interrupted"}:
                break
            await asyncio.sleep(0.02)
        assert detail.json()["status"] == "completed"
        pdf = await client.get(
            f"/api/v1/report-renders/{render_id}/pdf", headers=headers
        )
        assert pdf.status_code == 200

    assert len(on_loop) >= 1
    assert not any(on_loop)


@async_test
async def test_glyph_warnings_are_aggregated_into_one_bounded_warning(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Glyph warnings"))
    service = ReportRenderService(store=store, artifact_store=artifacts)
    emoji = ["💥", "🚀", "🧪"]
    dense_text = "".join(chr(0x4E00 + offset) for offset in range(300))
    observation_ids = []
    for symbol in emoji:
        note = await store.create(
            Observation(
                engagement_id=engagement.id,
                observation_type="note",
                title=f"Note {symbol}",
                body="Plain body.",
            )
        )
        observation_ids.append(note.id)
    dense = await store.create(
        Observation(
            engagement_id=engagement.id,
            observation_type="note",
            title="Dense note",
            body=dense_text,
        )
    )
    observation_ids.append(dense.id)
    report = await store.create(
        Report(
            engagement_id=engagement.id,
            title="Many unsupported glyphs",
            observation_ids=observation_ids,
        )
    )
    unsupported = {
        ord(character) for character in "".join(emoji) + dense_text
    } - service.supported_codepoints
    assert len(unsupported) > 100

    queued = await service.request_render(report.id, report_revision=report.revision)
    await service._tasks[queued.id]
    completed = await store.get(ReportRender, queued.id)

    assert completed.status == ReportRenderStatus.COMPLETED
    glyph_warnings = [
        warning
        for warning in completed.warnings
        if warning.startswith("Unsupported glyphs replaced")
    ]
    assert len(glyph_warnings) == 1
    warning = glyph_warnings[0]
    assert f"{len(unsupported)} code points" in warning
    assert "4 fields" in warning
    assert len(warning) < 600


@async_test
async def test_render_reports_a_corrupt_artifact_row_as_an_integrity_conflict(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Corrupt artifact row"))
    stored = artifacts.put_bytes(
        b"attached", engagement_id=engagement.id, filename="attached.txt"
    )
    corrupt = await store.create(
        stored.model_copy(update={"storage_path": "../outside"})
    )
    report = await store.create(
        Report(
            engagement_id=engagement.id,
            title="Corrupt attachment",
            artifact_ids=[corrupt.id],
        )
    )
    service = ReportRenderService(store=store, artifact_store=artifacts)

    with pytest.raises(ReportRenderError, match="integrity verification") as excinfo:
        await service.request_render(report.id, report_revision=report.revision)

    assert excinfo.value.code == "artifact_integrity"
    assert excinfo.value.status_code == 409


pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("asset_count", [3, 160, 900])
def test_pdf_lists_every_asset_of_a_finding_across_pages(asset_count):
    ids = [f"asset-{index}" for index in range(asset_count)]
    snapshot = {
        "report": {"title": "Many assets", "revision": 1, "status": "approved"},
        # Every other value of a fact table comes from free text as well.
        "engagement": {
            "name": "Wide engagement",
            "status": "active",
            "client_name": "client " * asset_count,
        },
        "scope_policy": None,
        "findings": [
            {
                "id": "finding-1",
                "title": "Exposed service",
                "severity": "high",
                "status": "open",
                "asset_ids": ids,
                "description": "Reachable from the internet.",
            }
        ],
        "observations": [],
        "assets": [
            {"id": asset_id, "name": f"host-{index}.internal.example.com"}
            for index, asset_id in enumerate(ids)
        ],
        "remediations": [],
        "evidence": [],
        "artifacts": [],
    }

    pdf, _ = _PdfRenderer().build(snapshot)

    text = "".join(
        "".join((page.extract_text() or "").split())
        for page in PdfReader(BytesIO(pdf)).pages
    )
    for index in (0, asset_count // 2, asset_count - 1):
        assert f"host-{index}.internal.example.com" in text
    assert "Reachablefromtheinternet." in text


def _template_snapshot(report: Report, engagement: Engagement) -> dict:
    return {
        "report": report.model_dump(mode="json"),
        "engagement": engagement.model_dump(mode="json"),
        "scope_policy": None,
        **{
            key: []
            for key in (
                "findings",
                "observations",
                "assets",
                "remediations",
                "evidence",
                "artifacts",
            )
        },
    }


def _template_report(engagement: Engagement, **changes) -> Report:
    spec = {
        "name": "Example program",
        "version": "7",
        "fields": [
            {"key": "platform", "label": "Platform", "kind": "select",
             "options": [{"value": "web", "label": "Web application"}]},
            {"key": "area", "label": "Area", "kind": "select", "options_by": {
                "field": "platform", "map": {"web": [
                    {"value": "w1", "label": "Session handling"}]}}},
            {"key": "impact", "label": "Impact text", "kind": "textarea"},
            {"key": "consent", "label": "Consent given", "kind": "checkbox"},
            {"key": "files", "label": "Attachments", "kind": "file"},
            {"key": "build", "label": "Build number", "kind": "text", "required": True},
            {"key": "signature", "label": "Team", "kind": "text", "locked": True,
             "default": "Fixed team"},
            {"key": "write_up", "label": "Full write-up", "kind": "textarea",
             "assembled_from_sections": True},
        ],
        "sections": [
            {"key": "steps", "heading": "Steps to reproduce", "required": True},
            {"key": "fix", "heading": "Proposed fix", "required": True},
        ],
        "assembly": {"write_up": {"sections": ["steps", "fix"]}},
    }  # fmt: skip
    return Report(
        **{
            "engagement_id": engagement.id,
            "title": "Template report",
            "template_id": "template-1",
            "template_snapshot": spec,
            "field_values": {
                "platform": "web",
                "area": "w1",
                "impact": "First line <b>raw</b>\nsecond line " + "impact words " * 40,
                "consent": True,
                "files": ["capture.pcap", "notes.txt"],
            },
            # Saved in another order than the template's.
            "sections": [
                {"key": "fix", "heading": "Proposed fix", "body": " "},
                {
                    "key": "steps",
                    "heading": "Steps to reproduce",
                    "body": "1. Open **the page**\n2. Send the request",
                },
            ],
            **changes,
        }
    )


def test_pdf_prints_template_values_and_sections_in_template_order():
    engagement = Engagement(name="Template PDF")
    pdf, warnings = _PdfRenderer().build(
        _template_snapshot(_template_report(engagement), engagement)
    )
    pages = PdfReader(BytesIO(pdf)).pages
    text = " ".join(" ".join(page.extract_text() for page in pages).split())

    expected = [
        "Example program · version 7",
        "Platform Web application",
        "Area Session handling",
        "Impact text First line <b>raw</b> second line",
        "Consent given Yes",
        "Attachments • capture.pcap • notes.txt",
        "Build number Not provided (required)",
        "Team Fixed team",
        "Full write-up Written in the sections below: Steps to reproduce, Proposed fix",
        "Steps to reproduce 1. Open **the page** 2. Send the request",
        "Proposed fix Not provided (required)",
        "Findings No findings selected",
    ]
    positions = [text.find(part) for part in expected]
    assert -1 not in positions, (positions, text)
    assert positions == sorted(positions)
    assert warnings == []


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (
            {"signoff": {"operator_display_name": "Example Operator"}},
            "Signed off by Example Operator Signed off at",
        ),
        (
            {},
            "Signed off by Operator operator-id-1 (name not recorded at sign-off) "
            "Signed off at",
        ),
    ],
)
def test_pdf_names_who_signed_the_report(metadata, expected):
    engagement = Engagement(name="Signed PDF")
    report = _template_report(
        engagement,
        status="final",
        signed_off_by="operator-id-1",
        signed_off_at="2026-12-26T10:00:00Z",
        metadata=metadata,
    )
    pdf, _ = _PdfRenderer().build(_template_snapshot(report, engagement))
    text = " ".join(
        " ".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages).split()
    )
    assert expected in text


@async_test
async def test_a_second_request_joins_the_running_render(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "nebula.db")
    engagement = await store.create(Engagement(name="Slow render"))
    report = await store.create(Report(engagement_id=engagement.id, title="Slow"))
    service = ReportRenderService(
        store=store, artifact_store=ArtifactStore(tmp_path / "artifacts")
    )
    release = asyncio.Event()

    async def slow(self, _render, snapshot):
        await release.wait()
        return self._build_pdf(snapshot)

    monkeypatch.setattr(ReportRenderService, "_render_pdf_with_budget", slow)

    async def request():
        return await service.request_render(report.id, report_revision=report.revision)

    first, together = await asyncio.gather(request(), request())
    later = await request()
    assert {first.id, together.id, later.id} == {first.id}
    assert later.status == ReportRenderStatus.QUEUED

    release.set()
    await service._tasks[first.id]
    assert (await request()).id == first.id
    assert len(await store.list_entities(ReportRender)) == 1
    # Changed content is another PDF, even while the first is cached.
    changed = await store.update(Report, report.id, {"title": "Slow, edited"})
    second = await service.request_render(report.id, report_revision=changed.revision)
    assert second.id != first.id
    await service._tasks[second.id]


@async_test
async def test_a_render_that_lost_its_task_is_reported_interrupted(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Lost render"))
    report = await store.create(Report(engagement_id=engagement.id, title="Lost"))
    headers = {"Authorization": "Bearer test-token"}
    app = create_app(store, artifact_store=artifacts, auth_token="test-token")
    service = app.state.report_render_service
    release = asyncio.Event()
    failing = 0
    read = store.get

    async def unreliable(model, entity_id, *args, **kwargs):
        nonlocal failing
        task = asyncio.current_task()
        if failing and task is not None and task.get_name().startswith("report-render"):
            failing -= 1
            raise OSError("synthetic database outage")
        return await read(model, entity_id, *args, **kwargs)

    monkeypatch.setattr(store, "get", unreliable)

    async def slow(self, _render, snapshot):
        await release.wait()
        return self._build_pdf(snapshot)

    monkeypatch.setattr(ReportRenderService, "_render_pdf_with_budget", slow)

    async with TestClient(app) as client:

        async def outcome():
            queued = await client.post(
                f"/api/v1/reports/{report.id}/renders",
                headers=headers,
                json={"report_revision": report.revision},
            )
            url = f"/api/v1/report-renders/{queued.json()['id']}"
            if task := service._tasks.get(queued.json()["id"]):
                await asyncio.wait([task], timeout=0.3)
            return (await client.get(url, headers=headers)).json()["status"]

        # One failed read: the task reports it.
        failing = 1
        assert await outcome() == "failed"
        # The report of it fails too: nothing runs the render any more.
        failing = 2
        assert await outcome() == "interrupted"
        # A render that still runs stays what it is.
        assert await outcome() == "queued"
        release.set()
        await asyncio.wait(list(service._tasks.values()))
        assert await outcome() == "completed"
