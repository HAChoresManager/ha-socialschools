"""Tests for the data models and JSON parsing (pure module).

All JSON is synthetic.  Dates are fixed: November 2026 is CET (+01:00), June
2026 is CEST (+02:00) and the school timezone is Europe/Amsterdam.  Content
that must never reach exception messages or log lines carries the
``private-`` marker.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, timedelta, timezone
import json
import logging
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.socialschools import models as models_module
from custom_components.socialschools.const import MEDIA_KIND_IMAGE, MEDIA_KIND_OTHER
from custom_components.socialschools.errors import ApiError
from custom_components.socialschools.models import (
    Account,
    ConnectedChild,
    Media,
    Post,
    School,
    SchoolEvent,
    media_kind,
    parse_account,
    parse_connected_children,
    parse_datetime,
    parse_event,
    parse_events,
    parse_post,
    parse_posts_page,
)
from custom_components.socialschools.payload import decode_json

TZ = ZoneInfo("Europe/Amsterdam")
CET = timezone(timedelta(hours=1))
NOV_4_10_UTC = datetime(2026, 11, 4, 10, 0, tzinfo=UTC)
JUN_10_10_UTC = datetime(2026, 6, 10, 10, 0, tzinfo=UTC)
ONE_HOUR = timedelta(hours=1)
TWO_HOURS = timedelta(hours=2)
NO_OFFSET = timedelta(0)


def assert_sanitised(exc: BaseException) -> None:
    """Exception messages never carry API content."""
    assert "private-" not in str(exc)


def event_json(**overrides: Any) -> dict[str, Any]:
    """Return a minimal timed event object with ``overrides`` applied."""
    data: dict[str, Any] = {"id": 1, "title": "Studiedag", "start": "2026-11-04T09:00:00+01:00"}
    data.update(overrides)
    return data


def post_json(**overrides: Any) -> dict[str, Any]:
    """Return a minimal post object with ``overrides`` applied."""
    data: dict[str, Any] = {"id": 1, "created": "2026-11-04T10:00:00Z"}
    data.update(overrides)
    return data


# --- parse_datetime -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected", "offset"),
    [
        pytest.param("2026-11-04T10:00:00Z", NOV_4_10_UTC, NO_OFFSET, id="zulu"),
        pytest.param("2026-11-04T11:00:00+01:00", NOV_4_10_UTC, ONE_HOUR, id="cet-offset"),
        pytest.param("2026-06-10T12:00:00+02:00", JUN_10_10_UTC, TWO_HOURS, id="cest-offset"),
        pytest.param(
            "2026-11-04T10:00:00.123Z",
            NOV_4_10_UTC.replace(microsecond=123000),
            NO_OFFSET,
            id="milliseconds",
        ),
        pytest.param(
            "2026-11-04T10:00:00.123456Z",
            NOV_4_10_UTC.replace(microsecond=123456),
            NO_OFFSET,
            id="microseconds",
        ),
        pytest.param(
            "2026-11-04T10:00:00.1234567Z",
            NOV_4_10_UTC.replace(microsecond=123456),
            NO_OFFSET,
            id="dotnet-seven-fraction-digits",
        ),
        pytest.param(
            "2026-11-04T11:00:00.5+01:00",
            NOV_4_10_UTC.replace(microsecond=500000),
            ONE_HOUR,
            id="fraction-with-offset",
        ),
        pytest.param(
            "  2026-11-04T10:00:00Z  ", NOV_4_10_UTC, NO_OFFSET, id="surrounding-whitespace"
        ),
    ],
)
def test_parse_datetime_aware(value: str, expected: datetime, offset: timedelta) -> None:
    """Aware values keep their own offset; ``assume_tz`` is not applied."""
    parsed = parse_datetime(value, assume_tz=TZ)
    assert parsed == expected
    assert parsed.utcoffset() == offset


@pytest.mark.parametrize(
    ("value", "assume_tz", "expected", "offset"),
    [
        pytest.param("2026-11-04T11:00:00", TZ, NOV_4_10_UTC, ONE_HOUR, id="winter-school-tz"),
        pytest.param("2026-06-10T12:00:00", TZ, JUN_10_10_UTC, TWO_HOURS, id="summer-school-tz"),
        pytest.param("2026-11-04T10:00:00", UTC, NOV_4_10_UTC, NO_OFFSET, id="utc"),
        pytest.param(
            "2026-11-04T11:00:00.250",
            CET,
            NOV_4_10_UTC.replace(microsecond=250000),
            ONE_HOUR,
            id="fixed-offset-with-fraction",
        ),
    ],
)
def test_parse_datetime_naive(
    value: str, assume_tz: timezone | ZoneInfo, expected: datetime, offset: timedelta
) -> None:
    """A value without offset is placed in ``assume_tz`` without shifting the wall clock."""
    parsed = parse_datetime(value, assume_tz=assume_tz)
    assert parsed.tzinfo is assume_tz
    assert parsed.utcoffset() == offset
    assert parsed == expected


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("2026-11-04", id="date-only"),
        pytest.param("2026-W45-3", id="week-date"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
        pytest.param("private-garbage", id="garbage"),
        pytest.param("vandaag 10:00", id="words"),
        pytest.param("04-11-2026T10:00:00Z", id="day-first"),
        pytest.param("2026-13-01T00:00:00Z", id="month-13"),
        pytest.param("2026-11-04T25:00:00Z", id="hour-25"),
        pytest.param("1762250400", id="epoch-seconds"),
    ],
)
def test_parse_datetime_rejects_strings_without_date_and_time(value: str) -> None:
    """A bare date or garbage is a ValueError whose message does not repeat the value."""
    with pytest.raises(ValueError, match="timestamp") as exc_info:
        parse_datetime(value, assume_tz=TZ)
    assert_sanitised(exc_info.value)
    if value.strip():
        assert value.strip() not in str(exc_info.value)


@pytest.mark.parametrize(
    "value",
    [
        None,
        1762250400,
        1.5,
        True,
        ["private-list"],
        {"private-key": 1},
        b"2026-11-04T10:00:00Z",
        NOV_4_10_UTC,
        date(2026, 11, 4),
    ],
)
def test_parse_datetime_rejects_non_strings(value: Any) -> None:
    """Only strings are timestamps."""
    with pytest.raises(ValueError, match="not a string") as exc_info:
        parse_datetime(value, assume_tz=TZ)
    assert_sanitised(exc_info.value)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("9999-12-31T23:59:59Z", id="max-datetime-sentinel"),
        pytest.param("0001-01-01T00:00:00+01:00", id="min-datetime-with-offset"),
        pytest.param("0001-01-01T00:00:00", id="min-datetime-naive"),
        pytest.param("1899-12-31T23:59:59Z", id="just-before-the-window"),
        pytest.param("9001-01-01T00:00:00Z", id="just-after-the-window"),
    ],
)
def test_parse_datetime_rejects_years_outside_the_window(value: str) -> None:
    """Edge-of-range timestamps are a ValueError (never an OverflowError) before any conversion."""
    with pytest.raises(ValueError, match="timestamp") as exc_info:
        parse_datetime(value, assume_tz=TZ)
    assert_sanitised(exc_info.value)
    assert value not in str(exc_info.value)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("1900-01-01T00:00:00Z", id="window-start"),
        pytest.param("1900-01-01T00:00:00", id="window-start-naive"),
        pytest.param("9000-12-31T23:59:59+01:00", id="window-end"),
        pytest.param("9000-12-31T23:59:59", id="window-end-naive"),
    ],
)
def test_parse_datetime_accepts_the_window_edges(value: str) -> None:
    """The first and last year of the window parse and can still be converted and shifted."""
    parsed = parse_datetime(value, assume_tz=TZ)
    assert parsed.year in (1900, 9000)
    assert (parsed.astimezone(UTC) + timedelta(days=1)).tzinfo is UTC


# --- parse_account --------------------------------------------------------------------------


def test_parse_account_parent_roles_at_two_schools() -> None:
    """Each parent role yields one school in API order; names are whitespace-collapsed."""
    account = parse_account(
        {
            "userProfileId": 42,
            "displayName": "  Ouder   Test ",
            "roles": [
                {
                    "id": 11,
                    "type": 1,
                    "school": {
                        "id": 100,
                        "displayName": "Voorbeeldschool",
                        "name": "voorbeeldschool",
                    },
                },
                {"id": 12, "type": 1, "school": {"id": 200, "name": " Tweede  Voorbeeldschool "}},
            ],
        }
    )
    assert account == Account(
        user_profile_id=42,
        display_name="Ouder Test",
        schools=(
            School(id=100, name="Voorbeeldschool", role_id=11),
            School(id=200, name="Tweede Voorbeeldschool", role_id=12),
        ),
    )


def test_parse_account_duplicate_school_is_listed_once() -> None:
    """Two parent roles at the same school (two children) give one school; the first role wins."""
    account = parse_account(
        {
            "userProfileId": 42,
            "roles": [
                {"id": 11, "type": 1, "school": {"id": 100, "displayName": "Voorbeeldschool"}},
                {
                    "id": 13,
                    "type": 1,
                    "school": {"id": 200, "displayName": "Tweede Voorbeeldschool"},
                },
                {"id": 12, "type": 1, "school": {"id": 100, "displayName": "Voorbeeldschool (2)"}},
            ],
        }
    )
    assert account.schools == (
        School(id=100, name="Voorbeeldschool", role_id=11),
        School(id=200, name="Tweede Voorbeeldschool", role_id=13),
    )


@pytest.mark.parametrize(
    "role",
    [
        pytest.param(
            {"id": 2, "type": 2, "school": {"id": 300, "displayName": "Werk"}}, id="employee"
        ),
        pytest.param({"id": 2, "type": "1", "school": {"id": 300}}, id="string-type"),
        pytest.param({"id": 2, "type": True, "school": {"id": 300}}, id="bool-type"),
        pytest.param({"id": 2, "school": {"id": 300}}, id="missing-type"),
        pytest.param(
            {"id": 2, "type": 1, "school": {"id": "300", "displayName": "X"}}, id="string-school-id"
        ),
        pytest.param({"id": 2, "type": 1, "school": {"id": None}}, id="null-school-id"),
        pytest.param({"id": 2, "type": 1, "school": {"id": True}}, id="bool-school-id"),
        pytest.param({"id": 2, "type": 1, "school": {"id": 3.5}}, id="float-school-id"),
        pytest.param(
            {"id": 2, "type": 1, "school": {"displayName": "Zonder id"}}, id="no-school-id"
        ),
        pytest.param({"id": 2, "type": 1, "school": None}, id="null-school"),
        pytest.param({"id": 2, "type": 1, "school": "private-string"}, id="string-school"),
        pytest.param({"id": 2, "type": 1}, id="no-school"),
        pytest.param("private-role", id="role-not-an-object"),
        pytest.param(None, id="null-role"),
    ],
)
def test_parse_account_ignores_unusable_roles(role: Any) -> None:
    """Non-parent roles and roles without a usable school are skipped, the rest is kept."""
    account = parse_account(
        {
            "userProfileId": 42,
            "roles": [role, {"id": 11, "type": 1, "school": {"id": 100, "displayName": "Echt"}}],
        }
    )
    assert account.schools == (School(id=100, name="Echt", role_id=11),)


@pytest.mark.parametrize(
    ("school", "expected_name"),
    [
        pytest.param(
            {"id": 7, "displayName": "Weergave", "name": "naam"}, "Weergave", id="displayName"
        ),
        pytest.param({"id": 7, "displayName": "", "name": "naam"}, "naam", id="empty-displayName"),
        pytest.param(
            {"id": 7, "displayName": "   ", "name": "naam"}, "naam", id="blank-displayName"
        ),
        pytest.param(
            {"id": 7, "displayName": None, "name": " de  naam "}, "de naam", id="null-displayName"
        ),
        pytest.param({"id": 7, "name": "naam"}, "naam", id="name-only"),
        pytest.param({"id": 7}, "7", id="id-only"),
        pytest.param({"id": 7, "displayName": 5, "name": ["x"]}, "7", id="non-string-names"),
    ],
)
def test_parse_account_school_name_fallbacks(school: dict[str, Any], expected_name: str) -> None:
    """The school name is displayName, else name, else the id as text."""
    account = parse_account({"userProfileId": 1, "roles": [{"id": 3, "type": 1, "school": school}]})
    assert account.schools == (School(id=7, name=expected_name, role_id=3),)


def test_parse_account_optional_fields() -> None:
    """A missing display name is empty, a role without id gets role_id 0, no roles is fine."""
    account = parse_account({"userProfileId": 1, "roles": []})
    assert account == Account(user_profile_id=1, display_name="", schools=())
    account = parse_account(
        {"userProfileId": 1, "displayName": None, "roles": [{"type": 1, "school": {"id": 9}}]}
    )
    assert account.display_name == ""
    assert account.schools == (School(id=9, name="9", role_id=0),)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(None, id="null"),
        pytest.param([], id="list"),
        pytest.param("private-string", id="string"),
        pytest.param(5, id="number"),
        pytest.param({}, id="empty-object"),
        pytest.param({"roles": []}, id="missing-userProfileId"),
        pytest.param({"userProfileId": None, "roles": []}, id="null-userProfileId"),
        pytest.param({"userProfileId": "42", "roles": []}, id="string-userProfileId"),
        pytest.param({"userProfileId": True, "roles": []}, id="bool-userProfileId"),
        pytest.param({"userProfileId": 4.2, "roles": []}, id="float-userProfileId"),
        pytest.param({"userProfileId": 42, "displayName": "private-name"}, id="missing-roles"),
        pytest.param({"userProfileId": 42, "roles": None}, id="null-roles"),
        pytest.param({"userProfileId": 42, "roles": {"id": 1}}, id="roles-object"),
        pytest.param({"userProfileId": 42, "roles": "private-roles"}, id="roles-string"),
    ],
)
def test_parse_account_rejects_unusable_profiles(data: Any) -> None:
    """Without an int userProfileId and a roles list the account is an ApiError without content."""
    with pytest.raises(ApiError, match="account") as exc_info:
        parse_account(data)
    assert exc_info.value.status is None
    assert_sanitised(exc_info.value)


# --- parse_connected_children ----------------------------------------------------------------


def _role(school_id: Any, connections: Any, role_type: int = 1) -> dict[str, Any]:
    """Return a role of ``useraccounts/current`` with ``connections``."""
    return {"id": 1, "type": role_type, "school": {"id": school_id}, "connections": connections}


def _connection(**overrides: Any) -> dict[str, Any]:
    """Return a connection in the live shape: groups are names, firstName is set."""
    data: dict[str, Any] = {
        "alias": None,
        "avatar": None,
        "code": "private-code",
        "displayName": "Kind Een Achternaam",
        "firstName": "Kind Een",
        "groups": ["6A"],
        "hasMissingConsentItemPreferences": False,
        "id": 5,
        "lastName": "Achternaam",
        "middleInitials": "",
        "roleType": 3,
        "yearClass": "6",
    }
    data.update(overrides)
    return data


def test_parse_connected_children_live_shape() -> None:
    """A child of the parent role: its first name and the names in ``groups``."""
    children = parse_connected_children({"roles": [_role(7, [_connection()])]})
    assert children == {7: (ConnectedChild(name="Kind Een", groups=("6A",)),)}


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param({}, ConnectedChild("Kind Een", ("6A",)), id="first-name"),
        pytest.param(
            {"firstName": None}, ConnectedChild("Kind Een Achternaam", ("6A",)), id="display-name"
        ),
        pytest.param(
            {"firstName": "  "},
            ConnectedChild("Kind Een Achternaam", ("6A",)),
            id="blank-first-name",
        ),
        pytest.param(
            {"groups": ["  6A ", "6A", "Neo  4/5/6"]},
            ConnectedChild("Kind Een", ("6A", "Neo 4/5/6")),
            id="collapsed-unique",
        ),
        pytest.param(
            {"groups": [{"name": "6A"}, {"id": 3}, 7, None, ""]},
            ConnectedChild("Kind Een", ("6A",)),
            id="objects-and-junk",
        ),
        pytest.param({"groups": None}, ConnectedChild("Kind Een", ()), id="no-groups"),
        pytest.param({"groups": "6A"}, ConnectedChild("Kind Een", ()), id="groups-not-a-list"),
    ],
)
def test_parse_connected_children_fields(
    overrides: dict[str, Any], expected: ConnectedChild
) -> None:
    """The name falls back to displayName; groups keep only non-empty names, in order."""
    children = parse_connected_children({"roles": [_role(7, [_connection(**overrides)])]})
    assert children == {7: (expected,)}


def test_parse_connected_children_skips_what_is_unusable() -> None:
    """Other role types, roles without a school id and connections without a name are skipped."""
    data = {
        "roles": [
            _role(7, [_connection(firstName=None, displayName=None), "private-string", None]),
            _role(8, [_connection()], role_type=2),
            _role(None, [_connection()]),
            {"type": 1, "connections": [_connection()]},
            "private-role",
        ]
    }
    assert parse_connected_children(data) == {7: ()}


def test_parse_connected_children_merges_roles_of_one_school() -> None:
    """Two parent roles at one school: one list, and a child named twice gets both groups."""
    data = {
        "roles": [
            _role(7, [_connection()]),
            _role(
                7,
                [
                    _connection(groups=["Neo 4/5/6"]),
                    _connection(firstName="Kind Twee", groups=["1/2A"]),
                ],
            ),
            _role(9, [_connection(firstName="Kind Drie", groups=["3A"])]),
        ]
    }
    assert parse_connected_children(data) == {
        7: (
            ConnectedChild("Kind Een", ("6A", "Neo 4/5/6")),
            ConnectedChild("Kind Twee", ("1/2A",)),
        ),
        9: (ConnectedChild("Kind Drie", ("3A",)),),
    }


@pytest.mark.parametrize(
    "data",
    [None, [], "private-string", {}, {"roles": None}, {"roles": "private-string"}],
)
def test_parse_connected_children_without_roles_is_empty(data: Any) -> None:
    """Anything without a list of roles yields no children instead of an error."""
    assert parse_connected_children(data) == {}


def test_parse_connected_children_replaces_unpaired_surrogates() -> None:
    """Names and groups from the API are safe for UTF-8 like every other text."""
    data = from_api({"roles": [_role(7, [_connection(firstName=CUT, groups=[CUT])])]})
    (child,) = parse_connected_children(data)[7]
    assert child == ConnectedChild(CLEANED, (CLEANED,))
    assert_utf8(child.name, *child.groups)


# --- parse_post -----------------------------------------------------------------------------


def test_parse_post_full() -> None:
    """A full feed item maps every field; attachments carry file names only."""
    post = parse_post(
        {
            "id": 1001,
            "title": "  Schoolreisje \n groep 3  ",
            "body": "<p>Beste ouders,</p><p>Neem&nbsp;mee:</p><ul><li>laarzen</li><li>regenjas</li></ul>",
            "created": "2026-11-04T10:00:00Z",
            "communities": [
                {"id": 1, "name": " Groep  3 "},
                {"id": 2, "name": "Groep 3"},
                {"id": 3, "name": "Hele school"},
                {"id": 4, "name": ""},
                {"id": 5},
                "private-string",
                None,
            ],
            "author": {"id": 5, "displayName": "  Juf   Voorbeeld "},
            "commentsCount": 3,
            "media": [
                {
                    "id": 1,
                    "fileName": "foto.jpg",
                    "fullPath": "https://cdn.example.test/private-path/1",
                },
                {"id": 2, "fullPath": "https://cdn.example.test/private-path/2"},
                {"id": 3, "fileName": "  brief .pdf "},
                {
                    "id": 4,
                    "fileName": "foto.jpg",
                    "fullPath": "https://cdn.example.test/private-path/4",
                },
                {"id": 5, "fileName": ""},
                None,
                "private-string",
            ],
        }
    )
    assert post == Post(
        id=1001,
        title="Schoolreisje groep 3",
        text="Beste ouders,\nNeem mee:\n- laarzen\n- regenjas",
        created=NOV_4_10_UTC,
        groups=("Groep 3", "Hele school"),
        author="Juf Voorbeeld",
        comments_count=3,
        attachments=("foto.jpg", "brief .pdf", "foto.jpg"),
        community_ids=(1, 2, 3, 4, 5),
        media=(
            Media(0, "foto.jpg", "https://cdn.example.test/private-path/1", MEDIA_KIND_IMAGE),
            Media(2, "brief .pdf", "", MEDIA_KIND_OTHER),
            Media(3, "foto.jpg", "https://cdn.example.test/private-path/4", MEDIA_KIND_IMAGE),
        ),
    )
    assert post.created.tzinfo is UTC
    assert "private-" not in repr(post)


def test_parse_post_minimal() -> None:
    """Only id and created are required; everything else has an empty default."""
    post = parse_post({"id": 7, "created": "2026-11-04T10:00:00Z"})
    assert post == Post(
        id=7,
        title="",
        text="",
        created=NOV_4_10_UTC,
        groups=(),
        author="",
        comments_count=0,
        attachments=(),
    )


@pytest.mark.parametrize(
    ("created", "expected"),
    [
        pytest.param("2026-11-04T10:00:00Z", NOV_4_10_UTC, id="zulu"),
        pytest.param("2026-11-04T11:00:00+01:00", NOV_4_10_UTC, id="cet-offset-normalised"),
        pytest.param("2026-11-04T12:00:00+02:00", NOV_4_10_UTC, id="other-offset-normalised"),
        pytest.param("2026-11-04T11:00:00", NOV_4_10_UTC, id="naive-is-school-time-winter"),
        pytest.param("2026-06-10T12:00:00", JUN_10_10_UTC, id="naive-is-school-time-summer"),
        pytest.param(
            "2026-11-04T10:00:00.1234567Z", NOV_4_10_UTC.replace(microsecond=123456), id="fraction"
        ),
    ],
)
def test_parse_post_created_is_utc(created: str, expected: datetime) -> None:
    """``created`` is always an aware UTC datetime; naive values are Europe/Amsterdam."""
    post = parse_post(post_json(created=created))
    assert post.created == expected
    assert post.created.tzinfo is UTC
    assert post.created.utcoffset() == NO_OFFSET


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param({"title": None}, {"title": ""}, id="null-title"),
        pytest.param({"title": 5}, {"title": ""}, id="numeric-title"),
        pytest.param({"body": None}, {"text": ""}, id="null-body"),
        pytest.param({"body": ["private-list"]}, {"text": ""}, id="list-body"),
        pytest.param(
            {"body": "Regel een\n\n\n\nRegel   twee"},
            {"text": "Regel een\n\nRegel twee"},
            id="plain-body",
        ),
        pytest.param({"author": None}, {"author": ""}, id="null-author"),
        pytest.param({"author": "private-string"}, {"author": ""}, id="string-author"),
        pytest.param({"author": {"id": 1}}, {"author": ""}, id="author-without-name"),
        pytest.param({"commentsCount": None}, {"comments_count": 0}, id="null-comments"),
        pytest.param({"commentsCount": "3"}, {"comments_count": 0}, id="string-comments"),
        pytest.param({"commentsCount": True}, {"comments_count": 0}, id="bool-comments"),
        pytest.param({"communities": None}, {"groups": ()}, id="null-communities"),
        pytest.param({"communities": {"name": "x"}}, {"groups": ()}, id="communities-object"),
        pytest.param({"media": None}, {"attachments": ()}, id="null-media"),
        pytest.param({"media": "private-string"}, {"attachments": ()}, id="media-string"),
    ],
)
def test_parse_post_tolerates_optional_fields(
    overrides: dict[str, Any], expected: dict[str, Any]
) -> None:
    """Optional fields with an unexpected type fall back to their empty default."""
    post = parse_post(post_json(**overrides))
    for name, value in expected.items():
        assert getattr(post, name) == value


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"created": "2026-11-04T10:00:00Z"}, id="missing-id"),
        pytest.param({"id": None, "created": "2026-11-04T10:00:00Z"}, id="null-id"),
        pytest.param({"id": "private-id", "created": "2026-11-04T10:00:00Z"}, id="string-id"),
        pytest.param({"id": True, "created": "2026-11-04T10:00:00Z"}, id="bool-id"),
        pytest.param({"id": 1.0, "created": "2026-11-04T10:00:00Z"}, id="float-id"),
        pytest.param({"id": 1}, id="missing-created"),
        pytest.param({"id": 1, "created": None}, id="null-created"),
        pytest.param({"id": 1, "created": "private-garbage"}, id="garbage-created"),
        pytest.param({"id": 1, "created": "2026-11-04"}, id="date-only-created"),
        pytest.param({"id": 1, "created": 1762250400}, id="numeric-created"),
        pytest.param(None, id="null"),
        pytest.param([], id="list"),
        pytest.param("private-string", id="string"),
    ],
)
def test_parse_post_rejects_unusable_items(data: Any) -> None:
    """Without an int id and a parsable created timestamp the item is a ValueError."""
    with pytest.raises(ValueError, match="post") as exc_info:
        parse_post(data)
    assert_sanitised(exc_info.value)


# --- parse_posts_page -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(None, id="null"),
        pytest.param([], id="list"),
        pytest.param("private-string", id="string"),
        pytest.param(5, id="number"),
        pytest.param({}, id="no-values"),
        pytest.param({"values": None}, id="null-values"),
        pytest.param({"values": "private-string"}, id="string-values"),
        pytest.param({"values": {"id": 1}}, id="values-object"),
        pytest.param({"values": []}, id="empty-values"),
    ],
)
def test_parse_posts_page_without_values_is_empty(data: Any) -> None:
    """Anything but an object with a values list yields no posts."""
    assert parse_posts_page(data) == []


def test_parse_posts_page_skips_invalid_items(caplog: pytest.LogCaptureFixture) -> None:
    """Unusable items are skipped with a debug line that names the index, not the content."""
    caplog.set_level(logging.DEBUG)
    posts = parse_posts_page(
        {
            "values": [
                {"id": "private-id", "created": "2026-11-04T10:00:00Z"},
                {"id": 2, "created": "private-created"},
                "private-string",
                {"id": 4, "created": "2026-11-04T10:00:00Z", "title": "Echt"},
                {"id": 5},
            ],
            "totalCount": 5,
        }
    )
    assert [post.id for post in posts] == [4]
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == parse_posts_page.__module__
    ]
    assert messages == [
        "posts page: skipping item 0 (post without a valid id)",
        "posts page: skipping item 1 (post without a valid created timestamp)",
        "posts page: skipping item 2 (post is not an object)",
        "posts page: skipping item 4 (post without a valid created timestamp)",
    ]
    assert "private-" not in "\n".join(messages)


def test_parse_posts_page_skips_out_of_range_timestamps(caplog: pytest.LogCaptureFixture) -> None:
    """A post dated at the edge of the datetime range is skipped; the page is not lost."""
    caplog.set_level(logging.DEBUG)
    posts = parse_posts_page(
        {
            "values": [
                {"id": 1, "created": "0001-01-01T00:00:00+01:00"},
                {"id": 4, "created": "2026-11-04T10:00:00Z"},
                {"id": 2, "created": "9999-12-31T23:59:59Z"},
            ]
        }
    )
    assert [post.id for post in posts] == [4]
    messages = [
        record.getMessage() for record in caplog.records if record.name == models_module.__name__
    ]
    assert messages == [
        "posts page: skipping item 0 (post without a valid created timestamp)",
        "posts page: skipping item 2 (post without a valid created timestamp)",
    ]


def test_parse_posts_page_sorted_newest_first_then_id_desc() -> None:
    """Posts are ordered by created descending; equal instants by id descending."""
    posts = parse_posts_page(
        {
            "values": [
                {"id": 1, "created": "2026-11-04T09:00:00Z"},
                {"id": 2, "created": "2026-11-04T10:00:00Z"},
                {"id": 9, "created": "2026-11-04T08:00:00Z"},
                {"id": 3, "created": "2026-11-04T10:00:00Z"},
                {"id": 4, "created": "2026-11-04T11:00:00+01:00"},
                {"id": 8, "created": "2026-11-04T11:00:00"},
            ]
        }
    )
    assert [post.id for post in posts] == [8, 4, 3, 2, 1, 9]


# --- parse_event ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end", "expected_start", "expected_end"),
    [
        pytest.param(
            "2026-11-04T00:00:00+01:00",
            "2026-11-05T00:00:00+01:00",
            date(2026, 11, 4),
            date(2026, 11, 5),
            id="end-next-day-midnight-is-exclusive",
        ),
        pytest.param(
            "2026-11-04T00:00:00+01:00",
            "2026-11-04T00:00:00+01:00",
            date(2026, 11, 4),
            date(2026, 11, 5),
            id="end-same-day-midnight",
        ),
        pytest.param(
            "2026-11-04T00:00:00+01:00",
            "2026-11-04T23:59:59+01:00",
            date(2026, 11, 4),
            date(2026, 11, 5),
            id="end-23-59-59-same-day",
        ),
        pytest.param(
            "2026-11-04T00:00:00+01:00",
            "2026-11-06T23:59:59+01:00",
            date(2026, 11, 4),
            date(2026, 11, 7),
            id="multi-day-inclusive-end",
        ),
        pytest.param(
            "2026-11-04T00:00:00+01:00",
            "2026-11-07T00:00:00+01:00",
            date(2026, 11, 4),
            date(2026, 11, 7),
            id="multi-day-exclusive-end",
        ),
        pytest.param(
            "2026-11-04T23:00:00Z",
            "2026-11-05T23:00:00Z",
            date(2026, 11, 4),
            date(2026, 11, 6),
            id="late-utc-times-are-read-as-written",
        ),
        pytest.param(
            "2026-11-03T23:00:00Z",
            "2026-11-04T22:59:59Z",
            date(2026, 11, 3),
            date(2026, 11, 5),
            id="inclusive-utc-end-is-read-as-written",
        ),
        pytest.param(
            "2026-06-10T00:00:00Z",
            "2026-06-11T00:00:00Z",
            date(2026, 6, 10),
            date(2026, 6, 11),
            id="utc-midnight-in-summer-time",
        ),
        pytest.param(
            "2026-06-10T00:00:00+02:00",
            "2026-06-11T00:00:00+02:00",
            date(2026, 6, 10),
            date(2026, 6, 11),
            id="cest-midnight",
        ),
        pytest.param(
            "2026-11-04T09:00:00+01:00",
            "2026-11-04T09:00:00+01:00",
            date(2026, 11, 4),
            date(2026, 11, 5),
            id="start-equals-end",
        ),
        pytest.param(
            "2026-11-06T00:00:00+01:00",
            "2026-11-04T00:00:00+01:00",
            date(2026, 11, 6),
            date(2026, 11, 7),
            id="end-before-start",
        ),
        pytest.param(
            "2026-11-04T00:00:00",
            "2026-11-05T00:00:00",
            date(2026, 11, 4),
            date(2026, 11, 5),
            id="naive-local",
        ),
        pytest.param(
            "2026-11-04T00:00:00+01:00",
            None,
            date(2026, 11, 4),
            date(2026, 11, 5),
            id="missing-end",
        ),
        pytest.param(
            "2026-11-04T00:00:00+01:00",
            "private-garbage",
            date(2026, 11, 4),
            date(2026, 11, 5),
            id="invalid-end",
        ),
    ],
)
def test_parse_event_all_day(
    start: str, end: str | None, expected_start: date, expected_end: date
) -> None:
    """All-day events become the dates as written, with an exclusive end after the start."""
    data = event_json(allDay=True, start=start)
    if end is not None:
        data["end"] = end
    event = parse_event(data, tz=TZ)
    assert event.all_day is True
    assert event.start == expected_start
    assert event.end == expected_end
    assert type(event.start) is date
    assert type(event.end) is date
    assert event.end > event.start


# The all-day items of the live calendar on 8 November 2026 (``scripts/probe.py --agenda-vorm``):
# whole days at UTC midnight with ``Z`` and an end that is already exclusive.
LIVE_ALL_DAY_ITEMS = [
    ("2026-11-26T00:00:00Z", "2026-11-27T00:00:00Z", date(2026, 11, 26), date(2026, 11, 27)),
    ("2026-12-03T00:00:00Z", "2026-12-04T00:00:00Z", date(2026, 12, 3), date(2026, 12, 4)),
    ("2026-12-04T00:00:00Z", "2026-12-05T00:00:00Z", date(2026, 12, 4), date(2026, 12, 5)),
    ("2026-12-17T00:00:00Z", "2026-12-18T00:00:00Z", date(2026, 12, 17), date(2026, 12, 18)),
    ("2026-12-18T00:00:00Z", "2026-12-19T00:00:00Z", date(2026, 12, 18), date(2026, 12, 19)),
    ("2026-12-21T00:00:00Z", "2027-01-04T00:00:00Z", date(2026, 12, 21), date(2027, 1, 4)),
]


@pytest.mark.parametrize(
    ("start", "end", "expected_start", "expected_end"),
    [pytest.param(*item, id=item[0][:10]) for item in LIVE_ALL_DAY_ITEMS],
)
def test_parse_event_live_all_day_shapes(
    start: str, end: str, expected_start: date, expected_end: date
) -> None:
    """The live shapes keep their dates: UTC midnight is not first moved to 01:00 local time.

    0.2.0 converted ``2026-11-27T00:00:00Z`` to 01:00 Europe/Amsterdam, saw no midnight and
    added a day, so every all-day item lasted one day too long.
    """
    event = parse_event(event_json(allDay=True, start=start, end=end), tz=TZ)
    assert (event.start, event.end) == (expected_start, expected_end)


def test_study_day_lasts_one_day() -> None:
    """The study day of 26 November covers that day only: 26 to 27 November, exclusive."""
    event = parse_event(
        event_json(allDay=True, start="2026-11-26T00:00:00Z", end="2026-11-27T00:00:00Z"), tz=TZ
    )
    assert event.start == date(2026, 11, 26)
    assert event.end == date(2026, 11, 27)
    assert event.end - event.start == timedelta(days=1)


def test_christmas_holiday_runs_through_sunday_3_january() -> None:
    """The Christmas holiday from 21 December 2026 ends exclusively on 4 January 2027.

    Its last day is Sunday 3 January; school starts again on Monday 4 January.
    """
    event = parse_event(
        event_json(allDay=True, start="2026-12-21T00:00:00Z", end="2027-01-04T00:00:00Z"), tz=TZ
    )
    assert event.start == date(2026, 12, 21)
    assert event.end == date(2027, 1, 4)
    last_day = event.end - timedelta(days=1)
    assert last_day == date(2027, 1, 3)
    assert last_day.isoweekday() == 7  # Sunday


@pytest.mark.parametrize(
    ("start", "end"),
    [
        pytest.param("2026-11-26T00:00:00Z", "2026-11-27T00:00:00Z", id="zulu"),
        pytest.param("2026-11-26T00:00:00", "2026-11-27T00:00:00", id="without-z"),
        pytest.param("2026-11-26T00:00:00+01:00", "2026-11-27T00:00:00+01:00", id="plus-01-00"),
        pytest.param("2026-11-26T00:00:00-05:00", "2026-11-27T00:00:00-05:00", id="minus-05-00"),
        pytest.param("2026-11-26T00:00:00.000Z", "2026-11-27T00:00:00.000Z", id="milliseconds"),
        pytest.param("2026-11-26T00:00:00Z", None, id="missing-end"),
        pytest.param("2026-11-26T00:00:00Z", "2026-11-26T00:00:00Z", id="end-equals-start"),
        pytest.param("2026-11-26T00:00:00+01:00", None, id="plus-01-00-missing-end"),
        pytest.param("2026-11-26T00:00:00+01:00", "2026-11-26T00:00:00+01:00", id="plus-equal"),
    ],
)
@pytest.mark.parametrize(
    "zone",
    [
        pytest.param(TZ, id="amsterdam"),
        pytest.param(UTC, id="utc"),
        pytest.param(ZoneInfo("America/Los_Angeles"), id="los-angeles"),
    ],
)
def test_all_day_variants_give_26_november(start: str, end: str | None, zone: Any) -> None:
    """``Z``, an offset or none: the date as written is the day; the zone never shifts it."""
    data = event_json(allDay=True, start=start)
    if end is not None:
        data["end"] = end
    event = parse_event(data, tz=zone)
    assert (event.start, event.end) == (date(2026, 11, 26), date(2026, 11, 27))


def test_live_all_day_items_parse_as_a_list() -> None:
    """The six live items come out of ``parse_events`` in order with their own dates."""
    items = [
        {"id": index, "title": "private-titel", "allDay": True, "start": start, "end": end}
        for index, (start, end, _, _) in enumerate(LIVE_ALL_DAY_ITEMS, 1)
    ]
    events = parse_events({"values": items}, tz=TZ)
    assert [(event.start, event.end) for event in events] == [
        (expected_start, expected_end) for _, _, expected_start, expected_end in LIVE_ALL_DAY_ITEMS
    ]
    one_day_items = events[:-1]
    assert all(event.end - event.start == timedelta(days=1) for event in one_day_items)


@pytest.mark.parametrize(
    ("start", "end", "expected_start", "expected_end", "offset"),
    [
        pytest.param(
            "2026-11-04T09:00:00+01:00",
            "2026-11-04T10:30:00+01:00",
            datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 30, tzinfo=TZ),
            ONE_HOUR,
            id="cet",
        ),
        pytest.param(
            "2026-11-04T08:00:00Z",
            "2026-11-04T09:30:00Z",
            datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 30, tzinfo=TZ),
            ONE_HOUR,
            id="utc-to-cet",
        ),
        pytest.param(
            "2026-06-10T09:00:00+02:00",
            "2026-06-10T10:00:00+02:00",
            datetime(2026, 6, 10, 9, 0, tzinfo=TZ),
            datetime(2026, 6, 10, 10, 0, tzinfo=TZ),
            TWO_HOURS,
            id="cest",
        ),
        pytest.param(
            "2026-06-10T07:00:00Z",
            "2026-06-10T08:00:00Z",
            datetime(2026, 6, 10, 9, 0, tzinfo=TZ),
            datetime(2026, 6, 10, 10, 0, tzinfo=TZ),
            TWO_HOURS,
            id="utc-to-cest",
        ),
        pytest.param(
            "2026-11-04T09:00:00",
            "2026-11-04T10:00:00",
            datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
            ONE_HOUR,
            id="naive-local",
        ),
        pytest.param(
            "2026-11-04T09:00:00+01:00",
            None,
            datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
            ONE_HOUR,
            id="missing-end-lasts-one-hour",
        ),
        pytest.param(
            "2026-11-04T09:00:00+01:00",
            "2026-11-04T08:00:00+01:00",
            datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
            ONE_HOUR,
            id="end-before-start-lasts-one-hour",
        ),
        pytest.param(
            "2026-11-04T09:00:00+01:00",
            "2026-11-04T09:00:00+01:00",
            datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
            ONE_HOUR,
            id="end-equals-start-lasts-one-hour",
        ),
        pytest.param(
            "2026-11-04T09:00:00+01:00",
            "private-garbage",
            datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
            ONE_HOUR,
            id="invalid-end-lasts-one-hour",
        ),
        pytest.param(
            "2026-11-04T09:00:00+01:00",
            "2026-11-04",
            datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
            datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
            ONE_HOUR,
            id="date-only-end-lasts-one-hour",
        ),
    ],
)
def test_parse_event_timed(
    start: str,
    end: str | None,
    expected_start: datetime,
    expected_end: datetime,
    offset: timedelta,
) -> None:
    """Timed events are aware datetimes in the school timezone; a bad end means one hour."""
    data = event_json(start=start)
    if end is not None:
        data["end"] = end
    event = parse_event(data, tz=TZ)
    assert event.all_day is False
    assert isinstance(event.start, datetime)
    assert isinstance(event.end, datetime)
    assert event.start.tzinfo is TZ
    assert event.end.tzinfo is TZ
    assert event.start == expected_start
    assert event.end == expected_end
    assert event.start.utcoffset() == offset
    assert event.end.utcoffset() == offset


def test_parse_event_default_duration_spans_the_dst_switch() -> None:
    """One hour after 02:30 CEST on 25 October 2026 is 02:30 CET: the hour is counted in instants."""
    event = parse_event(event_json(start="2026-10-25T02:30:00+02:00"), tz=TZ)
    assert isinstance(event.start, datetime)
    assert isinstance(event.end, datetime)
    assert event.start.utcoffset() == TWO_HOURS
    assert event.end.utcoffset() == ONE_HOUR
    assert event.end.astimezone(UTC) - event.start.astimezone(UTC) == ONE_HOUR


def test_parse_event_fields() -> None:
    """Title and location are collapsed, the description is plain text, groups are unique."""
    event = parse_event(
        {
            "id": 55,
            "title": "  Ouder\navond ",
            "description": "<p>Neem&nbsp;mee:</p><ul><li>pen</li><li>papier</li></ul>",
            "location": "  Gymzaal \n  A ",
            "start": "2026-11-04T19:00:00+01:00",
            "end": "2026-11-04T20:30:00+01:00",
            "allDay": False,
            "communities": [
                {"id": 1, "name": " Groep  3 "},
                {"id": 2, "name": "Groep 3"},
                {"id": 3, "name": "Hele school"},
                {"id": 4, "name": ""},
                {"id": 5},
                None,
                "private-string",
            ],
        },
        tz=TZ,
    )
    assert event == SchoolEvent(
        id=55,
        title="Ouder avond",
        description="Neem mee:\n- pen\n- papier",
        start=datetime(2026, 11, 4, 19, 0, tzinfo=TZ),
        end=datetime(2026, 11, 4, 20, 30, tzinfo=TZ),
        all_day=False,
        location="Gymzaal A",
        groups=("Groep 3", "Hele school"),
    )


def test_parse_event_minimal() -> None:
    """Only id and start are required."""
    event = parse_event({"id": 1, "start": "2026-11-04T09:00:00+01:00"}, tz=TZ)
    assert event == SchoolEvent(
        id=1,
        title="",
        description="",
        start=datetime(2026, 11, 4, 9, 0, tzinfo=TZ),
        end=datetime(2026, 11, 4, 10, 0, tzinfo=TZ),
        all_day=False,
        location="",
        groups=(),
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param({"title": None}, {"title": ""}, id="null-title"),
        pytest.param({"description": None}, {"description": ""}, id="null-description"),
        pytest.param({"description": 7}, {"description": ""}, id="numeric-description"),
        pytest.param(
            {"description": "Regel een\n\n\n\nRegel   twee"},
            {"description": "Regel een\n\nRegel twee"},
            id="plain-description",
        ),
        pytest.param({"location": None}, {"location": ""}, id="null-location"),
        pytest.param({"location": ["private-list"]}, {"location": ""}, id="list-location"),
        pytest.param({"communities": "private-string"}, {"groups": ()}, id="string-communities"),
        pytest.param({"allDay": None}, {"all_day": False}, id="null-allDay"),
        pytest.param({"allDay": 0}, {"all_day": False}, id="zero-allDay"),
        pytest.param({"allDay": True}, {"all_day": True}, id="true-allDay"),
    ],
)
def test_parse_event_tolerates_optional_fields(
    overrides: dict[str, Any], expected: dict[str, Any]
) -> None:
    """Optional fields with an unexpected type fall back to their empty default."""
    event = parse_event(event_json(**overrides), tz=TZ)
    for name, value in expected.items():
        assert getattr(event, name) == value


def test_parse_event_uses_the_given_timezone() -> None:
    """``tz`` decides the assumed zone of naive values and the zone of a timed result.

    All-day dates are read as written: ``tz`` never moves them to another day.
    """
    naive = parse_event(event_json(start="2026-11-04T09:00:00"), tz=UTC)
    assert naive.start == datetime(2026, 11, 4, 9, 0, tzinfo=UTC)
    assert isinstance(naive.start, datetime)
    assert naive.start.tzinfo is UTC
    aware = parse_event(event_json(start="2026-11-04T10:00:00+01:00"), tz=UTC)
    assert aware.start == datetime(2026, 11, 4, 9, 0, tzinfo=UTC)
    assert isinstance(aware.start, datetime)
    assert aware.start.tzinfo is UTC
    all_day = parse_event(event_json(start="2026-11-04T00:00:00+01:00", allDay=True), tz=UTC)
    assert all_day.start == date(2026, 11, 4)  # converted to UTC it would be 3 November
    assert all_day.end == date(2026, 11, 5)
    late = parse_event(event_json(start="2026-11-04T23:30:00+01:00", allDay=True), tz=UTC)
    assert late.start == date(2026, 11, 4)
    assert late.end == date(2026, 11, 5)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"start": "2026-11-04T09:00:00+01:00"}, id="missing-id"),
        pytest.param({"id": None, "start": "2026-11-04T09:00:00+01:00"}, id="null-id"),
        pytest.param({"id": "private-id", "start": "2026-11-04T09:00:00+01:00"}, id="string-id"),
        pytest.param({"id": True, "start": "2026-11-04T09:00:00+01:00"}, id="bool-id"),
        pytest.param({"id": 1}, id="missing-start"),
        pytest.param({"id": 1, "start": None}, id="null-start"),
        pytest.param({"id": 1, "start": "private-garbage"}, id="garbage-start"),
        pytest.param({"id": 1, "start": "2026-11-04"}, id="date-only-start"),
        pytest.param(None, id="null"),
        pytest.param([], id="list"),
        pytest.param("private-string", id="string"),
    ],
)
def test_parse_event_rejects_unusable_items(data: Any) -> None:
    """Without an int id and a parsable start the event is a ValueError without content."""
    with pytest.raises(ValueError, match="event") as exc_info:
        parse_event(data, tz=TZ)
    assert_sanitised(exc_info.value)


# --- parse_events ---------------------------------------------------------------------------

EVENT_ITEMS: list[Any] = [
    {"id": 1, "start": "2026-11-04T09:00:00+01:00"},
    {
        "id": 2,
        "start": "2026-11-04T00:00:00+01:00",
        "allDay": True,
        "end": "2026-11-05T00:00:00+01:00",
    },
    {"id": 3, "start": "2026-11-03T23:30:00+01:00"},
    {"id": 5, "start": "2026-11-04T00:00:00+01:00", "allDay": True},
    {"id": 4, "start": "2026-11-04T00:00:00+01:00", "allDay": True},
    {"id": 6, "start": "2026-11-04T00:00:00+01:00"},
    {"id": 7, "start": "2026-11-03T23:00:00Z", "allDay": True},  # the date as written: 3 November
]
EVENT_ORDER = [7, 3, 2, 4, 5, 6, 1]


def test_parse_events_sorted_by_start_then_id() -> None:
    """All-day events sort at local midnight of their date, before that day's timed events.

    Ties are broken by id.
    """
    assert [event.id for event in parse_events(EVENT_ITEMS, tz=TZ)] == EVENT_ORDER


def test_parse_events_accepts_values_wrapper() -> None:
    """A ``{"values": [...]}`` object is parsed like a bare list."""
    events = parse_events({"values": EVENT_ITEMS, "totalCount": len(EVENT_ITEMS)}, tz=TZ)
    assert [event.id for event in events] == EVENT_ORDER


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(None, id="null"),
        pytest.param("private-string", id="string"),
        pytest.param(5, id="number"),
        pytest.param({}, id="no-values"),
        pytest.param({"values": None}, id="null-values"),
        pytest.param({"values": "private-string"}, id="string-values"),
        pytest.param({"values": {"id": 1}}, id="values-object"),
        pytest.param([], id="empty-list"),
        pytest.param({"values": []}, id="empty-values"),
    ],
)
def test_parse_events_without_items_is_empty(data: Any) -> None:
    """Anything but a list (bare or under values) yields no events."""
    assert parse_events(data, tz=TZ) == []


def test_parse_events_skips_invalid_entries(caplog: pytest.LogCaptureFixture) -> None:
    """Unusable entries are skipped with a debug line that names the index, not the content."""
    caplog.set_level(logging.DEBUG)
    events = parse_events(
        [
            {"id": 1, "start": "2026-11-04T09:00:00+01:00"},
            None,
            "private-string",
            {"id": "private-id", "start": "2026-11-04T09:00:00+01:00"},
            {"id": 2},
            {"id": 3, "start": "private-garbage"},
            {"id": 4, "start": "2026-11-04T08:00:00+01:00", "title": "private-title"},
        ],
        tz=TZ,
    )
    assert [event.id for event in events] == [4, 1]
    messages = [
        record.getMessage() for record in caplog.records if record.name == parse_events.__module__
    ]
    assert messages == [
        "events: skipping item 1 (event is not an object)",
        "events: skipping item 2 (event is not an object)",
        "events: skipping item 3 (event without a valid id)",
        "events: skipping item 4 (event without a valid start)",
        "events: skipping item 5 (event without a valid start)",
    ]
    assert "private-" not in "\n".join(messages)


def test_parse_events_tolerates_out_of_range_timestamps(caplog: pytest.LogCaptureFixture) -> None:
    """An end at the datetime edge means a one-hour event; such a start skips only that event."""
    caplog.set_level(logging.DEBUG)
    events = parse_events(
        [
            {"id": 1, "start": "2026-11-04T09:00:00+01:00", "end": "9999-12-31T23:59:59Z"},
            {"id": 2, "start": "9999-12-31T23:59:59Z"},
            {"id": 3, "start": "0001-01-01T00:00:00+01:00", "allDay": True},
            {
                "id": 4,
                "start": "2026-11-04T00:00:00+01:00",
                "end": "9999-12-31T23:59:59Z",
                "allDay": True,
            },
        ],
        tz=TZ,
    )
    assert [(event.id, event.start, event.end) for event in events] == [
        (4, date(2026, 11, 4), date(2026, 11, 5)),
        (1, datetime(2026, 11, 4, 9, 0, tzinfo=TZ), datetime(2026, 11, 4, 10, 0, tzinfo=TZ)),
    ]
    messages = [
        record.getMessage() for record in caplog.records if record.name == models_module.__name__
    ]
    assert messages == [
        "events: skipping item 1 (event without a valid start)",
        "events: skipping item 2 (event without a valid start)",
    ]


@pytest.mark.parametrize(
    ("parsed", "parse", "parse_page", "message"),
    [
        pytest.param(
            datetime(1, 1, 1, 0, 0, tzinfo=CET),
            lambda: parse_post(post_json()),
            lambda: parse_posts_page({"values": [post_json()]}),
            "post without a valid created timestamp",
            id="post-created-to-utc",
        ),
        pytest.param(
            datetime(1, 1, 1, 0, 0, tzinfo=CET),
            lambda: parse_event(event_json(), tz=UTC),
            lambda: parse_events([event_json()], tz=UTC),
            "event without a valid start",
            id="event-start-to-tz",
        ),
        pytest.param(
            datetime(9999, 12, 31, 12, 0, tzinfo=UTC),
            lambda: parse_event(event_json(allDay=True), tz=UTC),
            lambda: parse_events([event_json(allDay=True)], tz=UTC),
            "event with a start or end outside the supported range",
            id="all-day-end-plus-one-day",
        ),
        pytest.param(
            datetime(9999, 12, 31, 23, 30, tzinfo=UTC),
            lambda: parse_event(event_json(), tz=UTC),
            lambda: parse_events([event_json()], tz=UTC),
            "event with a start or end outside the supported range",
            id="timed-end-plus-one-hour",
        ),
    ],
)
def test_overflowing_datetime_arithmetic_is_a_value_error(
    monkeypatch: pytest.MonkeyPatch, parsed: datetime, parse: Any, parse_page: Any, message: str
) -> None:
    """Even a datetime at the range edge (bypassing the year window) ends as a ValueError.

    ``parse_datetime`` is replaced so that the conversions and the one-day/one-hour arithmetic in
    ``parse_post``/``parse_event`` really overflow; the page parser then skips the item.
    """
    monkeypatch.setattr(models_module, "parse_datetime", lambda value, *, assume_tz: parsed)
    with pytest.raises(ValueError, match=message) as exc_info:
        parse()
    assert not isinstance(exc_info.value, OverflowError)
    assert exc_info.value.__cause__ is None
    assert parse_page() == []


# --- unpaired surrogates ---------------------------------------------------------------------

CUT = "a \ud83d b \udc00 c \udfff d \U0001f600"
"""Text with unpaired surrogates (an emoji cut in half by the server) and one whole emoji."""
CLEANED = "a \ufffd b \ufffd c \ufffd d \U0001f600"


def from_api(data: Any) -> Any:
    """Send ``data`` through JSON as the API does: non-ASCII as ``\\u`` escapes, pairs included.

    ``json.dumps`` writes the lone surrogates as ``\\ud83d`` escapes and the whole emoji as an
    escaped pair; decode_json turns them back into lone surrogates and one character.
    """
    body = json.dumps(data).encode("ascii")
    return decode_json(body, what="test", status=200, max_bytes=len(body))


def assert_utf8(*texts: str) -> None:
    """Every text can be encoded as UTF-8, as Home Assistant's JSON serialisation requires."""
    for text in texts:
        text.encode("utf-8")


