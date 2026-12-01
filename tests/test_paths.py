"""Path-segment validation: caller input must never change the API route.

Every Porkbun endpoint takes its parameters in the URL path and
``PorkbunClient.post`` attaches the API credentials to every call. Before
``porkbun_mcp.paths`` existed, tools interpolated ``domain`` / ``record_id`` /
``type`` / ``subdomain`` / ``host`` / ``label_id`` / ``key_tag`` straight into
that path, and httpx resolves ``..`` when it joins the path to the base URL,
so ``list_dns_records(domain="../delete/example.com/123")`` sent an
authenticated ``POST /dns/delete/example.com/123``.

These tests pin the fix at every layer: the validators, ``build()``, the
client-side ``check_path()`` guard, every ``*_impl`` that builds a path, and
every registered MCP tool.
"""

from __future__ import annotations

import inspect
import re
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from porkbun_mcp import paths
from porkbun_mcp.client import PorkbunClient
from porkbun_mcp.config import Config
from porkbun_mcp.errors import PorkbunValidationError
from porkbun_mcp.tools import account, dns, dnssec, domains, nameservers, ssl

BASE = "/api/json/v3"
REPO = Path(__file__).resolve().parent.parent

#: Inputs that tried (or would try) to re-route a call. None is valid for any
#: path parameter kind, so each must be refused before a request is built.
CRAFTED = [
    "example.com/../../dns/delete/example.com/123",  # as reported
    "example.com/../../delete/example.com/123",
    "../delete/example.com/123",
    "../delete/example.com/123#",
    "../delete/example.com/123?",
    "..",
    ".",
    "a/b",
    "example.com/",
    "example.com%2f..%2f..%2fdelete%2fexample.com%2f123",
    "example.com/%2e%2e/%2e%2e/delete/example.com/123",
    "%2e%2e",
    "example.com\\..\\..\\delete\\example.com\\123",
    "example.com?x=1",
    "example.com#frag",
    "example.com\r\nX-Injected: 1",
    "example.com\x00",
    " example.com",
    "*/../..",
]


@pytest.fixture
def recorder(fake_client: PorkbunClient) -> list[httpx.Request]:
    """Every request that reached the transport; each one gets SUCCESS."""
    seen: list[httpx.Request] = []

    def match(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"status": "SUCCESS", "id": 1})

    fake_client._handlers.append(match)  # type: ignore[attr-defined]
    return seen


# --- validators -------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("example.com", "example.com"),
        ("Example.COM", "example.com"),
        ("example.com.", "example.com"),
        ("sub.example.co.uk", "sub.example.co.uk"),
        ("a-b.example", "a-b.example"),
        ("bücher.de", "xn--bcher-kva.de"),
        ("xn--bcher-kva.de", "xn--bcher-kva.de"),
    ],
)
def test_domain_accepts_and_normalises(value: str, expected: str) -> None:
    assert paths.domain(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "com",
        "localhost",
        "1.2.3.4",
        "-a.com",
        "a-.com",
        "a..com",
        ".com",
        "ex_ample.com",
        "a" * 64 + ".com",
        "a." * 127 + "com",
        "example.com:443",
        "user@example.com",
        "example .com",
        123,
        None,
        *CRAFTED,
    ],
)
def test_domain_rejects(value: Any) -> None:
    with pytest.raises(PorkbunValidationError):
        paths.domain(value)


@pytest.mark.parametrize(("value", "expected"), [("123", "123"), (123, "123"), ("0", "0")])
def test_record_id_accepts(value: Any, expected: str) -> None:
    assert paths.record_id(value) == expected
    assert paths.label_id(value) == expected


@pytest.mark.parametrize(
    "value",
    ["", "12a", "-1", -1, "1.0", "１２３", "123\n", True, "1" * 21, None, *CRAFTED],
)
def test_record_id_rejects(value: Any) -> None:
    with pytest.raises(PorkbunValidationError):
        paths.record_id(value)
    with pytest.raises(PorkbunValidationError):
        paths.label_id(value)


def test_key_tag_range() -> None:
    assert paths.key_tag("0") == "0"
    assert paths.key_tag(65535) == "65535"
    for bad in ("65536", "abc", "", *CRAFTED):
        with pytest.raises(PorkbunValidationError):
            paths.key_tag(bad)


@pytest.mark.parametrize("rtype", sorted(paths.RECORD_TYPES))
def test_record_type_accepts_every_porkbun_type(rtype: str) -> None:
    assert paths.record_type(rtype) == rtype
    assert paths.record_type(rtype.lower()) == rtype


