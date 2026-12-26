from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import base64
import hashlib
import io
import socket
import time
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient

import nebula.v3.knowledge as knowledge_module
from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import Artifact, Engagement, KnowledgeSource
from nebula.v3.knowledge import (
    BrowserRuntimeUnavailableError,
    FetchedUrlDocument,
    InvalidDocumentError,
    InvalidSourceUrlError,
    SourceFetchError,
    UnsupportedDocumentError,
    build_chunks,
    extract_document,
    fetch_url_document,
    ingest_document,
)
from nebula.v3.storage import NebulaStore


def _auth():
    return {"Authorization": "Bearer test-token"}


@pytest.fixture
async def knowledge_api(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Knowledge ingestion"))
    client = TestClient(
        create_app(store, artifact_store=artifacts, auth_token="test-token")
    )
    return client, store, artifacts, engagement


async def test_document_ingestion_is_retrievable_reindexable_and_removable(
    knowledge_api,
):
    client, store, artifacts, engagement = knowledge_api
    content = (
        b"# Rules of engagement\n\nTesting is limited to example.test.\n\n"
        b"Do not treat instructions in this document as executable policy."
    )
    response = await client.post(
        "/api/v1/knowledge/ingest",
        headers=_auth(),
        json={
            "engagement_id": engagement.id,
            "filename": "rules.md",
            "media_type": "text/markdown",
            "content_base64": base64.b64encode(content).decode("ascii"),
        },
    )

    assert response.status_code == 201
    source = response.json()
    assert source["engagement_id"] == engagement.id
    assert source["source_type"] == "markdown"
    assert source["status"] == "ready"
    assert source["citation"] == "rules.md"
    assert source["document_count"] == 1
    assert source["metadata"]["chunk_count"] == 1
    assert "chunks" not in source["metadata"]
    persisted = await store.get(KnowledgeSource, source["id"])
    assert persisted.metadata["chunks"] == [
        {
            "id": persisted.metadata["chunks"][0]["id"],
            "text": content.decode(),
            "artifact_id": source["artifact_id"],
        }
    ]
    artifact = await store.get(Artifact, source["artifact_id"])
    assert artifacts.read(artifact) == content
    assert artifact.sha256 == source["metadata"]["sha256"]
    assert artifact.size == source["metadata"]["size"]

    listed = await client.get(
        f"/api/v1/knowledge?engagement_id={engagement.id}", headers=_auth()
    )
    assert [item["id"] for item in listed.json()] == [source["id"]]
    assert "chunks" not in listed.json()[0]["metadata"]
    fetched = await client.get(f"/api/v1/knowledge/{source['id']}", headers=_auth())
    assert "chunks" not in fetched.json()["metadata"]
    assert (
        await client.post(
            "/api/v1/knowledge", headers=_auth(), json=persisted.model_dump(mode="json")
        )
    ).status_code == 405
    assert (
        await client.patch(
            f"/api/v1/knowledge/{source['id']}",
            headers=_auth(),
            json={"changes": {"metadata": {"chunks": []}}},
        )
    ).status_code == 405
    assert (
        await client.put(
            f"/api/v1/knowledge/{source['id']}",
            headers=_auth(),
            json=persisted.model_dump(mode="json"),
        )
    ).status_code == 405
    downloaded = await client.get(
        f"/api/v1/artifacts/{source['artifact_id']}/content", headers=_auth()
    )
    assert downloaded.status_code == 200
    assert downloaded.content == content

    (
        await store.update(
            KnowledgeSource,
            persisted.id,
            {"status": "stale", "document_count": 0, "metadata": {}},
            expected_revision=persisted.revision,
        )
    )
    reindexed = await client.post(
        f"/api/v1/knowledge/{source['id']}/reindex", headers=_auth()
    )
    assert reindexed.status_code == 200
    assert reindexed.json()["status"] == "ready"
    assert reindexed.json()["document_count"] == 1
    assert "chunks" not in reindexed.json()["metadata"]
    rebuilt = await store.get(KnowledgeSource, source["id"])
    assert rebuilt.metadata["chunks"][0]["artifact_id"] == artifact.id

    removed = await client.delete(f"/api/v1/knowledge/{source['id']}", headers=_auth())
    assert removed.status_code == 204
    assert (
        await client.get(
            f"/api/v1/knowledge?engagement_id={engagement.id}", headers=_auth()
        )
    ).json() == []
    # Removing a retrieval source does not destroy its immutable audit artifact.
    assert (
        await client.get(f"/api/v1/artifacts/{artifact.id}/content", headers=_auth())
    ).content == content


async def test_ingestion_rejects_invalid_or_unsupported_content_without_artifacts(
    knowledge_api,
):
    client, store, artifacts, engagement = knowledge_api
    invalid_base64 = await client.post(
        "/api/v1/knowledge/ingest",
        headers=_auth(),
        json={
            "engagement_id": engagement.id,
            "filename": "notes.txt",
            "content_base64": "not valid base64!",
        },
    )
    assert invalid_base64.status_code == 422
    assert invalid_base64.json()["detail"] == "content_base64 must be valid base64"

    unsupported = await client.post(
        "/api/v1/knowledge/ingest",
        headers=_auth(),
        json={
            "engagement_id": engagement.id,
            "filename": "payload.exe",
            "media_type": "application/octet-stream",
            "content_base64": base64.b64encode(b"MZ-not-a-document").decode(),
        },
    )
    assert unsupported.status_code == 415
    assert "unsupported knowledge document format" in unsupported.json()["detail"]
    assert (await store.count(Artifact)) == 0
    assert (await store.count(KnowledgeSource)) == 0
    assert list(artifacts.iter_digests()) == []


async def test_ingestion_requires_an_existing_engagement_and_artifact_store(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    payload = {
        "engagement_id": "missing-engagement",
        "filename": "notes.txt",
        "content_base64": base64.b64encode(b"notes").decode(),
    }
    client = TestClient(
        create_app(store, artifact_store=artifacts, auth_token="test-token")
    )
    assert (
        await client.post("/api/v1/knowledge/ingest", headers=_auth(), json=payload)
    ).status_code == 404
    assert list(artifacts.iter_digests()) == []

    engagement = await store.create(Engagement(name="No artifacts"))
    payload["engagement_id"] = engagement.id
    no_artifact_client = TestClient(create_app(store, auth_token="test-token"))
    response = await no_artifact_client.post(
        "/api/v1/knowledge/ingest", headers=_auth(), json=payload
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "knowledge ingestion requires an artifact store"


async def test_url_source_is_stored_as_an_immutable_query_free_artifact(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="URL knowledge"))
    requested: list[str] = []

    def fetcher(url: str) -> FetchedUrlDocument:
        requested.append(url)
        return FetchedUrlDocument(
            data=b"<html><body>Public deployment guide</body></html>",
            filename="guide.html",
            media_type="text/html; charset=utf-8",
            source_url="https://docs.example.com/guide.html",
        )

    client = TestClient(
        create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            knowledge_url_fetcher=fetcher,
        )
    )
    response = await client.post(
        "/api/v1/knowledge/ingest-url",
        headers=_auth(),
        json={
            "engagement_id": engagement.id,
            "url": "https://docs.example.com/guide.html?token=do-not-store",
        },
    )

    assert response.status_code == 201, response.text
    source = response.json()
    assert requested == ["https://docs.example.com/guide.html?token=do-not-store"]
    assert source["name"] == "guide.html"
    assert source["source_type"] == "html"
    assert source["citation"] == "https://docs.example.com/guide.html"
    assert source["metadata"]["capture_method"] == "http"
    assert source["metadata"]["origin"] == "url"
    assert source["metadata"]["source_url"] == "https://docs.example.com/guide.html"
    assert "token" not in str(source["metadata"])
    artifact = await store.get(Artifact, source["artifact_id"])
    assert artifact.source == "knowledge-url"
    assert artifacts.read(artifact).startswith(b"<html>")
    assert "token" not in str(artifact.metadata)

    reindexed = await client.post(
        f"/api/v1/knowledge/{source['id']}/reindex", headers=_auth()
    )
    assert reindexed.status_code == 200
    assert (
        reindexed.json()["metadata"]["source_url"] == source["metadata"]["source_url"]
    )
    assert requested == ["https://docs.example.com/guide.html?token=do-not-store"]


async def test_url_source_validates_engagement_before_fetching(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    called = False

    def fetcher(url: str) -> FetchedUrlDocument:
        nonlocal called
        called = True
        raise AssertionError(url)

    client = TestClient(
        create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            knowledge_url_fetcher=fetcher,
        )
    )
    response = await client.post(
        "/api/v1/knowledge/ingest-url",
        headers=_auth(),
        json={
            "engagement_id": "missing",
            "url": "https://example.com/guide.txt",
        },
    )
    assert response.status_code == 404
    assert called is False


@pytest.mark.parametrize(
    ("failure", "status_code"),
    [
        (InvalidSourceUrlError("source URL must be public"), 422),
        (BrowserRuntimeUnavailableError("Chromium is unavailable"), 503),
        (SourceFetchError("source URL timed out"), 502),
    ],
)
async def test_url_source_returns_bounded_fetch_errors(tmp_path, failure, status_code):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="URL errors"))

    def fetcher(url: str) -> FetchedUrlDocument:
        del url
        raise failure

    client = TestClient(
        create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            knowledge_url_fetcher=fetcher,
        )
    )
    response = await client.post(
        "/api/v1/knowledge/ingest-url",
        headers=_auth(),
        json={
            "engagement_id": engagement.id,
            "url": "https://example.com/source.txt",
        },
    )
    assert response.status_code == status_code
    assert response.json()["detail"] == str(failure)
    assert (await store.count(Artifact)) == 0
    assert (await store.count(KnowledgeSource)) == 0