def test_unpaired_surrogates_in_a_post_are_replaced() -> None:
    """Every text field of a post replaces lone surrogates by U+FFFD and keeps whole emoji."""
    page = from_api(
        {
            "values": [
                post_json(
                    title=CUT,
                    body=f"<p>{CUT}</p>",
                    author={"displayName": CUT},
                    communities=[{"name": CUT}],
                    media=[{"fileName": CUT}],
                )
            ]
        }
    )
    assert "\ud83d" in page["values"][0]["title"]  # decode_json lets them through

    (post,) = parse_posts_page(page)

    assert (post.title, post.text, post.author) == (CLEANED, CLEANED, CLEANED)
    assert post.groups == (CLEANED,)
    assert post.attachments == (CLEANED,)
    assert_utf8(post.title, post.text, post.author, *post.groups, *post.attachments)


def test_unpaired_surrogates_in_an_event_are_replaced() -> None:
    """Title, description, location and groups of an event are UTF-8 safe."""
    data = from_api(
        [
            event_json(
                title=CUT, description=f"<p>{CUT}</p>", location=CUT, communities=[{"name": CUT}]
            )
        ]
    )

    (event,) = parse_events(data, tz=TZ)

    assert (event.title, event.description, event.location) == (CLEANED, CLEANED, CLEANED)
    assert event.groups == (CLEANED,)
    assert_utf8(event.title, event.description, event.location, *event.groups)


