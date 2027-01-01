# Native Rust Acceleration (`native/sentinel_vm/`, `native/proxy_pool_rs/` & `rust/`)

This repository uses Rust in three complementary ways to eliminate external runtime dependencies, handle high-concurrency network I/O cleanly, and accelerate hot CPU-bound Python paths while preserving 100% behavioral parity and pure-Python fallbacks:

1. **In-process Sentinel VM (`native/sentinel_vm/`)** — a compiled pure-Rust `cdylib` (`sms_tool/sentinel/runtime/sentinel_vm.dll`, loaded via `sms_tool/sentinel/native_ffi.py` and `sms_tool/sentinel/runner.py`) that executes OpenAI Sentinel PoW, Turnstile `dx`, Session Observer `so`, and single-authority `RequirementsToken` (`sdk.js getConfig()`) generation in-process with **zero Node.js runtime dependency**. Binary integrity is pinned by SHA-256 in `sms_tool/sentinel/bundle.py` (`NATIVE_LIB_SHA256`) and checked by `scripts/sentinel_asset_guard.py`.
2. **Async Tokio SOCKS5 Proxy Pool & Local Bridge (`native/proxy_pool_rs/`)** — a standalone `tokio` SOCKS5 listener and upstream relay binary (`proxy-pool-rs.exe`, `0 unsafe`, `~0.95 MB`) supporting SOCKS5 / HTTP-CONNECT upstreams (including `https://` TLS-to-proxy upstreams and hops via `native-tls`), dynamic per-slot sticky SID credential overrides (`pin-<idx>.<b64url>`), split `routing` / `traffic` mutexes so active relays never contend on slot selection, two-hop `hop_proxy -> upstream` chaining across all HTTP/SOCKS5/HTTPS combinations, `blocked_hosts` domain/subdomain rejection (SOCKS5 `0x02 REP_NOT_ALLOWED`), sliding-TTL sticky sessions, hysteresis health probing (tunnel check, or the native TLS edge probe `--health-edge-probe` → `health_edge_probe` config field mirroring `sms_tool/proxy/edge_probe.py`), and the `/stats` + `/health` + `/traffic` HTTP JSON endpoints shared with `sms_tool/proxy/bridge.py` via `bridge_native.py` (the Python `pool.py` and asyncio relay were removed on 2026-12-24); selectable via `scripts/start_proxy_pool.py --engine auto|rust` and `LocalProxyBridge` / `GPT_PROXY_BRIDGE_ENGINE=auto|rust`.
3. **Consolidated Domain PyO3 Extensions (`rust/*-rs/`)** — five consolidated domain Python extension crates (`sms-accounts-rs`, `sms-kernel-rs`, `sms-messaging-rs`, `sms-payment-rs`, `sms-registration-rs`) organizing 89 `rust-anything`-verified hot-path units and 202 functions under PyO3 `abi3-py39` (`0 unsafe`, static CRT with zero MinGW runtime DLL dependencies). Consolidating single-unit micro-crates into 5 domain `.pyd` binaries cuts compiled extension size from **223.9 MB to ~19.8 MB (-91.1%)** and loads 5 shared libraries instead of 89 while preserving per-unit `RUST_ANYTHING_UNIT_*` toggles.

## Consolidated `rust-anything` PyO3 Crates (5 Domain Crates · 89 Units · 202 Functions)

| Crate | Units | Functions | Recorded Cases | Safety |
| --- | ---: | ---: | ---: | --- |
| `rust/sms-accounts-rs/` | 21 units | 40 functions | 5,979 / 5,979 | 0 unsafe |
| `rust/sms-kernel-rs/` | 20 units | 52 functions | 9,693 / 9,693 | 0 unsafe |
| `rust/sms-messaging-rs/` | 10 units | 32 functions | 4,498 / 4,498 | 0 unsafe |
| `rust/sms-payment-rs/` | 19 units | 45 functions | 6,561 / 6,561 | 0 unsafe |
| `rust/sms-registration-rs/` | 19 units | 33 functions | 6,629 / 6,629 | 0 unsafe |

