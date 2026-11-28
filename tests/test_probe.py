"""Tests for ``scripts/probe.py``.

The probe is a stand-alone script: it must run on Python 3.12 with nothing but
``aiohttp`` installed, never import Home Assistant and never print anything
secret.  Its ``--check`` mode runs in a subprocess here; the rest is checked
by inspecting the source.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
import importlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import aiohttp
from multidict import CIMultiDict
import pytest

from custom_components.socialschools import (
    errors as errors_module,
    media as media_module,
    models as models_module,
)
from custom_components.socialschools.const import USER_AGENT
from custom_components.socialschools.errors import ApiError

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE = Path("scripts") / "probe.py"
PYTHON_312 = Path("/usr/bin/python3.12")
SUBPROCESS_TIMEOUT = 120

# Identifiers that may hold a secret in the probe: exact names, or names that start
# or end with a secret-like word (``refresh_token``, ``code_verifier``, ...).
FORBIDDEN_IDENTIFIER = re.compile(
    r"^(?:password|token|code|username|authorization|manager|session|exchanged|refreshed)$"
    r"|^(?:password|token|code|secret|cookie|verifier)_"
    r"|_(?:password|token|code|secret|cookie|verifier)$"
)
# The same words anywhere in code (not inside string literals), ``_`` not being a boundary.
FORBIDDEN_WORD = re.compile(r"(?<![a-z0-9])(?:password|token|code)(?![a-z0-9])", re.IGNORECASE)
STRING_LITERAL = re.compile(r"""[rRfFbB]{0,2}(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')""")

# Runs ``probe.py --check`` with every ``homeassistant`` import forbidden and reports
# which integration-related modules ended up in sys.modules.
IMPORT_GUARD = """\
import importlib.abc
import json
import runpy
import sys


class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "homeassistant" or name.startswith("homeassistant."):
            raise ImportError(f"forbidden import: {name}")
        return None


sys.meta_path.insert(0, Guard())
script = sys.argv[1]
sys.argv = [script, "--check"]
try:
    runpy.run_path(script, run_name="__main__")
except SystemExit as err:
    status = err.code
else:
    status = 0
prefixes = ("ss_probe", "custom_components", "homeassistant")
print(json.dumps(sorted(name for name in sys.modules if name.startswith(prefixes))))
sys.exit(status)
"""


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    """Run a command from the repository root without a terminal on stdin."""
    return subprocess.run(  # noqa: S603 - fixed interpreter paths and file names from this test
        list(args),
        cwd=REPO_ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT,
        check=False,
    )


def _source() -> str:
    """Return the probe's source text."""
    return (REPO_ROOT / PROBE).read_text(encoding="utf-8")


def _print_calls(tree: ast.AST) -> list[ast.Call]:
    """Return every ``print(...)`` call in the tree."""
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "print"
    ]


def test_check_mode_prints_ok() -> None:
    """``python -I scripts/probe.py --check`` loads the pure modules, prints ``ok`` and exits 0."""
    result = _run(sys.executable, "-I", str(PROBE), "--check")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "ok\n"
    assert result.stderr == ""


def test_check_mode_runs_with_home_assistant_imports_forbidden() -> None:
    """The ``--check`` run succeeds under a finder that raises on any ``homeassistant`` import.

    It must load the modules under the stand-in package, not the real integration package.
    """
    result = _run(sys.executable, "-I", "-c", IMPORT_GUARD, str(PROBE))
    assert result.returncode == 0, result.stderr
    output, loaded_line = result.stdout.splitlines()
    assert output == "ok"
    loaded = json.loads(loaded_line)
    assert {"ss_probe.login", "ss_probe.tokens", "ss_probe.client", "ss_probe.models"} <= set(
        loaded
    )
    assert not [name for name in loaded if not name.startswith("ss_probe")]


def test_compiles_with_python_312(tmp_path: Path) -> None:
    """The probe is valid Python 3.12, the version of the documented container image."""
    interpreter = str(PYTHON_312) if PYTHON_312.exists() else shutil.which("python3.12")
    if interpreter is None:
        pytest.skip("python3.12 is not installed")
    result = _run(
        interpreter,
        "-I",
        "-c",
        "import py_compile, sys; py_compile.compile(sys.argv[1], cfile=sys.argv[2], doraise=True)",
        str(PROBE),
        str(tmp_path / "probe.pyc"),
    )
    assert result.returncode == 0, result.stderr


