# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **DNS tools accept fully qualified record names.** `create_dns_record`,
  `edit_dns_record`, `get_dns_records_by_name_type`,
  `edit_dns_records_by_name_type` and `delete_dns_records_by_name_type`
  normalise `name` / `subdomain` against the requested domain: for
  `example.com`, `www.example.com` becomes `www` and the apex `example.com`
  becomes the empty subdomain. Bare subdomains (`www`, `_acme-challenge`,
  `*`) pass through unchanged; a name qualified by a different zone sharing
  the zone's TLD (`www.other.com` for `example.com`) is rejected with a
  `PorkbunValidationError`.

## [0.6.2] — 2026-12-01

### Security
- **Path-segment validation for every tool that puts input in an API path.**
  Tools interpolated `domain`, `record_id`, `type`, `subdomain`, glue `host`,
  `label_id` and `key_tag` into the Porkbun URL path unchecked, and httpx
  resolves `.`/`..` segments when joining that path to the base URL. A crafted
  value could therefore send an authenticated call to a different endpoint,
  e.g. `list_dns_records(domain="../delete/example.com/123")` became
  `POST /dns/delete/example.com/123`, a delete issued from a read tool with no
  `reason` and no audit row. New `porkbun_mcp.paths` module:
  - strict validators: domain (IDNA 2008/UTS 46, LDH labels, A-label output),
    numeric `record_id` / `label_id`, `key_tag` 0-65535, record `type`
    allowlist (the 16 types in Porkbun's OpenAPI spec), DNS-label-only
    `subdomain` / `host`;
  - `paths.build()` percent-encodes each segment and refuses empty/dot segments;
  - `PorkbunClient.post()` refuses any path with a dot segment, `?`, `#`,
    backslash or encoded separator before attaching credentials.
  Invalid input returns `PorkbunValidationError` (a `PorkbunError`, so tools
  report it as a structured error); nothing is sent and no audit row is
  written. Control characters in a path argument previously escaped the tool
  wrapper as a raw `httpx.InvalidURL`; they are now a validation error.

### Changed
- Path arguments are normalised: domains are lower-cased and IDNs sent as
  their `xn--` A-label; a trailing dot is dropped; by-name-type `type` is
  upper-cased in the path. Audit rows record the normalised values.
- `bulk_create_dns_records` rejects an invalid `domain` once, up front,
  instead of failing every record.
- `idna>=3.15` is now a declared dependency (already present via httpx); the
  floor clears CVE-2024-3651 and its bypass CVE-2026-45409, both `idna.encode()`
  DoS on crafted input, which domain validation now feeds.

## [0.6.1] — 2026-10-06

### Fixed
- **The server starts again.** 0.6.0 (and `main` since the mcp v2 bump in #37,
  2026-09-15) could not start: `server.py` imported `mcp.server.fastmcp`, which
  mcp 2 removed, while `pyproject.toml` required `mcp>=2.2`. Every launch died
  with `ModuleNotFoundError` before the handshake. Ported to mcp 2's
  `mcp.server.mcpserver.MCPServer` (the server now also reports its version in
  `serverInfo`). CI stayed green throughout because no test imported
  `server.py`; two new tests close that gap:
  - `tests/test_server_import.py` imports the module, checks every registered
    tool against `docs/tool-catalog.md`, that every tool taking `reason`
    requires it, and that `__version__` matches `pyproject.toml`.
  - `tests/test_stdio_entrypoint.py` spawns the installed `porkbun-mcp` console
    script and completes an MCP `initialize` + `tools/list` over stdio,
    offline and without credentials.
- `__version__` said `0.4.0.dev0`; it now matches the package version.
- Tool counts: the README and tool catalog said 49; the server registers 48.
  `get_glue` was missing from `docs/tool-catalog.md`.

### Added
- **The first real approval kinds: DNS records (`approval_handlers.py`).** The
  journal could hold a pending action and a human could answer it; this is where
  an approved one actually calls Porkbun. `dns.create` and `dns.delete`, wired
  into the poller's `handlers()` (#50877). (Merged in #47 after the 0.6.0
  release commit, so it is not in the 0.6.0 wheel; this entry previously sat
  under 0.6.0.)

  The rule that makes `deny` honest: **a revert must run from the record
  alone**, because the poller may resolve an approval hours later from a process
  that restarted in between. So `dns.create`'s apply writes the new record id
  back into the payload (which the journal persists), and `dns.delete`'s payload
  has to carry the record's contents — an apply that would delete something it
  cannot put back **refuses before the call**, rather than after.