def test_unpaired_surrogates_in_an_account_are_replaced() -> None:
    """The display name (the entry title) and the school name (the device name) are UTF-8 safe."""
    data = from_api(
        {
            "userProfileId": 1,
            "displayName": CUT,
            "roles": [{"id": 2, "type": 1, "school": {"id": 3, "displayName": CUT}}],
        }
    )

    account = parse_account(data)

    assert account.display_name == CLEANED
    assert account.schools[0].name == CLEANED
    assert_utf8(account.display_name, account.schools[0].name)


# --- dataclasses ----------------------------------------------------------------------------


def test_models_are_frozen() -> None:
    """The HA layer can rely on the models never changing under its feet."""
    school = School(id=1, name="x", role_id=2)
    with pytest.raises(FrozenInstanceError):
        school.name = "y"  # type: ignore[misc]
    account = Account(user_profile_id=1, display_name="x", schools=(school,))
    with pytest.raises(FrozenInstanceError):
        account.schools = ()  # type: ignore[misc]
    post = parse_post(post_json())
    with pytest.raises(FrozenInstanceError):
        post.title = "y"  # type: ignore[misc]
    event = parse_event(event_json(), tz=TZ)
    with pytest.raises(FrozenInstanceError):
        event.title = "y"  # type: ignore[misc]