@pytest.mark.parametrize("value", ["BOGUS", "", "A ", "PTR", "SPF", 1, None, *CRAFTED])
def test_record_type_rejects(value: Any) -> None:
    with pytest.raises(PorkbunValidationError):
        paths.record_type(value)


@pytest.mark.parametrize(
    "value", ["", "www", "WWW", "_acme-challenge", "_sip._tcp", "*", "*.dev", "a-b.c"]
)
def test_subdomain_accepts(value: str) -> None:
    assert paths.subdomain(value) == value


@pytest.mark.parametrize(
    "value",
    ["a..b", "www.", ".www", "a*", "dev.*", "x" * 64, "a b", "a%2fb", "a\\b", None, *CRAFTED],
)
def test_subdomain_rejects(value: Any) -> None:
    with pytest.raises(PorkbunValidationError):
        paths.subdomain(value)


def test_glue_host_is_non_empty_and_literal() -> None:
    assert paths.glue_host("ns1") == "ns1"
    assert paths.glue_host("ns1.sub") == "ns1.sub"
    for bad in ("", "*", "*.ns", *CRAFTED):
        with pytest.raises(PorkbunValidationError):
            paths.glue_host(bad)


# --- build() and check_path() ----------------------------------------------


def test_build_joins_and_encodes() -> None:
    assert paths.build("/dns/retrieve", "example.com") == "/dns/retrieve/example.com"
    assert paths.build("/dns/retrieve", "example.com", "1") == "/dns/retrieve/example.com/1"
    assert paths.build("/x", "a?b#c d") == "/x/a%3Fb%23c%20d"
    assert paths.build("/x", "*") == "/x/*"


@pytest.mark.parametrize("seg", ["", ".", "..", "a/b", "a\\b"])
def test_build_refuses_segments_that_could_traverse(seg: str) -> None:
    # quote() leaves '.' alone, so '..' must be refused, not encoded; '/' and
    # '\' encode to %2F / %5C, which check_path refuses (a decoding server
    # could split on them).
    with pytest.raises(PorkbunValidationError):
        paths.build("/dns/retrieve", seg)


def test_build_escapes_literal_percent() -> None:
    # A pre-encoded traversal is double-escaped, so one server-side decode
    # yields the literal text "%2e%2e", never "..".
    assert paths.build("/x", "%2e%2e") == "/x/%252e%252e"
    assert paths.build("/x", "a%2Fb") == "/x/a%252Fb"


@pytest.mark.parametrize(
    "path", ["/ping", "/pricing/get", "/dns/retrieve/example.com/123", "/x/a%3Fb", "/x/*"]
)
def test_check_path_accepts(path: str) -> None:
    paths.check_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/",
        "dns/retrieve/example.com",
        "/dns/retrieve/../delete/example.com/1",
        "/dns/./retrieve/example.com",
        "/dns//retrieve",
        "/dns/retrieve/",
        "/dns/retrieve/example.com?x",
        "/dns/retrieve/example.com#x",
        "/dns/retrieve/example.com\\..",
        "/dns/retrieve/%2e%2e/x",
        "/dns/retrieve/%2E/x",
        "/dns/retrieve/a%2Fb",
        "/dns/retrieve/a%5cb",
        "/dns/retrieve/a%00",
        "/dns/retrieve/a b",
        "/dns/retrieve/a\n",
    ],
)
def test_check_path_rejects(path: str) -> None:
    with pytest.raises(PorkbunValidationError):
        paths.check_path(path)


# --- client choke point -----------------------------------------------------


def test_httpx_resolves_dot_segments_which_is_why_this_matters() -> None:
    """Documents the mechanism: httpx collapses '..' client-side, so an
    unchecked path really does reach a different route."""
    http = httpx.Client(base_url=f"https://api.porkbun.com{BASE}")
    req = http.build_request("POST", "/dns/retrieve/../delete/example.com/123")
    assert req.url.path == f"{BASE}/dns/delete/example.com/123"


@pytest.mark.parametrize(
    "path",
    [
        "/dns/retrieve/../delete/example.com/123",
        "/dns/retrieve/example.com/../../delete/example.com/123",
        "/dns/retrieve/x#/ignored",
        "/dns/retrieve/x?y",
    ],
)
def test_client_post_refuses_unsafe_path_before_sending(
    fake_client: PorkbunClient, recorder: list[httpx.Request], path: str
) -> None:
    with pytest.raises(PorkbunValidationError):
        fake_client.post(path, idempotent=True)
    assert recorder == []


