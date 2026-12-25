"""Public registration facade and compatibility exports.

This module is the stable import surface for the registration lane: callers
(``cli``, ``account_recovery``, the test suite) import one module instead of
reaching into private siblings, including underscore-prefixed internals.

The re-exports are split in two on purpose (2026-11-01):

* **eager** -- the names this module's own functions read. They are module
  globals, and two of them are documented patch seams that tests replace on this
  module object (``run_email``, ``_login_existing_account_with_email_otp``). A
  PEP 562 ``__getattr__`` only answers *external* attribute access; module code
  resolves globals from the module dict, so hiding these would turn every
  function body into a ``NameError``.
* **lazy** -- the compatibility re-exports nothing here reads. They live in
  ``_MODULE_EXPORTS`` and are imported on first attribute access, which is what
  keeps their static imports out of this file (they were the largest single
  source of the unused-import baseline). The pattern matches
  ``sms_tool.auth_flow``, ``sms_tool.registration``, ``sms_tool.pay_link`` and
  ``sms_tool.upi_link``; the difference is only that this module still has code.

``__all__`` lists the **public** contract and covers both halves. Underscore-
prefixed names are internal re-exports kept for existing callers and are
deliberately excluded from it. Adding or removing a name here is a compatibility
statement -- keep it honest: re-export by adding a ``_MODULE_EXPORTS`` row (or an
eager import when this module's own code needs it), never by widening ``__all__``
alone.
"""

from __future__ import annotations

import importlib
import time
from typing import TYPE_CHECKING, Any

__all__ = [
    "CFG",
    "LOGIN_EMAIL_OTP_SUBJECT_KEYWORD",
    "REGISTRATION_EMAIL_OTP_SUBJECT_KEYWORD",
    "REGISTRATION_EMAIL_OTP_SUBJECT_KEYWORDS",
    "RegistrationStage",
    "RegistrationState",
    "RegistrationStateMachine",
    "SyntheticResponse",
    "auth_fingerprint_capabilities",
    "auth_impersonate",
    "build_session_file",
    "chatgpt_headers",
    "classify_error",
    "curl_cffi_capabilities",
    "current_auth_fingerprint",
    "current_config_data",
    "import_cookie_header",
    "load_cached_sentinel",
    "nextauth_headers",
    "normalize_proxy_url",
    "normalize_registration_driver",
    "openai_auth_headers",
    "prepare_registration_context",
    "probe_account_liveness",
    "refresh_proxy_sid",
    "registration_network_preflight",
    "registration_stage",
    "request_registration_cancel",
    "clear_registration_cancel",
    "registration_cancel_requested",
    "RegistrationCancelled",
    "cancellable_sleep",
    "cancel_scope",
    "ensure_not_cancelled",
    "request_with_retry",
    "resolve_runtime_config",
    "run_batch",
    "run_email",
    "run_phone_register",
    "runtime_config_scope",
    "runtime_file",
    "select_auth_fingerprint",
    "set_fingerprint_device",
    "set_fingerprint_geo",
    "think_stage",
    "track_registration",
    "validate_config",
    "validate_registration_driver_config",
    "with_sentinel",
]