# --- media (0.3.0) --------------------------------------------------------------------------

SIGNED = "https://cdn.example.test/private-signed/{}?sv=2026&se=2026-11-04T11%3A00%3A00Z&sig=private%2Bsig"


def test_parse_post_media_keeps_the_api_index() -> None:
    """Photos and other files in API order; nameless or non-object items are skipped.

    Every item keeps its place in ``media[]`` (the index of the HTTP view), so the
    skipped items do not shift the ones after them.  An item without a usable
    address stays, with ``url == ""``.
    """
    post = parse_post(
        post_json(
            media=[
                {"id": 1, "fileName": "IMG_2031.JPEG", "fullPath": SIGNED.format("a.jpeg")},
                {"id": 2, "fileName": "brief.pdf", "fullPath": SIGNED.format("brief.pdf")},
                {"id": 3, "fullPath": SIGNED.format("zonder-naam.jpg")},
                "private-not-an-object",
                {"id": 5, "fileName": "scan", "fullPath": SIGNED.format("scan.PNG")},
                {"id": 6, "fileName": "foto.webp"},
                {"id": 7, "fileName": "notulen", "fullPath": SIGNED.format("notulen.docx")},
                {"id": 8, "fileName": "klas.GIF", "fullPath": "http://cdn.example.test/klas.gif"},
                {"id": 9, "fileName": 42, "fullPath": SIGNED.format("getal.jpg")},
            ]
        )
    )
    assert [(item.index, item.name, item.kind, bool(item.url)) for item in post.media] == [
        (0, "IMG_2031.JPEG", MEDIA_KIND_IMAGE, True),
        (1, "brief.pdf", MEDIA_KIND_OTHER, True),
        (4, "scan", MEDIA_KIND_IMAGE, True),
        (5, "foto.webp", MEDIA_KIND_IMAGE, False),
        (6, "notulen", MEDIA_KIND_OTHER, True),
        (7, "klas.GIF", MEDIA_KIND_IMAGE, False),
    ]
    assert post.media[0].url == SIGNED.format("a.jpeg")
    # The attachment names are unchanged: every file name, photos included.
    assert post.attachments == (
        "IMG_2031.JPEG",
        "brief.pdf",
        "scan",
        "foto.webp",
        "notulen",
        "klas.GIF",
    )


