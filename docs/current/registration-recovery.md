# Browser Registration Recovery

> **Scope.** Owns what happens *after* a failure: classification, cooperative
> cancellation, concurrency and observability for the browser lane. The forward
> path and its retry vocabulary belong to
> [registration-architecture.md](registration-architecture.md).

## Failure Policy

- Navigation transport errors (`NS_ERROR_ABORT`, TLS/CONNECT failures) retry
  with `commit` navigation and are recorded against proxy health.
- Missing email fields trigger one same-context reload before the batch retry
  policy creates a fresh context.
- Unknown post-OTP state gets one extended state probe; profile completion gets
  one bounded follow-up probe.
- The OpenAI `/email-verification` route is classified separately. The runner
  may click one explicit continuation control, reload once, and then ends with
  `browser_email_verification_stuck` instead of hiding the cause as
  `browser_registration_state_unknown`.
- OTP acceptance in the browser runner requires destination evidence. A still
  mounted OTP form without a route transition is recorded as `pending` and is
  resolved by the post-OTP state probe.
- A token with an unknown AT probe status is persisted as `at_probe_pending`.
  It is not treated as a dead account and is not sent through the post-
  registration health queue until the probe succeeds.

## Failure Classification

`failure_registry.FAILURE_CLASSES` is the single ordered source of truth, and
`error_classification.classify_error` answers with the first class whose marker
matches. Two rules matter when reading a failure class:

- **A stage-scoped code beats a bare transport word.** `NETWORK` is tested before
  `AUTH_STATE`, and its markers include bare vocabulary (`timeout`,
  `connection`, `proxy`…). A code such as `browser_profile_submit_timeout`
  contains that vocabulary, so it used to be answered as `network` even though
  the browser lane pins it as `auth_state`. Bare transport words are now held
  back until no stage-scoped class matched; a compound token (`curl: (35)`,
  `session_circuit_open`, `connection reset`) still decides on its own.
- **Do not widen a stage class with a generic word to "catch" a failure.** Bare
  transport words also appear inside genuine defects
  (`NameError: name 'connection_pool' is not defined`), which would then be
  retried as a network error. Match the exact failure code instead.

Since 2026-09-13 `missing_auth_session_access_token`,
`browser_passwordless_otp_state_unknown`, `browser_email_value_mismatch` and
`browser_profile_submit_timeout` classify as `auth_state` (retryable) rather
than `unknown`/`network`. This is a **behaviour change**: those failures now feed
the retry guard below, so a mailbox that hits one of them twice is cooled down
instead of being retried immediately. The revert point is the marker list in
`failure_registry.py`.

There is only one shared classifier. Progress rows take their `failure_class`
from `registration_retry_decision()` too (`build_registration_result` applies it
via `setdefault`); the browser lane's `session._browser_failure_class` is the
only other place a class is assigned.

## Concurrency

Browser registration follows the requested worker count (the desktop UI allows
1-8). `registration.browser_worker_limit` is an optional extra cap: unset or 0
means no extra limit, a positive value still wins. When the browser process
pool is enabled, keep `registration.browser_process_pool.max_concurrent` at or
above the worker count or it becomes the effective cap. Stage gates remain
authoritative for shared auth/network work.

The auth-stage admission lease is acquired before allocating a browser process
or context. A run waiting for serialized auth work therefore does not consume a
browser slot. The same stage-group lease is reused as the run enters the first
auth stage.

