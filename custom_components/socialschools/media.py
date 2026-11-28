"""Fetching the photos of a post from their media address (HA-free).

A post lists its attachments in ``media[]``; every item carries a ``fullPath``, an
address at a storage service that is normally signed and valid for a limited time.
The integration fetches a photo from there only when a dashboard asks for it, and
this module holds the rules for those requests:

* only ``https`` on the standard port, no user name or password in the address, and a
  plain public host name: no IP address, no ``localhost``, no single label and no
  local suffix such as ``.local`` or ``.home.arpa`` (:func:`check_media_url`);
* no ``Authorization`` header, no cookies and no school headers: the address carries
  its own signature and the bearer token is meant for the API alone.  Only the honest
  ``User-Agent`` of the integration (and an ``Accept`` for images) is sent;
* redirects are followed by hand, at most MAX_MEDIA_REDIRECTS times, and every new
  address is checked like the first one;
* the body is read up to a limit, and its type comes from its first bytes, because
  storage services often answer ``application/octet-stream``.

Messages never contain the address or its host.  aiohttp errors, whose text names
the host, are reduced to their class name and are never chained to the errors raised
here.  This is the fifth kind of request of the integration, next to the four API
paths of ``client.py``: to another host and without the token.  The whitelist of the
API client is not involved and does not change.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import ipaddress
import re
from typing import Final

import aiohttp
from yarl import URL

from .const import LOCAL_HOST_SUFFIXES, MAX_MEDIA_REDIRECTS, MAX_MEDIA_URL_LENGTH, USER_AGENT
from .errors import (
    MediaError,
    MediaExpired,
    MediaNotAllowed,
    MediaNotAnImage,
    MediaTooLarge,
    MediaUnavailable,
)
from .payload import async_read_limited

REDIRECT_STATUSES: Final = frozenset({301, 302, 303, 307, 308})
"""Redirects that are followed (with a GET, after checking the new address)."""
EXPIRED_STATUSES: Final = frozenset({401, 403, 404, 410})
"""Answers of a storage service to a signed address that expired or was revoked."""
ACCEPT: Final = "image/jpeg,image/png,image/gif,image/webp,*/*;q=0.1"
"""Only the image types the integration understands, so content negotiation picks one."""

IMAGE_TYPE_NAMES: Final = {
    "image/jpeg": "jpeg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}
"""The image types recognised by their first bytes, with their short names."""

_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
"""One DNS label: letters, digits and inner hyphens (no underscore, no empty label)."""
_TOP_LABEL_RE = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}", re.ASCII)
"""A top-level domain: letters only, or an IDN in punycode.

This also refuses the numeric host forms that resolvers turn into IP addresses
(``127.1``, ``0x7f.1``, ``1.0x7f``): their last label is not alphabetic.
"""
_MAX_HOST_LENGTH = 253
_ENCODED_URL_RE = re.compile(r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.ASCII)
"""An address made of URL characters only: it is sent exactly as received, so the
percent-encoding of a signature is never changed.  Anything else is quoted by yarl."""
_SSRF_REDIRECT_ERROR = "SSRFRedirectError"
"""Home Assistant's sessions refuse a redirect to a loopback or unspecified address
themselves, with this aiohttp.ClientError (helpers/aiohttp_client.py), before the
integration sees the answer.  Such a redirect counts as refused by the rules here."""


@dataclass(frozen=True)
class _Parts:
    """The parts of an address the rules look at."""

    scheme: str
    host: str | None
    port: int | None
    user_info: bool
    length: int


def _refused(reason: str) -> MediaNotAllowed:
    """Return the error for an address that breaks the rules; ``reason`` names the rule only."""
    return MediaNotAllowed(f"media address refused: {reason}")


def _parts(url: URL) -> _Parts | None:
    """Return the parts of ``url`` the rules look at, or None when yarl cannot split it.

    yarl splits the host part of an address lazily: a malformed port (``:abc``,
    ``:99999``) or host (``[::1]@``) fails only when one of them is read, with a
    ValueError, an IndexError or another error.  Reading them all here keeps that
    inside one handler, so an odd address is refused instead of breaking a caller
    (one post, or the whole feed page).
    """
    try:
        return _Parts(
            scheme=url.scheme,
            host=url.raw_host,
            port=url.port,
            user_info=url.user is not None or url.password is not None,
            length=len(str(url)),
        )
    except Exception:  # whatever yarl raises: the address is unusable
        return None


def parse_media_url(value: str) -> URL:
    """Parse a media address as received, or raise MediaNotAllowed (never echoing it).

    An address made of URL characters only is taken as already encoded, so it is
    requested exactly as the API gave it; any other address is quoted by yarl.  The
    address is split completely here: one that yarl cannot split is refused.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_MEDIA_URL_LENGTH:
        raise _refused("not a usable address")
    parsed: URL | None
    try:
        parsed = URL(value, encoded=bool(_ENCODED_URL_RE.fullmatch(value)))
    except Exception:  # yarl raises ValueError, TypeError or IndexError on odd input
        parsed = None  # raised below, outside the handler: yarl's message is not kept
    if parsed is None or _parts(parsed) is None:
        raise _refused("not a valid address")
    return parsed