#: name -> (owning module, attribute name). Compatibility re-exports that no code in
#: this module reads; resolved on first attribute access.
_MODULE_EXPORTS: dict[str, tuple[str, str]] = {
    "CFG": ("sms_tool.config", "CFG"),
    "RegistrationCancelled": ("sms_tool.registration.cancel", "RegistrationCancelled"),
    "RegistrationStage": ("sms_tool.registration.state", "RegistrationStage"),
    "RegistrationState": ("sms_tool.registration.state", "RegistrationState"),
    "_absolute_url": ("sms_tool.auth_flow", "_absolute_url"),
    "_complete_existing_login_totp": ("sms_tool.auth_flow", "_complete_existing_login_totp"),
    "_continue_signup_username": ("sms_tool.auth_flow", "_continue_signup_username"),
    "_cookie_header": ("sms_tool.registration.account_creation", "_cookie_header"),
    "_cookie_jar_header": ("sms_tool.registration.sentinel_tokens", "_cookie_jar_header"),
    "_create_account_error": ("sms_tool.registration.outcome", "_create_account_error"),
    "_create_account_sentinel_token": ("sms_tool.registration.account_creation", "_create_account_sentinel_token"),
    "_extract_sentinel_http": ("sms_tool.registration.sentinel_tokens", "_extract_sentinel_http"),
    "_invalid_state_auth_response": ("sms_tool.auth_flow", "_invalid_state_auth_response"),
    "_is_email_verification_step": ("sms_tool.auth_flow", "_is_email_verification_step"),
    "_is_mfa_challenge_payload": ("sms_tool.auth_flow", "_is_mfa_challenge_payload"),
    "_openai_signin_url": ("sms_tool.auth_flow", "_openai_signin_url"),
    "_prime_email_verification_page": ("sms_tool.auth_flow", "_prime_email_verification_page"),
    "_response_next_url": ("sms_tool.auth_flow", "_response_next_url"),
    "_response_next_url_from_data": ("sms_tool.auth_flow", "_response_next_url_from_data"),
    "_sanitize": ("sms_tool.kernel.sanitizer", "sanitize"),
    "_send_existing_login_otp": ("sms_tool.auth_flow", "_send_existing_login_otp"),
    "_sentinel_frame_version": ("sms_tool.registration.sentinel_tokens", "_sentinel_frame_version"),
    "_tock": ("sms_tool.utils", "_tock"),
    "_totp_factor_id": ("sms_tool.auth_flow", "_totp_factor_id"),
    "_with_query_param": ("sms_tool.auth_flow", "_with_query_param"),
    "auth_fingerprint_capabilities": ("sms_tool.transport.auth_headers", "auth_fingerprint_capabilities"),
    "cancel_scope": ("sms_tool.registration.cancel", "cancel_scope"),
    "cancellable_sleep": ("sms_tool.registration.cancel", "cancellable_sleep"),
    "classify_error": ("sms_tool.kernel.error_classification", "classify_error"),
    "clear_registration_cancel": ("sms_tool.registration.cancel", "clear_registration_cancel"),
    "curl_cffi_capabilities": ("sms_tool.transport.auth_headers", "curl_cffi_capabilities"),
    "curl_requests": ("curl_cffi", "requests"),
    "current_auth_fingerprint": ("sms_tool.transport.auth_headers", "current_auth_fingerprint"),
    "ensure_not_cancelled": ("sms_tool.registration.cancel", "ensure_not_cancelled"),
    "import_cookie_header": ("sms_tool.codex.sentinel", "import_cookie_header"),
    "load_cached_sentinel": ("sms_tool.codex.sentinel", "load_cached_sentinel"),
    "normalize_proxy_url": ("sms_tool.phone.phone_proxy", "normalize_proxy_url"),
    "poll_email_otp": ("sms_tool.mailbox.router", "poll_email_otp"),
    "prepare_registration_context": ("sms_tool.registration.state", "prepare_registration_context"),
    "refresh_proxy_sid": ("sms_tool.phone.phone_proxy", "refresh_proxy_sid"),
    "registration_cancel_requested": ("sms_tool.registration.cancel", "registration_cancel_requested"),
    "request_registration_cancel": ("sms_tool.registration.cancel", "request_registration_cancel"),
    "runtime_file": ("sms_tool.kernel.paths", "runtime_file"),
    "with_sentinel": ("sms_tool.codex.sentinel", "with_sentinel"),
}