Cross-batch dispositions are tracked in
`runtime/registration_retry_guard.json`. `network` and `auth_state` failures
retain the existing class-based cooldown. `email_otp_send_stuck` has a stricter
path: the first observation cools the mailbox down, and the second quarantines
it independently of `partial_registered`. Immediate retry and future-batch
eligibility are separate decisions; the compatibility key `retryable` means
only immediate same-account retry. Because the guard action still depends on
the exact failure code, a misclassified failure is invisible here — see
[Failure Classification](#failure-classification) before changing any marker.

Registration batches also expose cooperative cancellation through
`request_registration_cancel()`. Remaining accounts receive a `cancelled`
terminal result, and browser polling loops stop at their next bounded check.
The desktop cancel button reaches that flag: after the WPF confirmation dialog,
`PythonBackendClient` writes `cancel` on the child's stdin and waits up to 30
seconds for a cooperative exit before falling back to `KillProcessTree`. A
`--desktop-ipc` registration run owns one outer `cancel_scope()` from preflight
through mailbox purchase and every replenishment round (`cli._run_registration_entry`;
nested scopes only clear the flag at the outermost exit). The preflight loop
aborts with `RegistrationCancelled` on that flag, and the `--target-at200` loop
stops before buying another round while recording mailboxes a cancelled round
never started in `runtime/mailbox_reclaim.txt`. Cancelled results also keep
their purchased mailboxes in that ledger. A `dead_end` verdict (such as
`password_claimed_unfinished`) is never written to the ledger by
`registration.result.record_mailbox_purchase_for_reclaim`. Outside a batch
scope (non-registration desktop commands) the stdin listener interrupts the main
thread instead. `BackendTaskCoordinator` exposes `IsCancelling` /
`WaitForIdleAsync()` so the window waits for a cancelling batch to unwind
instead of reporting "already running" to the next action.

Created-account session recovery propagates the recovery lane's own failure
(`existing_login_landed_on_profile_step:...`, including a followed HTML
`/about-you` page) into `existing_login_error`, so the outcome no longer
collapses to the generic, retryable `missing_auth_session_access_token` and the
batch does not retry the same account immediately.

## Observability

`registration_progress.jsonl` contains bounded DOM landmarks on browser
failures. Desktop IPC emits `batch_progress` events with completed/total counts
and sanitized failure classes. Proxy preflight and registration outcomes update
`runtime/registration_proxy_health.json` using host/port keys only.

Browser failure landmarks include the URL host/path and verification-input
count, which distinguishes a stalled verification route from a proxy or
browser-process failure without recording page content or secrets.

Each progress row also carries `batch_id`, attempt number, driver, safe proxy
audit, failure class, immediate retryability, future-batch eligibility, guard
disposition, and registration state. Protocol and browser registration use the
same audit shape. Browser results additionally include driver capability
metadata so orchestration can distinguish Camoucat's full-process recycle from
Playwright context reuse.

When synchronous promotion checking is requested, the registration command
does not enqueue a duplicate promotion-plan job. Account-health queue jobs use
renewable leases and heartbeats; expired or interrupted `running` jobs are
recovered for a later worker instead of remaining stuck indefinitely.

## Account Health

Local quota scans enforce a 15-minute batch deadline and a 6-minute per-account
deadline by default (`account_health.batch_timeout_seconds` and
`account_health.account_timeout_seconds`). Probe results are persisted before
any optional relogin; relogin failures are reported separately as
`relogin_otp_failed` or `relogin_failed` instead of blocking the entire scan.
The split is evidence-based (`account_recovery._relogin_spent_email_code`):
`relogin_otp_failed` only when an attempt's own error shows the email-code phase
was actually reached (an OTP send/wait/validate error, or a mailbox-side
blocker); a lane that stopped earlier -- notably
`existing_login_password_verify_failed`, where no code was requested and the
mailbox was never touched -- is `relogin_failed`. Naming the
`chatgpt_email_otp` strategy is not evidence, and reading it as such sent the
operator to the mailbox for a mailbox-independent failure (measured 2026-10-25).
A passwordless-registered account is probed with an empty password for the same
reason: it holds no server-side password, so submitting the locally generated
one could only answer 401 and never reach the code it was meant to save.

**Verified outcome (2026-10-25).** Two `registration_mode: passwordless`
remail/Outlook accounts whose AT had been revoked (`401 unauthorized_unknown`)
failed every 测活 run at `existing_login_password_verify_failed:401` and were
reported as `relogin_otp_failed`. On the first run after both changes, relogin
returned `mode=chatgpt_email_otp` with `ok=true` for both: probe
`200 / active`, the `runtime/account_relogin_guard.json` entries were cleared,
and the follow-up promotion check answered `trial_eligible` for both. Evidence:
`runtime/account_liveness_batches/fe68c05010c34577a0e7ecb0108b0976.json`
(failing run before the change:
`7282036c011c4092a56816801385b2f0.json`); landing record:
[landing-2026-10-25-desktop-hygiene-and-passwordless-relogin.md](../audits/landings/landing-2026-10-25-desktop-hygiene-and-passwordless-relogin.md).
The desktop account-scan plan passes the same deadlines to the backend and uses
a 15-minute process watchdog. Known OTP failures are held in
`runtime/account_relogin_guard.json` for the configured cooldown before another
mailbox recovery attempt is allowed.
