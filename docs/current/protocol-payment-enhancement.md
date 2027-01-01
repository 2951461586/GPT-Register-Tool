# Protocol Payment Architecture

> **Scope.** 现行契约。设计提案与改动前的 recon 已归档到
> [`docs/audits/plans/plan-2026-10-06-protocol-payment-enhancement.md`](../audits/plans/plan-2026-10-06-protocol-payment-enhancement.md)。
> 本文只描述当前代码实际如何路由、执行与归一提链结果。

## 1. Shared Flow Executor And Routing

Protocol-payment extraction now uses three common modules:

- `payment/flow.py` defines the canonical stage vocabulary and method profiles.
- `payment/routing.py` compiles named pools and stage routes into one immutable, redacted `PaymentRoutePlan`.
- `payment/executor.py` owns execution states, cancellation/unknown outcomes, normalization, and progress history.

CLI and batch paths compile the route plan before JIT authentication and pass
the same object through probes, retries, adapters, and transports. Checkout and
Approve legacy pools are still accepted, but selection and country-session
rotation are centralized in the planner.

## 2. Paylink Extraction Server Migration

The legacy in-repo source extractors (the former protocol-payment subprocess
tree, UPI link package, PayPal link package, wallet package, OAICS provider,
subprocess adapter layer, and regional payment adapter) have been retired. All
14 of the 16 catalog payment methods dispatch through the `extract_server`
adapter (`upi` runs in-process via `native_upi` / `sms_tool.upi_link` since
2026-12-23, and `team_trial` via `team_trial_direct`) (`sms_tool/pay_link/registry.py` → `sms_tool/pay_link/extract_server.py`,
backed by a pooled `requests.Session` / `HTTPAdapter` with
`ExtractLinkServerConfig.mode = "only"` matching `config.example.json`),
while `sms_tool/payment/capability.py` and `sms_tool/payment/qualification.py` remain in-tree
for read-only capability and payment-qualification checks.

## 3. Native Protocol Card Payment

Offline codecs and protocol card-payment workflows live in focused modules under `sms_tool/payment/`:

- `payment/protocol_codec/` (`js_codec`, `money`, `card`, `billing`, `checkout`, `elements`) owns Hosted Checkout `rv_timestamp` encode/decode, Stripe.js build-field extraction, deep quote parsing, billing catalog lookups (`BILLING_REGIONS` from `kernel/payment_contract.py`, shared with `payment/wire.py::CURRENCY_MAP` and `checkout_contract.COUNTRY_BROWSER_PROFILES`), `project_elements_context` (`/v1/elements/sessions` response projection & `passive_captcha` presence sensing without exposing raw `rqdata`), card secret scrubbing, and Stripe outcome classification (with optional PyO3 acceleration via `rust/sms-payment-rs/`, zero-DOM `raw_json=True` + `py.detach` raw HTTP JSON parsing, pure-Python fallback preserved, zero network I/O, zero CAPTCHA solving in the codec itself —
  the Radar passive hCaptcha is solved in `payment/protocol_pay_common.solve_passive_captcha`, see §5). Transport interruptions (`payment_outcome_unknown`) and HTTP 408/5xx gateway errors during `/confirm` classify as `unknown` (requiring reconciliation), while HTTP 429 classifies as `confirm_error` rather than `card_declined`.