def test_source_never_imports_home_assistant() -> None:
    """No static import, no dynamic import and not even the word ``homeassistant`` in the source."""
    source = _source()
    tree = ast.parse(source, filename=str(PROBE))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "the probe must not use relative imports"
            imported.append(node.module or "")
    assert imported
    assert not [name for name in imported if name.partition(".")[0] == "homeassistant"]
    assert "homeassistant" not in source.lower()
    assert 'PACKAGE_NAME = "ss_probe"' in source
    assert "types.ModuleType(PACKAGE_NAME)" in source


def test_prints_reference_no_secret_variables() -> None:
    """No ``print`` call references a variable or attribute that may hold a secret."""
    source = _source()
    offenders: list[str] = []
    for call in _print_calls(ast.parse(source, filename=str(PROBE))):
        for inner in ast.walk(call):
            if isinstance(inner, ast.Name):
                name = inner.id
            elif isinstance(inner, ast.Attribute):
                name = inner.attr
            else:
                continue
            if FORBIDDEN_IDENTIFIER.search(name):
                offenders.append(f"line {call.lineno}: {name}")
    assert not offenders, offenders
    # Sanity check on the raw text: no secret-like word in the code of a print line
    # (string literals, which carry the Dutch labels, are blanked first).
    for lineno, line in enumerate(source.splitlines(), 1):
        if "print(" not in line:
            continue
        code_only = STRING_LITERAL.sub('""', line)
        assert not FORBIDDEN_WORD.search(code_only), f"line {lineno}: {line.strip()}"


def test_credentials_come_only_from_prompts() -> None:
    """E-mail and password are prompted for; no command line option or environment variable."""
    source = _source()
    tree = ast.parse(source, filename=str(PROBE))
    options = [
        arg.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        for arg in node.args
        if isinstance(arg, ast.Constant)
    ]
    assert options == ["--check", "--agenda-vorm", "--kinderen-vorm", "--media-vorm"]
    assert 'input("E-mailadres: ")' in source
    assert 'getpass.getpass("Wachtwoord: ")' in source
    assert "del password" in source
    environment_access = [
        node.attr if isinstance(node, ast.Attribute) else node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute | ast.Name)
        and (node.attr if isinstance(node, ast.Attribute) else node.id) in {"environ", "getenv"}
    ]
    assert not environment_access