Total across all 5 domain crates (89 units): **33,360 / 33,360 recorded cases matched (0.0% fallback)**, **1691 / 1691 `rust-anything gate` checks passing**, **0 `unsafe` blocks**, and **0 external MinGW runtime DLL dependencies**. Upstream `rust-anything` 6.3.0 only accepts single-unit `bridge@1` manifests (the five shipped domain crates remain consolidated `.pyd` aggregates), so `python scripts/generate_unit_bridge_crates.py --clean` materialises git-ignored `rust/unit-bridge/<unit-name>/` views from the checked-in domain manifests, ports, and recorded cases for per-unit gating; `rust/unit-cases/<unit-name>.jsonl` overrides individual unit recordings when two units export the same function name (currently `playwright-proxy-rs`). All five domain crates share their `pyconv` (lazy `PyDict` conversion), `pyerr`, `pytext`, `jwt`, `proxy`, and `sanitize` (single compiled `sensitive_policy.json` engine with ASCII SIMD fast-path) modules through the internal workspace library crate `rust/sms-py-common/` (`0 unsafe`, zero cross-crate duplication, dead `js.rs`/`pynum.rs` removed; `jwt_claims_value` and the shared `mailbox_pool` line grammar live there too); `sms-messaging-rs` shares HTML entity unescaping via `html_common.rs`; large JSON parsers (`protocol_payment` and `account_promotion_parse`) accept raw HTTP JSON text directly via `raw_json=True` + `py.detach` without intermediate Python `json.loads()` DOM materialization; and Python callers share `NATIVE_SCALAR_TYPES` from `sms_tool/kernel/native_loader.py`. The 1691 gate checks are 89 single-unit bridge crates × 19 checks (recorded cases plus default held-out fuzz); upstream `rust-anything` 6.3.0 only accepts single-unit `bridge@1` manifests, so `python scripts/generate_unit_bridge_crates.py --clean` materialises git-ignored `rust/unit-bridge/<unit-name>/` views from the checked-in domain manifests, ports, and recorded cases while the five shipped `.pyd` crates remain consolidated aggregates. `rust/unit-cases/<unit-name>.jsonl` overrides individual unit recordings when two units export the same function name (currently `playwright-proxy-rs`).

### Domain Coverage Breakdown

- **`rust/sms-kernel-rs/`** (`sms_kernel_rs`): `env_loader`, `error_classification`, `registration_policy`, `sanitize_text`, `operation_journal`, `token_telemetry`, `auth_headers`, `auth_wire`, `geo_payload_parse`, `http_client_parse`, `http_utils`, `tls_fingerprint`, `normalize_proxy_url`, `proxy_bridge_parse`, `proxy_edge_probe`, `proxy_health_rank`, `proxy_routing`, `proxy_screening`, `stage_proxy_key`, `cookie_header` (20 units · 52 functions).
- **`rust/sms-accounts-rs/`** (`sms_accounts_rs`): `account_2fa_reauth`, `account_identity`, `account_inspection`, `account_lifecycle`, `account_promotion_parse`, `account_promotion_url`, `account_recovery`, `account_scan_jwt`, `account_terminal`, `desktop_read_batch`, `liveness_parse`, `recovery_state_classify`, `session_builder`, `session_converter`, `session_refresh_parse`, `store_normalize`, `agent_identity_jwt`, `sub2api_parse`, `codex_jwt`, `codex_oauth_jwt`, `codex_oauth_stage` (21 units · 40 functions).
- **`rust/sms-registration-rs/`** (`sms_registration_rs`): `account_stages_url`, `batch_proxy`, `registration_device_seed`, `registration_funnel`, `registration_quality`, `sentinel_device_check`, `sentinel_tokens`, `sentinel_client_digest`, `sentinel_runner_parse`, `auth_flow_steps`, `auth_password_step`, `browser_flow_decisions`, `browser_flow_dom`, `browser_flow_recovery`, `browser_flow_session`, `data_saver`, `playwright_proxy`, `captcha_config`, `profile_reclaim` (19 units · 33 functions).
- **`rust/sms-payment-rs/`** (`sms_payment_rs`): `batch_report_parse`, `capability_browser_parse`, `checkout_contract_parse`, `payment_capability_parse`, `payment_wire`, `pp_link_helpers`, `protocol_payment`, `qualification_batch_parse`, `qualification_parse`, `qualification_states`, `extract_server_parse`, `pay_link_normalize`, `team_trial`, `paypal_auth_queue`, `paypal_config_picker`, `paypal_dom`, `paypal_proxy_parse`, `paypal_reverse_html`, `upi_extract` (19 units · 45 functions).
- **`rust/sms-messaging-rs/`** (`sms_messaging_rs`): `cfworker_html`, `gmail_html`, `icloud_html`, `imap_rfc822_parse`, `mail_otp`, `mailbox_parsers`, `nexsms_phone`, `phone_proxy`, `sms_code`, `smsbower_phone` (10 units · 32 functions).