- `payment/protocol_pay.py` (with sibling `protocol_pay_common.py`, `protocol_pay_hosted.py`, and `protocol_pay_custom.py`) owns the protocol card-payment execution flow and result assembly, dispatched via CLI (`--protocol-card-pay` / `--protocol-card-quote` / `--protocol-read-only`, `sms_tool/commands/payment.py`) and the desktop `ProtocolCardPaymentWindow` (`SmsWorkbench/Views/ProtocolCardPaymentWindow.xaml` + `ProtocolCardPaymentViewModel`). Both Hosted and Custom Stripe sessions use `payment/wire.py::_new_session`, which builds a stateless per-handshake `curl_cffi` Windows Chrome impersonation session (`_CHECKOUT_FINGERPRINT`, UA + `Sec-CH-UA*`) alongside thread-safe TTL attestation caching and strict URL attestation guards in `payment/wire.py`.
- Key safety and contract guarantees:
  - **Durable idempotency (`PaymentOperationStore`)**: non-read-only runs record `side_effect_started` before `/confirm` leaves the process; completed or `unknown` runs block blind replay until reconciled, while conclusive non-paid outcomes (`card_declined`, `challenge_required`, `request_rejected`) remain retryable with a replacement card. The operator exit is the CLI itself, never deleting the record file: `--payment-operation list` prints every record (credential-free, with `replay_blocked` / `error_code`), and `--payment-operation resolve <id> <paid|failed> [--payment-operation-note ...]` closes one after a manual provider check — `paid` keeps replay blocked, `failed` re-opens it and bumps `attempt`. The same contract is on the desktop: `PaymentBatchWindow` → 「支付对账台账」 lists every record (read-only grid, 8 columns), the selected row fills the record id, and 「结案」 asks for confirmation and posts `--desktop-ipc --payment-operation resolve <id> <verdict> [--payment-operation-note …]`, then reloads the grid. Argument validation lives in the pure `PaymentBatchService.BuildResolvePaymentOperationArguments` so the refusal cases are unit-tested.
  - **Hosted amount-mismatch recovery**: on `checkout_amount_mismatch`, Hosted Checkout re-quotes, refreshes `amount_minor`, `eid`, and `checkout_config_id`, and classifies any secondary confirmation error through the same structured formatter; results also report `passive_captcha_present` and `elements_session_id` projected from `/v1/elements/sessions`.
  - **`oaics_` Custom Checkout parity**: `execute_protocol_card_payment` forwards billing `country` cleanly into `/checkout/taxes`, fails fast if an existing `pm_` ID is supplied without card details, returns structured read-only quotes (`ok=True`, `status="read_only"`, `amount_minor`, `currency`), aligns Elements session query params, Stripe attribution/device metadata (`payment_user_agent`, `client_attribution_metadata`, `guid`/`muid`/`sid`, `elements_session_id`), and `ElementsContext` projection (`passive_captcha_present`), consumes conclusive `/confirm` responses (e.g. `card_declined` / `requires_action`) immediately without redundant polling, polls settlement briefly after Stripe intent confirmation, and recognizes any active non-free paid plan.
  - **Cross-language contract locks**: `tests/governance/test_protocol_payment_contracts_parity.py` locks Stripe zero-decimal currencies across Python, Rust (`sms-payment-rs`), and C# (`ProtocolCardPaymentModels.cs`, 16 currencies excluding 2-decimal `IDR`), as well as the 25-region billing catalog and shared Python country/currency/locale tables.

## 4. 支付资格查询（read-only）

`payment/qualification.py` answers “can this account reach a zero-due Checkout
for a method its **exit country** supports?”. It creates a Checkout and calls
Stripe init, then stops; it never creates a payment method, confirms, or
approves. The batch wrapper is `payment/qualification_batch.py`; persistence is
`store/markers.mark_payment_qualification_status` and the desktop reads
`payment_qualification_display` / `_state`.

Load-bearing rules:

* **Country comes from a measurement, not a hint.** `_measured_country` calls
  the shared resolver with `hint=""` and `need_timezone=True`; a hint-only
  answer is rejected. The server compares `billing_details.country` with the
  request's egress, so trusting `region-XX` is exactly the
  `Billing country must match request country` failure this probe exists to
  prevent.