def check_media_url(url: str | URL) -> URL:
    """Return the parsed address when a photo may be fetched from it, else raise MediaNotAllowed.

    The rules: scheme ``https``; no user name or password; the standard port (443,
    written or not); and a host that is a plain public DNS name (see
    :func:`_check_host`).  A query (the signature) and any path are fine.  Nothing
    but MediaNotAllowed is raised, whatever the address.
    """
    parsed = url if isinstance(url, URL) else parse_media_url(url)
    parts = _parts(parsed)
    if parts is None:
        raise _refused("not a valid address")
    if parts.length > MAX_MEDIA_URL_LENGTH:
        raise _refused("not a usable address")
    if parts.scheme != "https":
        raise _refused("not https")
    if parts.user_info:
        raise _refused("a user name or password in the address")
    if parts.port != 443:
        raise _refused("not the standard port")
    _check_host(parts.host)
    return parsed


def is_allowed_media_url(value: str) -> bool:
    """Return True when :func:`check_media_url` accepts ``value``."""
    try:
        check_media_url(value)
    except MediaNotAllowed:
        return False
    return True


def _is_ip_address(host: str) -> bool:
    """Return True for an IPv4 or IPv6 address (an IPv6 zone included)."""
    if ":" in host or "%" in host:
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _check_host(raw_host: str | None) -> None:
    """Raise MediaNotAllowed unless ``raw_host`` is a plain public host name.

    Refused: no host; an IP address (v4 or v6); ``localhost`` and every name under it;
    a name ending in ``.local``, ``.lan``, ``.internal``, ``.home`` or ``.home.arpa``
    (or equal to one of those); a single label; and anything that is not a plain DNS
    name with an alphabetic (or punycode) top-level domain, a trailing dot included.
    """
    if not raw_host:
        raise _refused("no host")
    host = raw_host.lower()
    if _is_ip_address(host):
        raise _refused("an IP address")
    name = host.removesuffix(".")
    if name == "localhost" or any(
        name.endswith(suffix) or name == suffix.removeprefix(".") for suffix in LOCAL_HOST_SUFFIXES
    ):
        raise _refused("a local host name")
    labels = host.split(".")
    if len(labels) < 2:
        raise _refused("a single label")
    if (
        len(host) > _MAX_HOST_LENGTH
        or not all(_LABEL_RE.fullmatch(label) for label in labels)
        or not _TOP_LABEL_RE.fullmatch(labels[-1])
    ):
        raise _refused("not a plain public host name")


def sniff_image_type(data: bytes) -> str | None:
    """Return the image type of ``data`` from its first bytes, or None.

    JPEG (``FF D8 FF``), PNG (its eight-byte signature), GIF (``GIF87a``/``GIF89a``)
    and WebP (``RIFF....WEBP``).  The ``Content-Type`` header is never trusted.
    """
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def media_request_headers(user_agent: str = USER_AGENT) -> dict[str, str]:
    """Return the only headers a media request carries: no Authorization, cookies or school ids."""
    return {"User-Agent": user_agent, "Accept": ACCEPT}