@pytest.mark.parametrize(
    ("name", "full_path", "kind"),
    [
        ("foto.jpg", None, MEDIA_KIND_IMAGE),
        ("FOTO.JPG", None, MEDIA_KIND_IMAGE),
        ("foto.Jpeg", None, MEDIA_KIND_IMAGE),
        ("plaatje.png", None, MEDIA_KIND_IMAGE),
        ("animatie.gif", None, MEDIA_KIND_IMAGE),
        ("modern.WebP", None, MEDIA_KIND_IMAGE),
        ("map/foto.jpg", None, MEDIA_KIND_IMAGE),
        ("brief.pdf", "https://cdn.example.test/x/foto.jpg", MEDIA_KIND_OTHER),
        ("foto.heic", "https://cdn.example.test/x/foto.jpg", MEDIA_KIND_OTHER),
        ("foto.jpg.pdf", None, MEDIA_KIND_OTHER),
        ("scan", "https://cdn.example.test/x/scan.jpg?sig=1", MEDIA_KIND_IMAGE),
        ("scan", "https://cdn.example.test/x/SCAN.JPG", MEDIA_KIND_IMAGE),
        ("scan", "https://cdn.example.test/x/scan%2Ewebp", MEDIA_KIND_IMAGE),
        ("scan", "https://cdn.example.test/x/scan", MEDIA_KIND_OTHER),
        ("scan", "https://cdn.example.test/foto.jpg/download", MEDIA_KIND_OTHER),
        ("scan", "https://[kapot/x.jpg", MEDIA_KIND_OTHER),
        ("scan", None, MEDIA_KIND_OTHER),
        ("scan", 42, MEDIA_KIND_OTHER),
        ("schoolreis.2026", "https://cdn.example.test/x/abc.webp", MEDIA_KIND_IMAGE),
        ("foto.", "https://cdn.example.test/x/abc.png", MEDIA_KIND_IMAGE),
        (".jpg", None, MEDIA_KIND_OTHER),
        ("foto.toolongext", "https://cdn.example.test/x/abc.gif", MEDIA_KIND_IMAGE),
    ],
)
def test_media_kind(name: str, full_path: Any, kind: str) -> None:
    """A photo by the extension of its name; only without a usable one by its address."""
    assert media_kind(name, full_path) == kind