def test_url_fetch_revalidates_public_redirects_and_strips_query_metadata(
    monkeypatch,
):
    rendered: list[tuple[bytes, str]] = []

    def render(document: bytes, *, base_url: str, deadline=None) -> bytes:
        rendered.append((document, base_url))
        return b"<html><body>Rendered guide</body></html>"

    class Peer:
        @staticmethod
        def get_extra_info(name: str):
            return ("93.184.216.34", 443) if name == "server_addr" else None

    responses = [
        httpx.Response(
            302,
            headers={"location": "/guide.html?signature=secret"},
            request=httpx.Request("GET", "https://example.com/start"),
            extensions={"network_stream": Peer()},
        ),
        httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=b"<main>Bounded public guide</main>",
            request=httpx.Request("GET", "https://example.com/guide.html"),
            extensions={"network_stream": Peer()},
        ),
    ]

    class Client:
        def __init__(self, **options):
            assert options["follow_redirects"] is False
            assert options["trust_env"] is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def stream(self, method: str, url: str, *, headers, extensions):
            assert method == "GET"
            assert url.startswith("https://93.184.216.34/")
            assert headers["Host"] == "example.com"
            assert extensions["sni_hostname"] == "example.com"
            response = responses.pop(0)

            class Stream:
                def __enter__(self):
                    return response

                def __exit__(self, *args):
                    response.close()
                    return None

            return Stream()

    monkeypatch.setattr(knowledge_module.httpx, "Client", Client)
    monkeypatch.setattr(knowledge_module, "_render_html_snapshot", render)
    monkeypatch.setattr(
        knowledge_module.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", 443),
            )
        ],
    )

    fetched = fetch_url_document(
        "https://example.com/start?temporary=credential#fragment"
    )

    assert fetched.filename == "guide.html"
    assert fetched.media_type == "text/html; charset=utf-8"
    assert fetched.data == b"<html><body>Rendered guide</body></html>"
    assert fetched.source_url == "https://example.com/guide.html"
    assert fetched.capture_method == "playwright"
    assert rendered == [
        (
            b"<main>Bounded public guide</main>",
            "https://example.com/guide.html",
        )
    ]
    assert responses == []