* **One Checkout per probed *contract*, not per method.**
  `CheckoutRequestContract.checkout_payload()` carries only
  `billing_details.country/currency`, plan, entry point and the promo campaign —
  **not** the payment method — so a per-method loop bought the same answer twice
  (measured 2026-10-27: `grabpay` and `direct_card` from a PH exit send byte-identical
  creates). `_contract_key` groups candidates by (probe transport, country, currency);
  the first probe's published-method inventory answers the rest, and those rows are
  marked `evidence_source=shared_checkout` + `derived_from`. Only the *availability*
  differs between them — the currency/zero-due verdict is contract-level, which is
  exactly the split `build_capability_probe_result` already makes. A method that is
  not in the published list is a conclusive `payment_method_unavailable`, not a
  failure. PayPal and GCash own separate probes, so they never share a checkout;
  evidence without a method list (a failure, an unnamed `oaics` channel id) is
  never used to derive. `payment_qualification.probe_all_methods` (CLI
  `--payment-qualification-all-methods`) is the diagnostic grid: every method pays
  for its own create. The default still stops at the first eligible *probe*; the
  siblings of that same contract are reported from the one answer it already got.
* **Unknown method ids are rows, not exceptions.** `_select_candidates` emits
  an `unknown_method` row and the probe continues.
* **Country-agnostic methods use the exit currency, and refuse an unknown one.**
  `direct_card` / `paypal` take `payment.wire.CURRENCY_MAP[country]`. When the exit
  country is not in that map there is no valid billing currency, so the method is
  skipped as `currency_unknown` (badge 币种未知, state `unknown`) instead of being
  billed in the catalogue default (PH/PHP) and paying for a guaranteed rejection
  reported as 检测失败.
* **Per-method errors are proxy-redacted before persistence.**
  `_safe_error` masks `http(s)` and `socks5` URL credentials; `_run_method`
  scrubs the exact candidate proxy as a second gate.
* **Egress attribution is retained.** Batch rows carry
  `proxy_fingerprint` / `proxy_host` / `proxy_attempts` (credential-free) for
  “which exit produced this verdict” diagnosis.
* **The batch breaker uses the shared vocabulary.** `_env_failure_class`
  returns `network` for transport/risk blocks and `account` for an invalid AT;
  `BatchCircuitBreaker` only trips on `network` / `auth_state`.
* **Stripe is a separate egress gate, and no longer a hard one.**
  `_stripe_preflight` probes `https://api.stripe.com/` through the candidate
  pool before any account. A proxy can answer `chatgpt.com` with 200 and still
  deny Stripe at the tunnel (measured 2026-10-27: all nine proxylane exits
  returned `503 Target host denied`). A failed preflight now **warns and keeps
  going** (`batch_warning` + `summary.warnings` + first denial host/status),
  because the `oaics_` custom checkout answers without Stripe — measured the
  same day, one account returned `可用·PayPal` that way through the very pool
  that denied Stripe. `stripe_preflight: "strict"` restores the hard abort
  (`abort_reason=stripe_unreachable`), `false` skips the probe, and a selection
  whose previous verdicts were all `oaics_` skips it automatically
  (`reason=oaics_only`).
* **A dedicated pool is tried first.**
  `payment_qualification.proxy_pool` (or `proxy.lanes.payment_qualification`)
  is passed as *explicit* egress input, so it outranks the registration proxy
  that the desktop always also passes; the desktop pool stays as a fallback.
  When empty, the promotion lane is used unchanged. This exists because the
  registration pool is a ChatGPT edge, not a Stripe edge.
* **Rotation moves exactly one step per attempt.** The batch resolves the whole
  egress order once (`_routing_inputs`: dedicated pool, then the desktop route)
  and hands one candidate per attempt with `pinned_proxy=True`, which puts that
  candidate at the head instead of letting the dedicated pool demote it. Without
  the flag the single-account probe's dedicated-pool promotion (the rule above)
  made every rotation re-dial `dedicated[0]`: `max_proxy_attempts` was a no-op
  and `proxy_host` named an exit that was never used. The single-account/CLI path
  keeps the promotion, because there the caller hands the *desktop* proxy.
