"""Validated, percent-encoded Porkbun API paths.

Porkbun carries most parameters in the URL path (``/dns/retrieve/DOMAIN``)
and :meth:`PorkbunClient.post` attaches the API key and secret to every
call. A caller-supplied value spliced into that path unchecked can
therefore re-route an authenticated call: httpx resolves ``.`` and ``..``
segments when it joins the path onto the base URL, so
``domain="../delete/example.com/123"`` turns the read-only
``list_dns_records`` into ``POST /dns/delete/example.com/123``.

Three layers, so one omission does not reopen the hole:

1. **Per-kind validators** (:func:`domain`, :func:`record_id`,
   :func:`record_type`, :func:`subdomain`, :func:`glue_host`,
   :func:`label_id`, :func:`key_tag`) enforce a strict grammar and return
   the normalised value, which the tool uses for both the path and the
   audit row.
2. :func:`build` percent-encodes every dynamic segment and refuses empty
   and dot segments. Encoding alone is not enough: ``.`` is an unreserved
   character, so ``..`` survives ``quote()`` untouched.
3. :func:`check_path` runs inside :meth:`PorkbunClient.post` on the final
   path, so a tool that bypasses :func:`build` still cannot send a dot
   segment, ``?``, ``#``, a backslash or an encoded separator.
"""

from __future__ import annotations

import re
from urllib.parse import quote

import idna

from .errors import PorkbunValidationError

#: Record types Porkbun's API v3 accepts: the `type` enum in its OpenAPI spec
#: (https://porkbun.com/api/json/v3/spec), read 2026-12-01.
RECORD_TYPES: frozenset[str] = frozenset(
    {
        "A",
        "AAAA",
        "ALIAS",
        "CAA",
        "CNAME",
        "DS",
        "HTTPS",
        "MX",
        "NS",
        "OPENPGPKEY",
        "SMIMEA",
        "SRV",
        "SSHFP",
        "SVCB",
        "TLSA",
        "TXT",
    }
)

_MAX_NAME_LEN = 253
_LDH_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Record-name labels may carry underscores (_dmarc, _acme-challenge, _sip._tcp).
_NAME_LABEL = re.compile(r"[A-Za-z0-9_-]{1,63}")
_NUMERIC = re.compile(r"[0-9]{1,20}")
# Every segment non-empty; only unreserved characters, '*' and %XX escapes.
_SAFE_PATH = re.compile(r"(?:/(?:[A-Za-z0-9._~*-]|%[0-9A-Fa-f]{2})+)+")
# Encoded '.', '/', '\' and NUL: a server that decodes before routing could
# turn these back into traversal. quote() never emits %2E, and every
# validator rejects '/', '\' and NUL, so no legitimate path contains them.
_ENCODED_SEPARATOR = re.compile(r"%(?:2[EeFf]|5[Cc]|00)")


def _fail(field: str, value: object, why: str) -> PorkbunValidationError:
    shown = repr(value)
    if len(shown) > 80:
        shown = shown[:77] + "..."
    return PorkbunValidationError(message=f"{shown} {why}", field=field)


def _require_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise _fail(field, value, "must be a string")
    return value


def domain(value: object, *, field: str = "domain") -> str:
    """A registrable domain name, e.g. ``example.com`` or ``bücher.de``.

    Internationalised names are converted to their ASCII (A-label) form
    with IDNA 2008 / UTS 46; the result is lower-case LDH labels, at least
    two of them, with a non-numeric TLD. One trailing dot is accepted.
    """
    s = _require_str(value, field)
    if s.endswith("."):
        s = s[:-1]
    # Bound the input before handing it to the IDNA codec.
    if not s or len(s) > _MAX_NAME_LEN:
        raise _fail(field, value, "is not a valid domain name")
    try:
        ascii_name = idna.encode(s, uts46=True).decode("ascii")
    except (idna.IDNAError, UnicodeError, ValueError):
        raise _fail(field, value, "is not a valid domain name") from None
    labels = ascii_name.split(".")
    if (
        len(ascii_name) > _MAX_NAME_LEN
        or len(labels) < 2
        or not all(_LDH_LABEL.fullmatch(label) for label in labels)
        or labels[-1].isdigit()
    ):
        raise _fail(field, value, "is not a valid domain name")
    return ascii_name