Candidates benchmarked and deliberately left in Python (100% diff parity, but < 1.1× end-to-end speedup or tie due to PyO3 call-crossing cost on tiny dicts/strings/lists, or keyword-only harness mismatch): `kernel/promotion_states.py`, `transport/auth_state.py`, `session/converter.py::strip_unavailable`, `payment/checkout_contract.py::_collect_method_group`, `mailbox_icloud_url.py::{_api_payload_text,_walk_api_code,_decode_mail_body,_discover_spa_pickup_urls}`, `mailbox_gmail.py::_normalize_recipients`, `payment/pp_link_helpers.py::extract_paypal_approve_url`, `accounts/account_identity.py::_restore_session`, `accounts/account_recovery.py::_relogin_failure_shape`, `payment/qualification_states.py::{method_label,qualification_state_group}`, `browser/fingerprint_pool.py::{classify_proxy_org,_stable_index}`, `transport/auth_wire.py::_with_query_param`, `registration/batch_runner.py::_proxy_endpoint_group`, `importers/sub2api.py::_parse_name_list`, `kernel/env_loader.py::_decode_value`, `kernel/sanitizer.py::drop_sensitive_fields`, `proxy/screening.py::{score_probe_quality,evaluate_sample}`, `codex/sentinel.py::strip_cookie_names`, `accounts/account_lifecycle.py::_email_fuzzy_pattern`, `commands/accounts.py::_probe_reason_label`, `paypal/reverse_protocol.py::{extract_form_action,is_js_only_page}`, `accounts/wham_usage.py::format_wham_usage_label`, `payment/protocol_codec/money.py::expected_amount_minor`, `payment/protocol_codec/card.py::scrub_card_secrets`, `payment/protocol_codec/checkout.py::{submission_failure_detail,classify_stripe_outcome}`, `payment/capability_browser.py::_cookies_from_header`, `geo/resolver.py::_extract_asn`, `mailbox/pool_writer.py::_line_owner_email`, `payment/batch_report.py::unique_emails`, `paypal/protocol.py::{extract_ec_token,_mask_ba_token}`, `sentinel/runner.py::_impersonate_family`, `accounts/account_terminal.py::is_terminal_account_status`, `proxy/dynamic.py::_reason_token`, `store/accounts.py::_terminal_state_from`, `registration/policy.py::dead_end_reason`, and `paypal/config_picker.py::{_normalize_us_state,_sanitize_paypal_alias_local}`.

**Retired after measuring (2026-12-20):** `browser-fingerprint-validate-rs`
(`browser/fingerprint_pool.py::validate_browser_profile`) recorded a **0.5×**
speedup — the PyO3 crossing plus the `list[str]` return cost more than the
validation itself — so the unit and its 36 recorded cases were removed and the
function is Python-only again (see `scan-2026-12-20-deep-module-upgrade-and-rust-units.md` §3.2).

WPF / C# desktop frontend (`SmsWorkbench/` & `SmsWorkbench.Contracts/`) intentionally stays in C#/.NET 10: UI/MVVM/Dialog/Service/Interop modules are presentation & process orchestration (`keep`), and `SmsWorkbench.Contracts` pure helpers are already JIT-compiled by CoreCLR where `rust-anything`'s `dotnet-ffi` JSON-over-P/Invoke round-trip costs more than managed execution while adding native DLL packaging overhead.

### 2027-01-02 wave: units retired, added and re-measured

- **Retired (no production caller)**: `cpa-classify-rs` (`classify_cpa_auth_file`;
  `refresh_cpa_quota_statuses` derives status from the probe instead) and the
  `proxy_for_country_template` export of `pp-link-helpers-rs` (its callers now go
  through `proxy.entry.retarget_region`). Their Python wrappers and tests were
  deleted with them.