* **An exit refusal has its own state.** `egress_denied` (markers: `Target host
  denied` / `Tunnel connection failed` / `403 forbidden ip` / `407`) sits between
  `auth_invalid` and the generic `probe_failed`, both in `qualification_state`
  and in `_aggregate_state`. The badge reads 出口被拒, `_summary` and the
  completion line carry an `出口被拒 N` counter (so the counters add up to
  `total`), the desktop result dialog counts it separately, and the batch
  breaker treats it as `network`. Before this it was indistinguishable from a
  dead token or an unavailable method.
* **A proven-dead pool is not re-dialled.** `_retryable_transport` treats
  `egress_denied` as exit-level (another exit may differ in a mixed pool), but
  `_probe_with_rotation` stops after the first denial when the batch preflight
  already found 0/N Stripe-reachable candidates. Measured 2026-10-27: two
  accounts burnt 3 attempts each (54 s + 43 s) against a pool the preflight had
  just proven dead. A risk refusal (`400 unusual activity`) keeps rotating: it
  happens on `chatgpt.com` and *is* exit-dependent. The rule "an HTTP answer
  proves the exit worked, so do not rotate" reads `status_code`, which
  `check_payment_qualification` now carries from the first non-eligible row
  (`_method_row` keeps `http_status` / `retryable`) — before that the field was
  dropped and the rule could never see a status.
* **The egress preflight probes the head first.** `_stripe_preflight` dials
  `candidates[0]` alone; only a denial widens to the rest in parallel, so a
  healthy pool costs **one** request instead of nine. The `chatgpt.com` preflight
  samples `PREFLIGHT_SAMPLE` and reports `sampled` / `pool` separately, so the
  abort line says "抽样的 3 条（池内共 9 条）" instead of implying all nine died.
* **The account badge keeps the failure's flavour.** `_aggregate_label` consults
  `is_risk_blocked()` for `probe_failed`, so a risk refusal renders 风控拦截
  instead of the generic 检测失败 (measured: bo***@icloud.com, 2026-10-27 17:45).
* **The preflight verdict is cached per candidate set.** `_stripe_preflight`
  keys a 5-minute (configurable, `0` disables) cache on a credential-free hash of
  the sorted exits + their source, so an operator retry does not re-probe a pool
  that already answered. Changing the pool invalidates the key.
* **The account budget is derived, not configured.** `--refresh-timeout` stays
  the per-request HTTP timeout; each attempt is additionally capped by the time
  left of `timeout × max_proxy_attempts`, and an exhausted budget returns
  `error_code=account_budget_exhausted` instead of starting another request.
* **`max_proxy_attempts` is configurable.** Default 3, clamped 1..32; a
  proxy-level failure may need the full pool, but raising it only helps when
  the pool actually contains reachable exits.
* **A transient failure preserves the last conclusive verdict.**
  `payment_qualification.last_conclusive` is written by the store marker; the
  desktop renders `检测失败（上次：可用·PayPal）` instead of erasing a good
  badge.
* **The badge names the checkout kind.** `checkout_kind` / `probe_checkout_kind`
  is retained on every method row: `可用·PayPal（自定义）` for an `oaics_`
  custom checkout and `可用·PayPal（Stripe）` for a `cs_*` path that passed
  Stripe init. A custom-checkout success is not evidence that the Stripe path
  works through the same exit.
* **PayPal failures keep their real stage.** `_paypal_capability_probe` wraps
  checkout-create and Stripe-init exceptions in `CapabilityProbeError`, so the
  row reports `checkout_create` / `checkout_transport_failed` or
  `stripe_init` / `stripe_init_transport_failed` instead of a generic
  `capability_probe`.

There is deliberately no separate durable job queue. Each account's verdict is
persisted the moment it finishes (`mark_payment_qualification_status`), so a
restart loses only the in-flight accounts; rerunning with the same email list is
the resume path. This keeps the desktop task model (one IPC run, per-account
progress events) without a second source of truth.

## 5. Product lines beyond the subscription checkout (2026-12-31)