def _numeric(value: object, field: str, *, maximum: int | None = None) -> str:
    if isinstance(value, bool):
        raise _fail(field, value, "must be a non-negative integer id")
    s = str(value) if isinstance(value, int) else _require_str(value, field)
    if not _NUMERIC.fullmatch(s) or (maximum is not None and int(s) > maximum):
        raise _fail(field, value, "must be a non-negative integer id")
    return s


def record_id(value: object, *, field: str = "record_id") -> str:
    """A Porkbun record id (DNS record or URL forward): ASCII digits only."""
    return _numeric(value, field)


def label_id(value: object, *, field: str = "label_id") -> str:
    """A Porkbun label id: ASCII digits only."""
    return _numeric(value, field)


def key_tag(value: object, *, field: str = "key_tag") -> str:
    """A DNSSEC key tag: an integer 0-65535 (RFC 4034)."""
    return _numeric(value, field, maximum=65535)


def record_type(value: object, *, field: str = "type") -> str:
    """A DNS record type from :data:`RECORD_TYPES`; returned upper-case."""
    s = _require_str(value, field).upper()
    if s not in RECORD_TYPES:
        raise _fail(
            field, value, f"is not a Porkbun record type ({', '.join(sorted(RECORD_TYPES))})"
        )
    return s


def subdomain(
    value: object,
    *,
    field: str = "subdomain",
    allow_empty: bool = True,
    allow_wildcard: bool = True,
) -> str:
    """A record name relative to the zone: ``""`` (apex), ``www``,
    ``_acme-challenge``, ``_sip._tcp``, ``*`` or ``*.dev``.

    Dot-separated labels of letters, digits, ``-`` and ``_`` (1-63 each);
    ``*`` is accepted only as the whole leftmost label.
    """
    s = _require_str(value, field)
    if s == "":
        if allow_empty:
            return s
        raise _fail(field, value, "must not be empty")
    if len(s) > _MAX_NAME_LEN:
        raise _fail(field, value, "is too long")
    for i, label in enumerate(s.split(".")):
        if label == "*" and i == 0 and allow_wildcard:
            continue
        if not _NAME_LABEL.fullmatch(label):
            raise _fail(field, value, "may only contain DNS labels (letters, digits, '-', '_')")
    return s


def glue_host(value: object, *, field: str = "host") -> str:
    """The glue host's subdomain part (``ns1``); same grammar as
    :func:`subdomain`, but non-empty and without a wildcard."""
    return subdomain(value, field=field, allow_empty=False, allow_wildcard=False)


def check_path(path: str) -> None:
    """Refuse any API path that could resolve to a route other than the one
    it names. Called by :meth:`PorkbunClient.post` before credentials are
    attached, so it also covers call sites that do not use :func:`build`."""
    if (
        not isinstance(path, str)
        or not _SAFE_PATH.fullmatch(path)
        or _ENCODED_SEPARATOR.search(path)
        or any(seg in (".", "..") for seg in path.split("/"))
    ):
        raise PorkbunValidationError(message=f"refusing unsafe API path {path!r}", field="path")


def build(route: str, *segments: str) -> str:
    """Join a static ``route`` with validated dynamic ``segments``.

    ``build("/dns/retrieve", "example.com", "123")`` returns
    ``"/dns/retrieve/example.com/123"``. Each segment is percent-encoded
    (``/``, ``?``, ``#``, ``%``, ``\\`` and whitespace all become escapes);
    empty, ``.`` and ``..`` segments are refused outright because encoding
    leaves them unchanged.
    """
    parts = [route.rstrip("/")]
    for seg in segments:
        if not isinstance(seg, str) or seg in ("", ".", ".."):
            raise PorkbunValidationError(
                message=f"refusing path segment {seg!r} for {route}", field="path"
            )
        parts.append(quote(seg, safe="*"))
    path = "/".join(parts)
    check_path(path)
    return path
