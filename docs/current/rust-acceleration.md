# Native Rust Acceleration (`native/sentinel_vm/`, `native/proxy_pool_rs/` & `rust/`)

This repository uses Rust in three complementary ways to eliminate external runtime dependencies, handle high-concurrency network I/O cleanly, and accelerate hot CPU-bound Python paths while preserving 100% behavioral parity and pure-Python fallbacks:

1. **In-process Sentinel VM (`native/sentinel_vm/`)** — a compiled pure-Rust `cdylib` (`sms_tool/sentinel/runtime/sentinel_vm.dll`, loaded via `sms_tool/sentinel/native_ffi.py` and `sms_tool/sentinel/runner.py`) that executes OpenAI Sentinel PoW, Turnstile `dx`, Session Observer `so`, and single-authority `RequirementsToken` (`sdk.js getConfig()`) generation in-process with **zero Node.js runtime dependency**. Binary integrity is pinned by SHA-256 in `sms_tool/sentinel/bundle.py` (`NATIVE_LIB_SHA256`) and checked by `scripts/sentinel_asset_guard.py`.
2. **Async Tokio SOCKS5 Proxy Pool & Local Bridge (`native/proxy_pool_rs/`)** — a standalone `tokio` SOCKS5 listener and upstream relay binary (`proxy-pool-rs.exe`, `0 unsafe`, `~0.88 MB`) supporting SOCKS5 / HTTP-CONNECT upstreams, dynamic per-slot sticky SID credential overrides (`pin-<idx>.<b64url>`), split `routing` / `traffic` mutexes so active relays never contend on slot selection, two-hop `hop_proxy -> upstream` chaining across all HTTP/SOCKS5 combinations, `blocked_hosts` domain/subdomain rejection (SOCKS5 `0x02 REP_NOT_ALLOWED`), sliding-TTL sticky sessions, hysteresis health probing, and the `/stats` + `/health` + `/traffic` HTTP JSON endpoints matching `sms_tool/proxy/pool.py` and `sms_tool/proxy/bridge.py`, selectable via `scripts/start_proxy_pool.py --engine auto|rust|python` and `LocalProxyBridge(engine=...)` / `GPT_PROXY_BRIDGE_ENGINE=auto|rust|python`.
3. **Consolidated Domain PyO3 Extensions (`rust/*-rs/`)** — five consolidated domain Python extension crates (`sms-accounts-rs`, `sms-kernel-rs`, `sms-messaging-rs`, `sms-payment-rs`, `sms-registration-rs`) organizing 91 `rust-anything`-verified hot-path units and 204 functions under PyO3 `abi3-py39` (`0 unsafe`, static CRT with zero MinGW runtime DLL dependencies). Consolidating single-unit micro-crates into 5 domain `.pyd` binaries cuts compiled extension size from **223.9 MB to ~19.8 MB (-91.1%)** and loads 5 shared libraries instead of 89 while preserving per-unit `RUST_ANYTHING_UNIT_*` toggles.

## Consolidated `rust-anything` PyO3 Crates (5 Domain Crates · 91 Units · 204 Functions)

| Crate | Units | Functions | Recorded Cases | Safety |
| --- | ---: | ---: | ---: | --- |
| `rust/sms-accounts-rs/` | 23 units | 42 functions | 4,807 / 4,807 | 0 unsafe |
| `rust/sms-kernel-rs/` | 19 units | 54 functions | 7,899 / 7,899 | 0 unsafe |
| `rust/sms-messaging-rs/` | 10 units | 29 functions | 2,644 / 2,644 | 0 unsafe |
| `rust/sms-payment-rs/` | 19 units | 45 functions | 6,400 / 6,400 | 0 unsafe |
| `rust/sms-registration-rs/` | 20 units | 34 functions | 5,870 / 5,870 | 0 unsafe |