- **Extended**: `cfworker-html-rs` gained `_message_recipients` (90 µs on a
  20-recipient message) and `_emails_from_value`; the shared Python `re.I`
  `[a-z]` extras (U+0130/U+0131) are spelled out in the Rust pattern so the
  match set is identical.
- **Added**: `cookie-header-rs` (`sms-kernel-rs`) ships `session_token_from_cookie`
  only — `cookie_pairs` measured 1.5× *slower* across the bridge and stays pure
  Python; `upi-extract-rs` (`sms-payment-rs`) ships `_upi_scrape_page_identity`
  (1.2× on 18 KB pages) and `_upi_collect_urls` (1.1×); its three payload-walking
  exports (`_upi_find_submission_attempt`, `_upi_extract_payment_amount`,
  `_upi_scan_free_trial`) measured slower than the Python walk once the JSON
  crossing is paid and were dropped before shipping.
- **Re-measured**: `qualification-parse-rs` 1.2× (kept). `proxy-screening-rs`
  corpus grew 137 → 267 cases (real org/ISP/asn/privacy shapes), so every unit
  now records ≥150 cases.
- **Single owner for recorded facts**: `cases.jsonl` (plus
  `rust/unit-cases/<unit>.jsonl`) owns case counts and the manifest `speedup`
  field owns the unit speedup; `tests/governance/test_rust_stats_consistency.py`
  now fails when a manifest `cases` count or a `Unit speedup` doc-table row
  drifts from them.

### Known limits and recorded decisions (2027-01-02)

- **UPI payload walkers stay in Python**: `_upi_find_submission_attempt`
  (11× slower across the bridge), `_upi_extract_payment_amount` (2.0×) and
  `_upi_scan_free_trial` (1.1×) lose to the Python walk because serialising the
  whole Stripe init payload costs more than the traversal itself. Moving them
  would need a batch API that takes one payload per call site — the current
  call sites parse one init response per link, so there is nothing to batch.
- **`cookie_pairs` stays in Python** (1634 ns vs 2456 ns across the bridge):
  small header strings do not repay the crossing; only
  `session_token_from_cookie` is shipped. Both functions now agree on Unicode
  decimal digits (`٣`, `１`, …) and on `isdigit`-only characters (`²`, circled
  digits) raising `ValueError`, pinned by `test_wave25_rust_parity.py`.
- **`_upi_scrape_page_identity` (1.2×) is corpus-size sensitive**: the 1.2×
  figure comes from the 18 KB page recorded in the corpus; a much smaller page
  would drop near the threshold.
- **`proxy-screening-rs::aggregate_by_asn` corpus** (2027-01-02, closed): the
  function now accepts the `ScreeningSample.to_dict()` mapping form as well as
  the dataclass, in both Python (`_as_sample`) and the Rust port (`field()` reads
  `get_item` on a dict, `getattr` on an object), so the JSON recorder can drive
  it: 212 recorded cases (only 2 of them the `AttributeError` paths) replaced the
  old 16. Recording them exposed a real nondeterminism in the Python fallback —
  `max(set(isps), key=isps.count)` broke ISP ties by string-hash order
  (per-process `PYTHONHASHSEED`); it is now first-seen, which is also what the
  Rust port always did.
- **Measured at real payload sizes, still not worth porting** (2027-01-02):
  the three UPI walkers that were dropped before shipping lose by *more* at the
  sizes actually seen — the runtime's own request dumps (`runtime/upi_dumps/`,
  1,351 files) have a median of 305 B and a p75 of 613 B, where the JSON
  crossing dominates a few hundred nanoseconds of Python. `_upi_scrape_page_identity`
  was re-measured across page sizes instead of trusting the 18 KB sample:
  1.25× at 308 B, 1.10× at 1 KB, 1.23× at 2 KB, 1.18× at 3 KB, 1.07× at 6 KB,
  1.10× at 18 KB (warm regex caches) — it stays above the 1.1× threshold from
  300 B up, so the export keeps shipping.