def _probe_module() -> Any:
    """Import scripts/probe.py as a module (its helpers need no network)."""
    spec = importlib.util.spec_from_file_location("probe_under_test", PROBE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_agenda_shape_prints_only_all_day_and_raw_times(capsys: pytest.CaptureFixture[str]) -> None:
    """``--agenda-vorm`` shows allDay, raw start/end and their zone; never titles or text."""
    probe = _probe_module()
    probe.describe_agenda(
        [
            {
                "title": "private-titel",
                "description": "private-tekst",
                "location": "private-plek",
                "allDay": True,
                "start": "2026-11-26T00:00:00Z",
                "end": "2026-11-27T00:00:00Z",
            },
            {"allDay": False, "start": "2026-11-30T19:00:00", "end": "2026-11-30T20:30:00+01:00"},
            {"allDay": "ja", "start": "private-geen-datum", "end": None},
        ]
    )
    out = capsys.readouterr().out
    assert "private-" not in out
    assert "start=2026-11-26T00:00:00Z (tijdzone: Z)" in out
    assert "start=2026-11-30T19:00:00 (tijdzone: geen)" in out
    assert "end=2026-11-30T20:30:00+01:00 (tijdzone: +01:00)" in out
    assert "allDay=<str>  start=<str> (tijdzone: onbekend)" in out


def test_children_shape_prints_field_names_and_overlap_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--kinderen-vorm`` shows field names and yes/no answers; never names or ids."""
    probe = _probe_module()
    account = {
        "displayName": "private-ouder",
        "roles": [
            {
                "id": 11,
                "type": 1,
                "school": {"id": 7, "name": "private-school"},
                "connections": [
                    {
                        "id": 5,
                        "displayName": "private-kind",
                        "communities": [{"id": 900, "name": "private-6A"}],
                    }
                ],
            },
            {"id": 12, "type": 2, "school": {"id": 8}},
        ],
    }
    posts = [{"communities": [{"id": 900, "groupId": 3, "name": "private-6A"}]}]
    probe.describe_children(account, posts, 1)
    out = capsys.readouterr().out
    assert "private-" not in out
    assert "900" not in out
    assert (
        "Velden van roles[0].connections[0]: communities (list), displayName (str), id (int)" in out
    )
    assert "Community-id's in connections: ja" in out
    assert "Overlap van die id's met communities[].id: ja" in out
    assert "Overlap van die id's met communities[].groupId: nee" in out


def _account_with(connections: list[Any]) -> dict[str, Any]:
    """Return a ``useraccounts/current`` body with one parent role holding ``connections``."""
    return {
        "displayName": "private-ouder",
        "roles": [
            {
                "id": 11,
                "type": 1,
                "school": {"id": 7, "name": "private-school"},
                "connections": connections,
            }
        ],
    }


def _children_output(
    probe: Any, capsys: pytest.CaptureFixture[str], connections: list[Any], posts: list[Any]
) -> str:
    """Run ``describe_children`` and return what it printed; no value may have leaked."""
    probe.describe_children(_account_with(connections), posts, 1)
    out = capsys.readouterr().out
    assert "private-" not in out
    for number in ("987001", "987002", "555001", "555002", "424242"):
        assert number not in out
    return out


CHILD = {
    "id": 424242,
    "displayName": "private-kind",
    "firstName": "private-voornaam",
    "code": "private-code",
    "yearClass": "private-6A",
}
FEED = [
    {"communities": [{"id": 555001, "groupId": 987001, "name": "private-6A"}]},
    {"communities": [{"id": 555002, "groupId": 987002, "name": "private-Schoolnieuws"}]},
]


def test_children_groups_linked_by_group_id(capsys: pytest.CaptureFixture[str]) -> None:
    """Group objects: their field names and types, and which field links to the feed."""
    probe = _probe_module()
    group = {"groupId": 987001, "id": "private-guid", "name": "private-6A"}
    out = _children_output(probe, capsys, [{**CHILD, "groups": [group]}], FEED)
    lines = out.splitlines()
    assert "Groepen per connection: 1" in lines
    assert (
        "Vorm van roles[0].connections[0].groups[0]: object; "
        "velden: groupId (int), id (str), name (str)"
    ) in lines
    assert (
        "groupId uit de feed in de groepen van een kind: ja, bij 1 van 2 berichten "
        "(via groups[].groupId)"
    ) in lines
    assert "id uit de feed in de groepen van een kind: nee" in lines
    assert (
        "Groepsnaam van een kind gelijk aan een communitynaam in de feed: "
        "ja, bij 1 van 2 berichten (via groups[].name)"
    ) in lines
    assert "yearClass exact gelijk aan een communitynaam in de feed: ja, bij 1 van 2 berichten" in (
        lines
    )
    assert (
        "yearClass gelijk zonder verschil in hoofdletters en spaties: ja, bij 1 van 2 berichten"
    ) in lines


def test_children_groups_as_bare_ids(capsys: pytest.CaptureFixture[str]) -> None:
    """A group list of bare numbers: the type is shown and the link goes through ``groups[]``."""
    probe = _probe_module()
    connections = [{**CHILD, "groups": [987001, 987002]}, {**CHILD, "groups": []}]
    out = _children_output(probe, capsys, connections, FEED)
    lines = out.splitlines()
    assert "Groepen per connection: 2, 0" in lines
    assert "Vorm van roles[0].connections[0].groups[0]: int" in lines
    assert (
        "groupId uit de feed in de groepen van een kind: ja, bij 2 van 2 berichten (via groups[])"
    ) in lines
    assert "id uit de feed in de groepen van een kind: nee" in lines
    assert "Groepsnaam van een kind gelijk aan een communitynaam in de feed: nee" in lines


def test_children_without_groups_compare_year_class_loosely(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without groups nothing links by group; yearClass differs only in case and spacing."""
    probe = _probe_module()
    child = {**CHILD, "yearClass": " private-6a ", "groups": []}
    sibling = {"id": 424242, "displayName": "private-broer", "groups": None}
    out = _children_output(probe, capsys, [child, sibling], FEED)
    lines = out.splitlines()
    assert "Groepen per connection: 0, 0" in lines
    assert "Vorm van connections[].groups[0]: geen groepen (lijst leeg of ontbreekt)" in lines
    assert "groupId uit de feed in de groepen van een kind: nee" in lines
    assert "yearClass exact gelijk aan een communitynaam in de feed: nee" in lines
    assert (
        "yearClass gelijk zonder verschil in hoofdletters en spaties: ja, bij 1 van 2 berichten"
    ) in lines


def test_children_with_a_feed_without_group_ids(capsys: pytest.CaptureFixture[str]) -> None:
    """Communities without ``groupId`` cannot answer the question: the probe says so."""
    probe = _probe_module()
    group = {"groupId": 987001, "name": "private-6A"}
    feed = [{"communities": [{"id": 555001, "name": "private-Iets"}]}]
    child = {key: value for key, value in CHILD.items() if key != "yearClass"}
    out = _children_output(probe, capsys, [{**child, "groups": [group]}], feed)
    lines = out.splitlines()
    assert (
        "groupId uit de feed in de groepen van een kind: onbekend "
        "(geen communities[].groupId in de feed)"
    ) in lines
    assert "id uit de feed in de groepen van een kind: nee" in lines
    assert "yearClass gelijk aan een communitynaam in de feed: onbekend (geen yearClass)" in lines


def test_children_with_an_empty_feed(capsys: pytest.CaptureFixture[str]) -> None:
    """Without posts there is nothing to compare; the probe still shows the shape of the groups."""
    probe = _probe_module()
    group = {"groupId": 987001, "name": "private-6A"}
    out = _children_output(probe, capsys, [{**CHILD, "groups": [group]}], [])
    lines = out.splitlines()
    assert (
        "Vorm van roles[0].connections[0].groups[0]: object; velden: groupId (int), name (str)"
        in (lines)
    )
    assert "Communitynamen in de feed: geen, dus niets te vergelijken" in lines


# --- --media-vorm ---------------------------------------------------------------------------

MEDIA_NOW = datetime(2026, 11, 4, 10, 0, tzinfo=UTC)
SIGNED_PHOTO = (
    "https://cdn.example.test/private-signed/IMG_2031.jpeg"
    "?sv=2026-01-01&se=2026-11-04T10%3A59%3A30Z&sp=r&sig=private-sig%2B"
)
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"private-pixels" * 10


class ProbeResponse:
    """A fake response for the probe's one GET."""

    def __init__(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        """Store what the fake storage service answers."""
        self.status = status
        self.headers = CIMultiDict(headers)
        self._body = body
        self.content = self

    async def read(self, n: int = -1) -> bytes:
        """Return the next chunk of the body."""
        size = len(self._body) if n < 0 else n
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    async def __aenter__(self) -> ProbeResponse:
        """Enter the request context."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Nothing to release."""


class ProbeSession:
    """Records the probe's GET and answers it (or fails with ``error``)."""

    def __init__(
        self,
        status: int = 200,
        body: bytes = JPEG_BYTES,
        headers: dict[str, str] | None = None,
        error: BaseException | None = None,
    ) -> None:
        """Answer every GET the same way."""
        self.answer = (status, body, headers or {"Content-Type": "application/octet-stream"})
        self.error = error
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: Any, **kwargs: Any) -> ProbeResponse:
        """Record the request; raise or answer."""
        self.requests.append((str(url), kwargs))
        if self.error is not None:
            raise self.error
        return ProbeResponse(*self.answer)


class ProbeApi:
    """A fake API client that answers the detail of a post (or raises)."""

    def __init__(self, detail: Any = None, error: BaseException | None = None) -> None:
        """Answer ``detail``, or raise ``error``."""
        self.detail = detail
        self.error = error
        self.calls: list[tuple[int, int]] = []

    async def async_get_post(self, school_id: int, post_id: int) -> Any:
        """Return the detail of a post."""
        self.calls.append((school_id, post_id))
        if self.error is not None:
            raise self.error
        return self.detail


def _media_feed(photo_path: Any = SIGNED_PHOTO) -> list[Any]:
    """Return a feed: a post without media, a letter, and a post with a photo and a letter."""
    return [
        {"id": 1, "title": "private-titel", "media": []},
        {
            "id": 2,
            "media": [{"id": 20, "fileName": "private-brief.pdf", "fullPath": "x", "size": 9}],
        },
        {
            "id": 3,
            "title": "private-titel",
            "media": [
                {"id": 30, "fileName": "private-notulen.docx"},
                {"id": 31, "fileName": "IMG_2031.jpeg", "fullPath": photo_path},
            ],
        },
    ]


async def _describe_media(
    capsys: pytest.CaptureFixture[str],
    feed: list[Any],
    *,
    session: ProbeSession | None = None,
    api: ProbeApi | None = None,
) -> list[str]:
    """Run the media section and return its lines; no content may have leaked."""
    probe = _probe_module()
    await probe.async_describe_media(
        api or ProbeApi(),
        7,
        feed,
        models=models_module,
        media=media_module,
        errors=errors_module,
        limit=25 * 1_048_576,
        now=MEDIA_NOW,
        photo_session=session or ProbeSession(),
    )
    out = capsys.readouterr().out
    for fragment in ("private-", "IMG_2031", "brief", "notulen", "titel", "2026-11-04T10", "sig="):
        assert fragment not in out, fragment
    return out.splitlines()


async def test_media_shape_prints_shapes_and_one_get_without_credentials(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Counts, field types, scheme and host, parameter names, minutes, the GET, the detail."""
    detail = {"id": 3, "media": [{"id": 30}, {"id": 31, "fullPath": SIGNED_PHOTO + "&x=1"}]}
    session, api = ProbeSession(), ProbeApi(detail)
    lines = await _describe_media(capsys, _media_feed(), session=session, api=api)
    assert lines == [
        "Media-vorm: 2 van 3 berichten met media, 3 media-items",
        "Velden van het eerste media-item (media[0]): fileName (str), fullPath (str), id (int), "
        "size (int)",
        "Schema en host van fullPath: https, cdn.example.test",
        "Queryparameters (alleen namen): se, sig, sp, sv",
        "Nog geldig (minuten): 59 (volgens se)",
        "Toegestaan door de regels van de integratie: ja",
        f"GET zonder Authorization en cookies: status 200, Content-Type application/octet-stream, "
        f"{len(JPEG_BYTES)} bytes, type volgens de eerste bytes: jpeg",
        "Ander fullPath in het detail (communityposts/{id}): ja",
    ]
    ((url, kwargs),) = session.requests
    assert url == SIGNED_PHOTO
    assert kwargs == {
        "headers": {"User-Agent": USER_AGENT, "Accept": media_module.ACCEPT},
        "allow_redirects": False,
    }
    assert api.calls == [(7, 3)]


async def test_media_shape_without_media(capsys: pytest.CaptureFixture[str]) -> None:
    """A feed without media says so and requests nothing."""
    session, api = ProbeSession(), ProbeApi()
    feed = [{"id": 1, "media": []}, {"id": 2}]
    lines = await _describe_media(capsys, feed, session=session, api=api)
    assert lines == [
        "Media-vorm: 0 van 2 berichten met media, 0 media-items",
        "Velden en typen van media[0]: geen media in de feed",
    ]
    assert session.requests == []
    assert api.calls == []


async def test_media_shape_without_a_photo(capsys: pytest.CaptureFixture[str]) -> None:
    """Media but no photo: the counts and the fields, then a note; nothing is requested."""
    session = ProbeSession()
    feed = _media_feed()[:2]
    lines = await _describe_media(capsys, feed, session=session)
    assert lines[-1] == "Eerste foto: geen media-item waarvan de naam op een foto lijkt"
    assert session.requests == []


async def test_a_photo_found_by_the_extension_of_its_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A name without an extension is a photo when the path of fullPath ends in one."""
    feed = [{"id": 5, "media": [{"fileName": "private-scan", "fullPath": SIGNED_PHOTO}]}]
    lines = await _describe_media(capsys, feed)
    assert "Schema en host van fullPath: https, cdn.example.test" in lines


@pytest.mark.parametrize(
    ("photo_path", "line"),
    [
        (
            "http://cdn.example.test/private-a.jpg",
            "Schema en host van fullPath: http, cdn.example.test",
        ),
        ("https://127.0.0.1/private-a.jpg", "Schema en host van fullPath: https, 127.0.0.1"),
        ("https://nas.local/private-a.jpg", "Schema en host van fullPath: https, nas.local"),
    ],
)
async def test_an_address_outside_the_rules_is_not_requested(
    capsys: pytest.CaptureFixture[str], photo_path: str, line: str
) -> None:
    """The probe requests only what the integration would request."""
    session = ProbeSession()
    lines = await _describe_media(capsys, _media_feed(photo_path), session=session)
    assert line in lines
    assert "Toegestaan door de regels van de integratie: nee" in lines
    assert "GET zonder Authorization en cookies: overgeslagen (adres buiten de regels)" in lines
    assert session.requests == []


@pytest.mark.parametrize(
    ("photo_path", "line"),
    [
        (None, "Schema en host van fullPath: geen fullPath (null)"),
        (42, "Schema en host van fullPath: geen fullPath (int)"),
        (
            "https://cdn.example.test\\@private/x.jpg",
            "Schema en host van fullPath: onbekend (geen geldig adres)",
        ),
    ],
)
async def test_an_unusable_address_is_described_without_its_value(
    capsys: pytest.CaptureFixture[str], photo_path: Any, line: str
) -> None:
    """A missing, non-text or unparsable fullPath: only its type or "onbekend"."""
    feed = [{"id": 5, "media": [{"fileName": "foto.jpg", "fullPath": photo_path}]}]
    session = ProbeSession()
    lines = await _describe_media(capsys, feed, session=session)
    assert line in lines
    assert session.requests == []


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({"se": "2026-11-04T10:59:30Z"}, (59, "se")),
        ({"se": "2026-11-04T11:00:00+01:00"}, (0, "se")),
        ({"se": "2026-11-05"}, (840, "se")),
        ({"Expires": str(int(MEDIA_NOW.timestamp()) + 3600)}, (60, "expires")),
        ({"exp": str(int(MEDIA_NOW.timestamp()) - 90)}, (-2, "exp")),
        ({"X-Amz-Date": "20261104T094500Z", "X-Amz-Expires": "3600"}, (45, "x-amz-expires")),
        ({"x-amz-expires": "3600"}, None),
        ({"X-Amz-Date": "20261104T094500Z", "X-Amz-Expires": "veel"}, None),
        ({"se": "private-niet-een-tijd"}, None),
        ({"sig": "private-sig", "sv": "2026-01-01"}, None),
        ({}, None),
    ],
)
def test_expiry_minutes(query: dict[str, str], expected: tuple[int, str] | None) -> None:
    """Minutes left according to se, Expires, X-Amz-Expires (with X-Amz-Date) or exp."""
    assert _probe_module().expiry_minutes(query, MEDIA_NOW) == expected