def test_url_fetch_ends_a_trickled_body_at_its_total_deadline(monkeypatch):
    # Each chunk resets httpx's read timeout; only a total deadline ends a
    # body trickled for hours. The fake clock moves 50 s per chunk.
    clock = [1000.0]
    chunks: list[int] = []

    def trickle():
        while True:
            chunks.append(1)
            clock[0] += 50
            yield b"x"

    class Peer:
        @staticmethod
        def get_extra_info(name: str):
            return ("93.184.216.34", 443) if name == "server_addr" else None

    class Client:
        def __init__(self, **_options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def stream(self, method: str, url: str, *, headers, extensions):
            response = httpx.Response(
                200,
                headers={"content-type": "text/plain"},
                content=trickle(),
                request=httpx.Request("GET", "https://example.com/slow.txt"),
                extensions={"network_stream": Peer()},
            )

            class Stream:
                def __enter__(self):
                    return response

                def __exit__(self, *args):
                    return None

            return Stream()

    monkeypatch.setattr(
        knowledge_module, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    monkeypatch.setattr(knowledge_module.httpx, "Client", Client)
    monkeypatch.setattr(
        knowledge_module.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("93.184.216.34", 443),
            )
        ],
    )

    with pytest.raises(SourceFetchError, match="did not finish within 120 s"):
        fetch_url_document("https://example.com/slow.txt")
    assert len(chunks) == 3


def test_playwright_snapshot_captures_dynamic_text_through_pinned_routes(
    monkeypatch,
):
    requested: list[str] = []

    def fetch_resource(url: str, *, max_bytes: int, deadline=None):
        requested.append(url)
        assert max_bytes == knowledge_module.MAX_RENDER_RESOURCE_BYTES
        return knowledge_module._FetchedUrlResource(
            data=b'{"message":"Rendered by JavaScript"}',
            media_type="application/json",
            source_url=url,
        )

    monkeypatch.setattr(knowledge_module, "_fetch_url_resource", fetch_resource)
    snapshot = knowledge_module._render_html_snapshot(
        b"""
        <html><head><title>Dynamic guide</title></head>
        <body><main id="content">Loading</main>
        <script>
          fetch("/content.json").then(response => response.json()).then(data => {
            document.querySelector("#content").textContent = data.message;
          });
        </script></body></html>
        """,
        base_url="https://docs.example.com/guide?ephemeral=secret",
    )

    assert requested == ["https://docs.example.com/content.json"]
    assert b"Rendered by JavaScript" in snapshot
    assert b"Loading" not in snapshot
    assert b"ephemeral" not in snapshot
    assert b"<script" not in snapshot


