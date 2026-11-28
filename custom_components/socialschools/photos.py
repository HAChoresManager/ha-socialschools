"""Photos of posts for dashboards: the HTTP view, the downloads and an in-memory cache.

``GET /api/socialschools/media/{entry_id}/{school_id}/{post_id}/{index}/{size}``

* ``requires_auth``: a dashboard has Home Assistant sign the path (websocket command
  ``auth/sign_path``) and uses the signed path as ``<img src>``; a bearer token works too.
  A signature covers one path, so it is valid for one photo in one size only.
* ``size`` is ``klein`` or ``groot``; ``index`` is the place of the item in ``media[]``.
* The post is looked up without a request: in the feed, the opened post and the cache
  of ``open_bericht``.  Unknown entry, school, post, index or size, or an item that is
  not a photo with a usable address: 404.
* A size in the cache is served from there.  Otherwise the photo is fetched from its
  media address (``media.fetch_media``: no token, no cookies) and both sizes are made in
  one executor job (``images.make_variants``) and cached, so ``klein`` and ``groot``
  cost one download together.  An expired address (MediaExpired) fetches the post once
  more with the whitelisted ``GET communityposts/{id}`` and retries with its new address.
* At most MAX_CONCURRENT_DOWNLOADS downloads per entry; requests for the same photo
  wait for the same download.
* The cache lives in memory only, per entry, up to MEDIA_CACHE_MAX_BYTES and
  MEDIA_CACHE_MAX_ITEMS (least recently used out first), and is emptied when the entry
  unloads.  Nothing is written to disk or to the recorder.

The media address never leaves the integration: not in an attribute, a response, a
header, a log line, an error or the diagnostics.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from http import HTTPStatus
import logging
import re
import time
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp import hdrs, web
from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .const import (
    ATTR_PHOTO_NAME,
    ATTR_PHOTO_PATH,
    DOMAIN,
    MAX_ATTACHMENT_NAME_LENGTH,
    MAX_ATTACHMENTS,
    MAX_CONCURRENT_DOWNLOADS,
    MAX_MEDIA_BYTES,
    MAX_PHOTO_PATH_LENGTH,
    MEDIA_CACHE_CONTROL,
    MEDIA_CACHE_MAX_BYTES,
    MEDIA_CACHE_MAX_ITEMS,
    MEDIA_KIND_IMAGE,
    MEDIA_SIZES,
    MEDIA_TIMEOUT,
    MEDIA_URL_PREFIX,
    PHOTO_PATH_PATTERN,
    REFRESHED_POSTS_KEPT,
)
from .errors import (
    MediaError,
    MediaExpired,
    MediaNotAllowed,
    MediaNotAnImage,
    MediaTooLarge,
    MediaUnavailable,
    SocialSchoolsError,
)
from .images import ImageData, make_variants
from .media import fetch_media, parse_media_url
from .models import Media, Post
from .textutil import truncate

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

_PHOTO_PATH_RE = re.compile(PHOTO_PATH_PATTERN, re.ASCII)
REFRESH_REUSE_SECONDS = 60
"""A post fetched again after an expired address serves the other photos of that post
for this long, so a page of photos costs one detail request, not one per photo; and
within it an address the post still holds counts as expired without a new request."""

# School id, post id, index in media[] and the identity of the file there (_identity).
type PhotoKey = tuple[int, int, int, str]
type FindPost = Callable[[int, int], Post | None]
type FetchPost = Callable[[int, int], Awaitable[Post]]


class PhotoNotFound(MediaError):
    """No photo with a usable address at this place of a known post: the view answers 404."""


def photo_path(entry_id: str, school_id: int, post_id: int, index: int) -> str | None:
    """Return the path of the view for one photo, without the size.

    None when a dashboard card could not use it: the card draws only paths that match
    PHOTO_PATH_PATTERN (letters, digits, ``_``, ``-`` and ``/``; no query) and are at
    most MAX_PHOTO_PATH_LENGTH characters long.
    """
    if min(school_id, post_id, index) < 0:
        return None
    path = f"{MEDIA_URL_PREFIX}/{entry_id}/{school_id}/{post_id}/{index}"
    if len(path) > MAX_PHOTO_PATH_LENGTH or not _PHOTO_PATH_RE.fullmatch(path):
        return None
    return path


def photo_items(entry_id: str, school_id: int, post: Post) -> list[dict[str, str]]:
    """Return the ``fotos`` attribute of a post: ``naam`` and ``pad`` per photo, in API order.

    One item per media item that is a photo with a usable address, at most
    MAX_ATTACHMENTS; ``naam`` is cut like the names in ``bijlagen``.  A dashboard adds
    ``/klein`` or ``/groot`` to ``pad``.
    """
    items: list[dict[str, str]] = []
    for media in post.media:
        if len(items) >= MAX_ATTACHMENTS:
            break
        if media.kind != MEDIA_KIND_IMAGE or not media.url:
            continue
        if (path := photo_path(entry_id, school_id, post.id, media.index)) is None:
            continue
        items.append(
            {
                ATTR_PHOTO_NAME: truncate(media.name, MAX_ATTACHMENT_NAME_LENGTH)[0],
                ATTR_PHOTO_PATH: path,
            }
        )
    return items


def _identity(media: Media) -> str:
    """Return what tells two files at the same place apart: the name and the address path.

    The signature in the query changes with every signing; the path of a stored file does
    not.  A photo that was removed or replaced therefore never matches the images cached
    for its place.  The identity holds part of the address: it is never logged or shown.
    """
    try:
        path = parse_media_url(media.url).raw_path
    except MediaNotAllowed:
        path = ""
    return f"{media.name}\n{path}"


def _photo_at(media: tuple[Media, ...], index: int) -> Media | None:
    """Return the photo with a usable address at ``index`` of ``media[]``, if there is one."""
    item = next((item for item in media if item.index == index), None)
    if item is None or item.kind != MEDIA_KIND_IMAGE or not item.url:
        return None
    return item


class ImageCache:
    """Resized photos in memory: least recently used out first, bounded in bytes and items."""

    def __init__(self, max_bytes: int, max_items: int) -> None:
        """Create an empty cache with its two bounds."""
        self._images: OrderedDict[tuple[PhotoKey, str], ImageData] = OrderedDict()
        self._max_bytes = max_bytes
        self._max_items = max_items
        self.bytes = 0

    def __len__(self) -> int:
        """Return the number of cached images (one per photo and size)."""
        return len(self._images)

    def get(self, key: tuple[PhotoKey, str]) -> ImageData | None:
        """Return a cached image and mark it as recently used."""
        image = self._images.get(key)
        if image is not None:
            self._images.move_to_end(key)
        return image

    def put(self, key: tuple[PhotoKey, str], image: ImageData) -> None:
        """Store an image, then drop the least recently used ones until both bounds hold."""
        if (previous := self._images.pop(key, None)) is not None:
            self.bytes -= len(previous.data)
        self._images[key] = image
        self.bytes += len(image.data)
        while self._images and (
            len(self._images) > self._max_items or self.bytes > self._max_bytes
        ):
            _key, dropped = self._images.popitem(last=False)
            self.bytes -= len(dropped.data)

    def drop_other_files(self, key: PhotoKey) -> None:
        """Drop the images of another file at the place of ``key`` (removed or replaced)."""
        place = key[:3]
        stale = [cached for cached in self._images if cached[0][:3] == place and cached[0] != key]
        for cached in stale:
            self.bytes -= len(self._images.pop(cached).data)

    def clear(self) -> None:
        """Drop every image."""
        self._images.clear()
        self.bytes = 0


class PhotoStore:
    """Downloads, resizes and caches the photos of the posts of one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry[Any],
        *,
        find_post: FindPost,
        fetch_post: FetchPost,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Bind to an entry; ``find_post`` looks a post up without a request, ``fetch_post``
        fetches it again (``GET communityposts/{id}``) after an expired address.

        The downloads use a session of their own without a cookie jar: Home Assistant's
        shared session keeps cookies, and a media request carries none.  It shares the
        shared session's connector and is detached when the entry unloads.
        """
        self._hass = hass
        self._entry = entry
        self._find_post = find_post
        self._fetch_post = fetch_post
        self._session = session or async_create_clientsession(
            hass, cookie_jar=aiohttp.DummyCookieJar()
        )
        self._cache = ImageCache(MEDIA_CACHE_MAX_BYTES, MEDIA_CACHE_MAX_ITEMS)
        self._downloads: dict[PhotoKey, asyncio.Task[dict[str, ImageData]]] = {}
        self._download_slots = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
        self._refresh_lock = asyncio.Lock()
        self._refreshed: OrderedDict[tuple[int, int], tuple[float, tuple[Media, ...]]] = (
            OrderedDict()
        )
        self.downloads_succeeded = 0
        self.downloads_failed = 0
        entry.async_on_unload(self.async_clear)

    @property
    def cached_count(self) -> int:
        """Return how many images (photo and size) are cached."""
        return len(self._cache)

    @property
    def cached_bytes(self) -> int:
        """Return how many bytes the cached images take."""
        return self._cache.bytes

    @callback
    def async_clear(self) -> None:
        """Stop the running downloads and empty the cache (the entry unloads)."""
        for task in self._downloads.values():
            task.cancel()
        self._downloads.clear()
        self._cache.clear()
        self._refreshed.clear()

    def photo(self, school_id: int, post_id: int, index: int) -> Media:
        """Return the photo at ``index`` of a known post, or raise PhotoNotFound.

        The post comes from the feed, the opened post or the ``open_bericht`` cache.
        """
        post = self._find_post(school_id, post_id)
        media = _photo_at(post.media, index) if post is not None else None
        if media is None:
            raise PhotoNotFound("no photo at this place")
        return media

    async def async_get(self, school_id: int, post_id: int, index: int, size: str) -> ImageData:
        """Return one size of a photo: from the cache, else after one shared download.

        Raises PhotoNotFound, MediaNotAllowed, MediaExpired, MediaUnavailable,
        MediaTooLarge or MediaNotAnImage.
        """
        media = self.photo(school_id, post_id, index)
        key: PhotoKey = (school_id, post_id, index, _identity(media))
        if (cached := self._cache.get((key, size))) is not None:
            return cached
        task = self._downloads.get(key)
        if task is None:
            task = self._entry.async_create_background_task(
                self._hass, self._async_download(key, media), "socialschools photo download"
            )
            if not task.done():
                self._downloads[key] = task
                task.add_done_callback(lambda done: self._download_finished(key, done))
        try:
            variants = await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # this request itself was cancelled
            stopped = True  # the download was cancelled: the entry unloads
        else:
            stopped = False
        if stopped:
            raise MediaUnavailable("photo download stopped")
        return variants[size]

    def _download_finished(self, key: PhotoKey, task: asyncio.Task[Any]) -> None:
        """Forget a finished download; its outcome reached every waiting request."""
        if self._downloads.get(key) is task:
            del self._downloads[key]
        if not task.cancelled():
            task.exception()  # retrieved, so asyncio never reports it

    async def _async_download(self, key: PhotoKey, media: Media) -> dict[str, ImageData]:
        """Fetch a photo, make every size of it and cache them; counted for diagnostics."""
        unexpected: str | None = None
        try:
            async with self._download_slots:
                content_type, data = await self._async_fetch(key, media)
                variants = await self._hass.async_add_executor_job(
                    make_variants, data, content_type
                )
        except MediaError as err:
            self.downloads_failed += 1
            _LOGGER.debug(
                "Entry %s: photo %s/%s/%s not served: %s (%s)",
                self._entry.entry_id,
                *key[:3],  # never the identity: it holds the path of the address
                type(err).__name__,
                err,
            )
            raise
        except Exception as err:  # a bug; its text could name the address, so only its class
            unexpected = type(err).__name__
        if unexpected is not None:
            self.downloads_failed += 1
            _LOGGER.warning(
                "Entry %s: photo %s/%s/%s failed unexpectedly (%s)",
                self._entry.entry_id,
                *key[:3],
                unexpected,
            )
            raise MediaUnavailable(f"photo download failed unexpectedly ({unexpected})")
        self.downloads_succeeded += 1
        self._cache.drop_other_files(key)
        for size, image in variants.items():
            self._cache.put((key, size), image)
        return variants

    async def _async_fetch(self, key: PhotoKey, media: Media) -> tuple[str, bytes]:
        """Fetch a photo; after MediaExpired once more with the address of a fresh post."""
        try:
            return await self._async_fetch_url(media.url)
        except MediaExpired:
            pass
        fresh = await self._async_refreshed_photo(key, media)
        return await self._async_fetch_url(fresh.url)  # a second MediaExpired: 502

    async def _async_fetch_url(self, url: str) -> tuple[str, bytes]:
        """Download one media address within the size and time limits."""
        return await fetch_media(
            self._session, url, max_bytes=MAX_MEDIA_BYTES, timeout=MEDIA_TIMEOUT
        )

    async def _async_refreshed_photo(self, key: PhotoKey, expired: Media) -> Media:
        """Return the photo at the same place of the post as fetched again.

        At most one detail request runs at a time, and a post fetched again serves every
        photo of that post for REFRESH_REUSE_SECONDS, so a page of photos costs one
        detail request.  MediaExpired when the photo at that place has another name (it
        was removed or replaced) or the post holds the very address that just expired
        (it is not requested a second time); a failed fetch is MediaUnavailable.
        """
        school_id, post_id, index, _identity_of_file = key
        async with self._refresh_lock:
            known = self._refreshed.get((school_id, post_id))
            if known is not None and time.monotonic() - known[0] <= REFRESH_REUSE_SECONDS:
                media = known[1]
            else:
                media = await self._async_fetch_post_media(school_id, post_id)
                self._refreshed[(school_id, post_id)] = (time.monotonic(), media)
                self._refreshed.move_to_end((school_id, post_id))
                while len(self._refreshed) > REFRESHED_POSTS_KEPT:
                    self._refreshed.popitem(last=False)
        fresh = _photo_at(media, index)
        if fresh is None or fresh.name != expired.name:
            raise MediaExpired("photo no longer at this place of the post")
        if fresh.url == expired.url:
            raise MediaExpired("post fetched again with the same address")
        return fresh

    async def _async_fetch_post_media(self, school_id: int, post_id: int) -> tuple[Media, ...]:
        """Fetch the post again and return its media; any failure is MediaUnavailable."""
        failure: str | None = None
        try:
            post = await self._fetch_post(school_id, post_id)
        except (SocialSchoolsError, ValueError) as err:
            failure = type(err).__name__
        if failure is not None:  # raised outside the handler: nothing of the cause is kept
            raise MediaUnavailable(f"post could not be fetched again ({failure})")
        return post.media


def _empty(status: HTTPStatus) -> web.Response:
    """Return an error answer with an empty body that no browser keeps."""
    return web.Response(status=int(status), headers={hdrs.CACHE_CONTROL: "no-store"})


class SocialSchoolsMediaView(HomeAssistantView):
    """Serve the photos of posts to dashboards (see the module docstring)."""

    url = (
        MEDIA_URL_PREFIX
        + r"/{entry_id}/{school_id:\d{1,18}}/{post_id:\d{1,18}}/{index:\d{1,9}}/{size}"
    )
    name = "api:socialschools:media"
    requires_auth = True

    async def get(
        self,
        request: web.Request,
        entry_id: str,
        school_id: str,
        post_id: str,
        index: str,
        size: str,
    ) -> web.Response:
        """Return one size of one photo, or an empty error answer."""
        hass = request.app[KEY_HASS]
        entry = hass.config_entries.async_get_entry(entry_id)
        if (
            size not in MEDIA_SIZES
            or entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            return _empty(HTTPStatus.NOT_FOUND)
        store: PhotoStore = entry.runtime_data.photos
        try:
            image = await store.async_get(int(school_id), int(post_id), int(index), size)
        except (PhotoNotFound, MediaNotAllowed):
            return _empty(HTTPStatus.NOT_FOUND)
        except MediaTooLarge:
            return _empty(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        except MediaNotAnImage:
            return _empty(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        except (MediaExpired, MediaUnavailable):
            return _empty(HTTPStatus.BAD_GATEWAY)
        return web.Response(
            body=image.data,
            content_type=image.content_type,
            headers={
                hdrs.CACHE_CONTROL: MEDIA_CACHE_CONTROL,
                hdrs.X_CONTENT_TYPE_OPTIONS: "nosniff",
            },
        )


@callback
def async_register_view(hass: HomeAssistant) -> None:
    """Register the photo view once; it looks the entry up at every request.

    Views cannot be removed again, so this runs from ``async_setup`` (once per run of
    Home Assistant), not per entry.
    """
    hass.http.register_view(SocialSchoolsMediaView())