### Changed
- Python 3.14 added to the CI test matrix and the classifiers.
- `.pre-commit-config.yaml` ruff rev v0.16.0 → v0.16.10, back in step with the
  `ruff==0.16.10` dev pin (#50 bumped only the pin).
- Dependencies: `mcp>=2.3.0,<2.4.0` (#51); ruff 0.16.10 (#50); GitHub Actions
  pins (#49); transitive security floors in `requirements.txt` for
  httpx2/httpcore2/python-multipart (#48).

## [0.6.0] — 2026-09-29

### Added
- **Matrix approval surface + a runnable poller (`matrix_surface.py`,
  `approval_poller.py`) and its systemd unit.** The seam existed and was tested
  against files; this is the real transport. One message per action with the
  action id in the body, and **reactions as the answer** — ✅ approve, ❌ deny —
  because a reaction is a closed set the poller cannot misread, where a reply
  has to be parsed and can say anything.
  Partyline already runs the homeserver, so nothing new is stood up. The
  action-id to event-id map is on disk so a poller restart does not orphan a
  request already sitting in the room (#50877).
- **Approval surface and poller (`approval_surface.py`), behind no tool yet.**
  The engine can hold a pending action and project its effect; this is how a
  human answer reaches it. The point is that **neither side blocks**: the agent
  submits and carries on, and a separate poller process posts the request and
  applies or denies it later. The fleet's existing `matrix_await_approval`
  blocks the session, which is exactly the limitation this removes.
  The Matrix call sits behind an `ApprovalSurface` Protocol, so resolution is
  testable offline and swapping the transport does not touch it (#50877).
  12 offline tests.

### Added
- **Async approval engine (`approval.py`), behind no tool yet.** A mutating call
  can be *submitted* instead of executed: it becomes a `PENDING` record whose
  effect is projected onto reads, so an unattended run is not blocked waiting on
  a human. The projection is a pure replay of the journal, so denying an action
  that never reached the provider costs nothing — drop the record, replay again.
  Where the provider may already have committed, `mark_unknown()` keeps the
  record and a reconciliation warning rather than leaving a clean journal that
  reads as "never happened".
  Pattern from Cloudflare OS's Gatekeepers, reimplemented without any
  Cloudflare dependency (#50877). 11 offline tests.

### Changed
- ruff is now **pinned** rather than floating. The lint job ran `pip install ruff`
  (unpinned), the `dev` extra said `ruff>=0.5.0`, and pre-commit pinned `v0.15.11`
  — three gates, three different linters. A ruff release that adds default rules
  then reddens the repo on a day nobody touched it. All three are now `0.16.0`,
  and the lint job installs `-e '.[dev]'` so there is one source of truth.

### Fixed
- **Network errors surface as `PorkbunAPIError`.** httpx exceptions
  (`ConnectError`, `ReadTimeout`, …) from the underlying transport are now
  wrapped in `PorkbunAPIError(status_code=0)` instead of propagating raw
  to the MCP framework (#47983).
- **Transient 5xx retries for reads.** `PorkbunClient.post()` gained a
  keyword-only `idempotent` flag; read-style endpoints (retrieve/get/list/
  check/ping — 22 call sites) now retry 502/503/504 with exponential
  backoff. Mutations are never retried on 5xx to avoid double-applying
  behind a failing gateway (#47984).
- **`PorkbunRateLimit.retry_after_seconds`** now carries the last known
  `Retry-After` value after retry exhaustion instead of `0.0` (#47985).
- **Audit failures are logged.** JSONL write errors, external emit-binary
  launch failures, and non-zero emit-binary exits now `log.warning` on the
  `porkbun_mcp.audit` logger instead of being silently swallowed; mutations
  still never block on audit problems (#47987, #47988).

### Security
- **Audit payloads no longer visible in the process table.** The external
  audit handler is invoked with `--payload -` and the JSON piped via
  stdin, so payloads (e.g. TXT verification secrets) never appear in
  `/proc/PID/cmdline`. The handler binary must support the `-` stdin
  convention (`inkwell-emit` does as of its 2026-07-05 update) (#47986).

## [0.5.0] — 2026-06-10

### Added
- **TTL disk cache for pricing tools.** `get_pricing`, `get_pricing_for_tld`,
  and `list_supported_tlds` now read through a disk cache at
  `$XDG_CACHE_HOME/porkbun-mcp/pricing.json` (default
  `~/.cache/porkbun-mcp/pricing.json`). 24h TTL, configurable via
  `PORKBUN_PRICING_CACHE_TTL` (seconds, `0` disables). All three tools
  gain a `force_refresh` parameter. Corrupt/unwritable cache falls back
  to live fetch; writes are atomic (`os.replace`). 23 new tests.
- **Pluggable audit handler.** Audit output is now configurable via
  `PORKBUN_MCP_AUDIT_HANDLER` env var: `"jsonl"` (default, writes to
  `~/.local/share/porkbun-mcp/audit.jsonl`), an absolute path to an
  external binary, or `"none"` to disable.

### Security
- Bump `mcp` SDK pin to `>=1.23.0,<1.24.0` to clear three high-severity
  advisories on the prior `<1.9.0` pin.

## [0.4.0] — 2026-05-11

### Added
- **Domain registration, renewal, and transfer tools.** `register_domain`,
  `renew_domain`, `transfer_domain`, `get_transfer_status`, `list_transfers`.
- **Email hosting tools.** `set_email_password`, `request_api_key`,
  `retrieve_api_key`.
- **Marketplace tools.** `get_marketplace`, `add_label`, `remove_label`,
  `list_labels`, `create_invite`, `get_invite_status`.

## [0.3.0] — 2026-05-08

### Added
- **URL forwarding tools.** `add_url_forward`, `get_url_forwarding`,
  `delete_url_forward`.
- **Glue record tools.** `create_glue`, `get_glue`, `update_glue`,
  `delete_glue`.
- **Nameserver tools.** `get_name_servers`, `update_name_servers`,
  `update_auto_renew`.

## [0.2.0] — 2026-05-06

### Added
- **DNS mutation tools.** `create_dns_record`, `edit_dns_record`,
  `delete_dns_record`, `bulk_create_dns_records`,
  `edit_dns_records_by_name_type`, `delete_dns_records_by_name_type`.
- **DNSSEC tools.** `create_dnssec_record`, `delete_dnssec_record`.
- **Domain management.** `get_domain`, `get_api_settings`.
- Audit emit for all mutation tools with `reason` parameter.

## [0.1.0] — 2026-05-04

### Added
- Initial release: 16 read-only tools across 6 modules.
- `account.py`: `ping`, `get_pricing`, `get_account_balance`,
  `check_availability`, `check_bulk_availability`, `get_pricing_for_tld`,
  `list_supported_tlds`.
- `domains.py`: `list_domains`, `get_url_forwarding`, `list_labels`.
- `dns.py`: `list_dns_records`, `get_dns_record`, `get_dns_records_by_name_type`.
- `dnssec.py`: `get_dnssec_records`.
- `ssl.py`: `get_ssl_bundle`.
- `nameservers.py`: `get_name_servers`.
- FastMCP stdio server with env-var configuration.
- 37 unit tests.