- **`transport/http_utils.py::_extract_workspace_id` measured, stays Python**
  (2027-01-02): 6.6 µs on the cookie path, 2.1 µs on a 0.6 KB page and 12.8 µs
  on a 14 KB page — below the ~10 µs crossing threshold for the realistic
  shapes, and it reads `session.cookies` (an object the JSON recorder cannot
  build), so a port would have no parity corpus either.
- **`openai_auth_headers` remaining cost** (2027-01-02): 15.2 µs per request
  (was 34.5 µs before the 2026-12-20 micro-opts). One `supported_impersonations()`
  call per request accounts for ~6 µs: ~2.2 µs is the live `configured_backend()`
  config read (must stay live for hot reload) and the rest is the set build. The
  wreq branch no longer copies the ~100-entry preset map per name
  (`_wreq_profile_map_view`). Caching the set itself would need a config-version
  key and would break the tests that patch `wreq_module`, so it stays as is.
- **wreq TLS extension permutation** (2027-01-02, closed): the per-account
  order now feeds both stacks from the one derivation in
  `transport/tls_fingerprint.py` — `curl_cffi` as `CurlOpt.TLS_EXTENSION_ORDER`,
  `wreq` as `TlsOptions(extension_permutation=[ExtensionType...])` through
  `WREQ_EXTENSION_MEMBERS`. Measured against `tls.peet.ws` on wreq 0.13.1:
  preset `6f7889b9…`, seed-a `3bff4f44…`, seed-b `d5c2800d…`, seed-a again
  `3bff4f44…` (per-account, stable), all HTTP 200. The same round fixed the
  wreq adapter itself: `default_headers=False` is a **request** option in wreq,
  not a client one, so `WreqSession(...)` raised
  `TypeError: unexpected keyword argument 'default_headers'` on 0.13.1 and the
  backend could not build a session at all.
- **WPF**: the payment idempotency ledger is reachable from the desktop
  (`PaymentBatchWindow` → "查询支付对账台账" / "结案") via the same
  `--desktop-ipc --payment-operation list|resolve` contract the CLI exposes.

## Runtime Switches & Graceful Fallback

Every accelerated Python module loads its unit submodule from its domain extension at import time and falls back cleanly to the pure-Python implementation if the compiled `_native.pyd` is absent (for example in a pure-Python CI checkout without a Rust build):

- `RUST_ANYTHING_MODE=old` (or `original`): force all 89 units onto their pure-Python implementations (used for differential testing and re-recording).
- `RUST_ANYTHING_MODE=new` (or `rust`): require native extensions to load and raise immediately on import error.
- Per-unit override: `RUST_ANYTHING_UNIT_<UNIT>=old|new` (for example `RUST_ANYTHING_UNIT_PROTOCOL_PAYMENT=old`, `RUST_ANYTHING_UNIT_REGISTRATION_DEVICE_SEED=old`, `RUST_ANYTHING_UNIT_REGISTRATION_QUALITY=old`, `RUST_ANYTHING_UNIT_SENTINEL_DEVICE_CHECK=old`, `RUST_ANYTHING_UNIT_NORMALIZE_PROXY_URL=old`, `RUST_ANYTHING_UNIT_SANITIZE_TEXT=old`).

## Verification & Build Commands

```powershell
# Native Sentinel VM unit tests
cargo test --manifest-path native/sentinel_vm/Cargo.toml --release

# Native Tokio SOCKS5 Proxy Pool tests & build
cargo test --manifest-path native/proxy_pool_rs/Cargo.toml --release
cargo build --manifest-path native/proxy_pool_rs/Cargo.toml --release

# Static + Cargo type/borrow check across all 5 consolidated PyO3 crates
python scripts/rust_crates_guard.py --cargo-check

# Rebuild all 5 consolidated PyO3 .pyd binaries on Windows
$env:PYO3_PYTHON = (Resolve-Path .venv\Scripts\python.exe).Path
$env:RUSTFLAGS = "-C target-feature=+crt-static"
cargo build --manifest-path rust/Cargo.toml --release --workspace

# Dual-mode Python vs Rust parity & single-source-of-truth tests
python -m pytest -q tests/governance/test_rust_stats_consistency.py tests/governance/test_proxy_screening_rust_parity.py tests/governance/test_html_extractors_rust_parity.py tests/governance/test_protocol_payment_rust_parity.py tests/governance/test_wave*_rust_parity.py

# Regenerate disposable single-unit bridge crates and run the upstream gate per unit
$env:PYO3_PYTHON = (Resolve-Path .venv\Scripts\python.exe).Path
$env:RUST_ANYTHING_PYTHON = $env:PYO3_PYTHON
python scripts/generate_unit_bridge_crates.py --clean
Get-ChildItem rust\unit-bridge\*-rs | ForEach-Object { rust-anything gate $_.FullName }
```

