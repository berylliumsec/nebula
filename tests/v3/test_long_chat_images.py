"""Long screenshots reach the model in readable parts, all others as before."""

import base64
import hashlib
import io
import json
from types import SimpleNamespace

import pytest
from PIL import ExifTags, Image, ImageDraw

from nebula.v3 import chat_media
from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.chat import (
    ChatRequestMessage,
    ChatService,
    _estimation_message,
    resolve_chat_model_content,
)
from nebula.v3.context import estimate_messages
from nebula.v3.domain import Artifact, ChatRole, Engagement
from nebula.v3.harnesses import CodexAppServerConnection
from nebula.v3.providers import ModelMessage, _anthropic_message, _bedrock_content
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import AsyncTestClient as TestClient

pytestmark = pytest.mark.anyio
AUTH = {"Authorization": "Bearer test-token"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def empty_cache(monkeypatch):
    monkeypatch.setattr(chat_media, "_part_cache", chat_media._PartCache())


def _page(width, height, **options):
    """A page whose colour names each pixel's position along the long side."""

    image = Image.new("RGB", (width, height))
    draw = ImageDraw.Draw(image)
    for at in range(0, max(width, height), 20):
        colour = (at // 100, 255 - at // 100, 90)
        box = (0, at, width, at + 19) if height > width else (at, 0, at + 19, height)
        draw.rectangle(box, fill=colour)
    output = io.BytesIO()
    image.save(output, format="PNG", **options)
    return output.getvalue()


@pytest.fixture
async def project(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Long images"))
    app = create_app(store, artifact_store=artifacts, auth_token="test-token")
    async with TestClient(app) as client:

        async def upload(data):
            response = await client.post(
                "/api/v1/chat/images",
                headers=AUTH,
                json={
                    "engagement_id": engagement.id,
                    "filename": "page.png",
                    "media_type": "image/png",
                    "content_base64": base64.b64encode(data).decode(),
                },
            )
            assert response.status_code == 201, response.text
            return response.json()

        def message(*uploads):
            return ChatRequestMessage.model_validate(
                {
                    "role": "user",
                    "content": "Look.",
                    "content_blocks": [
                        {
                            "type": "image",
                            "artifact_id": item["artifact_id"],
                            "media_type": item["media_type"],
                            "alt": "page.png",
                            "metadata": {
                                "preview_artifact_id": item["preview_artifact_id"],
                                "width": item["width"],
                                "height": item["height"],
                            },
                        }
                        for item in uploads
                    ],
                }
            )

        async def resolve(sent, part_tokens=50_000):
            return await resolve_chat_model_content(
                store, artifacts, sent, engagement.id, part_tokens=part_tokens
            )

        yield SimpleNamespace(
            store=store,
            artifacts=artifacts,
            engagement=engagement,
            upload=upload,
            message=message,
            resolve=resolve,
        )


def _shown(part):
    return Image.open(io.BytesIO(base64.b64decode(part["data"]))).convert("RGB")


def _estimated(sent, part_tokens):
    return estimate_messages(
        [
            _estimation_message(
                ChatRole.USER,
                sent.content,
                sent.content_blocks,
                images_supported=True,
                part_tokens=part_tokens,
            )
        ]
    )


@pytest.mark.parametrize("tall", [True, False])
async def test_a_long_page_is_sent_in_labelled_overlapping_parts(project, tall):
    size = (900, 9000) if tall else (9000, 900)
    saved = await project.upload(_page(*size))
    assert saved["notice"] is None
    sent = project.message(saved)
    parts = await project.resolve(sent)

    assert parts[0] == {"type": "text", "text": "Look."}
    order = "top to bottom" if tall else "left to right"
    assert [part["text"] for part in parts[1::2]] == [
        f"Part {number} of 4, {order}" for number in range(1, 5)
    ]
    position = 0
    for part in parts[2::2]:
        image = _shown(part)
        across, along = image.size if tall else image.size[::-1]
        assert across == 900 and along <= 2400
        middle = position + 10
        pixel = image.getpixel((450, 10) if tall else (10, 450))
        assert abs(pixel[0] - middle // 100) <= 4
        position += along - 80
    assert position + 80 == 9000
    # The same message is the same bytes again, cached or cut anew.
    assert await project.resolve(sent) == parts
    chat_media._part_cache = chat_media._PartCache()
    assert await project.resolve(sent) == parts


async def test_parts_come_upright_and_without_metadata(project):
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = 6
    exif[ExifTags.Base.ImageDescription] = "private place"
    # Stored on its side: the operator sees a tall page.
    saved = await project.upload(_page(6000, 600, exif=exif))
    parts = await project.resolve(project.message(saved))
    assert len(parts) == 7 and "top to bottom" in parts[1]["text"]
    for part in parts[2::2]:
        assert _shown(part).size[0] == 600
        assert b"private place" not in base64.b64decode(part["data"])


@pytest.mark.parametrize(
    "size", [(1200, 800), (1920, 1080), (700, 2576), (1100, 4000), (3440, 1440)]
)
async def test_every_other_image_is_sent_exactly_as_before(project, size):
    saved = await project.upload(_page(*size))
    preview = project.artifacts.read(
        await project.store.get(Artifact, saved["preview_artifact_id"])
    )
    data, media_type = chat_media.fit_model_image(preview, "image/jpeg")
    sent = project.message(saved)
    expected = [
        {"type": "text", "text": "Look."},
        {
            "type": "image",
            "media_type": media_type,
            "data": base64.b64encode(data).decode(),
            "alt": "page.png",
        },
    ]
    assert await project.resolve(sent) == expected
    assert await project.resolve(sent, 0) == expected
    assert saved["notice"] is None
    assert 2_048 < _estimated(sent, 50_000) == _estimated(sent, 0) < 2_150


@pytest.mark.parametrize(
    ("size", "shape"), [((400, 9_400), "tall"), ((9_400, 400), "wide")]
)
async def test_a_page_of_too_many_parts_is_scaled_and_both_are_told(
    project, size, shape
):
    saved = await project.upload(_page(*size))
    assert saved["notice"] == (
        f"This image is too {shape} to read in full. Crop it or attach it in parts."
    )
    parts = await project.resolve(project.message(saved))
    assert [part["type"] for part in parts] == ["text", "text", "image"]
    assert f"scaled down from {size[0]} x {size[1]} pixels" in parts[1]["text"]
    assert max(_shown(parts[2]).size) == 2576


async def test_parts_are_estimated_by_their_size(project):
    sent = project.message(await project.upload(_page(900, 9000)))
    parts = await project.resolve(sent)
    # 33 x 83 squares of 28 pixels for each 900 x 2310 part.
    assert (
        4 * 33 * 83
        < estimate_messages([ModelMessage(role="user", content=parts)])
        < 4 * 33 * 83 + 300
    )
    # Sized before it is cut, it counts the same.
    assert _estimated(sent, 50_000) == estimate_messages(
        [ModelMessage(role="user", content=parts)]
    )
    # Providers get no field they do not know.
    wire = json.dumps(
        _anthropic_message(ModelMessage(role="user", content=parts)), default=str
    )
    assert '"size"' not in wire and "Part 2 of 4" in wire
    assert len(_bedrock_content(parts)) == 9


async def test_parts_never_take_more_than_their_share_of_the_window(project):
    first = await project.upload(_page(900, 9000))
    second = await project.upload(_page(900, 8800))
    both = project.message(first, second)
    # Room for one page in parts: the other is scaled, as it was before.
    parts = await project.resolve(both, 15_000)
    assert sum(part["type"] == "image" for part in parts) == 5
    assert "scaled down" in parts[-2]["text"]
    assert _estimated(both, 15_000) == estimate_messages(
        [ModelMessage(role="user", content=parts)]
    )
    assert len(await project.resolve(both, 0)) == 5
    allowance = chat_media.image_part_allowance
    assert allowance("us.anthropic.claude-sonnet-5-6", 200_000) == 50_000
    assert allowance("openai/gpt-5.6", 128_000) == 32_000
    # A route that may refuse more than a few images gets one, as before.
    assert allowance("qwen3-vl", 200_000) == 0
    assert allowance(None) == 0


@pytest.mark.parametrize(
    "limit", ["_MAX_REQUEST_IMAGES", "_MAX_REQUEST_IMAGE_CHARACTERS"]
)
async def test_a_request_near_a_route_limit_scales_its_older_pages(
    project, monkeypatch, limit
):
    from nebula.v3 import chat

    messages = [
        project.message(await project.upload(_page(900, height)))
        for height in (9000, 8800, 8600)
    ]
    service = SimpleNamespace(store=project.store, artifact_store=project.artifacts)
    service._model_content = ChatService._model_content.__get__(service)

    async def images(count):
        built = await ChatService._model_messages(
            service,
            messages[:count],
            project.engagement.id,
            profile=SimpleNamespace(capabilities=SimpleNamespace(vision=True)),
            model="claude-opus-5-6",
            context_window=1_000_000,
        )
        return [
            sum(part["type"] == "image" for part in message.content)
            for message in built
        ]

    assert await images(3) == [4, 4, 4]
    size = sum(
        len(part["data"])
        for part in await project.resolve(messages[0])
        if part["type"] == "image"
    )
    monkeypatch.setattr(chat, limit, 9 if limit == "_MAX_REQUEST_IMAGES" else 2 * size)
    assert await images(2) == [4, 4]
    assert await images(3) == [1, 1, 4]
    monkeypatch.setattr(chat, limit, 3)
    assert await images(3) == [1, 1, 1]


async def test_parts_are_cut_once_for_many_turns(project, monkeypatch):
    sent = project.message(await project.upload(_page(900, 9000)))
    cuts = []
    cut = chat_media._decoded_image
    monkeypatch.setattr(
        chat_media, "_decoded_image", lambda *a: cuts.append(1) or cut(*a)
    )
    for _turn in range(3):
        await project.resolve(sent)
    assert cuts == [1]
    # The cache is bounded.
    monkeypatch.setattr(chat_media, "_PART_CACHE_BYTES", 10)
    cache = chat_media._PartCache()
    cache.put("a", [(b"x" * 8, "image/png")])
    cache.put("b", [(b"x" * 8, "image/png")])
    assert cache.get("a") is None and cache.get("b")


async def test_an_unreadable_original_is_sent_scaled(project):
    saved = await project.upload(_page(900, 9000))
    original = await project.store.get(Artifact, saved["artifact_id"])
    path = project.artifacts.path_for(original)
    path.chmod(0o600)
    path.write_bytes(b"changed")
    parts = await project.resolve(project.message(saved))
    assert [part["type"] for part in parts] == ["text", "text", "image"]
    assert "scaled down from 900 x 9000" in parts[1]["text"]


def test_a_huge_canvas_is_refused_before_it_is_decoded(monkeypatch):
    data = io.BytesIO()
    Image.new("1", (2_000, 30_000)).save(data, format="PNG")
    plan = chat_media.ImagePlan(2_000, 30_000, ((0, 0, 2_000, 2_400),))
    with pytest.raises(chat_media.ChatImageError, match="40 megapixel"):
        chat_media.cut_model_image(data.getvalue(), plan)


async def test_codex_receives_the_labels_with_the_parts(project, monkeypatch):
    parts = await project.resolve(
        project.message(await project.upload(_page(900, 9000)))
    )
    connection = CodexAppServerConnection(
        SimpleNamespace(connection_state="connected"),
        external_session_id="thread",
        permission_handler=None,
    )
    started = []

    async def nothing():
        return []

    async def start(params):
        started.append(params)
        raise RuntimeError("stop here")

    monkeypatch.setattr(connection, "_answer_requests_left_between_turns", nothing)
    monkeypatch.setattr(connection, "_await_turn_start", start)
    with pytest.raises(RuntimeError, match="stop here"):
        async for _event in connection.run_turn(
            "Look.", model="gpt-5.6", images=parts[1:]
        ):
            pass
    sent = started[0]["input"]
    assert [item["type"] for item in sent] == ["text", *["text", "image"] * 4]
    assert sent[3]["text"] == "Part 2 of 4, top to bottom"
    assert hashlib.sha256(sent[4]["url"].encode()).digest() != (
        hashlib.sha256(sent[2]["url"].encode()).digest()
    )