@dataclass(frozen=True)
class MediaResponse:
    """The outcome of one GET on a media address; ``location`` and ``body`` stay out of repr()."""

    status: int
    content_type: str  # the Content-Type header as sent, "" when absent
    location: str | None = field(repr=False)  # the redirect target as sent
    body: bytes | None = field(repr=False)  # None when not read or over the limit
    too_large: bool = False  # the body was over the limit (body is None then)


async def async_get_media_once(
    session: aiohttp.ClientSession,
    url: URL,
    *,
    max_bytes: int,
    read_any_status: bool = False,
    user_agent: str = USER_AGENT,
) -> MediaResponse:
    """Send one GET without credentials and without following redirects.

    The body is read for a 200 (or for any status with ``read_any_status``), at most
    ``max_bytes`` bytes: ``Content-Length`` is checked first, then at most one byte
    more is read.  aiohttp errors and timeouts propagate; callers reduce them.  The
    caller checks ``url`` first (:func:`check_media_url`).
    """
    async with session.get(
        url, headers=media_request_headers(user_agent), allow_redirects=False
    ) as response:
        status = response.status
        location = response.headers.get("Location")
        content_type = response.headers.get("Content-Type", "")
        body: bytes | None = None
        too_large = False
        if status == 200 or read_any_status:
            body = await async_read_limited(response, max_bytes)
            too_large = body is None
    return MediaResponse(status, content_type, location, body, too_large)


async def fetch_media(
    session: aiohttp.ClientSession,
    url: str,
    *,
    max_bytes: int,
    timeout: float,  # noqa: ASYNC109 - signature fixed by the design contract
    user_agent: str = USER_AGENT,
) -> tuple[str, bytes]:
    """Return ``(content type, bytes)`` of the photo at ``url``, or raise a media error.

    * MediaNotAllowed: the address, or the target of a redirect, breaks the rules;
    * MediaExpired: 401, 403, 404 or 410 (the signed address expired or was revoked);
    * MediaTooLarge: a 200 body over ``max_bytes``;
    * MediaNotAnImage: the first bytes are not a JPEG, PNG, GIF or WebP image;
    * MediaUnavailable: a timeout (``timeout`` seconds for everything), a network
      error, a 5xx, a redirect without a target, more than MAX_MEDIA_REDIRECTS
      redirects, any other status, or any other error while requesting.

    The content type comes from the first bytes, never from the header.
    """
    target = check_media_url(url)
    failure: str | None = None
    try:
        async with asyncio.timeout(timeout):
            for _ in range(MAX_MEDIA_REDIRECTS + 1):
                response = await async_get_media_once(
                    session, target, max_bytes=max_bytes, user_agent=user_agent
                )
                if response.status not in REDIRECT_STATUSES:
                    return _outcome(response)
                target = _redirect_target(target, response.location)
    except MediaError:
        raise
    except Exception as err:  # aiohttp, the time limit, or an answer it cannot handle
        failure = type(err).__name__  # its text could name the host: only the class is kept
    if failure == _SSRF_REDIRECT_ERROR:
        raise _refused("a redirect to a blocked address")
    if failure is not None:
        raise MediaUnavailable(f"media download failed ({failure})")
    raise MediaUnavailable(f"media download failed (more than {MAX_MEDIA_REDIRECTS} redirects)")


def _redirect_target(current: URL, location: str | None) -> URL:
    """Return the checked target of a redirect, resolved against the current address."""
    if not location:
        raise MediaUnavailable("media download failed (a redirect without a target)")
    relative = parse_media_url(location)
    target: URL | None
    try:
        target = current.join(relative)
    except Exception:  # yarl cannot resolve it: refused below, nothing of the error kept
        target = None
    if target is None:
        raise _refused("not a valid address")
    return check_media_url(target)


def _outcome(response: MediaResponse) -> tuple[str, bytes]:
    """Map the final answer of a media download onto its result or a media error."""
    status = response.status
    if status in EXPIRED_STATUSES:
        raise MediaExpired(f"media address no longer valid (HTTP {status})")
    if status != 200:
        raise MediaUnavailable(f"media download failed (HTTP {status})")
    if response.too_large or response.body is None:
        raise MediaTooLarge("media larger than the download limit")
    content_type = sniff_image_type(response.body)
    if content_type is None:
        raise MediaNotAnImage("media is not a JPEG, PNG, GIF or WebP image")
    return content_type, response.body