async def test_the_get_of_an_expired_address(capsys: pytest.CaptureFixture[str]) -> None:
    """A 403 with an XML error: status, type and length, never the body."""
    body = b"<Error><Code>AuthenticationFailed</Code>private-detail</Error>"
    session = ProbeSession(403, body, {"Content-Type": "application/xml; charset=utf-8"})
    lines = await _describe_media(capsys, _media_feed(), session=session)
    assert (
        f"GET zonder Authorization en cookies: status 403, Content-Type application/xml, "
        f"{len(body)} bytes, type volgens de eerste bytes: anders"
    ) in lines


async def test_the_get_of_a_huge_photo_reads_at_most_the_limit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """More than 25 MiB is not read: the line says so."""
    session = ProbeSession(headers={"Content-Length": str(30 * 1_048_576)})
    lines = await _describe_media(capsys, _media_feed(), session=session)
    assert any("meer dan 25 MiB" in line for line in lines)


@pytest.mark.parametrize(
    ("location", "allowed"),
    [("/private-elders.jpg", "ja"), ("https://127.0.0.1/private-x.jpg", "nee"), (None, "nee")],
)
async def test_the_get_of_a_redirect(
    capsys: pytest.CaptureFixture[str], location: str | None, allowed: str
) -> None:
    """A redirect is not followed; the probe tells whether the integration would follow it."""
    headers = {"Content-Type": "text/html"} | ({"Location": location} if location else {})
    session = ProbeSession(302, b"", headers)
    lines = await _describe_media(capsys, _media_feed(), session=session)
    assert f"Doorverwijzing naar een adres dat de integratie toestaat: {allowed}" in lines
    assert len(session.requests) == 1