@pytest.mark.parametrize(
    "full_path",
    [
        "http://cdn.example.test/private-a.jpg",
        "https://127.0.0.1/private-a.jpg",
        "https://[::1]/private-a.jpg",
        "https://nas.local/private-a.jpg",
        "https://intranet/private-a.jpg",
        "https://cdn.example.test:8443/private-a.jpg",
        "https://private-user:private-pw@cdn.example.test/a.jpg",
        "  ",
        "",
        None,
        42,
        ["https://cdn.example.test/private-a.jpg"],
    ],
)
def test_parse_post_media_without_a_usable_address(full_path: Any) -> None:
    """A photo whose address breaks the media rules (or is missing) keeps its place, without url."""
    post = parse_post(post_json(media=[{"fileName": "foto.jpg", "fullPath": full_path}]))
    assert post.media == (Media(0, "foto.jpg", "", MEDIA_KIND_IMAGE),)
    assert "private-" not in repr(post)


def test_media_address_stays_out_of_repr() -> None:
    """repr() and str() of a post, its media tuple and an item never show the address."""
    post = parse_post(post_json(media=[{"fileName": "foto.jpg", "fullPath": SIGNED.format("f")}]))
    assert post.media[0].url == SIGNED.format("f")
    for text in (repr(post), str(post), repr(post.media), str(post.media[0])):
        assert "private-" not in text
        assert "cdn.example.test" not in text
        assert "foto.jpg" in text


