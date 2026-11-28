"""Tests for the photos of posts: the ``fotos`` attribute, the HTTP view, the downloads and the cache.

The Social Schools API is the fake of ``conftest.py``; the storage service that holds
the photos is a second fake on ``cdn.example.test`` (also through ``aioclient_mock``)
that records every request with its headers.  Dashboards reach the view through a real
local HTTP server (``hass_client``), with a bearer token or a signed path.

These tests do not freeze the clock: the concurrency tests let real time pass.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from io import BytesIO
import json
import logging
import re
from typing import Any
from unittest.mock import patch

import aiohttp
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from PIL import Image
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from pytest_homeassistant_custom_component.typing import (
    ClientSessionGenerator,
    WebSocketGenerator,
)
from yarl import URL

from custom_components.socialschools import photos as photos_module
from custom_components.socialschools.client import ALLOWED_PATHS
from custom_components.socialschools.const import (
    ATTRIBUTES_BYTE_BUDGET,
    DOMAIN,
    MAX_ATTACHMENT_NAME_LENGTH,
    MAX_ATTACHMENTS,
    MAX_PHOTO_PATH_LENGTH,
    SERVICE_OPEN_POST,
    USER_AGENT,
)
from custom_components.socialschools.diagnostics import async_get_config_entry_diagnostics
from custom_components.socialschools.images import ImageData
from custom_components.socialschools.photos import ImageCache, photo_path
from tests.conftest import ENTRY_ID, SCHOOL_ID, ApiState, make_post, setup_integration

CDN = "cdn.example.test"
LATEST_ID = "sensor.social_schools_private_school_laatste_bericht"
OPEN_ID = "sensor.social_schools_private_school_geopend_bericht"
CARD_PATTERN = re.compile(r"^/api/socialschools/media/[A-Za-z0-9_\-/]{1,160}$")
NAMES = ("IMG_2031.jpeg", "IMG_2032.jpeg", "brief.pdf")
PREFIX = f"/api/socialschools/media/{ENTRY_ID}/{SCHOOL_ID}"


def media_url(post_id: int, index: int, name: str, sig: str = "feed") -> str:
    """Return a signed media address of the fake storage service."""
    return (
        f"https://{CDN}/private-signed/{post_id}/{index}/{name}"
        f"?se=2026-11-04T11%3A00%3A00Z&sig=private-{sig}"
    )


def photo_post(
    post_id: int,
    created: str = "2026-11-03T08:00:00Z",
    names: tuple[str, ...] = NAMES,
    sig: str = "feed",
    **kwargs: Any,
) -> dict[str, Any]:
    """Return a feed item whose media carry signed addresses of the fake storage service."""
    post = make_post(post_id, created, attachments=names, **kwargs)
    for index, item in enumerate(post["media"]):
        item["fullPath"] = media_url(post_id, index, item["fileName"], sig)
    return post


def jpeg(
    size: tuple[int, int] = (2400, 1600), colour: tuple[int, int, int] = (200, 40, 40)
) -> bytes:
    """Return a JPEG with a GPS position in its EXIF data."""
    exif = Image.Exif()
    exif[0x8825] = {1: "N", 2: (52.0, 5.0, 30.0)}
    buffer = BytesIO()
    Image.new("RGB", size, colour).save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


PHOTO = jpeg()


def view(post_id: int = 103, index: int = 0, size: str = "klein", **parts: Any) -> str:
    """Return the path of the view for one photo in one size."""
    entry_id = parts.get("entry_id", ENTRY_ID)
    school_id = parts.get("school_id", SCHOOL_ID)
    return f"/api/socialschools/media/{entry_id}/{school_id}/{post_id}/{index}/{size}"


@dataclass
class Storage:
    """The fake storage service: files per address, every request with its headers."""

    files: dict[str, tuple[int, bytes, dict[str, str]]] = field(default_factory=dict)
    requests: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    hold: asyncio.Event | None = None
    active: int = 0
    most_active: int = 0

    def serve(
        self,
        url: str,
        body: bytes = PHOTO,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Answer ``url`` with ``status`` and ``body``."""
        self.files[url] = (status, body, headers or {"Content-Type": "application/octet-stream"})

    def requested(self, url: str) -> int:
        """Return how often ``url`` was requested."""
        return sum(1 for requested, _headers in self.requests if requested == url)