- **Codex credits** — `payment/checkout_variants.py::create_credit_checkout`
  posts `entry_point=codex_credit_purchase_modal` + `credit_purchase_data`
  (`quantity` in credits, `unit=credit`, multiple of 250) and returns a hosted
  `cs_*` checkout that `execute_protocol_card_payment` pays unchanged.
  CLI: `--buy-credits N` (quote only).
- **Redeem** — `checkout_variants.py::create_redeem_checkout` posts
  `entry_point=direct_purchase_redirect` with an explicit empty `promo_code`
  (an absent field lets the account-level promo apply) and
  `shouldUsePaidSubscriptionBillingCurrency`. CLI: `--redeem-plan PLAN`.
- **Subscription upgrade (proration)** — `payment/upgrade.py`: `fetch_subscription`
  → `preview_upgrade` (0-cost hard stop) → `submit_upgrade(confirm=True)` which
  posts `{updated_plan, flow_id, mutation_attempt_id[, payment_method_id]}`.
  `confirm` defaults to **false**; the CLI is `--upgrade-plan PLAN` plus
  `--upgrade-confirm`.
- **3DS continuation** — `CustomCheckoutProtocolClient._authenticate_3ds` posts
  the 3DS device fingerprint (`/v1/3ds2/authenticate`) for a `requires_action`
  intent and re-classifies the refreshed intent. Opt-in: `--protocol-auto-3ds`
  (`auto_3ds=True`); default stays `challenge_required`.
- **Catalog price guard** — `payment/pricing_config.py` reads the anonymous
  `checkout_pricing_config/configs/{CC}` table and computes the expected amount
  (`psp_override` when present, else the displayed amount, honouring
  zero-decimal currencies). `--checkout-plan PLAN` on `--protocol-card-pay`
  passes it as `expected_amount_minor`; `_sync_quote` stops with
  `checkout_amount_mismatch` before confirm when the quote differs.
- **Stripe.js build salt** — `STRIPE_JS_BUILD` in `payment/protocol_pay_common.py`
  is the single owner; `scripts/stripe_js_probe.py` compares it with
  `js.stripe.com/v3/` (the `STRIPE_JS_BUILD_SALT` annotation) and exits non-zero
  on drift.
- **Account-less (T0) canary** — `payment/canary.py` + `scripts/payment_canary.py`:
  egress country, sentinel mint, anonymous 401 shape on `checkout/taxes|confirm`,
  `api.stripe.com` reachability and the Stripe.js salt, with no account and no
  card. A 200 on an anonymous endpoint is a failure, and a 0/5xx `unknown` counts
  as one too (an unproven chain is not a working chain).
- **Card source port** — `payment/card_source.py`: `FileCardSource` (the shipped
  file/env source) and `CardPlatformSource` (wraps a `CardPlatformClient`-shaped
  object, one fresh card per attempt). A platform that does not implement the
  port answers `CARD_PLATFORM_NOT_CONFIGURED`.
- **Sealed crash-recovery records** — `kernel/secret_envelope.py` seals
  `registration_checkpoints.payload_json` with a host-local 0600 key
  (`config_dir()/envelope.key`) when PyNaCl is installed; a legacy plaintext
  record still parses.