# --- every *_impl that builds a path ----------------------------------------

D = "example.com"
R = "r"

#: (impl, valid kwargs, route the valid call must hit, path-parameter names)
IMPL_CASES: list[tuple[Any, dict[str, Any], str, tuple[str, ...]]] = [
    (dns.list_dns_records_impl, {"domain": D}, "/dns/retrieve/example.com", ("domain",)),
    (
        dns.get_dns_record_impl,
        {"domain": D, "record_id": "123"},
        "/dns/retrieve/example.com/123",
        ("domain", "record_id"),
    ),
    (
        dns.get_dns_records_by_name_type_impl,
        {"domain": D, "type": "A", "subdomain": "www"},
        "/dns/retrieveByNameType/example.com/A/www",
        ("domain", "type", "subdomain"),
    ),
    (
        dns.create_dns_record_impl,
        {"domain": D, "type": "A", "name": "www", "content": "1.2.3.4", "reason": R},
        "/dns/create/example.com",
        ("domain",),
    ),
    (
        dns.edit_dns_record_impl,
        {
            "domain": D,
            "record_id": "123",
            "type": "A",
            "name": "www",
            "content": "1.2.3.4",
            "reason": R,
        },
        "/dns/edit/example.com/123",
        ("domain", "record_id"),
    ),
    (
        dns.edit_dns_records_by_name_type_impl,
        {"domain": D, "type": "A", "subdomain": "www", "content": "1.2.3.4", "reason": R},
        "/dns/editByNameType/example.com/A/www",
        ("domain", "type", "subdomain"),
    ),
    (
        dns.delete_dns_record_impl,
        {"domain": D, "record_id": "123", "reason": R},
        "/dns/delete/example.com/123",
        ("domain", "record_id"),
    ),
    (
        dns.delete_dns_records_by_name_type_impl,
        {"domain": D, "type": "A", "subdomain": "www", "reason": R},
        "/dns/deleteByNameType/example.com/A/www",
        ("domain", "type", "subdomain"),
    ),
    (
        dns.bulk_create_dns_records_impl,
        {"domain": D, "records": [{"type": "A", "name": "", "content": "1.2.3.4"}], "reason": R},
        "/dns/create/example.com",
        ("domain",),
    ),
    (
        dnssec.get_dnssec_records_impl,
        {"domain": D},
        "/dns/getDnssecRecords/example.com",
        ("domain",),
    ),
    (
        dnssec.create_dnssec_record_impl,
        {"domain": D, "key_tag": "1", "alg": "13", "digest_type": "2", "digest": "ab", "reason": R},
        "/dns/createDnssecRecord/example.com",
        ("domain",),
    ),
    (
        dnssec.delete_dnssec_record_impl,
        {"domain": D, "key_tag": "12345", "reason": R},
        "/dns/deleteDnssecRecord/example.com/12345",
        ("domain", "key_tag"),
    ),
    (ssl.get_ssl_bundle_impl, {"domain": D}, "/ssl/retrieve/example.com", ("domain",)),
    (nameservers.get_name_servers_impl, {"domain": D}, "/domain/getNs/example.com", ("domain",)),
    (
        nameservers.update_name_servers_impl,
        {"domain": D, "ns": ["ns1.example.net"], "reason": R},
        "/domain/updateNs/example.com",
        ("domain",),
    ),
    (
        account.check_availability_impl,
        {"domain": D},
        "/domain/checkDomain/example.com",
        ("domain",),
    ),
    (
        domains.get_url_forwarding_impl,
        {"domain": D},
        "/domain/getUrlForwarding/example.com",
        ("domain",),
    ),
    (domains.get_domain_impl, {"domain": D}, "/domain/get/example.com", ("domain",)),
    (domains.get_glue_impl, {"domain": D}, "/domain/getGlue/example.com", ("domain",)),
    (
        domains.get_transfer_status_impl,
        {"domain": D},
        "/domain/getTransfer/example.com",
        ("domain",),
    ),
    (
        domains.register_domain_impl,
        {"domain": D, "cost": 1000, "reason": R},
        "/domain/create/example.com",
        ("domain",),
    ),
    (
        domains.renew_domain_impl,
        {"domain": D, "cost": 1000, "reason": R},
        "/domain/renew/example.com",
        ("domain",),
    ),
    (
        domains.transfer_domain_impl,
        {"domain": D, "auth_code": "x", "cost": 1000, "reason": R},
        "/domain/transfer/example.com",
        ("domain",),
    ),
    (
        domains.update_auto_renew_impl,
        {"domain": D, "auto_renew": True, "reason": R},
        "/domain/updateAutoRenew/example.com",
        ("domain",),
    ),
    (
        domains.create_glue_impl,
        {"domain": D, "host": "ns1", "ips": ["1.2.3.4"], "reason": R},
        "/domain/createGlue/example.com/ns1",
        ("domain", "host"),
    ),
    (
        domains.update_glue_impl,
        {"domain": D, "host": "ns1", "ips": ["1.2.3.4"], "reason": R},
        "/domain/updateGlue/example.com/ns1",
        ("domain", "host"),
    ),
    (
        domains.delete_glue_impl,
        {"domain": D, "host": "ns1", "reason": R},
        "/domain/deleteGlue/example.com/ns1",
        ("domain", "host"),
    ),
    (
        domains.add_url_forward_impl,
        {"domain": D, "subdomain": "www", "location": "https://example.org", "reason": R},
        "/domain/addUrlForward/example.com",
        ("domain",),
    ),
    (
        domains.delete_url_forward_impl,
        {"domain": D, "record_id": "77", "reason": R},
        "/domain/deleteUrlForward/example.com/77",
        ("domain", "record_id"),
    ),
    (
        domains.add_label_impl,
        {"domain": D, "label_name": "x", "color": "red", "reason": R},
        "/domain/labels/add/example.com",
        ("domain",),
    ),
    (
        domains.remove_label_impl,
        {"domain": D, "label_id": "99", "reason": R},
        "/domain/labels/remove/example.com/99",
        ("domain", "label_id"),
    ),
]