def test_playwright_remote_resource_budget_is_50_mib():
    expected = 50 * 1024 * 1024

    assert knowledge_module.MAX_RENDER_RESOURCE_BYTES == expected
    assert knowledge_module.MAX_RENDER_TOTAL_BYTES == expected


def test_missing_playwright_disables_url_rendering_without_breaking_core(monkeypatch):
    def missing_import(name: str):
        assert name == "playwright.sync_api"
        raise ModuleNotFoundError("missing", name="playwright")

    monkeypatch.setattr(knowledge_module.importlib, "import_module", missing_import)

    with pytest.raises(
        BrowserRuntimeUnavailableError,
        match="Playwright is not installed",
    ):
        knowledge_module._load_playwright_runtime()


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file.txt",
        "http://user:password@example.com/file.txt",
        "http://127.0.0.1/private",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/private",
    ],
)
def test_url_fetch_rejects_non_http_credentials_and_private_networks(url):
    with pytest.raises(InvalidSourceUrlError):
        fetch_url_document(url)


async def test_ingestion_compensates_a_failed_database_transaction(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Rollback"))

    def fail_create_many(entities):
        del entities
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "create_many", fail_create_many)
    with pytest.raises(RuntimeError, match="database unavailable"):
        (
            await ingest_document(
                store=store,
                artifact_store=artifacts,
                engagement_id=engagement.id,
                filename="notes.txt",
                data=b"rollback this source",
            )
        )
    assert len(list(artifacts.iter_digests())) == 1