@pytest.fixture
def storage(aioclient_mock: AiohttpClientMocker, mock_api: AiohttpClientMocker) -> Storage:
    """Serve the fake storage service on every address of ``cdn.example.test``."""
    state = Storage()

    async def _answer(method: str, url: URL, data: Any) -> AiohttpClientMockResponse:
        headers = aioclient_mock.mock_calls[-1][3] or {}
        state.requests.append((str(url), dict(headers)))
        state.active += 1
        state.most_active = max(state.most_active, state.active)
        try:
            if state.hold is not None:
                await state.hold.wait()
        finally:
            state.active -= 1
        status, body, extra = state.files.get(str(url), (404, b"", {}))
        return AiohttpClientMockResponse(method, url, status=status, response=body, headers=extra)

    aioclient_mock.get(re.compile(rf"^https://{re.escape(CDN)}/"), side_effect=_answer)
    return state


def serve_photos(storage: Storage, post: dict[str, Any], body: bytes = PHOTO) -> None:
    """Serve every photo of ``post`` (not its other files)."""
    for item in post["media"]:
        if item["fileName"].lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
            storage.serve(item["fullPath"], body)


@pytest.fixture
async def photo_entry(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
) -> MockConfigEntry:
    """Set the entry up with post 103 holding two photos and a letter."""
    api_state.posts[0] = photo_post(103)
    serve_photos(storage, api_state.posts[0])
    return await setup_integration(hass, mock_config_entry)