def _ids(cases: list[tuple[Any, ...]]) -> list[str]:
    return [c[0].__name__.removesuffix("_impl") for c in cases]


def test_every_path_building_impl_is_covered() -> None:
    """A new tool that puts input in a path must be added to IMPL_CASES."""
    covered = {c[0] for c in IMPL_CASES} | {account.check_bulk_availability_impl}
    building = set()
    for mod in (account, dns, dnssec, domains, nameservers, ssl):
        for _, fn in inspect.getmembers(mod, inspect.isfunction):
            if (
                fn.__module__ == mod.__name__
                and not fn.__name__.startswith("_")
                and any(m in inspect.getsource(fn) for m in ("paths.build(", "_by_name_type_path("))
            ):
                building.add(fn)
    assert building - covered == set()


@pytest.mark.parametrize(
    ("impl", "kwargs", "route", "path_params"), IMPL_CASES, ids=_ids(IMPL_CASES)
)
def test_valid_input_hits_exactly_its_route(
    fake_client: PorkbunClient,
    recorder: list[httpx.Request],
    subprocess_spy: list[list[str]],
    impl: Any,
    kwargs: dict[str, Any],
    route: str,
    path_params: tuple[str, ...],
) -> None:
    impl(fake_client, **kwargs)
    assert [r.url.raw_path.decode() for r in recorder] == [BASE + route]


@pytest.mark.parametrize(
    ("impl", "kwargs", "route", "path_params"), IMPL_CASES, ids=_ids(IMPL_CASES)
)
def test_crafted_path_input_is_refused_before_any_request_or_audit(
    fake_client: PorkbunClient,
    recorder: list[httpx.Request],
    subprocess_spy: list[list[str]],
    impl: Any,
    kwargs: dict[str, Any],
    route: str,
    path_params: tuple[str, ...],
) -> None:
    leaked: list[str] = []
    for param in path_params:
        for value in CRAFTED:
            try:
                impl(fake_client, **{**kwargs, param: value})
            except PorkbunValidationError:
                pass
            else:
                leaked.append(f"{param}={value!r}")
    assert leaked == [], f"accepted crafted input: {leaked}"
    assert recorder == [], [str(r.url) for r in recorder]
    assert subprocess_spy == []


def test_check_bulk_availability_refuses_crafted_entries_individually(
    fake_client: PorkbunClient, recorder: list[httpx.Request]
) -> None:
    out = account.check_bulk_availability_impl(fake_client, ["example.com", *CRAFTED])
    assert [r.url.raw_path.decode() for r in recorder] == [f"{BASE}/domain/checkDomain/example.com"]
    assert out["results"]["example.com"]["status"] == "SUCCESS"
    for value in CRAFTED:
        assert out["results"][value]["status"] == "ERROR"
        assert "Invalid domain" in out["results"][value]["message"]