## Speedup threshold and re-measured low-multiplier units (2026-12-20)

**Threshold:** a Rust unit is only kept on the native path when its end-to-end
measurement (`rust-anything bench`, crossing included) is **≥ 1.1× faster** than
the Python original. Units/functions at or below ~1.0–1.1× should be
retired/optimized rather than kept as "free" acceleration, because the PyO3
crossing dominates the gain.

The 16 units historically recorded at 1.2–1.7× were re-measured with
`rust-anything bench rust/unit-bridge/<unit>` (machine: 12 cores, Windows):

| Unit | Function(s) | Unit speedup | Verdict |
| --- | --- | --- | --- |
| `wham-usage-rs` | `parse_wham_usage` | 1.1× | **retired 2026-12-20 → pure Python** |
| `env-loader-rs` | `_parse_lines` | 1.4× | keep |
| `proxy-edge-probe-rs` | `classify_edge_response` 1.3×; `classify_edge_challenge` 1.1× slower | 1.3× | keep `classify_edge_response`; **`classify_edge_challenge` retired 2026-12-20 → pure Python** |
| `stage-proxy-key-rs` | `proxy_key` | 1.5× | keep |
| `tls-fingerprint-rs` | `permute_extension_order` | 1.4× | keep |
| `proxy-routing-rs` | 5/7 ≥1.1× (`parse_lane_proxy_pool` 1.8×, `canonical_lane_pool` 1.3×, `canonical_payment_pools` 1.3–1.8×, `proxy_pool_for` 2.8–3.0×, `legacy_mailbox_proxy_candidates` 1.4–1.6×); `proxy_affinity` 1.03–1.1× slower, `_endpoint_matches` 1.3–1.5× slower | 1.3–1.4× | keep 5 faster functions; **`proxy_affinity` / `_endpoint_matches` retired 2026-12-20 → pure Python** |
| `phone-proxy-rs` | `_api_url_for_region` | 1.5× | keep |
| `paypal-proxy-rank-rs` | `rank_stage_proxies_json` | 1.2× | **retired 2026-12-20 → pure Python** |
| `pp-link-helpers-rs` | `normalize_proxy_template` 1.4×, `is_paypal_ba_approve_url` 1.3× | 1.4× | keep; `proxy_for_country_template` **retired 2027-01-02 (no production caller)** |
| `qualification-parse-rs` | `parse_method_selection` | 1.2× | keep (re-measured 2027-01-02: 1.2×) |
| `qualification-states-rs` | `qualification_state` 1.9×, `qualification_label` 2.2× | 2.0× | keep |
| `browser-flow-decisions-rs` | `needs_chat_base_navigation` | 1.5× | keep |
| `registration-quality-rs` | `_aggregate_progress_jsonl` | 1.6× | keep |
| `sentinel-device-check-rs` | `_validate_sentinel_device_payload` | 1.9× | keep |
| `sentinel-runner-parse-rs` | `_impersonate_version` | 1.5× | keep |
| `cpa-classify-rs` | `classify_cpa_auth_file` | 2.5× | **retired 2027-01-02: no production caller** |
| `cookie-header-rs` | `session_token_from_cookie` 1.7× | 1.7× | keep; `cookie_pairs` **not shipped 2027-01-02 (1.5× slower across the bridge)** |
| `upi-extract-rs` | `_upi_scrape_page_identity` 1.2×, `_upi_collect_urls` 1.1× | 1.2× | keep 2; `_upi_find_submission_attempt` / `_upi_extract_payment_amount` / `_upi_scan_free_trial` **not shipped 2027-01-02 (payload conversion slower than the Python walk)** |

