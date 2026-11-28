"""Tests for fetching the photos of a post (``media.py``, a pure module).

Most tests drive :func:`fetch_media` with a fake session that records every request
and plays canned answers: that covers the address rules, the redirects, the status
codes, the size limit and the time limit without a network.  Two tests use a real
aiohttp session against a local server, with the address check opened up for
loopback, to show what really goes over the wire: no token and no cookie.

All addresses are synthetic; secret-like parts carry the ``private-`` marker and the
host ``cdn.example.test`` must never reach an error message.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
import pytest
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator
from yarl import URL

from custom_components.socialschools import media as media_module
from custom_components.socialschools.const import MAX_MEDIA_REDIRECTS, USER_AGENT
from custom_components.socialschools.errors import (
    MediaError,
    MediaExpired,
    MediaNotAllowed,
    MediaNotAnImage,
    MediaTooLarge,
    MediaUnavailable,
)
from custom_components.socialschools.media import (
    ACCEPT,
    check_media_url,
    fetch_media,
    is_allowed_media_url,
    media_request_headers,
    sniff_image_type,
)

HOST = "cdn.example.test"
PHOTO = (
    f"https://{HOST}/private-signed/foto.jpg?sv=2026&se=2026-11-04T11%3A00%3A00Z&sig=private%2Bsig"
)
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"private-pixels" * 8
PNG = b"\x89PNG\r\n\x1a\n" + b"private-pixels" * 8
GIF87 = b"GIF87a" + b"private-pixels" * 8
GIF89 = b"GIF89a" + b"private-pixels" * 8
WEBP = b"RIFF\x40\x00\x00\x00WEBPVP8 " + b"private-pixels" * 8
LIMIT = 4096


@dataclass
class Answer:
    """One canned answer of the fake storage service."""

    status: int = 200
    body: bytes = JPEG
    headers: dict[str, str] = field(default_factory=dict)
    error: BaseException | None = None  # raised instead of answering
    hold: asyncio.Event | None = None  # waited for before answering


class FakeContent:
    """The body stream of a fake response; counts what was read."""

    def __init__(self, data: bytes) -> None:
        """Serve ``data`` in chunks."""
        self._data = data
        self.read_bytes = 0

    async def read(self, n: int = -1) -> bytes:
        """Return at most ``n`` bytes (at most 1000 at a time, like a network)."""
        size = len(self._data) - self.read_bytes if n < 0 else min(n, 1000)
        chunk = self._data[self.read_bytes : self.read_bytes + size]
        self.read_bytes += len(chunk)
        return chunk


class FakeResponse:
    """A fake response: status, headers and a body stream."""

    def __init__(self, answer: Answer) -> None:
        """Take everything from ``answer``."""
        self.status = answer.status
        self.headers = CIMultiDict(answer.headers)
        self.content = FakeContent(answer.body)


class FakeRequest:
    """What ``session.get`` returns: an async context manager around the response."""

    def __init__(self, answer: Answer, responses: list[FakeResponse]) -> None:
        """Answer with ``answer``; every response is kept in ``responses``."""
        self._answer = answer
        self._responses = responses

    async def __aenter__(self) -> FakeResponse:
        """Wait, fail or answer as the canned answer says."""
        if self._answer.hold is not None:
            await self._answer.hold.wait()
        if self._answer.error is not None:
            raise self._answer.error
        response = FakeResponse(self._answer)
        self._responses.append(response)
        return response

    async def __aexit__(self, *args: object) -> None:
        """Nothing to release."""


class FakeSession:
    """Records every GET with its keyword arguments and plays the canned answers."""

    def __init__(self, answers: Mapping[str, Answer]) -> None:
        """Answer every known address with its answer; anything else is a 404."""
        self.answers = dict(answers)
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.responses: list[FakeResponse] = []

    def get(self, url: URL | str, **kwargs: Any) -> FakeRequest:
        """Record the request and return its answer."""
        self.requests.append((str(url), kwargs))
        answer = self.answers.get(str(url), Answer(status=404, body=b""))
        return FakeRequest(answer, self.responses)

    @property
    def urls(self) -> list[str]:
        """Return the requested addresses in order."""
        return [url for url, _kwargs in self.requests]


async def _fetch(session: FakeSession, url: str = PHOTO, **kwargs: Any) -> tuple[str, bytes]:
    """Fetch with small limits unless the test gives others."""
    return await fetch_media(
        session,  # type: ignore[arg-type]
        url,
        max_bytes=kwargs.pop("max_bytes", LIMIT),
        timeout=kwargs.pop("timeout", 5),
        **kwargs,
    )


def _assert_anonymous(err: BaseException) -> None:
    """An error names neither the address nor its host, and drags no other error along."""
    text = f"{err!s} {err!r}"
    assert HOST not in text
    assert "private-" not in text
    assert "127.0.0.1" not in text
    assert err.__cause__ is None
    assert err.__context__ is None or err.__suppress_context__


# --- the type comes from the first bytes ---------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (JPEG, "image/jpeg"),
        (PNG, "image/png"),
        (GIF87, "image/gif"),
        (GIF89, "image/gif"),
        (WEBP, "image/webp"),
    ],
)
async def test_type_comes_from_the_first_bytes(body: bytes, expected: str) -> None:
    """Storage services often answer ``application/octet-stream``: the bytes decide."""
    session = FakeSession(
        {PHOTO: Answer(body=body, headers={"Content-Type": "application/octet-stream"})}
    )
    assert await _fetch(session) == (expected, body)


async def test_the_header_type_is_never_trusted() -> None:
    """A PNG labelled as JPEG is a PNG; an HTML page labelled as JPEG is no image at all."""
    session = FakeSession({PHOTO: Answer(body=PNG, headers={"Content-Type": "image/jpeg"})})
    assert await _fetch(session) == ("image/png", PNG)
    page = b"<html>private-login-page</html>"
    session = FakeSession({PHOTO: Answer(body=page, headers={"Content-Type": "image/jpeg"})})
    with pytest.raises(MediaNotAnImage) as excinfo:
        await _fetch(session)
    _assert_anonymous(excinfo.value)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xff\xd8",
        b"\x89PNG\r\n\x1a",
        b"GIF88a" + GIF89[6:],
        b"RIFF\x40\x00\x00\x00WAVEfmt ",
        b"BM" + b"\x00" * 20,
        b"\x00\x00\x00\x18ftypheic",
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    ],
)
def test_sniff_refuses_everything_else(data: bytes) -> None:
    """Truncated signatures, BMP, HEIC, SVG and RIFF files that are not WebP are no photos."""
    assert sniff_image_type(data) is None


# --- what a request carries ------------------------------------------------------------------


async def test_a_request_carries_no_credentials() -> None:
    """Only the User-Agent of the integration and an Accept header; redirects are not followed.

    No Authorization, no Cookie, no school headers and no cookies argument.
    """
    session = FakeSession({PHOTO: Answer()})
    await _fetch(session)
    ((url, kwargs),) = session.requests
    assert url == PHOTO  # exactly as received: the signature keeps its encoding
    assert kwargs == {
        "headers": {"User-Agent": USER_AGENT, "Accept": ACCEPT},
        "allow_redirects": False,
    }
    headers = {name.lower() for name in kwargs["headers"]}
    assert not headers & {"authorization", "cookie", "schoolid", "roletypeid"}
    assert media_request_headers() == kwargs["headers"]


# --- address rules ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        f"http://{HOST}/private-a.jpg",
        f"ftp://{HOST}/private-a.jpg",
        f"//{HOST}/private-a.jpg",
        "/private-a.jpg",
        "https:///private-a.jpg",
        "https://127.0.0.1/private-a.jpg",
        "https://10.0.0.8/private-a.jpg",
        "https://169.254.169.254/private-latest",
        "https://[::1]/private-a.jpg",
        "https://[fe80::1%25eth0]/private-a.jpg",
        "https://[::ffff:127.0.0.1]/private-a.jpg",
        "https://127.1/private-a.jpg",
        "https://0x7f.1/private-a.jpg",
        "https://1.0x7f/private-a.jpg",
        "https://2130706433/private-a.jpg",
        "https://localhost/private-a.jpg",
        "https://localhost./private-a.jpg",
        "https://private.localhost/a.jpg",
        "https://nas.local/private-a.jpg",
        "https://printer.lan/private-a.jpg",
        "https://grafana.internal/private-a.jpg",
        "https://nas.home/private-a.jpg",
        "https://router.home.arpa/private-a.jpg",
        "https://home.arpa/private-a.jpg",
        "https://intranet/private-a.jpg",
        f"https://private-user:private-pw@{HOST}/a.jpg",
        f"https://private-user@{HOST}/a.jpg",
        f"https://:private-pw@{HOST}/a.jpg",
        f"https://{HOST}:8443/private-a.jpg",
        f"https://{HOST}:80/private-a.jpg",
        f"https://{HOST}./private-a.jpg",
        "https://cdn..example.test/private-a.jpg",
        "https://private_cdn.example.test/a.jpg",
        "https://-cdn.example.test/private-a.jpg",
        f"https://{HOST}\\@evil.example.test/private-a.jpg",
        f"https://{HOST}:abc/private-a.jpg",
        f"https://{HOST}:99999/private-a.jpg",
        f"https://{HOST}:443:443/private-a.jpg",
        "https://[::1]@/private-a.jpg",
        "https://[::1/private-a.jpg",
        f"https://{HOST}/" + "private-" * 1100,
        "",
    ],
)
async def test_refused_addresses_are_never_requested(url: str) -> None:
    """https only, standard port, no user info, a public host name: else no request at all."""
    session = FakeSession({})
    with pytest.raises(MediaNotAllowed) as excinfo:
        await _fetch(session, url)
    assert session.requests == []
    _assert_anonymous(excinfo.value)
    assert not is_allowed_media_url(url)


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        (PHOTO, PHOTO),
        (f"https://{HOST}:443/a.jpg", f"https://{HOST}/a.jpg"),
        ("https://xn--bcher-kva.example/a.jpg", "https://xn--bcher-kva.example/a.jpg"),
        ("https://CDN.Example.TEST/a.jpg", "https://CDN.Example.TEST/a.jpg"),
        (f"https://{HOST}/IMG 2031.jpg?x=1 2", f"https://{HOST}/IMG%202031.jpg?x=1+2"),
        (
            "https://account.blob.core.windows.net/c/IMG%202031.jpg?se=2026-11-04T11%3A00%3A00Z&sig=a%2Fb%3D",
            "https://account.blob.core.windows.net/c/IMG%202031.jpg?se=2026-11-04T11%3A00%3A00Z&sig=a%2Fb%3D",
        ),
    ],
)
async def test_allowed_addresses_are_sent_as_received(url: str, sent: str) -> None:
    """A signed address is requested byte for byte; one with spaces is quoted first."""
    session = FakeSession({sent: Answer()})
    assert await _fetch(session, url) == ("image/jpeg", JPEG)
    assert session.urls == [sent]
    assert is_allowed_media_url(url)
    assert str(check_media_url(url)) == sent


@pytest.mark.parametrize("value", [None, 42, b"https://cdn.example.test/a.jpg", ["x"]])
def test_values_that_are_not_text_are_refused(value: Any) -> None:
    """Only a string can be an address."""
    with pytest.raises(MediaNotAllowed):
        check_media_url(value)


# --- redirects -------------------------------------------------------------------------------


async def test_redirects_are_followed_by_hand_and_checked() -> None:
    """Up to three redirects (301/302/303/307/308), relative ones resolved, each one checked."""
    first = f"https://{HOST}/private-a.jpg"
    second = f"https://{HOST}/private-b.jpg"
    third = "https://other.example.test/private-c.jpg?sig=private%2B"
    fourth = "https://other.example.test/private-d.jpg"
    session = FakeSession(
        {
            first: Answer(status=302, headers={"Location": "/private-b.jpg"}),
            second: Answer(status=301, headers={"Location": third}),
            third: Answer(status=307, headers={"Location": "private-d.jpg"}),
            fourth: Answer(body=WEBP),
        }
    )
    assert await _fetch(session, first) == ("image/webp", WEBP)
    assert session.urls == [first, second, third, fourth]
    assert all(kwargs["allow_redirects"] is False for _url, kwargs in session.requests)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_every_redirect_status_is_followed(status: int) -> None:
    """Every redirect status leads to a GET of its target."""
    target = f"https://{HOST}/private-b.jpg"
    session = FakeSession(
        {PHOTO: Answer(status=status, headers={"Location": target}), target: Answer()}
    )
    assert await _fetch(session) == ("image/jpeg", JPEG)
    assert session.urls == [PHOTO, target]


async def test_more_than_three_redirects_is_unavailable() -> None:
    """The fourth redirect in a row is not followed."""
    hops = [f"https://{HOST}/private-{index}.jpg" for index in range(MAX_MEDIA_REDIRECTS + 2)]
    session = FakeSession(
        {
            hop: Answer(status=302, headers={"Location": hops[index + 1]})
            for index, hop in enumerate(hops[:-1])
        }
        | {hops[-1]: Answer()}
    )
    with pytest.raises(MediaUnavailable) as excinfo:
        await _fetch(session, hops[0])
    assert session.urls == hops[: MAX_MEDIA_REDIRECTS + 1]
    assert "redirects" in str(excinfo.value)
    _assert_anonymous(excinfo.value)


@pytest.mark.parametrize(
    "location",
    [
        f"http://{HOST}/private-b.jpg",
        "https://127.0.0.1/private-b.jpg",
        "https://[::1]/private-b.jpg",
        "https://nas.local/private-b.jpg",
        "https://localhost/private-b.jpg",
        f"https://{HOST}:8080/private-b.jpg",
        f"https://private-user@{HOST}/b.jpg",
        "https://metadata/private-latest",
        f"https://{HOST}:99999/private-b.jpg",
        f"https://{HOST}:abc/private-b.jpg",
        "https://[::1]@/private-b.jpg",
        "https://cdn.example.test\\@127.0.0.1/private-b.jpg",
    ],
)
async def test_a_redirect_to_a_forbidden_address_is_refused(location: str) -> None:
    """The target of a redirect meets the same rules; a forbidden one is never requested."""
    session = FakeSession({PHOTO: Answer(status=302, headers={"Location": location})})
    with pytest.raises(MediaNotAllowed) as excinfo:
        await _fetch(session)
    assert session.urls == [PHOTO]
    _assert_anonymous(excinfo.value)


async def test_a_redirect_without_a_target_is_unavailable() -> None:
    """A redirect must say where to."""
    session = FakeSession({PHOTO: Answer(status=302)})
    with pytest.raises(MediaUnavailable) as excinfo:
        await _fetch(session)
    _assert_anonymous(excinfo.value)


# --- status codes, errors and limits ---------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 404, 410])
async def test_expired_statuses(status: int) -> None:
    """The storage service no longer accepts the signed address: MediaExpired."""
    session = FakeSession({PHOTO: Answer(status=status, body=b"<Error>private-sig</Error>")})
    with pytest.raises(MediaExpired) as excinfo:
        await _fetch(session)
    assert str(status) in str(excinfo.value)
    assert session.responses[0].content.read_bytes == 0  # an error body is never read
    _assert_anonymous(excinfo.value)


@pytest.mark.parametrize("status", [500, 502, 503, 504, 400, 405, 429, 201, 204, 206, 304])
async def test_other_statuses_are_unavailable(status: int) -> None:
    """5xx and every other status except 200 and a redirect: MediaUnavailable."""
    session = FakeSession({PHOTO: Answer(status=status)})
    with pytest.raises(MediaUnavailable) as excinfo:
        await _fetch(session)
    _assert_anonymous(excinfo.value)


@pytest.mark.parametrize(
    "error",
    [
        aiohttp.ClientConnectionError(f"Cannot connect to host {HOST}:443 private-detail"),
        aiohttp.ServerDisconnectedError(f"private-{HOST}"),
        aiohttp.ClientPayloadError(f"private-{HOST}"),
        aiohttp.InvalidURL(PHOTO),
        TimeoutError(f"private-{HOST}"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_network_errors_are_unavailable_without_the_host(error: BaseException) -> None:
    """aiohttp names the host in its messages: only the class name is kept, nothing chained."""
    session = FakeSession({PHOTO: Answer(error=error)})
    with pytest.raises(MediaUnavailable) as excinfo:
        await _fetch(session)
    assert type(error).__name__ in str(excinfo.value)
    _assert_anonymous(excinfo.value)


async def test_the_time_limit_covers_the_whole_download() -> None:
    """A storage service that does not answer in time: MediaUnavailable (TimeoutError)."""
    session = FakeSession({PHOTO: Answer(hold=asyncio.Event())})
    with pytest.raises(MediaUnavailable) as excinfo:
        await _fetch(session, timeout=0.05)
    assert "TimeoutError" in str(excinfo.value)
    _assert_anonymous(excinfo.value)


async def test_a_body_over_the_limit_is_too_large() -> None:
    """At most the limit is read; one byte more is MediaTooLarge."""
    session = FakeSession({PHOTO: Answer(body=JPEG.ljust(LIMIT + 1, b"\x00"))})
    with pytest.raises(MediaTooLarge) as excinfo:
        await _fetch(session)
    assert session.responses[0].content.read_bytes == LIMIT + 1
    _assert_anonymous(excinfo.value)
    exact = JPEG.ljust(LIMIT, b"\x00")
    assert await _fetch(FakeSession({PHOTO: Answer(body=exact)})) == ("image/jpeg", exact)


async def test_a_declared_length_over_the_limit_is_refused_before_reading() -> None:
    """A Content-Length over the limit is refused without reading a single byte."""
    session = FakeSession({PHOTO: Answer(headers={"Content-Length": str(10**9)})})
    with pytest.raises(MediaTooLarge):
        await _fetch(session)
    assert session.responses[0].content.read_bytes == 0


def test_every_media_error_is_a_social_schools_error() -> None:
    """The view maps the media errors; they share a base class with the other errors."""
    for error in (MediaNotAllowed, MediaExpired, MediaUnavailable, MediaTooLarge, MediaNotAnImage):
        assert issubclass(error, MediaError)


# --- a real session over loopback ------------------------------------------------------------


def _loopback_allowed(url: str | URL) -> URL:
    """Stand-in for check_media_url that lets the local test server through."""
    return url if isinstance(url, URL) else URL(url)


@pytest.fixture
async def storage(
    aiohttp_client: ClientSessionGenerator, socket_enabled: None, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, list[CIMultiDict[str]]]:
    """Serve a redirect that sets a cookie, then the photo; record the headers of each request."""
    seen: list[CIMultiDict[str]] = []

    async def first(request: web.Request) -> web.Response:
        seen.append(CIMultiDict(request.headers))
        response = web.Response(status=302, headers={"Location": "/photo"})
        response.set_cookie("private-session", "private-value")
        return response

    async def photo(request: web.Request) -> web.Response:
        seen.append(CIMultiDict(request.headers))
        return web.Response(body=JPEG, content_type="application/octet-stream")

    app = web.Application()
    app.router.add_get("/first", first)
    app.router.add_get("/photo", photo)
    server = await aiohttp_client(app)
    monkeypatch.setattr(media_module, "check_media_url", _loopback_allowed)
    return server, seen


async def test_a_real_session_without_cookie_jar_sends_no_cookie_and_no_token(
    storage: tuple[Any, list[CIMultiDict[str]]],
) -> None:
    """With the session the integration uses (no cookie jar) nothing personal goes along.

    The storage service sets a cookie on the redirect; the request that follows carries
    no Cookie header, no Authorization header and the integration's User-Agent.
    """
    server, seen = storage
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
        result = await fetch_media(
            session, str(server.make_url("/first")), max_bytes=LIMIT, timeout=5
        )
    assert result == ("image/jpeg", JPEG)
    assert len(seen) == 2
    for headers in seen:
        assert "Cookie" not in headers
        assert "Authorization" not in headers
        assert "Schoolid" not in headers
        assert headers["User-Agent"] == USER_AGENT


async def test_a_session_with_a_cookie_jar_would_send_the_cookie(
    storage: tuple[Any, list[CIMultiDict[str]]],
) -> None:
    """The control experiment: a session that keeps cookies (as Home Assistant's shared one
    does) sends the cookie back.  That is why the photos have a session of their own."""
    server, seen = storage
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        await fetch_media(session, str(server.make_url("/first")), max_bytes=LIMIT, timeout=5)
    assert "Cookie" not in seen[0]
    assert "private-session" in seen[1]["Cookie"]


async def test_any_other_error_while_requesting_is_unavailable() -> None:
    """An error aiohttp (or Home Assistant's session) raises outside its own classes, such as a
    ValueError on a malformed redirect target: MediaUnavailable, only the class kept."""
    session = FakeSession({PHOTO: Answer(error=ValueError(f"Invalid URL: {PHOTO}"))})
    with pytest.raises(MediaUnavailable) as excinfo:
        await _fetch(session)
    assert "ValueError" in str(excinfo.value)
    _assert_anonymous(excinfo.value)


class SSRFRedirectError(aiohttp.ClientError):
    """Stand-in with the name of the error Home Assistant's sessions raise for a redirect
    to a loopback address (helpers/aiohttp_client.py)."""


async def test_home_assistant_s_own_redirect_refusal_counts_as_not_allowed() -> None:
    """Home Assistant refuses a redirect to localhost before the integration sees it: 404, not 502."""
    error = SSRFRedirectError(f"Redirect from {HOST} to a blocked address is not allowed")
    session = FakeSession({PHOTO: Answer(error=error)})
    with pytest.raises(MediaNotAllowed) as excinfo:
        await _fetch(session)
    _assert_anonymous(excinfo.value)