def test_normalised_values_reach_path_and_audit(
    fake_client: PorkbunClient, recorder: list[httpx.Request], subprocess_spy: list[list[str]]
) -> None:
    dns.list_dns_records_impl(fake_client, "Bücher.DE.")
    dns.delete_dns_records_by_name_type_impl(
        fake_client, "Example.COM", type="txt", subdomain="_acme-challenge", reason=R
    )
    assert [r.url.raw_path.decode() for r in recorder] == [
        f"{BASE}/dns/retrieve/xn--bcher-kva.de",
        f"{BASE}/dns/deleteByNameType/example.com/TXT/_acme-challenge",
    ]
    cmd = subprocess_spy[0]
    assert cmd[cmd.index("--service") + 1] == "example.com"
    assert cmd[cmd.index("--target") + 1] == "TXT `_acme-challenge`"


# --- every registered MCP tool ----------------------------------------------

#: A valid value for every parameter name any tool takes without a default.
VALID_ARGS: dict[str, Any] = {
    "domain": D,
    "domains": [D],
    "record_id": "123",
    "label_id": "99",
    "key_tag": "12345",
    "type": "A",
    "subdomain": "www",
    "host": "ns1",
    "name": "www",
    "content": "1.2.3.4",
    "reason": R,
    "records": [{"type": "A", "name": "", "content": "1.2.3.4"}],
    "ns": ["ns1.example.net"],
    "ips": ["1.2.3.4"],
    "cost": 1000,
    "auth_code": "x",
    "auto_renew": True,
    "location": "https://example.org",
    "label_name": "x",
    "color": "red",
    "alg": "13",
    "digest_type": "2",
    "digest": "ab",
    "tld": "com",
    "token": "t",
    "email_address": "a@example.com",
    "password": "p",
    "request_token": "t",
}


def _tool_names() -> list[str]:
    text = (REPO / "docs" / "tool-catalog.md").read_text(encoding="utf-8")
    return sorted(set(re.findall(r"^\| `(\w+)` \|", text, re.MULTILINE)))


def _is_str_param(p: inspect.Parameter) -> bool:
    ann = p.annotation
    return ann is str or (isinstance(ann, types.UnionType) and str in ann.__args__)


@pytest.fixture
def wired_server(
    monkeypatch: pytest.MonkeyPatch, fake_client: PorkbunClient, subprocess_spy: list[list[str]]
) -> Any:
    from porkbun_mcp import server

    monkeypatch.setattr(server, "_client", fake_client)
    monkeypatch.setattr(
        server, "_config", Config(api_key="pk1_x", secret_key="sk1_x", audit_enabled=False)
    )
    return server


@pytest.mark.parametrize("tool", _tool_names())
def test_no_tool_argument_can_change_the_route(
    wired_server: Any, recorder: list[httpx.Request], tool: str
) -> None:
    """For every tool and every string argument, crafted input either is
    refused or leaves the request path exactly as a valid call's."""
    fn = getattr(wired_server, tool)
    params = inspect.signature(fn).parameters.values()
    base = {p.name: VALID_ARGS[p.name] for p in params if p.default is inspect.Parameter.empty}

    fn(**base)
    allowed = {r.url.raw_path for r in recorder}
    recorder.clear()

    targets = [p.name for p in params if _is_str_param(p)]
    for name in targets:
        for value in CRAFTED:
            fn(**{**base, name: value})
    if "domains" in base:
        for value in CRAFTED:
            fn(**{**base, "domains": [value]})

    rerouted = {r.url.raw_path for r in recorder} - allowed
    assert rerouted == set(), f"{tool}: crafted input reached {rerouted}"


def test_reported_payload_returns_structured_error_and_sends_nothing(
    wired_server: Any, recorder: list[httpx.Request]
) -> None:
    out = wired_server.list_dns_records("example.com/../../delete/example.com/123")
    assert out["status"] == "ERROR"
    assert out["error_class"] == "PorkbunValidationError"
    out = wired_server.get_dns_records_by_name_type(
        "example.com", "A", "../../../deleteByNameType/example.com/A"
    )
    assert out["error_class"] == "PorkbunValidationError"
    assert recorder == []