async def test_a_failing_get_prints_only_the_error_class(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """aiohttp names the host in its message: the probe prints only the class."""
    error = aiohttp.ClientConnectionError("Cannot connect to host private-host.example.test:443")
    lines = await _describe_media(capsys, _media_feed(), session=ProbeSession(error=error))
    assert "GET zonder Authorization en cookies: mislukt (ClientConnectionError)" in lines


@pytest.mark.parametrize(
    ("api", "line"),
    [
        (ProbeApi({"media": [{}, {"fullPath": SIGNED_PHOTO}]}), "nee"),
        (ProbeApi({"media": [{}]}), "onbekend (geen media-item op dezelfde plek)"),
        (ProbeApi({"media": [{}, {"fileName": "x"}]}), "onbekend (geen fullPath in het detail)"),
        (
            ProbeApi(error=ApiError("GET ^communityposts/\\d+$: HTTP 404", 404)),
            "onbekend (ApiError)",
        ),
    ],
)
async def test_the_detail_comparison(
    capsys: pytest.CaptureFixture[str], api: ProbeApi, line: str
) -> None:
    """Same address, no item, no address or a failed request: ja/nee/onbekend only."""
    lines = await _describe_media(capsys, _media_feed(), api=api)
    assert lines[-1] == f"Ander fullPath in het detail (communityposts/{{id}}): {line}"


def test_unusual_hosts_names_and_types_are_not_printed() -> None:
    """Only plain host names, parameter names and media types are shown."""
    probe = _probe_module()
    assert probe.safe_host("cdn.example.test") == "cdn.example.test"
    assert probe.safe_host("private host") == "<ongewone host>"
    assert probe.safe_parameter_name("X-Amz-Signature") == "X-Amz-Signature"
    assert probe.safe_parameter_name("private value=1") == "<ongewone naam>"
    assert probe.safe_media_type("image/JPEG; charset=binary") == "image/jpeg"
    assert probe.safe_media_type("private stuff") == "<ongewoon type>"
    assert probe.safe_media_type("") == "(geen)"


class WiredApi:
    """A fake API client for the whole read-only round of the probe."""

    def __init__(self, feed: list[Any]) -> None:
        """Answer with one parent school, ``feed`` and no events."""
        self.feed = feed
        self.detail_calls = 0

    async def async_get_current_account(self) -> dict[str, Any]:
        """Return an account with one parent role."""
        return {"userProfileId": 1, "roles": [{"id": 2, "type": 1, "school": {"id": 7}}]}

    async def async_get_posts(self, school_id: int) -> dict[str, Any]:
        """Return the feed."""
        return {"values": self.feed}

    async def async_get_post(self, school_id: int, post_id: int) -> dict[str, Any]:
        """Return the post from the feed as its detail."""
        self.detail_calls += 1
        return next(post for post in self.feed if post["id"] == post_id)

    async def async_get_events(self, school_id: int, start: Any, end: Any) -> list[Any]:
        """Return no events."""
        return []


async def test_the_media_section_is_wired_into_the_probe(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--media-vorm`` adds its section after the normal output, through async_probe_api."""
    probe = _probe_module()
    feed = list(reversed(_media_feed("http://cdn.example.test/private-a.jpg")))
    api = WiredApi(feed)
    await probe.async_probe_api(
        api,
        models=models_module,
        textutil=importlib.import_module("custom_components.socialschools.textutil"),
        lookback=timedelta(days=7),
        horizon=timedelta(days=90),
        parent_role=1,
        media_vorm=True,
        media=media_module,
        errors=errors_module,
        media_limit=25 * 1_048_576,
    )
    out = capsys.readouterr().out
    assert "private-" not in out
    assert "Media-vorm: 2 van 3 berichten met media, 3 media-items" in out
    assert "GET zonder Authorization en cookies: overgeslagen (adres buiten de regels)" in out
    assert out.index("Aantal events in venster: 0") < out.index("Media-vorm:")
    assert api.detail_calls == 2  # the body comparison and the media comparison