- **Sentinel PoW** — `sentinel/pow.py` owns the FNV-1a-32/fmix32 answer and the
  `gAAAAAC` / `gAAAAAB` token shapes; `_requirements_token_python` now emits a
  proof that satisfies the difficulty prefix. `forge_token()` assembles the
  complete `{p,t,c,id,flow}` token in pure Python (enforcement `p` from the
  challenge's own `proofofwork`), and `sentinel/client._forge_token_python`
  falls back to it when the native VM cannot be loaded — only for a challenge
  that requires neither Turnstile `dx` nor Session Observer `so`, so a half
  token is never sent and the native failure stands otherwise.
  `payment/wire._checkout_sentinel_headers` logs a warning instead of returning
  `{}` silently.
- **Radar passive CAPTCHA solving (2026-12-31)** — reference parity with the
  `paycore` lanes: when `/v1/elements/sessions` reports `passive_captcha`,
  `payment/protocol_pay_common.solve_passive_captcha` runs the shared Playwright
  hCaptcha bridge (`browser/captcha_solver._solve_hcaptcha`, the same solver the
  UPI lane uses) with the session's `site_key` + enterprise `rqdata`, and the
  solved token is sent as `payment_method_data[radar_options][hcaptcha_token]`
  (custom: `/v1/confirmation_tokens`) or `radar_options[hcaptcha_token]`
  (hosted: `/v1/payment_methods`) so the PaymentMethod is actually created
  instead of stopping at `passive_captcha_required`. `rqdata` is projected only
  with `include_rqdata=True` and stays in the private context (never in results
  or logs). Switch: `PROTOCOL_PASSIVE_CAPTCHA=0` disables, budget
  `PROTOCOL_PASSIVE_CAPTCHA_TIMEOUT_MS` (default 120 s, capped by the command
  timeout; the desktop planner adds 150 s of headroom). A failed solve keeps the
  old `challenge_required / passive_captcha_required` stop. The solver browser
  rides the **payment proxy** (the pool entry the dialog/CLI uses) first and
  falls back to a **direct** solve when the pool exit yields no token (measured
  2026-12-31: pool 45 s timeout, direct 5-10 s, 51 s end to end);
  `PROTOCOL_CAPTCHA_DIRECT=1` forces direct only. Per-attempt budget:
  `PROTOCOL_PASSIVE_CAPTCHA_TIMEOUT_MS` (default 45 s; two attempts stay inside
  the 210 s command timeout). The Rust `captcha_config::_playwright_proxy` now
  unquotes percent-encoded proxy credentials (`4%26E%23O8` was being sent
  literally, so the browser never authenticated and the hCaptcha frame never
  loaded).
- **Pre-confirm transport retry (2026-12-31)** — a `ProxyError` blip on the
  idempotent pre-confirm reads (`_read_checkout` / `_sync_quote` /
  `_read_elements` in the custom lane) used to reject the whole run with
  `pre-confirm failure (ProxyError)` before any side effect. Those three calls
  now retry up to 3 times with a short backoff, and the failure message names
  the exit (`pre-confirm failure (OSError) via host:port`) with no credentials.
- **Desktop dialog parity** — `ProtocolCardPaymentWindow` now carries the two
  pay-only switches the CLI grew: a price-guard plan combo
  (`--checkout-plan`, options pinned to `checkout_contract.CHECKOUT_PLAN_NAMES`
  by `tests/governance/test_protocol_payment_contracts_parity.py`) and
  auto-3DS (`--protocol-auto-3ds`). Both are omitted on `--protocol-card-quote`.
  The Stripe publishable key field is optional: an empty value lets the backend
  use the shared `DEFAULT_STRIPE_PK` (`PP_STRIPE_PUBLISHABLE_KEY` overrides it).
  The dialog also offers **协议直充** (Plus trial / Plus / Go / Pro 5x / Pro 20x /
  Pro Max / Team): `--create-plan-checkout PLAN` (+ `--plan-promo` for the Plus
  trial campaign) wraps `protocol_pay.create_plan_checkout` and returns the
  checkout URL plus its `publishable_key`, which the dialog fills in for the
  quote/pay step. A selected plan now rides along on quotes too, so the result
  shows the catalog price next to the amount due (`plan_amount_minor` ->
  `20.00 USD / 0.00 USD` for a Plus trial); only a real payment uses it as the
  guard, and a zero-due trial quote is never a `checkout_amount_mismatch`. The dialog is reached from the sidebar's `协议直充` entry and
  from the account-grid context menu (`协议直充`). The result panel renders a
  translated field list (`ProtocolCardPaymentResult.DisplayText`: status, plan,
  amount, checkout mode, session, intent, challenge, error/decline codes) instead
  of the raw backend JSON; the copy button copies that readable text.