def _attributes(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    """Return the attributes of an entity."""
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return dict(state.attributes)


def _size_of(body: bytes) -> tuple[int, int]:
    """Return the pixel size of an image."""
    return Image.open(BytesIO(body)).size


async def _until(predicate: Callable[[], bool], what: str) -> None:
    """Let the loop run (real time) until ``predicate`` holds, at most five seconds."""
    for _ in range(1000):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting for {what}")


# --- the fotos attribute ---------------------------------------------------------------------


async def test_fotos_on_the_latest_and_the_opened_post(
    hass: HomeAssistant, photo_entry: MockConfigEntry
) -> None:
    """Both sensors list the photos by name and path; ``bijlagen`` keeps every file name."""
    expected = [
        {"naam": "IMG_2031.jpeg", "pad": f"{PREFIX}/103/0"},
        {"naam": "IMG_2032.jpeg", "pad": f"{PREFIX}/103/1"},
    ]
    for entity_id in (LATEST_ID, OPEN_ID):
        attributes = _attributes(hass, entity_id)
        assert attributes["fotos"] == expected
        assert attributes["bijlagen"] == list(NAMES)
        for item in attributes["fotos"]:
            assert CARD_PATTERN.fullmatch(item["pad"])
            assert len(item["pad"]) <= MAX_PHOTO_PATH_LENGTH
        state_info = hass.states.get(entity_id).state_info
        assert "fotos" in state_info["unrecorded_attributes"]


async def test_fotos_lists_usable_photos_in_api_order(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
) -> None:
    """Only photos with a usable address; each path keeps the item's place in ``media[]``."""
    post = make_post(103, "2026-11-03T08:00:00Z", attachments=())
    post["media"] = [
        {"id": 1, "fullPath": media_url(103, 0, "zonder-naam.jpg")},
        {"id": 2, "fileName": "IMG_1.JPG", "fullPath": media_url(103, 1, "IMG_1.JPG")},
        {"id": 3, "fileName": "brief.pdf", "fullPath": media_url(103, 2, "brief.pdf")},
        {"id": 4, "fileName": "foto.png", "fullPath": "http://cdn.example.test/private-x.png"},
        {"id": 5, "fileName": "foto.gif"},
        {"id": 6, "fileName": "scan", "fullPath": media_url(103, 5, "scan.webp")},
    ]
    api_state.posts[0] = post
    await setup_integration(hass, mock_config_entry)
    attributes = _attributes(hass, LATEST_ID)
    assert attributes["fotos"] == [
        {"naam": "IMG_1.JPG", "pad": f"{PREFIX}/103/1"},
        {"naam": "scan", "pad": f"{PREFIX}/103/5"},
    ]
    assert attributes["bijlagen"] == ["IMG_1.JPG", "brief.pdf", "foto.png", "foto.gif", "scan"]


async def test_fotos_is_capped_and_its_names_are_cut(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api_state: ApiState, storage: Storage
) -> None:
    """At most MAX_ATTACHMENTS photos, names cut like ``bijlagen``."""
    names = tuple(f"{'x' * 130}{index:02d}.jpg" for index in range(25))
    api_state.posts[0] = photo_post(103, names=names)
    await setup_integration(hass, mock_config_entry)
    photos = _attributes(hass, LATEST_ID)["fotos"]
    assert len(photos) == MAX_ATTACHMENTS
    assert [item["pad"] for item in photos] == [f"{PREFIX}/103/{index}" for index in range(20)]
    assert all(len(item["naam"]) == MAX_ATTACHMENT_NAME_LENGTH for item in photos)
    assert all(item["naam"].endswith("…") for item in photos)


async def test_a_post_without_photos_has_an_empty_list(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api_state: ApiState, storage: Storage
) -> None:
    """``fotos`` is always there, empty without photos: a dashboard sees photos are possible."""
    await setup_integration(hass, mock_config_entry)
    for entity_id in (LATEST_ID, OPEN_ID):
        assert _attributes(hass, entity_id)["fotos"] == []


def _size(attributes: dict[str, Any]) -> int:
    """Return the JSON size of the attributes as the sensors count it."""
    attributes = {key: value for key, value in attributes.items() if key != "friendly_name"}
    return len(json.dumps(attributes, ensure_ascii=False).encode())


async def test_budget_drops_attachment_names_before_photos(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api_state: ApiState, storage: Storage
) -> None:
    """Over the byte budget the names in ``bijlagen`` go first, then photos from the end."""
    names = tuple(f"{'€' * 116}{index:02d}.jpg" for index in range(20))
    api_state.posts[0] = photo_post(103, names=names, body="<p>" + "€" * 2500 + "</p>")
    await setup_integration(hass, mock_config_entry)
    attributes = _attributes(hass, LATEST_ID)
    assert attributes["bijlagen"] == []
    photos = attributes["fotos"]
    assert 0 < len(photos) < 20
    assert [item["pad"] for item in photos] == [
        f"{PREFIX}/103/{index}" for index in range(len(photos))
    ]
    size = _size(attributes)
    assert size <= ATTRIBUTES_BYTE_BUDGET
    one_more = len(json.dumps(photos[0], ensure_ascii=False).encode()) + len(", ")
    assert size + one_more > ATTRIBUTES_BYTE_BUDGET


async def test_opened_post_cuts_the_text_before_dropping_files(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api_state: ApiState, storage: Storage
) -> None:
    """The opened post gives up text first; names and photos stay while they fit."""
    api_state.posts[0] = photo_post(103, body="<p>" + "€" * 8000 + "</p>")
    await setup_integration(hass, mock_config_entry)
    attributes = _attributes(hass, OPEN_ID)
    assert attributes["afgekapt"] is True
    assert attributes["bijlagen"] == list(NAMES)
    assert len(attributes["fotos"]) == 2
    assert _size(attributes) <= ATTRIBUTES_BYTE_BUDGET


async def test_opened_post_drops_photos_last(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, api_state: ApiState, storage: Storage
) -> None:
    """When even an empty text does not make room: no names, then fewer photos."""
    emoji = "\U0001f600"  # four bytes in UTF-8
    names = tuple(f"{emoji * 116}{index:02d}.jpg" for index in range(20))
    api_state.posts[0] = photo_post(
        103,
        names=names,
        body="<p>" + "€" * 8000 + "</p>",
        groups=(emoji * 300,),
        author=emoji * 200,
    )
    await setup_integration(hass, mock_config_entry)
    attributes = _attributes(hass, OPEN_ID)
    assert attributes["tekst"] == ""
    assert attributes["bijlagen"] == []
    photos = attributes["fotos"]
    assert 0 < len(photos) < 20
    size = _size(attributes)
    assert size <= ATTRIBUTES_BYTE_BUDGET
    one_more = len(json.dumps(photos[0], ensure_ascii=False).encode()) + len(", ")
    assert size + one_more > ATTRIBUTES_BYTE_BUDGET


@pytest.mark.parametrize(
    ("entry_id", "school_id", "post_id", "index", "expected"),
    [
        ("01JABCDEFGHJKMNPQRSTVWXYZ0", 1234, 4682, 0, "/01JABCDEFGHJKMNPQRSTVWXYZ0/1234/4682/0"),
        ("a" * 32, 7, 103, 19, "/" + "a" * 32 + "/7/103/19"),
        ("entry.with.dots", 7, 103, 0, None),
        ("entry?query", 7, 103, 0, None),
        ("entry with space", 7, 103, 0, None),
        ("x" * 200, 7, 103, 0, None),
        ("01ENTRY", -7, 103, 0, None),
        ("01ENTRY", 7, -103, 0, None),
    ],
)
def test_photo_path_only_gives_paths_a_card_accepts(
    entry_id: str, school_id: int, post_id: int, index: int, expected: str | None
) -> None:
    """Letters, digits, ``_``, ``-`` and ``/`` only, no query, at most 185 characters."""
    path = photo_path(entry_id, school_id, post_id, index)
    if expected is None:
        assert path is None
        return
    assert path == "/api/socialschools/media" + expected
    assert CARD_PATTERN.fullmatch(path)
    assert len(path) <= MAX_PHOTO_PATH_LENGTH


# --- the view: logging in --------------------------------------------------------------------


async def test_without_a_login_the_view_answers_401(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """No bearer token and no signature: 401, and nothing is downloaded."""
    client = await hass_client_no_auth()
    response = await client.get(view())
    assert response.status == 401
    assert storage.requests == []


async def test_a_signed_path_shows_the_photo(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_ws_client: WebSocketGenerator,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """The card signs the path with ``auth/sign_path`` (expires 3600) and uses it as img src.

    A signature covers one path: it does not open photo 1, nor the other size.
    """
    assert await async_setup_component(hass, "auth", {})
    websocket = await hass_ws_client(hass)
    await websocket.send_json({"id": 1, "type": "auth/sign_path", "path": view(), "expires": 3600})
    message = await websocket.receive_json()
    assert message["success"], message
    signed = message["result"]["path"]
    assert signed.startswith(view() + "?authSig=")

    client = await hass_client_no_auth()
    response = await client.get(signed)
    assert response.status == 200
    assert response.headers["Content-Type"] == "image/jpeg"
    assert _size_of(await response.read()) == (480, 320)

    for other in (view(index=1), view(size="groot")):
        response = await client.get(signed.replace(view(), other))
        assert response.status == 401
    assert len(storage.requests) == 1


async def test_a_signature_for_photo_0_does_not_open_photo_1(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_access_token: str,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """The signed path names one photo; reusing its signature for another is refused."""
    refresh_token = hass.auth.async_validate_access_token(hass_access_token)
    assert refresh_token is not None
    signed = async_sign_path(
        hass, view(index=0), timedelta(seconds=3600), refresh_token_id=refresh_token.id
    )
    query = URL(signed).query_string
    client = await hass_client_no_auth()
    assert (await client.get(signed)).status == 200
    assert (await client.get(f"{view(index=1)}?{query}")).status == 401
    assert storage.requested(media_url(103, 1, "IMG_2032.jpeg")) == 0


# --- the view: answers -----------------------------------------------------------------------


async def test_a_photo_with_a_bearer_token_and_its_headers(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """The bytes with their type, private caching, nosniff; no file name and no address."""
    client = await hass_client()
    response = await client.get(view(size="groot"))
    assert response.status == 200
    body = await response.read()
    assert _size_of(body) == (1920, 1280)
    assert response.headers["Content-Type"] == "image/jpeg"
    assert response.headers["Cache-Control"] == "private, max-age=3600"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "Content-Disposition" not in response.headers
    headers = json.dumps(dict(response.headers))
    assert "IMG_2031" not in headers
    assert CDN not in headers
    assert b"Exif\x00\x00" not in body  # the GPS position of the original is gone


@pytest.mark.parametrize(
    "path",
    [
        view(entry_id="01UNKNOWNENTRY"),
        view(school_id=8),
        view(post_id=999),
        view(index=7),
        view(index=2),  # the letter: not a photo
        view(size="middel"),
        view(size="KLEIN"),
    ],
)
async def test_unknown_entry_school_post_index_or_size_is_404(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
    path: str,
) -> None:
    """Anything the entry does not know answers 404, with an empty body and no download."""
    client = await hass_client()
    response = await client.get(path)
    assert response.status == 404
    assert await response.read() == b""
    assert storage.requests == []


@pytest.mark.parametrize(
    "path",
    [
        view(size=""),
        f"{PREFIX}/103/abc/klein",
        f"{PREFIX}/103/0",
        f"{PREFIX}/103/0/klein/extra",
        f"{PREFIX}/{'9' * 19}/0/klein",
        f"{PREFIX}/-103/0/klein",
    ],
)
async def test_paths_outside_the_route_are_404(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
    path: str,
) -> None:
    """A path the route does not match (missing parts, letters, over 18 digits) never reaches it."""
    response = await (await hass_client()).get(path)
    assert response.status == 404
    assert storage.requests == []


async def test_another_domain_entry_is_404(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """An entry id of another integration is not looked into."""
    other = MockConfigEntry(domain="other_domain", entry_id="01OTHERDOMAIN")
    other.add_to_hass(hass)
    response = await (await hass_client()).get(view(entry_id="01OTHERDOMAIN"))
    assert response.status == 404


async def test_klein_and_groot_cost_one_download(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """Both sizes are made from one download, also when they are asked for at the same time."""
    storage.hold = asyncio.Event()
    client = await hass_client()
    requests = [
        asyncio.ensure_future(client.get(view(size=size))) for size in ("klein", "groot", "klein")
    ]
    await _until(lambda: storage.active == 1, "the download to start")
    storage.hold.set()
    responses = await asyncio.gather(*requests)
    assert [response.status for response in responses] == [200, 200, 200]
    sizes = [_size_of(await response.read()) for response in responses]
    assert sizes == [(480, 320), (1920, 1280), (480, 320)]
    assert len(storage.requests) == 1
    # Both sizes are cached now.
    for size in ("groot", "klein"):
        assert (await client.get(view(size=size))).status == 200
    assert len(storage.requests) == 1
    assert photo_entry.runtime_data.photos.cached_count == 2


async def test_at_most_three_downloads_at_a_time(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """Five photos asked for at once: three downloads run, two wait for a free slot."""
    names = tuple(f"IMG_{index}.jpg" for index in range(5))
    api_state.posts[0] = photo_post(103, names=names)
    serve_photos(storage, api_state.posts[0])
    entry = await setup_integration(hass, mock_config_entry)
    store = entry.runtime_data.photos
    storage.hold = asyncio.Event()
    client = await hass_client()
    requests = [asyncio.ensure_future(client.get(view(index=index))) for index in range(5)]
    await _until(lambda: len(store._downloads) == 5, "five downloads to be queued")
    await _until(lambda: storage.active == 3, "three downloads to run")
    for _ in range(20):
        await asyncio.sleep(0.005)
    assert storage.active == 3
    assert len(storage.requests) == 3
    storage.hold.set()
    responses = await asyncio.gather(*requests)
    assert [response.status for response in responses] == [200] * 5
    assert len(storage.requests) == 5
    assert storage.most_active == 3


# --- the view: expired addresses -------------------------------------------------------------


async def test_an_expired_address_fetches_the_post_once_more(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """403 on the feed address: one GET communityposts/{id}, the new address, then 200.

    The other photo of the same post uses the post just fetched: no second detail request.
    """
    fresh = photo_post(103, sig="fresh")
    api_state.post_details[103] = fresh
    for index, name in enumerate(NAMES[:2]):
        storage.serve(media_url(103, index, name), b"<Error>private-expired</Error>", status=403)
    serve_photos(storage, fresh)
    client = await hass_client()
    response = await client.get(view(index=0))
    assert response.status == 200
    assert _size_of(await response.read()) == (480, 320)
    assert len(api_state.requests_for("/api/v1/communityposts/103")) == 1
    assert storage.requested(media_url(103, 0, NAMES[0])) == 1
    assert storage.requested(media_url(103, 0, NAMES[0], "fresh")) == 1

    response = await client.get(view(index=1, size="groot"))
    assert response.status == 200
    assert len(api_state.requests_for("/api/v1/communityposts/103")) == 1
    assert storage.requested(media_url(103, 1, NAMES[1], "fresh")) == 1


async def test_an_address_the_post_still_gives_costs_one_detail_request(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """The storage keeps refusing addresses the post, fetched again, still gives.

    No second GET for the same address, and the post fetched again serves the other photo
    and the next page views for a minute: three views of two photos cost one detail
    request and one GET per photo per view.
    """
    api_state.post_details[103] = photo_post(103)  # the same addresses as the feed
    for index, name in enumerate(NAMES[:2]):
        storage.serve(media_url(103, index, name), b"", status=403)
    client = await hass_client()
    for _view in range(3):
        for index in (0, 1):
            assert (await client.get(view(index=index))).status == 502
    assert len(api_state.requests_for("/api/v1/communityposts/103")) == 1
    assert len(storage.requests) == 6


async def test_a_second_expiry_answers_502(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """The fresh address is refused as well: 502 after exactly one detail request."""
    fresh = photo_post(103, sig="fresh")
    api_state.post_details[103] = fresh
    storage.serve(media_url(103, 0, NAMES[0]), b"", status=410)
    storage.serve(media_url(103, 0, NAMES[0], "fresh"), b"", status=403)
    response = await (await hass_client()).get(view())
    assert response.status == 502
    assert await response.read() == b""
    assert len(api_state.requests_for("/api/v1/communityposts/103")) == 1
    assert photo_entry.runtime_data.photos.downloads_failed == 1


async def test_a_photo_gone_from_the_fresh_post_answers_502(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """The post as fetched again no longer has the photo: 502."""
    api_state.post_details[103] = photo_post(103, names=("brief.pdf",), sig="fresh")
    storage.serve(media_url(103, 0, NAMES[0]), b"", status=404)
    response = await (await hass_client()).get(view())
    assert response.status == 502
    assert len(api_state.requests_for("/api/v1/communityposts/103")) == 1


async def test_a_failed_detail_request_answers_502(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """The post cannot be fetched again: 502."""
    api_state.post_detail_status = 500
    storage.serve(media_url(103, 0, NAMES[0]), b"", status=401)
    response = await (await hass_client()).get(view())
    assert response.status == 502
    assert len(api_state.requests_for("/api/v1/communityposts/103")) == 1


# --- the view: other errors ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "headers", "expected"),
    [
        (500, b"", None, 502),
        (503, b"", None, 502),
        (200, b"<html>private-page</html>", {"Content-Type": "image/jpeg"}, 415),
        (302, b"", {"Location": f"http://{CDN}/private-elsewhere.jpg"}, 404),
        (302, b"", {"Location": "https://nas.local/private-elsewhere.jpg"}, 404),
        (302, b"", {"Location": "https://127.0.0.1/private-elsewhere.jpg"}, 404),
        (302, b"", None, 502),
    ],
)
async def test_errors_answer_with_an_empty_body(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
    status: int,
    body: bytes,
    headers: dict[str, str] | None,
    expected: int,
) -> None:
    """502 unavailable, 415 not an image, 404 not allowed: empty body, never kept by a browser."""
    storage.serve(media_url(103, 0, NAMES[0]), body, status=status, headers=headers or {})
    response = await (await hass_client()).get(view())
    assert response.status == expected
    assert await response.read() == b""
    assert response.headers["Cache-Control"] == "no-store"
    assert len(storage.requests) == 1


async def test_a_photo_over_the_limit_answers_413(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More than the download limit: 413."""
    monkeypatch.setattr(photos_module, "MAX_MEDIA_BYTES", len(PHOTO) - 1)
    response = await (await hass_client()).get(view())
    assert response.status == 413
    assert await response.read() == b""


async def test_an_unreadable_photo_is_passed_on(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """A JPEG that Pillow cannot read goes out unchanged (it is small)."""
    broken = b"\xff\xd8\xff" + b"\x00" * 100
    storage.serve(media_url(103, 0, NAMES[0]), broken)
    response = await (await hass_client()).get(view())
    assert response.status == 200
    assert response.headers["Content-Type"] == "image/jpeg"
    assert await response.read() == broken


# --- the cache and the lifecycle -------------------------------------------------------------


async def test_a_removed_photo_is_never_served_from_the_cache(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """A photo removed from a post (no consent, say) is never served for its old place.

    Post 103 loses its first photo and the second one moves to place 0: the view serves
    that second photo for place 0 (one new download), and the images of the removed photo
    leave the cache.
    """
    client = await hass_client()
    response = await client.get(view(index=0))
    assert response.status == 200
    removed = await response.read()
    store = photo_entry.runtime_data.photos
    assert store.cached_count == 2
    changed = photo_post(103, names=NAMES[1:])
    storage.serve(changed["media"][0]["fullPath"], jpeg(size=(1600, 2400), colour=(20, 20, 220)))
    api_state.posts[0] = changed
    await photo_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _attributes(hass, LATEST_ID)["fotos"] == [
        {"naam": "IMG_2032.jpeg", "pad": f"{PREFIX}/103/0"}
    ]
    response = await client.get(view(index=0))
    assert response.status == 200
    body = await response.read()
    assert body != removed
    assert _size_of(body) == (320, 480)  # the other, upright photo
    assert storage.requested(changed["media"][0]["fullPath"]) == 1
    assert store.cached_count == 2  # klein and groot of the new photo only
    assert len(storage.requests) == 2


def test_the_image_cache_drops_another_file_at_the_same_place() -> None:
    """Only the images of the same place with another identity go; others stay."""
    cache = ImageCache(max_bytes=1000, max_items=10)
    old, new, other = (7, 103, 0, "a\n/a"), (7, 103, 0, "b\n/b"), (7, 103, 1, "c\n/c")
    for key in (old, other):
        for size in ("klein", "groot"):
            cache.put((key, size), ImageData("image/jpeg", b"x" * 10))
    cache.drop_other_files(new)
    assert cache.get((old, "klein")) is None
    assert cache.get((old, "groot")) is None
    assert cache.get((other, "klein")) is not None
    assert (len(cache), cache.bytes) == (2, 20)


def test_the_image_cache_keeps_to_its_bounds() -> None:
    """Least recently used out first, by number of images and by bytes."""
    cache = ImageCache(max_bytes=100, max_items=3)
    key = lambda index, size="klein": ((7, 103, index), size)  # noqa: E731
    for index in range(3):
        cache.put(key(index), ImageData("image/jpeg", b"x" * 10))
    assert (len(cache), cache.bytes) == (3, 30)
    assert cache.get(key(0)) is not None  # 0 is now the most recently used
    cache.put(key(3), ImageData("image/jpeg", b"x" * 10))
    assert cache.get(key(1)) is None  # the least recently used went out
    assert {cache.get(key(index)) is not None for index in (0, 2, 3)} == {True}
    cache.put(key(4), ImageData("image/jpeg", b"x" * 80))  # 100 bytes would be exceeded
    assert len(cache) <= 3 and cache.bytes <= 100
    assert cache.get(key(4)) is not None
    cache.put(key(4), ImageData("image/jpeg", b"x" * 5))  # a replacement is counted once
    assert cache.bytes == sum(
        len(image.data) for index in (0, 2, 3, 4) if (image := cache.get(key(index)))
    )
    cache.put(key(5), ImageData("image/jpeg", b"x" * 101))  # larger than the whole cache
    assert cache.get(key(5)) is None
    assert cache.bytes <= 100
    cache.clear()
    assert (len(cache), cache.bytes) == (0, 0)


async def test_the_cache_of_an_entry_keeps_to_its_bounds(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With room for three images, a fourth push the oldest out; it is downloaded again."""
    monkeypatch.setattr(photos_module, "MEDIA_CACHE_MAX_ITEMS", 3)
    names = tuple(f"IMG_{index}.jpg" for index in range(3))
    api_state.posts[0] = photo_post(103, names=names)
    serve_photos(storage, api_state.posts[0])
    entry = await setup_integration(hass, mock_config_entry)
    store = entry.runtime_data.photos
    client = await hass_client()
    for index in range(3):
        assert (await client.get(view(index=index))).status == 200
        assert store.cached_count <= 3
    assert len(storage.requests) == 3
    assert (await client.get(view(index=0))).status == 200
    assert len(storage.requests) == 4  # photo 0 had been pushed out
    assert store.cached_bytes == sum(len(image.data) for image in store._cache._images.values())


async def test_after_unloading_the_view_answers_404(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """Unloading empties the cache; the view stays registered but knows no entry."""
    store = photo_entry.runtime_data.photos
    client = await hass_client()
    assert (await client.get(view())).status == 200
    assert store.cached_count == 2
    assert await hass.config_entries.async_unload(photo_entry.entry_id)
    await hass.async_block_till_done()
    assert store.cached_count == 0
    assert store.cached_bytes == 0
    response = await client.get(view())
    assert response.status == 404
    assert len(storage.requests) == 1
    # Loading again registers no second view and serves photos again.
    assert await hass.config_entries.async_setup(photo_entry.entry_id)
    await hass.async_block_till_done()
    assert (await client.get(view())).status == 200


async def test_a_download_running_at_unload_answers_502(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """A download in flight is stopped when the entry unloads; its request gets 502."""
    storage.hold = asyncio.Event()
    client = await hass_client()
    request = asyncio.ensure_future(client.get(view()))
    await _until(lambda: storage.active == 1, "the download to start")
    assert await hass.config_entries.async_unload(photo_entry.entry_id)
    response = await request
    assert response.status == 502
    storage.hold.set()


async def test_photos_of_an_opened_post_that_left_the_feed(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """A post opened after it left the feed comes from the open cache; its photos are served."""
    older = photo_post(90, "2026-10-01T08:00:00Z", names=("klas.png",))
    serve_photos(storage, older)
    api_state.post_details[90] = older
    coordinator = photo_entry.runtime_data
    coordinator._trackers[SCHOOL_ID].seen_ids.insert(0, 90)  # seen in the feed before
    await hass.services.async_call(DOMAIN, SERVICE_OPEN_POST, {"post_id": 90}, blocking=True)
    await hass.async_block_till_done()
    assert len(api_state.requests_for("/api/v1/communityposts/90")) == 1
    assert _attributes(hass, OPEN_ID)["fotos"] == [{"naam": "klas.png", "pad": f"{PREFIX}/90/0"}]
    response = await (await hass_client()).get(view(post_id=90))
    assert response.status == 200
    assert response.headers["Content-Type"] == "image/jpeg"
    assert len(api_state.requests_for("/api/v1/communityposts/90")) == 1


# --- privacy ---------------------------------------------------------------------------------


async def test_downloads_use_a_session_without_cookie_jar(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, storage: Storage
) -> None:
    """Home Assistant's shared session keeps cookies; the photos get a session that does not."""
    created: list[dict[str, Any]] = []
    real = photos_module.async_create_clientsession

    def spy(hass: HomeAssistant, *args: Any, **kwargs: Any) -> aiohttp.ClientSession:
        created.append(kwargs)
        return real(hass, *args, **kwargs)

    with patch.object(photos_module, "async_create_clientsession", spy):
        await setup_integration(hass, mock_config_entry)
    assert len(created) == 1
    assert isinstance(created[0]["cookie_jar"], aiohttp.DummyCookieJar)


async def test_media_requests_carry_no_token_and_the_api_stays_read_only(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """Photo requests carry no token, cookie or school header; the API sees only whitelisted GETs."""
    api_state.post_details[103] = photo_post(103, sig="fresh")
    storage.serve(media_url(103, 1, NAMES[1]), b"", status=403)
    serve_photos(storage, api_state.post_details[103])
    client = await hass_client()
    for index in (0, 1):
        assert (await client.get(view(index=index))).status == 200
    assert len(storage.requests) == 3
    for _url, headers in storage.requests:
        lowered = {name.lower(): value for name, value in headers.items()}
        assert not lowered.keys() & {"authorization", "cookie", "schoolid", "roletypeid"}
        assert lowered["user-agent"] == USER_AGENT
    for method, url, _headers in api_state.request_log:
        if url.host == "login.socialschools.eu":
            assert (method, url.path) == ("POST", "/connect/token")
            continue
        assert url.host == "api.socialschools.eu"
        assert method == "GET"
        relative = url.path.removeprefix("/api/v1/")
        assert any(pattern.fullmatch(relative) for pattern in ALLOWED_PATHS), relative


async def test_no_address_in_logs_states_or_diagnostics(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    api_state: ApiState,
    storage: Storage,
    hass_client: ClientSessionGenerator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After successes and every kind of failure: no address and no host anywhere."""
    caplog.set_level(logging.DEBUG)
    api_state.post_details[103] = photo_post(103, sig="fresh")
    storage.serve(media_url(103, 1, NAMES[1]), b"", status=403)
    storage.serve(media_url(103, 1, NAMES[1], "fresh"), b"", status=403)
    client = await hass_client()
    assert (await client.get(view(index=0))).status == 200
    assert (await client.get(view(index=1))).status == 502
    storage.serve(
        media_url(103, 0, NAMES[0]), b"", status=302, headers={"Location": "https://nas.local/x"}
    )
    store = photo_entry.runtime_data.photos
    store.async_clear()
    assert (await client.get(view(index=0))).status == 404
    storage.serve(media_url(103, 0, NAMES[0]), b"<html>private-page</html>")
    assert (await client.get(view(index=0))).status == 415

    diagnostics = await async_get_config_entry_diagnostics(hass, photo_entry)
    assert diagnostics["coordinator"]["photo_downloads_succeeded"] == 1
    assert diagnostics["coordinator"]["photo_downloads_failed"] == 3
    assert diagnostics["coordinator"]["photo_cache_count"] == 0
    assert diagnostics["coordinator"]["photo_cache_bytes"] == 0
    states = json.dumps([state.as_dict() for state in hass.states.async_all()], default=str)
    for text in (caplog.text, states, json.dumps(diagnostics)):
        assert CDN not in text
        assert "nas.local" not in text
        assert "private-signed" not in text
        assert "private-feed" not in text
        assert "private-fresh" not in text
        assert "fullPath" not in text
    assert "photo 7/103/1 not served: MediaExpired" in caplog.text


async def test_diagnostics_count_cached_photos_and_bytes(
    hass: HomeAssistant,
    photo_entry: MockConfigEntry,
    storage: Storage,
    hass_client: ClientSessionGenerator,
) -> None:
    """The diagnostics show how many images and bytes are cached, as numbers only."""
    client = await hass_client()
    assert (await client.get(view())).status == 200
    store = photo_entry.runtime_data.photos
    diagnostics = await async_get_config_entry_diagnostics(hass, photo_entry)
    coordinator = diagnostics["coordinator"]
    assert coordinator["photo_cache_count"] == 2
    assert coordinator["photo_cache_bytes"] == store.cached_bytes > 0
    assert coordinator["photo_downloads_succeeded"] == 1
    assert coordinator["photo_downloads_failed"] == 0