The **Unit speedup** column is the single recorded value per unit: it is mirrored
verbatim from `speedup` in `rust/*-rs/rust-anything.json`, and
`tests/governance/test_rust_stats_consistency.py` fails when the two disagree.
Retired rows keep their last measurement for the record and are exempt.

### Corpus expansion (2026-12-20, §3.3)

Low-case units were re-recorded with `RUST_ANYTHING_MODE=old rust-anything
record rust/unit-bridge/<unit> --count 60|150` (old + new merged, deduped) and
re-gated. Total recorded cases rose from **28,430 to 33,360**:

- expanded: `account-promotion-parse-rs` (5→185), `geo-payload-parse-rs`
  (6→165), `imap-rfc822-parse-rs` (12→222), `proxy-health-rank-rs` (14→231),
  `recovery-state-classify-rs` (17→114), `auth-wire-rs` (25→96),
  `account-inspection-rs` (39→140), `data-saver-rs` (47→321),
  `account-recovery-rs` (53→225), `sms-code-rs` (58→216), `http-utils-rs`
  (76→235), `session-converter-rs` (137→423), `cfworker-html-rs` (127→413),
  `registration-funnel-rs` (139→319), `checkout-contract-parse-rs` (95→181),
  `sentinel-tokens-rs` (98→306), `proxy-routing-rs` (93→1133),
  `paypal-proxy-rank-rs` (142→292).
- Real Rust port divergences exposed by the new corpora and fixed:
  `account_promotion_parse::extract_personal_account_id` and
  `geo_payload_parse::extract_asn` now raise `AttributeError: '<type>' object has
  no attribute 'items'/'get'` for non-mapping input (matching Python's fallback);
  `proxy_routing::endpoint_matches` raises the same AttributeError for a
  non-mapping affinity; `cfworker_html::_normalize_cfworker_messages` treats any
  falsy `messages` (0/False/""/None) as empty like `messages or ()`.
- Remaining low-case units: only `proxy-screening-rs` (137) is still below 150
  recordings (the 2026-12-20 backlog for `gmail-html-rs` 233, `pay-link-normalize-rs`
  166, `cpa-classify-rs` (retired 2027-01-02) and the two shared
  `_playwright_proxy` units was closed in §17 A3).

### Duplicate export consolidation (§3.5)

- `_jwt_claims` (2 units: `agent-identity-jwt-rs`, `codex-jwt-rs`): unified on
  `sms_py_common::jwt::jwt_claims_value`; both ports are now thin wrappers.
- `_playwright_proxy` (3 units) already share the low-level parsers in
  `sms_py_common::proxy`, but their Python contracts intentionally differ
  (strict `urlsplit` for payment capability, normalized `socks5h→socks5` for
  browser session, `urlparse` + `bypass=127.0.0.1,localhost` for captcha solver),
  so they stay three named wrappers over shared primitives.
- `_parse_mailbox_pool_text` (desktop-read-batch vs mailbox-parsers): the line
  grammar now lives once in `sms_py_common::mailbox_pool` (`ParsedPoolLine`,
  `PoolParseEvent`, `parse_mailbox_pool_text`, `parse_mailbox_pool_line`,
  `parse_mailbox_password_text`); both unit ports are thin delegates/adapters
  (`dict` rows for desktop vs tuple rows for mailbox parsers). Both gates pass
  against their recorded corpora (344 and 323 cases).

### proxy-routing: lane-pool ownership (2026-12-30)

`proxy_pool_for` and its Rust port grew `declared_lane_pool` / `lane_pool_aliases`
so the health lanes (`liveness` / `relogin` / `promotion`) read the pool the
`protocol_registration` lane declares instead of restating it in
`account_health.proxies.liveness_pool` / `.promotion_pool`. The Python body in
`sms_tool/proxy/routing.py` and `rust/sms-kernel-rs/src/units/proxy_routing/port.rs`
were changed together, because `_NATIVE_PROXY_POOL_FOR` short-circuits the Python
path whenever the `.pyd` is built. `rust-anything gate rust/unit-bridge/proxy-routing-rs`
still reports 748/748 recorded cases plus 112 fresh and 150 perturbed inputs
matching — the change moves no recorded outcome, it only adds an owner lookup
that the recorded configs never reach.