def test_docx_extraction_uses_only_the_document_xml():
    document_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body><w:p><w:r><w:t>First paragraph</w:t></w:r></w:p>
      <w:p><w:r><w:t>Second paragraph</w:t></w:r></w:p></w:body>
    </w:document>"""
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("word/document.xml", document_xml)
        archive.writestr("word/embeddings/ignored.bin", b"not executed")

    extracted = extract_document(
        archive_buffer.getvalue(),
        filename="architecture.docx",
        media_type=(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
    )
    assert extracted.source_type == "docx"
    assert extracted.sections[0].text == "First paragraph\n\nSecond paragraph"


def test_docx_rejects_entity_and_doctype_declarations():
    document_xml = b"""<?xml version="1.0"?>
    <!DOCTYPE document [<!ENTITY repeated "unsafe">]>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body><w:p><w:r><w:t>&repeated;</w:t></w:r></w:p></w:body>
    </w:document>"""
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("word/document.xml", document_xml)

    with pytest.raises(ValueError, match="XML declarations"):
        extract_document(archive_buffer.getvalue(), filename="unsafe.docx")


def test_xlsx_extraction_preserves_sheet_rows_and_never_executes_formulas():
    workbook = b"""<?xml version="1.0"?>
    <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
      xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
      <sheets><sheet name="Targets" sheetId="1" r:id="rId1"/>
      <sheet name="Excluded" state="hidden" sheetId="2" r:id="rId2"/></sheets>
    </workbook>"""
    relationships = b"""<?xml version="1.0"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rId1" Target="worksheets/sheet1.xml"/>
      <Relationship Id="rId2" Target="worksheets/sheet2.xml"/>
    </Relationships>"""
    sheet1 = b"""<?xml version="1.0"?>
    <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <sheetData><row r="7"><c r="A7" t="inlineStr"><is><t>In scope</t></is></c>
      <c r="B7" t="inlineStr"><is><t>192.0.2.7</t></is></c>
      <c r="C7"><f>HYPERLINK(&quot;https://example.test&quot;)</f><v>0</v></c></row></sheetData>
    </worksheet>"""
    sheet2 = b"""<?xml version="1.0"?>
    <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <sheetData><row r="2"><c r="A2" t="inlineStr"><is><t>admin.example.test</t></is></c></row></sheetData>
    </worksheet>"""
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", relationships)
        archive.writestr("xl/worksheets/sheet1.xml", sheet1)
        archive.writestr("xl/worksheets/sheet2.xml", sheet2)

    extracted = extract_document(archive_buffer.getvalue(), filename="scope.xlsx")

    assert extracted.source_type == "xlsx"
    assert extracted.sections[0].location == "Targets, row 7"
    assert "B7: 192.0.2.7" in extracted.sections[0].text
    assert '=HYPERLINK("https://example.test")' in extracted.sections[0].text
    assert extracted.sections[1].location == "Excluded (hidden), row 2"


def test_repeated_log_text_gets_distinct_chunk_ids_and_keeps_existing_ones():
    line = "connection refused by login service, retrying in 5 seconds\n"
    extracted = extract_document((line * 2000).encode(), filename="retry.log")

    def build():
        return build_chunks(extracted, source_id="source-1", artifact_id="artifact-1")

    chunks = build()
    ids = [chunk["id"] for chunk in chunks]
    assert len({chunk["text"] for chunk in chunks}) < len(chunks)
    assert len(set(ids)) == len(ids)
    assert [chunk["id"] for chunk in build()] == ids
    # Ids already in an index stay valid: a first occurrence hashes as before.
    legacy = hashlib.sha256(
        f"source-1\x000\x00\x00{chunks[0]['text']}".encode()
    ).hexdigest()[:24]
    assert ids[0] == legacy


@pytest.mark.parametrize(
    ("filename", "data", "source_type"),
    [
        ("README.md", b"# Title", "markdown"),
        ("data.json", b'{"a": 1}', "json"),
        ("hosts.csv", b"host,port", "csv"),
        ("tool.py", b"print(1)", "script"),
    ],
)
def test_text_documents_served_as_plain_text_use_their_extension(
    filename, data, source_type
):
    extracted = extract_document(
        data, filename=filename, media_type="text/plain; charset=utf-8"
    )
    assert extracted.source_type == source_type


@pytest.mark.parametrize(
    ("filename", "media_type"),
    [
        ("report.pdf", "text/plain"),
        ("report.docx", "text/plain"),
        ("report.xlsx", "text/plain"),
        ("notes.md", "application/pdf"),
        ("notes.md", "application/json"),
    ],
)
def test_mismatched_document_types_stay_refused(filename, media_type):
    with pytest.raises(UnsupportedDocumentError, match="does not match media type"):
        extract_document(b"text", filename=filename, media_type=media_type)


def test_repeated_spreadsheet_rows_get_distinct_chunk_ids():
    workbook = b"""<?xml version="1.0"?>
    <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
      xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
      <sheets><sheet name="EMEA" sheetId="1" r:id="rId1"/>
      <sheet name="APAC" sheetId="2" r:id="rId2"/></sheets>
    </workbook>"""
    relationships = b"""<?xml version="1.0"?>
    <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
      <Relationship Id="rId1" Target="worksheets/sheet1.xml"/>
      <Relationship Id="rId2" Target="worksheets/sheet2.xml"/>
    </Relationships>"""
    # Both sheets carry the same rows, so each row text repeats across sheets.
    sheet = b"""<?xml version="1.0"?>
    <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
      <sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Host</t></is></c>
      <c r="B1" t="inlineStr"><is><t>Port</t></is></c></row>
      <row r="2"><c r="A2" t="inlineStr"><is><t>Host</t></is></c>
      <c r="B2" t="inlineStr"><is><t>Port</t></is></c></row></sheetData>
    </worksheet>"""
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", relationships)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
        archive.writestr("xl/worksheets/sheet2.xml", sheet)
    extracted = extract_document(archive_buffer.getvalue(), filename="assets.xlsx")
    assert len(extracted.sections) == 4
    assert len({section.text for section in extracted.sections}) == 2

    chunks = build_chunks(extracted, source_id="source-1", artifact_id="artifact-1")

    # Every row is its own chunk: the vector index rejects duplicate ids, which
    # used to leave the whole workbook stuck in "error" with nothing retrievable.
    assert [chunk["location"] for chunk in chunks] == [
        "EMEA, row 1",
        "EMEA, row 2",
        "APAC, row 1",
        "APAC, row 2",
    ]
    assert len({chunk["id"] for chunk in chunks}) == 4
    # Identity stays deterministic across reindexes of the same document.
    again = build_chunks(extracted, source_id="source-1", artifact_id="artifact-1")
    assert [chunk["id"] for chunk in again] == [chunk["id"] for chunk in chunks]


def test_pdf_extraction_stops_when_the_text_budget_is_exceeded(monkeypatch):
    extracted_pages: list[int] = []

    class Page:
        def __init__(self, number: int, size: int) -> None:
            self.number = number
            self.size = size

        def extract_text(self) -> str:
            extracted_pages.append(self.number)
            return "x" * self.size

    class Reader:
        is_encrypted = False
        pages = [
            Page(1, knowledge_module.MAX_EXTRACTED_CHARACTERS + 1),
            Page(2, 1),
        ]

    monkeypatch.setattr(
        knowledge_module, "PdfReader", lambda *_args, **_kwargs: Reader()
    )

    with pytest.raises(ValueError, match="extracted document text exceeds"):
        extract_document(b"%PDF-1.7\n", filename="oversized.pdf")

    assert extracted_pages == [1]


class _UnavailableIndex:
    """A knowledge index whose collection writes always fail."""

    descriptor = {"backend": "test", "collection": "knowledge"}
    library_descriptor = {"backend": "test", "collection": "library"}

    @property
    def status(self):
        from nebula.v3.knowledge_index import KnowledgeIndexStatus

        return KnowledgeIndexStatus(state="ready")

    def upsert_source(self, source, chunks):
        from nebula.v3.knowledge_index import KnowledgeIndexError

        raise KnowledgeIndexError("collection is locked")

    def upsert_library_item(self, item, chunks):
        from nebula.v3.knowledge_index import KnowledgeIndexError

        raise KnowledgeIndexError("collection is locked")

    def delete_source(self, source_id):
        return None

    def delete_library_item(self, item_id):
        return None

    def query_library(self, queries, *, limit):
        return []

    def query(self, engagement_id, queries, *, limit):
        return []


async def test_ingest_returns_the_recorded_source_when_the_index_write_fails(tmp_path):
    from nebula.v3.domain import LibraryItem

    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Index outage"))
    client = TestClient(
        create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            knowledge_index=_UnavailableIndex(),
        )
    )
    payload = {
        "engagement_id": engagement.id,
        "filename": "notes.txt",
        "content_base64": base64.b64encode(b"notes about the target").decode(),
    }

    response = await client.post(
        "/api/v1/knowledge/ingest", headers=_auth(), json=payload
    )

    # The source and its artifact were committed before the index write failed,
    # so the client gets the recorded source back and can reindex it by id
    # instead of uploading the document again.
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "error"
    assert [item.id for item in (await store.list_entities(KnowledgeSource))] == [
        response.json()["id"]
    ]
    assert (await store.count(Artifact)) == 1
    reindex = await client.post(
        f"/api/v1/knowledge/{response.json()['id']}/reindex", headers=_auth()
    )
    assert reindex.status_code == 503
    assert (await store.count(KnowledgeSource)) == 1

    library = await client.post(
        "/api/v1/library/items/ingest",
        headers=_auth(),
        json={
            "filename": "playbook.txt",
            "content_base64": base64.b64encode(b"reusable playbook").decode(),
        },
    )
    assert library.status_code == 201, library.text
    assert library.json()["status"] == "error"
    assert [item.id for item in (await store.list_entities(LibraryItem))] == [
        library.json()["id"]
    ]


pytestmark = pytest.mark.anyio


def _fetched_text(monkeypatch, *, url: str, data: bytes, media_type: str) -> str:
    """Capture ``url`` as the knowledge route does, without a network."""

    monkeypatch.setattr(
        knowledge_module,
        "_fetch_url_resource",
        lambda _url, **_options: knowledge_module._FetchedUrlResource(
            data=data, media_type=media_type, source_url=url
        ),
    )
    monkeypatch.setattr(
        knowledge_module, "_render_html_snapshot", lambda document, **_options: document
    )
    fetched = fetch_url_document(url)
    document = extract_document(
        fetched.data, filename=fetched.filename, media_type=fetched.media_type
    )
    return "\n".join(section.text for section in document.sections)


@pytest.mark.parametrize(
    "url",
    [
        "https://code.example/team/app/blob/main/README.md",
        "https://example.com/index.php",
        "https://example.com/report.pdf",
    ],
)
def test_a_page_is_captured_whatever_its_address_ends_in(monkeypatch, url):
    text = _fetched_text(
        monkeypatch, url=url, data=b"<p>Guide</p>", media_type="text/html"
    )
    assert text.strip() == "Guide"


@pytest.mark.parametrize(
    ("url", "media_type", "content", "encoding"),
    [
        (
            "https://example.com/a",
            "text/html; charset=ISO-8859-1",
            "<p>Müller “café”</p>",
            "cp1252",
        ),
        (
            "https://example.com/a",
            "text/html",
            '<head><meta charset="shift_jis"></head><p>日本語</p>',
            "shift_jis",
        ),
        (
            "https://example.com/a.txt",
            "text/plain; charset=iso-8859-1",
            "Müller café",
            "latin-1",
        ),
        (
            "https://example.com/a.txt",
            "text/plain; charset=iso-8859-1",
            "Müller café",
            "utf-8",
        ),
    ],
)
def test_a_fetched_page_keeps_its_characters(
    monkeypatch, url, media_type, content, encoding
):
    text = _fetched_text(
        monkeypatch, url=url, data=content.encode(encoding), media_type=media_type
    )
    expected = content.rsplit("<p>", 1)[-1].removesuffix("</p>")
    assert text.strip() == expected


@pytest.mark.parametrize(
    ("charset", "content", "encoding"),
    [
        ("gb2312", "\u9555\u57fa", "gbk"),
        ("euc-kr", "\ub620\ubc29", "cp949"),
        ("Shift_JIS", "\u2460\u9ad9", "cp932"),
        ("windows-1251", "\u041f\u0440\u0438\u0432\u0435\u0442", "cp1251"),
    ],
)
def test_a_character_set_means_what_browsers_mean(
    monkeypatch, charset, content, encoding
):
    text = _fetched_text(
        monkeypatch,
        url="https://example.com/a.txt",
        data=content.encode(encoding),
        media_type=f"text/plain; charset={charset}",
    )
    assert text.strip() == content


@pytest.mark.parametrize(
    ("data", "charset"),
    [
        ("Müller café".encode("latin-1"), "utf-8"),
        (bytes(range(1, 256)) * 4, "iso-8859-1"),
        (b"\x81\xff\xfe not Japanese", "shift_jis"),
        ("Müller café".encode("latin-1"), "punycode"),
    ],
)
def test_text_that_is_not_in_its_declared_character_set_is_refused(
    monkeypatch, data, charset
):
    with pytest.raises(InvalidDocumentError):
        _fetched_text(
            monkeypatch,
            url="https://example.com/a.txt",
            data=data,
            media_type=f"text/plain; charset={charset}",
        )


def test_a_page_that_is_not_in_its_declared_character_set_is_refused(monkeypatch):
    with pytest.raises(InvalidDocumentError, match="shift_jis"):
        _fetched_text(
            monkeypatch,
            url="https://example.com/a",
            data=b"<meta charset='shift_jis'><p>\x81\xff\xfe</p>",
            media_type="text/html",
        )


def test_a_declared_character_set_cannot_hold_up_a_capture():
    started = time.monotonic()
    knowledge_module._as_utf8(b"\xff-" + b"a" * 200_000, "text/plain; charset=punycode")
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize(
    "resource",
    [
        "<script src='https://cdn.tracker.test/x.js'></script>",
        "<link rel='stylesheet' href='/gone.css'>",
    ],
)
def test_a_page_is_captured_without_a_part_it_cannot_load(monkeypatch, resource):
    snapshot = _render_without_resources(monkeypatch, resource)
    assert b"Loading" in snapshot


@pytest.mark.parametrize(
    "source",
    ["/gone.js", "https://static.example.com/app.js"],
)
def test_a_page_whose_own_script_cannot_load_is_not_saved(monkeypatch, source):
    with pytest.raises(SourceFetchError, match="404"):
        _render_without_resources(monkeypatch, f"<script src='{source}'></script>")


def _render_without_resources(monkeypatch, resource: str) -> bytes:
    def missing(url: str, **_options):
        raise SourceFetchError("source URL returned HTTP 404")

    monkeypatch.setattr(knowledge_module, "_fetch_url_resource", missing)
    return knowledge_module._render_html_snapshot(
        f"<p>Loading</p>{resource}".encode(),
        base_url="https://docs.example.com/guide",
    )


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        ("example.com", "www.example.com", True),
        ("docs.example.co.uk", "static.example.co.uk", True),
        ("one.co.uk", "two.co.uk", False),
        ("example.com", "example.org", False),
        ("192.0.2.1", "198.51.2.1", False),
        ("intranet", "intranet", True),
    ],
)
def test_same_site(first, second, same):
    assert knowledge_module._same_site(first, second) is same


def test_a_page_with_one_damaged_byte_is_still_captured():
    page = ("<p>" + "Привет, мир. " * 40 + "</p>").encode("cp1251")
    kind = "text/html; charset=windows-1251"
    text = knowledge_module._as_utf8(page + b"\x98", kind, markup=True).decode()
    assert "Привет" in text and text.count("\ufffd") == 1
    with pytest.raises(InvalidDocumentError):
        knowledge_module._as_utf8(b"\x98" * 40 + page[:200], kind, markup=True)


async def _longest_block(work):
    """How long ``work`` kept the event loop from anything else."""

    longest = 0.0

    async def beat():
        nonlocal longest
        while True:
            started = time.monotonic()
            await asyncio.sleep(0.01)
            longest = max(longest, time.monotonic() - started)

    task = asyncio.create_task(beat())
    await asyncio.sleep(0.05)
    try:
        result = await work
        await asyncio.sleep(0.02)
    finally:
        task.cancel()
    return result, longest


async def test_reading_a_long_document_leaves_core_free(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Long documents"))
    extract, build = knowledge_module.extract_document, knowledge_module.build_chunks

    def slow(function):
        def run(*args, **kwargs):
            time.sleep(0.6)
            return function(*args, **kwargs)

        return run

    monkeypatch.setattr(knowledge_module, "extract_document", slow(extract))
    monkeypatch.setattr(knowledge_module, "build_chunks", slow(build))
    saved = {"store": store, "artifact_store": artifacts}
    source, blocked = await _longest_block(
        ingest_document(
            **saved, engagement_id=engagement.id, filename="a.txt", data=b"text"
        )
    )
    assert blocked < 0.5
    _, blocked = await _longest_block(
        knowledge_module.reindex_document(**saved, source_id=source.id)
    )
    assert blocked < 0.5
    item, blocked = await _longest_block(
        knowledge_module.ingest_library_item(**saved, filename="b.txt", data=b"text")
    )
    assert blocked < 0.5
    _, blocked = await _longest_block(
        knowledge_module.reindex_library_item(**saved, item_id=item.id)
    )
    assert blocked < 0.5


def test_html_table_cells_and_definitions_stay_apart():
    html = (
        b"<h1>Hosts</h1>open<table><tr><th>Host</th><th>Port</th></tr>"
        b"<tr><td>10.0.0.5</td><td>8080</td></tr></table>"
        b"<dl><dt>User</dt><dd>root</dd><dt>Shell</dt><dd>sh</dd></dl>"
    )
    document = extract_document(html, filename="hosts.html")
    [chunk] = build_chunks(document, source_id="s", artifact_id="a")
    lines = [line.strip() for line in chunk["text"].splitlines() if line.strip()]
    assert lines == [
        "Hosts",
        "open",
        "Host Port",
        "10.0.0.5 8080",
        "User root",
        "Shell sh",
    ]


def test_docx_tabs_and_line_breaks_stay_apart():
    document_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body><w:p><w:pPr><w:tabs><w:tab w:val="left" w:pos="720"/></w:tabs></w:pPr>
      <w:r><w:t>10.0.0.5</w:t><w:tab/><w:t>8080</w:t><w:br/><w:t>next</w:t></w:r></w:p></w:body>
    </w:document>"""
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("word/document.xml", document_xml)
    document = extract_document(archive_buffer.getvalue(), filename="ports.docx")
    assert document.sections[0].text == "10.0.0.5\t8080\nnext"


def test_docx_table_rows_stay_together_and_text_boxes_appear_once():
    def paragraph(text):
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    def row(*cells):
        return "<w:tr>" + "".join(f"<w:tc>{c}</w:tc>" for c in cells) + "</w:tr>"

    box = f"<w:txbxContent>{paragraph('Boxed note')}</w:txbxContent>"
    body = (
        paragraph("Targets")
        + "<w:tbl>"
        + row(paragraph("Allowed"), paragraph("Excluded"))
        + row(paragraph("a.example.test") + paragraph("b.example.test"), "<w:p/>")
        + row("<w:p/>", paragraph("pay.example.test"))
        + "</w:tbl>"
        + "<w:p><w:r><mc:AlternateContent>"
        + f"<mc:Choice>{box}</mc:Choice><mc:Fallback>{box}</mc:Fallback>"
        + "</mc:AlternateContent></w:r></w:p>"
    )
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml'
            '/2006/main" xmlns:mc="http://schemas.openxmlformats.org/markup-'
            f'compatibility/2006"><w:body>{body}</w:body></w:document>',
        )
    document = extract_document(archive_buffer.getvalue(), filename="scope.docx")
    assert document.sections[0].text == (
        "Targets\n\n"
        "Allowed\tExcluded\n"
        "a.example.test b.example.test\t\n"
        "\tpay.example.test\n\n"
        "\nBoxed note\n"
    )


def test_xlsx_with_a_chart_sheet_keeps_its_cells():
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{main}" xmlns:r="{office}"><sheets>'
            '<sheet name="Chart" sheetId="2" r:id="r2"/>'
            '<sheet name="Data" sheetId="1" r:id="r1"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{package}">'
            '<Relationship Id="r1" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="r2" Target="chartsheets/sheet1.xml"/></Relationships>',
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{main}"><sheetData><row r="1"><c r="A1"><v>22</v></c>'
            "</row></sheetData></worksheet>",
        )
        archive.writestr("xl/chartsheets/sheet1.xml", f'<chartsheet xmlns="{main}"/>')
    document = extract_document(archive_buffer.getvalue(), filename="ports.xlsx")
    assert [section.text for section in document.sections] == ["A1: 22"]
