"""Exception hierarchy for the Social Schools integration (HA-free).

Messages must never contain secrets (passwords, tokens, cookies, codes) or
response bodies; they are safe to log and to show in the UI.
"""

from __future__ import annotations


class SocialSchoolsError(Exception):
    """Base class for all Social Schools errors."""


class CannotConnect(SocialSchoolsError):
    """Network error, timeout, DNS failure or HTTP 5xx: retry later."""


class InvalidAuth(SocialSchoolsError):
    """Credentials or tokens are not accepted: a new login is required."""


class UnsupportedLogin(SocialSchoolsError):
    """The login flow returned an unknown page, redirect or extra step."""


class ApiError(SocialSchoolsError):
    """Unexpected HTTP status (non-auth 4xx) or an invalid JSON body."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Initialise with a sanitised message and the HTTP status if known."""
        super().__init__(message)
        self.status = status


class RequestNotAllowed(SocialSchoolsError):
    """A request outside the read-only whitelist was attempted (programming error)."""


class MediaError(SocialSchoolsError):
    """A photo of a post could not be served; messages never contain its address or host."""


class MediaNotAllowed(MediaError):
    """The media address breaks the rules (https only, standard port, a public host name)."""


class MediaExpired(MediaError):
    """The storage service answered 401, 403, 404 or 410: the signed address expired or was revoked."""


class MediaUnavailable(MediaError):
    """Timeout, network error, 5xx, too many redirects or any other unexpected answer."""


class MediaTooLarge(MediaError):
    """The photo is larger than the download limit."""


class MediaNotAnImage(MediaError):
    """The bytes are not a JPEG, PNG, GIF or WebP image (by their first bytes), or cannot be used."""
