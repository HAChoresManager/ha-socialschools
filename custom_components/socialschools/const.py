"""Constants for the Social Schools integration.

This module is HA-free: it must not import anything from ``homeassistant`` so
that the protocol modules (and ``scripts/probe.py``) can use it on their own.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "socialschools"
VERSION: Final = "0.2.2"  # keep equal to manifest.json "version" (checked by a test)
USER_AGENT: Final = f"HomeAssistant-SocialSchools/{VERSION}"

# --- OpenID Connect / native app flow -------------------------------------------------------
OIDC_ISSUER: Final = "https://login.socialschools.eu"
OIDC_CLIENT_ID: Final = "eu.socialschools.ios"
OIDC_REDIRECT_URI: Final = "eu.socialschools.ios:/oauthredirect"
# Live-verified scope set. Narrowing it later is a one-line change here.
OIDC_SCOPES: Final = "openid profile SocsWebApi email offline_access SocsNotificationApi"
OIDC_AUTHORIZE_PATH: Final = "/connect/authorize"
OIDC_CALLBACK_PATH: Final = "/connect/authorize/callback"
OIDC_TOKEN_PATH: Final = "/connect/token"  # noqa: S105 - a URL path, not a secret
LOGIN_FORM_PATH: Final = "/Account/Login"
MAX_LOGIN_STEPS: Final = 10

# --- API ------------------------------------------------------------------------------------
API_BASE_URL: Final = "https://api.socialschools.eu/api/v1/"
ROLE_TYPE_PARENT: Final = 1
FEED_LIMIT: Final = 20
FEED_FILTER_TYPE: Final = 0
REQUEST_TIMEOUT: Final = 30  # seconds, for every HTTP call
TOKEN_REFRESH_LEEWAY: Final = 60  # seconds before expiry at which the access token is renewed
DEFAULT_EXPIRES_IN: Final = 3600
MAX_EXPIRES_IN: Final = 10 * 365 * 86400  # seconds; a larger expires_in is clamped to this

# --- Transport limits -----------------------------------------------------------------------
# Response bodies are never buffered beyond these sizes: Content-Length is checked first,
# then at most limit + 1 bytes are read.  Over the limit: UnsupportedLogin / ApiError.
MAX_LOGIN_PAGE_BYTES: Final = 1_048_576  # 1 MiB, pages of the login flow
MAX_TOKEN_BODY_BYTES: Final = 1_048_576  # 1 MiB, token endpoint responses
MAX_API_BODY_BYTES: Final = 8 * 1_048_576  # 8 MiB, API responses
# Deepest array/object nesting accepted in a JSON body, checked before json.loads so the
# outcome never depends on the interpreter's recursion limit or C stack size.  Real
# responses nest about four levels deep.
MAX_JSON_DEPTH: Final = 64
# Longest integer literal (digits, a minus sign not counted) accepted in a JSON body.  Without
# this bound json.loads defers to the process-wide int_max_str_digits setting (4300 by
# default, 0 for unlimited with a conversion cost that grows quadratically).  A non-zero
# setting is never below 640, so with at most 640 digits the outcome is the same on every
# interpreter.  Real ids and counts have at most 20 digits.
MAX_JSON_INT_DIGITS: Final = 640
# Plain http is accepted only for these hosts (local test servers); any other host needs https.
LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "::1", "localhost"})

# --- Config entry data ----------------------------------------------------------------------
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"  # noqa: S105 - a key name; only used inside the flows, never stored
CONF_REFRESH_TOKEN: Final = "refresh_token"  # noqa: S105 - a key name
CONF_CLIENT_ID: Final = "client_id"
CONF_USER_PROFILE_ID: Final = "user_profile_id"

# --- Options --------------------------------------------------------------------------------
OPT_POSTS_INTERVAL: Final = "posts_interval"  # minutes
OPT_CALENDAR_DAYS: Final = "calendar_days"  # days ahead
OPT_POSTS_IN_LIST: Final = "posts_in_list"  # entries in the ``berichten`` attribute
OPT_READERS: Final = "lezers"  # person entity ids that must have read a post
OPT_CHILDREN: Final = "kinderen"  # one line per child: ``Naam=groep, groep``
DEFAULT_POSTS_INTERVAL: Final = 15
MIN_POSTS_INTERVAL: Final = 10
MAX_POSTS_INTERVAL: Final = 1440
DEFAULT_CALENDAR_DAYS: Final = 90
MIN_CALENDAR_DAYS: Final = 7
MAX_CALENDAR_DAYS: Final = 365
DEFAULT_POSTS_IN_LIST: Final = 10
MIN_POSTS_IN_LIST: Final = 1
MAX_POSTS_IN_LIST: Final = 20

# --- Polling --------------------------------------------------------------------------------
CALENDAR_LOOKBACK_DAYS: Final = 7
CALENDAR_REFRESH_INTERVAL: Final = timedelta(hours=1)
# The children of the account and their groups (useraccounts/current) are fetched again once
# a day, so a new school year or a child that starts school needs no restart; a failed fetch
# is retried after an hour and keeps the children of the previous fetch meanwhile.
ACCOUNT_REFRESH_INTERVAL: Final = timedelta(days=1)
ACCOUNT_RETRY_INTERVAL: Final = timedelta(hours=1)
POST_COUNT_WINDOW: Final = timedelta(days=7)
SCHOOL_TIMEZONE: Final = "Europe/Amsterdam"

# --- Entity limits --------------------------------------------------------------------------
MAX_TITLE_LENGTH: Final = 255
MAX_TEXT_LENGTH: Final = 2000
MAX_SHORT_TEXT_LENGTH: Final = 300
MAX_LIST_TITLE_LENGTH: Final = 120
MAX_LIST_GROUP_LENGTH: Final = 120
MAX_GROUP_LENGTH: Final = 255  # ``groep`` of the latest-post sensor
MAX_AUTHOR_LENGTH: Final = 120  # ``auteur`` everywhere
MAX_ATTACHMENTS: Final = 20  # entries of ``bijlagen``
MAX_ATTACHMENT_NAME_LENGTH: Final = 120  # characters per entry of ``bijlagen``
ATTRIBUTES_BYTE_BUDGET: Final = 12_000  # JSON bytes of all attributes of one entity

# --- Events / storage -----------------------------------------------------------------------
EVENT_TYPE_NEW_POST: Final = "nieuw_bericht"
STORAGE_VERSION: Final = 2  # 2 adds the local read marks per person
STORAGE_KEY_TEMPLATE: Final = "socialschools.{entry_id}"
SEEN_IDS_LIMIT: Final = 500
NEW_POST_GRACE: Final = timedelta(days=7)
# Set to True only if scripts/probe.py reports that the feed body is shorter than the
# post detail body; the coordinator then fetches ``communityposts/{id}`` for new posts.
FETCH_POST_DETAILS: Final = False
MAX_DETAIL_FETCHES_PER_UPDATE: Final = 20

# --- Attribute keys (Dutch, fixed, never translated) ----------------------------------------
ATTR_POST_ID: Final = "post_id"
ATTR_TITLE: Final = "titel"
ATTR_GROUP: Final = "groep"
ATTR_AUTHOR: Final = "auteur"
ATTR_POSTED: Final = "geplaatst"
ATTR_TEXT: Final = "tekst"
ATTR_SHORT_TEXT: Final = "tekst_kort"
ATTR_TRUNCATED: Final = "afgekapt"
ATTR_ATTACHMENTS: Final = "bijlagen"
ATTR_COMMENTS: Final = "reacties"
ATTR_POSTS: Final = "berichten"
ATTR_READ_BY: Final = "gelezen_door"
ATTR_TO_READ: Final = "nog_lezen"
ATTR_NEW: Final = "nieuw"
ATTR_CHILDREN: Final = "kinderen"
ATTR_SCHOOLWIDE: Final = "schoolbreed"
ATTR_URL: Final = "url"
ATTR_FIRST: Final = "eerste"
ATTR_PER_PERSON: Final = "per_persoon"

# --- Local read tracking, opened post, children (0.2) ------------------------------------
# "Read" is bookkeeping inside Home Assistant only; nothing of it is ever sent to Social Schools.
READ_MARKS_MARGIN: Final = 30  # read marks kept for posts that dropped out of the feed
OPEN_POST_CACHE_SIZE: Final = 20  # post details kept in memory for open_bericht
MAX_OPEN_TEXT_LENGTH: Final = 8000
SCHOOLWIDE_GROUP_THRESHOLD: Final = 3  # a post in more groups than this counts as school-wide
POST_URL_TEMPLATE: Final = "https://app.socialschools.eu/communityposts/{post_id}"
SERVICE_MARK_READ: Final = "markeer_gelezen"
SERVICE_MARK_ALL_READ: Final = "markeer_alles_gelezen"
SERVICE_OPEN_POST: Final = "open_bericht"
FIELD_POST_ID: Final = "post_id"
FIELD_PERSON: Final = "persoon"
FIELD_READ: Final = "gelezen"
SIGNAL_LOCAL_UPDATE: Final = "socialschools_local_update_{entry_id}"

# --- Photos of a post (0.3.0) ----------------------------------------------------------------
# A photo is fetched only when a dashboard asks for it (the HTTP view), from the media address
# the post carries (``fullPath``), without the bearer token, and kept in memory only.  That
# address never leaves the integration: not in attributes, logs, errors or diagnostics.
MEDIA_KIND_IMAGE: Final = "image"
MEDIA_KIND_OTHER: Final = "other"
IMAGE_EXTENSIONS: Final = frozenset({"jpg", "jpeg", "png", "gif", "webp"})
MAX_MEDIA_URL_LENGTH: Final = 8192  # characters; a longer media address is refused
MAX_MEDIA_BYTES: Final = 25 * 1_048_576  # 25 MiB per download; more → MediaTooLarge
MAX_MEDIA_REDIRECTS: Final = 3  # redirects followed (each target checked like the first)
MEDIA_TIMEOUT: Final = 60  # seconds for one download, redirects and body included
# Host names that never belong to a public storage service (with "localhost", one label
# without a dot, IP addresses and anything that is not a plain DNS name).
LOCAL_HOST_SUFFIXES: Final = (".localhost", ".local", ".lan", ".internal", ".home", ".home.arpa")
# Sizes of the photos the HTTP view serves: name → longest side in pixels (never enlarged).
MEDIA_SIZES: Final = {"klein": 480, "groot": 1920}
JPEG_QUALITY: Final = 82
MAX_IMAGE_PIXELS: Final = 60_000_000  # a larger image is refused (decompression bomb)
MAX_PASSTHROUGH_BYTES: Final = 8 * 1_048_576  # an unreadable image is passed on up to this size
# In-memory cache of resized photos, per entry: least recently used out first.
MEDIA_CACHE_MAX_BYTES: Final = 48 * 1_048_576
MEDIA_CACHE_MAX_ITEMS: Final = 200
MAX_CONCURRENT_DOWNLOADS: Final = 3  # per entry
REFRESHED_POSTS_KEPT: Final = 20  # media lists of posts fetched again after an expired address
MEDIA_URL_PREFIX: Final = "/api/socialschools/media"
# The dashboard card draws only paths that match this pattern (and at most this long).
PHOTO_PATH_PATTERN: Final = r"^/api/socialschools/media/[A-Za-z0-9_\-/]{1,160}$"
MAX_PHOTO_PATH_LENGTH: Final = 185
MEDIA_CACHE_CONTROL: Final = "private, max-age=3600"
ATTR_PHOTOS: Final = "fotos"
ATTR_PHOTO_NAME: Final = "naam"
ATTR_PHOTO_PATH: Final = "pad"