if TYPE_CHECKING:  # pragma: no cover - static checkers only
    # Only the lazy re-exports: the eager ones are real runtime imports above, so
    # pyright already sees them. Grouped per module -- one statement per name would
    # add one type-only edge each to the dependency graph for no extra precision.
    from curl_cffi import requests as curl_requests  # noqa: F401
    from sms_tool.registration.account_creation import (  # noqa: F401
        _cookie_header,
        _create_account_sentinel_token,
    )
    from sms_tool.auth_flow import (  # noqa: F401
        _absolute_url,
        _complete_existing_login_totp,
        _continue_signup_username,
        _invalid_state_auth_response,
        _is_email_verification_step,
        _is_mfa_challenge_payload,
        _openai_signin_url,
        _prime_email_verification_page,
        _response_next_url,
        _response_next_url_from_data,
        _send_existing_login_otp,
        _totp_factor_id,
        _with_query_param,
    )
    from sms_tool.transport.auth_headers import (  # noqa: F401
        auth_fingerprint_capabilities,
        curl_cffi_capabilities,
        current_auth_fingerprint,
    )
    from sms_tool.codex.sentinel import (  # noqa: F401
        import_cookie_header,
        load_cached_sentinel,
        with_sentinel,
    )
    from sms_tool.config import CFG  # noqa: F401
    from sms_tool.kernel.error_classification import classify_error  # noqa: F401
    from sms_tool.kernel.paths import runtime_file  # noqa: F401
    from sms_tool.kernel.sanitizer import sanitize as _sanitize  # noqa: F401
    from sms_tool.mailbox.router import poll_email_otp  # noqa: F401
    from sms_tool.phone.phone_proxy import (  # noqa: F401
        normalize_proxy_url,
        refresh_proxy_sid,
    )
    from sms_tool.registration.cancel import (  # noqa: F401
        RegistrationCancelled,
        cancel_scope,
        cancellable_sleep,
        clear_registration_cancel,
        ensure_not_cancelled,
        registration_cancel_requested,
        request_registration_cancel,
    )
    from sms_tool.registration.outcome import _create_account_error  # noqa: F401
    from sms_tool.registration.state import (  # noqa: F401
        RegistrationStage,
        RegistrationState,
        prepare_registration_context,
    )
    from sms_tool.registration.sentinel_tokens import (  # noqa: F401
        cookie_jar_header as _cookie_jar_header,
        extract_sentinel_http as _extract_sentinel_http,
        sentinel_frame_version as _sentinel_frame_version,
    )
    from sms_tool.utils import tock as _tock  # noqa: F401