def test_media_is_frozen_and_survives_unusable_lists() -> None:
    """Media items are immutable; a ``media`` value that is not a list gives no items."""
    item = Media(0, "foto.jpg", SIGNED.format("f"), MEDIA_KIND_IMAGE)
    with pytest.raises(FrozenInstanceError):
        item.url = ""  # type: ignore[misc]
    for value in ({"fileName": "foto.jpg"}, "private-text", 3, None):
        post = parse_post(post_json(media=value))
        assert post.media == ()
        assert post.attachments == ()


def test_media_names_are_cleaned_like_attachment_names() -> None:
    """Whitespace collapses and half an emoji becomes U+FFFD, as in ``bijlagen``."""
    post = parse_post(post_json(media=[{"fileName": "  foto \ud83d .jpg ", "fullPath": None}]))
    assert post.media[0].name == "foto \ufffd .jpg"
    assert post.attachments == ("foto \ufffd .jpg",)
    assert post.media[0].kind == MEDIA_KIND_IMAGE


@pytest.mark.parametrize(
    "full_path",
    [
        "https://cdn.example.test:abc/private-a.jpg",
        "https://cdn.example.test:99999/private-a.jpg",
        "https://cdn.example.test:443:443/private-a.jpg",
        "https://[::1]@/private-a.jpg",
        "https://[::1/private-a.jpg",
        "https://cdn.example.test\\@private/a.jpg",
    ],
)
def test_a_malformed_address_never_drops_the_post(full_path: str) -> None:
    """yarl fails late on a malformed port or host; the post stays, only without the address.

    Before, such an attachment made ``parse_post`` raise (the whole post was skipped) or
    raised an IndexError that failed the whole feed page.
    """
    page = parse_posts_page(
        {
            "values": [
                post_json(id=2, media=[{"fileName": "foto.jpg", "fullPath": full_path}]),
                post_json(id=1, created="2026-11-03T10:00:00Z"),
            ]
        }
    )
    assert [post.id for post in page] == [2, 1]
    assert page[0].media == (Media(0, "foto.jpg", "", MEDIA_KIND_IMAGE),)
    assert page[0].attachments == ("foto.jpg",)