Total across all 5 domain crates (91 units): **27,620 / 27,620 recorded cases matched (0.0% fallback)**, **1729 / 1729 `rust-anything gate` checks passing**, **0 `unsafe` blocks**, and **0 external MinGW runtime DLL dependencies**. Upstream `rust-anything` 6.3.0 only accepts single-unit `bridge@1` manifests (the five shipped domain crates remain consolidated `.pyd` aggregates), so `python scripts/generate_unit_bridge_crates.py --clean` materialises git-ignored `rust/unit-bridge/<unit-name>/` views from the checked-in domain manifests, ports, and recorded cases for per-unit gating; `rust/unit-cases/<unit-name>.jsonl` overrides individual unit recordings when two units export the same function name (currently `playwright-proxy-rs`). All five domain crates share their `pyconv` (lazy `PyDict` conversion), `pyerr`, `pytext`, `jwt`, `proxy`, and `sanitize` (single compiled `sensitive_policy.json` engine with ASCII SIMD fast-path) modules through the internal workspace library crate `rust/sms-py-common/` (`0 unsafe`, zero cross-crate duplication, dead `js.rs`/`pynum.rs` removed); `sms-messaging-rs` shares HTML entity unescaping via `html_common.rs`; large JSON parsers (`protocol_payment` and `account_promotion_parse`) accept raw HTTP JSON text directly via `raw_json=True` + `py.detach` without intermediate Python `json.loads()` DOM materialization; and Python callers share `NATIVE_SCALAR_TYPES` from `sms_tool/kernel/native_loader.py`. The 1729 gate checks are 91 single-unit bridge crates × 19 checks (recorded cases plus default held-out fuzz); upstream `rust-anything` 6.3.0 only accepts single-unit `bridge@1` manifests, so `python scripts/generate_unit_bridge_crates.py --clean` materialises git-ignored `rust/unit-bridge/<unit-name>/` views from the checked-in domain manifests, ports, and recorded cases while the five shipped `.pyd` crates remain consolidated aggregates. `rust/unit-cases/<unit-name>.jsonl` overrides individual unit recordings when two units export the same function name (currently `playwright-proxy-rs`).

### Domain Coverage Breakdown

- **`rust/sms-kernel-rs/`** (`sms_kernel_rs`): `env_loader`, `error_classification`, `registration_policy`, `sanitize_text`, `operation_journal`, `token_telemetry`, `auth_headers`, `auth_wire`, `geo_payload_parse`, `http_client_parse`, `http_utils`, `tls_fingerprint`, `normalize_proxy_url`, `proxy_bridge_parse`, `proxy_edge_probe`, `proxy_health_rank`, `proxy_routing`, `proxy_screening`, `stage_proxy_key` (19 units · 54 functions).
- **`rust/sms-accounts-rs/`** (`sms_accounts_rs`): `account_2fa_reauth`, `account_identity`, `account_inspection`, `account_lifecycle`, `account_promotion_parse`, `account_promotion_url`, `account_recovery`, `account_scan_jwt`, `account_terminal`, `desktop_read_batch`, `liveness_parse`, `recovery_state_classify`, `wham_usage`, `session_builder`, `session_converter`, `session_refresh_parse`, `store_normalize`, `agent_identity_jwt`, `cpa_classify`, `sub2api_parse`, `codex_jwt`, `codex_oauth_jwt`, `codex_oauth_stage` (23 units · 42 functions).
- **`rust/sms-registration-rs/`** (`sms_registration_rs`): `account_stages_url`, `batch_proxy`, `registration_device_seed`, `registration_funnel`, `registration_quality`, `sentinel_device_check`, `sentinel_tokens`, `sentinel_client_digest`, `sentinel_runner_parse`, `auth_flow_steps`, `auth_password_step`, `browser_flow_decisions`, `browser_flow_dom`, `browser_flow_recovery`, `browser_flow_session`, `data_saver`, `playwright_proxy`, `captcha_config`, `profile_reclaim`, `browser_fingerprint_validate` (20 units · 34 functions).
- **`rust/sms-payment-rs/`** (`sms_payment_rs`): `batch_report_parse`, `capability_browser_parse`, `checkout_contract_parse`, `payment_capability_parse`, `payment_wire`, `pp_link_helpers`, `protocol_payment`, `qualification_batch_parse`, `qualification_parse`, `qualification_states`, `extract_server_parse`, `pay_link_normalize`, `team_trial`, `paypal_auth_queue`, `paypal_config_picker`, `paypal_dom`, `paypal_proxy_parse`, `paypal_proxy_rank`, `paypal_reverse_html` (19 units · 45 functions).
- **`rust/sms-messaging-rs/`** (`sms_messaging_rs`): `cfworker_html`, `gmail_html`, `icloud_html`, `imap_rfc822_parse`, `mail_otp`, `mailbox_parsers`, `nexsms_phone`, `phone_proxy`, `sms_code`, `smsbower_phone` (10 units · 29 functions).