def __getattr__(name: str) -> Any:
    """Import and cache one lazy re-export on first access (PEP 562)."""
    try:
        module_name, attribute = _MODULE_EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(importlib.import_module(module_name), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(__all__)


from sms_tool.registration.account_creation import (
    _auth_session_access_token,
    _create_account_continue_url,
    _email_otp_send_url,
    _fetch_auth_session,
    _is_user_already_exists,
    _is_wrong_email_otp_code,
    _validate_email_otp,
)
from sms_tool.accounts import account_liveness
from sms_tool.auth_flow import (
    LOGIN_EMAIL_OTP_SUBJECT_KEYWORD,
    _auth_request_headers,
    _is_chatgpt_auth_login_landing,
    _is_existing_login_redirect,
    _is_signup_password_step,
    _json_or_raw,
    _login_existing_account_with_email_otp,
    _passwordless_signin_attempts,
    _prepare_signup_auth_state,
    _prime_create_account_password_page,
    _prime_create_account_password_page_enabled,
    _signup_signin_attempts,
)
from sms_tool.transport.auth_headers import (
    auth_impersonate,
    chatgpt_headers,
    nextauth_headers,
    openai_auth_headers,
    select_auth_fingerprint,
    set_fingerprint_device,
    set_fingerprint_geo,
)
from sms_tool.transport.auth_state import fetch_client_auth_session_dump as _fetch_client_auth_session_dump
from sms_tool.config import (
    current_config_data,
    normalize_registration_driver,
    resolve_runtime_config,
    runtime_config_scope,
    validate_config,
    validate_registration_driver_config,
)
from sms_tool.transport.http_client import request_with_retry
from sms_tool.transport.http_utils import (
    follow_continue_url as _follow_continue_url,
    minimal_chatgpt_cookie_header,
)

_minimal_chatgpt_cookie_header = minimal_chatgpt_cookie_header
from sms_tool.kernel.sanitizer import sanitize_text as _sanitize_text
from sms_tool.mailbox.router import (
    ensure_mailbox_account,
    snapshot_mailbox_message,
)
from sms_tool.registration.otp_strategy import (
    SyntheticResponse,
    _poll_registration_email_otp,
    send_registration_email_otp as _send_registration_email_otp,
)
from sms_tool.phone.registration import run_phone_register as _run_phone_register_impl
from sms_tool.registration.operations import (
    RegistrationOperations,
    RegistrationOtpPollingOperations,
)
from sms_tool.registration.outcome import (
    _failure_result,
    _mailbox_snapshot,
    _oauth_result_summary,
    _probe_registration_access_token as _probe_registration_access_token_impl,
    _registration_outcome,
    _retain_registration_checkpoint as _retain_registration_checkpoint_impl,
)
from sms_tool.registration.cancel import (
    RegistrationCancelled as _RegistrationCancelled,
    cancellable_sleep as _cancellable_sleep,
)
from sms_tool.registration.preflight import (
    _resolve_proxy_scheme,
    registration_network_preflight,
)
from sms_tool.registration.progress import (
    registration_stage,
    track_registration,
)
from sms_tool.registration.state import (
    RegistrationStateMachine,
    _normalize_registration_mode,
    _stored_registration_password,
    _stored_registration_totp,
)
from sms_tool.registration.sentinel_tokens import (
    extract_sentinel as _extract_sentinel,
    import_sentinel_cookies as _import_sentinel_cookies,
    sentinel_device_id as _sentinel_device_id,
    set_oai_did_cookie as _set_oai_did_cookie,
    assert_sentinel_device_id,
)
from sms_tool.session.builder import build_session_file
from sms_tool.utils import (
    generate_password as _generate_password,
    print_timings as _print_timings,
    random_birthdate as _random_birthdate,
    random_name as _random_name,
    safe_tock as _safe_tock,
    tick as _tick,
    timing_summary as _timing_summary,
    tl as _tl,
    think_stage,
)

_UTILS_THINK_STAGE = think_stage
_ORIGINAL_TIME_SLEEP = time.sleep

REGISTRATION_EMAIL_OTP_SUBJECT_KEYWORD = "verification code"
REGISTRATION_EMAIL_OTP_SUBJECT_KEYWORDS = f"{REGISTRATION_EMAIL_OTP_SUBJECT_KEYWORD}|{LOGIN_EMAIL_OTP_SUBJECT_KEYWORD}"


def _cancellable_think_sleep(seconds: float) -> None:
    if _cancellable_sleep(seconds, poll_interval=0.25):
        raise _RegistrationCancelled()


def _registration_think_stage(stage_label: str = "", cfg: Any = None) -> None:
    # Delegate to module global ``think_stage`` so tests patching
    # ``orchestrator.think_stage`` continue to intercept it; pass
    # ``sleep_fn`` only when the active callable is the real helper.
    if think_stage is _UTILS_THINK_STAGE:
        think_stage(stage_label, cfg, sleep_fn=_cancellable_think_sleep)
    else:
        think_stage(stage_label, cfg)


def probe_account_liveness(*args, **kwargs):
    """Delegate dynamically so runtime instrumentation and tests can replace the canonical probe."""
    return account_liveness.probe_account_liveness(*args, **kwargs)


def _email_registration_operations() -> RegistrationOperations:
    """Explicit dependency wiring for the protocol (email) registration flow.

    Every dependency is named literally instead of being swept up by
    ``bind(globals())``. Two things come out of that:

    * A missing import becomes statically visible. Linters see each name
      referenced in this module, so ``pyflakes`` stops flagging these imports
      as unused -- this one file accounted for ~89 of the repo's unused-import
      findings, all of them false positives caused by the glob sweep.
    * The dependency set for the protocol flow is auditable by reading one
      function instead of by knowing that ``globals()`` happens to contain it.

    The mapping is built *inside* the function, not at import time, on purpose:
    bare names resolve against module globals when the call happens, so
    ``patch.object(registration, "<name>")`` in tests still takes effect.
    Hoisting this to a module-level constant would silently freeze patched
    values and break the suite.
    """
    return RegistrationOperations.bind(
        {
            "current_config_data": current_config_data,
            "runtime_config_scope": runtime_config_scope,
            "validate_config": validate_config,
            "SyntheticResponse": SyntheticResponse,
            "_auth_request_headers": _auth_request_headers,
            "_json_or_raw": _json_or_raw,
            "_resolve_proxy_scheme": _resolve_proxy_scheme,
            "chatgpt_headers": chatgpt_headers,
            "nextauth_headers": nextauth_headers,
            "openai_auth_headers": openai_auth_headers,
            "registration_network_preflight": registration_network_preflight,
            "request_with_retry": request_with_retry,
            "_extract_sentinel": _extract_sentinel,
            "_import_sentinel_cookies": _import_sentinel_cookies,
            "_sentinel_device_id": _sentinel_device_id,
            "_set_oai_did_cookie": _set_oai_did_cookie,
            "assert_sentinel_device_id": assert_sentinel_device_id,
            "auth_impersonate": auth_impersonate,
            "select_auth_fingerprint": select_auth_fingerprint,
            "set_fingerprint_device": set_fingerprint_device,
            "set_fingerprint_geo": set_fingerprint_geo,
            "_auth_session_access_token": _auth_session_access_token,
            "_fetch_auth_session": _fetch_auth_session,
            "_fetch_client_auth_session_dump": _fetch_client_auth_session_dump,
            "_oauth_result_summary": _oauth_result_summary,
            "_prepare_signup_auth_state": _prepare_signup_auth_state,
            "_probe_registration_access_token": _probe_registration_access_token,
            "_create_account_continue_url": _create_account_continue_url,
            "_follow_continue_url": _follow_continue_url,
            "_is_chatgpt_auth_login_landing": _is_chatgpt_auth_login_landing,
            "_is_existing_login_redirect": _is_existing_login_redirect,
            "_is_signup_password_step": _is_signup_password_step,
            "_prime_create_account_password_page": _prime_create_account_password_page,
            "_prime_create_account_password_page_enabled": _prime_create_account_password_page_enabled,
            "_is_user_already_exists": _is_user_already_exists,
            "_login_existing_account_with_email_otp": _login_existing_account_with_email_otp,
            "_passwordless_signin_attempts": _passwordless_signin_attempts,
            "_signup_signin_attempts": _signup_signin_attempts,
            "_generate_password": _generate_password,
            "_normalize_registration_mode": _normalize_registration_mode,
            "_random_birthdate": _random_birthdate,
            "_random_name": _random_name,
            "_stored_registration_password": _stored_registration_password,
            "_stored_registration_totp": _stored_registration_totp,
            "_email_otp_send_url": _email_otp_send_url,
            "ensure_mailbox_account": ensure_mailbox_account,
            "_is_wrong_email_otp_code": _is_wrong_email_otp_code,
            "_mailbox_snapshot": _mailbox_snapshot,
            "otp_poll": RegistrationOtpPollingOperations(
                subject_keywords=REGISTRATION_EMAIL_OTP_SUBJECT_KEYWORDS,
                poll=_poll_registration_email_otp,
                resend=_send_registration_email_otp,
            ),
            "snapshot_mailbox_message": snapshot_mailbox_message,
            "_validate_email_otp": _validate_email_otp,
            "_failure_result": _failure_result,
            "_print_timings": _print_timings,
            "_registration_outcome": _registration_outcome,
            "_retain_registration_checkpoint": _retain_registration_checkpoint,
            "_safe_tock": _safe_tock,
            "_sanitize_text": _sanitize_text,
            "_tick": _tick,
            "_timing_summary": _timing_summary,
            "_tl": _tl,
            "think_stage": _registration_think_stage,
        }
    )


@track_registration
def run_email(
    proxy=None,
    password=None,
    sentinel_data=None,
    mailbox=None,
    phone_pool=None,
    codex_oauth=False,
    registration_mode=None,
    browser_headless: bool | None = None,
    enroll_2fa=True,
    runtime_config=None,
    registration_driver=None,
    proxy_metadata=None,
    batch_id=None,
    registration_attempt=0,
    persistence=None,
    post_process_result=None,
):
    """Run the staged email-registration workflow."""
    config = resolve_runtime_config(runtime_config, workflow="registration")
    selected_driver = normalize_registration_driver(registration_driver, config.data)
    # Validate selected browser credentials before the driver can claim a
    # disposable mailbox or create an external profile/session.
    validate_registration_driver_config(config.data, selected_driver, proxy=proxy)
    if selected_driver != "protocol":
        from ..registration_drivers.playwright import run_browser_registration

        result = run_browser_registration(
            driver_name=selected_driver,
            proxy=proxy,
            password=password,
            mailbox=mailbox,
            config=config.data,
            browser_headless=browser_headless,
            enroll_2fa=enroll_2fa,
            proxy_metadata=proxy_metadata,
            # Every browser registration validates the first AT inside the
            # same browser context.  Crossing to the protocol/health proxy at
            # this point creates fingerprint and egress drift on a new account.
            probe_fn=None,
        )
        # Driver-independent caller hook: protocol applies it in ``finalize``;
        # browser results get the exact same hook at the driver boundary.
        if post_process_result is not None and isinstance(result, dict):
            result = post_process_result(result)
        if isinstance(result, dict) and batch_id:
            result["batch_id"] = str(batch_id)
        return result
    from .handlers import RegistrationEmailWorkflow

    flow = RegistrationStateMachine(registration_stage)
    result = RegistrationEmailWorkflow(
        flow,
        proxy=proxy,
        password=password,
        sentinel_data=sentinel_data,
        mailbox=mailbox,
        phone_pool=phone_pool,
        codex_oauth=codex_oauth,
        registration_mode=registration_mode,
        browser_headless=browser_headless,
        enroll_2fa=enroll_2fa,
        config=config.data,
        proxy_metadata=proxy_metadata,
        operations=_email_registration_operations(),
        persistence=persistence,
        post_process_result=post_process_result,
    ).run()
    if isinstance(result, dict) and batch_id:
        result["batch_id"] = str(batch_id)
    return result


def run_phone_register(
    proxy=None,
    password=None,
    sentinel_data=None,
    codex_oauth=False,
    smsbower_country=None,
    smsbower_api_key=None,
    bind_email=None,
):
    """Register a ChatGPT account via phone number (SMS OTP), then optionally bind email."""
    return _run_phone_register_impl(
        proxy=proxy,
        password=password,
        sentinel_data=sentinel_data,
        codex_oauth=codex_oauth,
        smsbower_country=smsbower_country,
        smsbower_api_key=smsbower_api_key,
        bind_email=bind_email,
    )


def _probe_registration_access_token(access_token, auth_session, proxy=None, cfg=None, *, session=None):
    sleep_fn = _cancellable_think_sleep if time.sleep is _ORIGINAL_TIME_SLEEP else time.sleep
    return _probe_registration_access_token_impl(
        access_token,
        auth_session,
        proxy=proxy,
        cfg=cfg or current_config_data(),
        probe_fn=probe_account_liveness,
        stage_fn=registration_stage,
        sleep_fn=sleep_fn,
        session=session,
    )


def _retain_registration_checkpoint(success, access_token, at_probe):
    return _retain_registration_checkpoint_impl(success, access_token, at_probe)


def run_batch(
    count=1,
    proxy=None,
    proxy_pool=None,
    mailboxes=None,
    workers=4,
    phone_pool=None,
    codex_oauth=False,
    registration_mode=None,
    max_attempts=2,
    retry_delay_seconds=1.0,
    browser_headless=None,
    enroll_2fa=True,
    on_result=None,
    registration_driver=None,
    cancel_event=None,
    target_success=None,
    batch_id=None,
):
    """Compatibility entry point for callers importing ``registration.run_batch``."""
    from .batch_runner import run_batch_impl

    return run_batch_impl(
        count=count,
        proxy=proxy,
        proxy_pool=proxy_pool,
        mailboxes=mailboxes,
        workers=workers,
        phone_pool=phone_pool,
        codex_oauth=codex_oauth,
        registration_mode=registration_mode,
        max_attempts=max_attempts,
        retry_delay_seconds=retry_delay_seconds,
        on_result=on_result,
        browser_headless=browser_headless,
        enroll_2fa=enroll_2fa,
        registration_driver=registration_driver,
        cancel_event=cancel_event,
        target_success=target_success,
        batch_id=batch_id,
        run_email_func=run_email,
    )


# 保持向后兼容（cli.py 等通过 `_build_session_file` 引用）
_build_session_file = build_session_file