Candidates benchmarked and deliberately left in Python (100% diff parity, but < 1.1× end-to-end speedup or tie due to PyO3 call-crossing cost on tiny dicts/strings/lists, or keyword-only harness mismatch): `kernel/promotion_states.py`, `transport/auth_state.py`, `session/converter.py::strip_unavailable`, `payment/checkout_contract.py::_collect_method_group`, `mailbox_icloud_url.py::{_api_payload_text,_walk_api_code,_decode_mail_body,_discover_spa_pickup_urls}`, `mailbox_gmail.py::_normalize_recipients`, `payment/pp_link_helpers.py::extract_paypal_approve_url`, `accounts/account_identity.py::_restore_session`, `accounts/account_recovery.py::_relogin_failure_shape`, `payment/qualification_states.py::{method_label,qualification_state_group}`, `browser/fingerprint_pool.py::{classify_proxy_org,_stable_index}`, `transport/auth_wire.py::_with_query_param`, `registration/batch_runner.py::_proxy_endpoint_group`, `importers/sub2api.py::_parse_name_list`, `kernel/env_loader.py::_decode_value`, `kernel/sanitizer.py::drop_sensitive_fields`, `proxy/screening.py::{score_probe_quality,evaluate_sample}`, `codex/sentinel.py::strip_cookie_names`, `accounts/account_lifecycle.py::_email_fuzzy_pattern`, `commands/accounts.py::_probe_reason_label`, `paypal/reverse_protocol.py::{extract_form_action,is_js_only_page}`, `accounts/wham_usage.py::format_wham_usage_label`, `payment/protocol_codec/money.py::expected_amount_minor`, `payment/protocol_codec/card.py::scrub_card_secrets`, `payment/protocol_codec/checkout.py::{submission_failure_detail,classify_stripe_outcome}`, `payment/capability_browser.py::_cookies_from_header`, `geo/resolver.py::_extract_asn`, `mailbox/pool_writer.py::_line_owner_email`, `payment/batch_report.py::unique_emails`, `paypal/protocol.py::{extract_ec_token,_mask_ba_token}`, `sentinel/runner.py::_impersonate_family`, `accounts/account_terminal.py::is_terminal_account_status`, `proxy/dynamic.py::_reason_token`, `store/accounts.py::_terminal_state_from`, `registration/policy.py::dead_end_reason`, and `paypal/config_picker.py::{_normalize_us_state,_sanitize_paypal_alias_local}`.

WPF / C# desktop frontend (`SmsWorkbench/` & `SmsWorkbench.Contracts/`) intentionally stays in C#/.NET 10: UI/MVVM/Dialog/Service/Interop modules are presentation & process orchestration (`keep`), and `SmsWorkbench.Contracts` pure helpers are already JIT-compiled by CoreCLR where `rust-anything`'s `dotnet-ffi` JSON-over-P/Invoke round-trip costs more than managed execution while adding native DLL packaging overhead.

## Runtime Switches & Graceful Fallback

Every accelerated Python module loads its unit submodule from its domain extension at import time and falls back cleanly to the pure-Python implementation if the compiled `_native.pyd` is absent (for example in a pure-Python CI checkout without a Rust build):

- `RUST_ANYTHING_MODE=old` (or `original`): force all 91 units onto their pure-Python implementations (used for differential testing and re-recording).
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
