"""Offline tests for resilience and timing bundle (items 1-4, 6)."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from playwright.sync_api import Error as PlaywrightError

from sms_tool.registration_drivers.base import BrowserRegistrationError
from sms_tool.registration_drivers.browser_flow import dom_fields, orchestrator, page_state
from sms_tool.registration_drivers.browser_session import PlaywrightBrowserSession
from sms_tool.registration_drivers.external_sessions.probe import verify_browser_proxy_country


# 1. Post-2FA refresh must never crash on a dead browser cookie call.
def test_post_totp_refresh_survives_closed_browser_cookies():
    browser = MagicMock()
    browser.cookie_header.side_effect = PlaywrightError(
        "BrowserContext.cookies: Target page, context or browser has been closed"
    )
    with patch.object(orchestrator, "_refresh_post_totp_in_browser", return_value={"ok": False, "error": "x"}):
        at, body, ch, warn = orchestrator._apply_post_totp_token_refresh(
            browser=browser,
            success=True,
            totp_secret="S",
            access_token="old-at",
            auth_body={"accessToken": "old-at"},
            warning="",
            email="a@example.com",
            mailbox=object(),
            password=None,
            password_used=False,
            device_id="dev-1",
            proxy=None,
            chat_base="https://chatgpt.com",
            config={},
            timeout=60,
        )
    assert at == "old-at" and ch == "" and "twofa_post_token_refresh_failed" in warn


def test_post_totp_refresh_success_never_reads_browser_cookies():
    browser = MagicMock()
    browser.cookie_header.side_effect = AssertionError("must not call browser.cookie_header on success")
    with patch.object(
        orchestrator,
        "_refresh_post_totp_in_browser",
        return_value={
            "ok": True,
            "access_token": "new-at",
            "body": {"accessToken": "new-at"},
            "cookie_header": "new-c",
        },
    ):
        at, body, ch, warn = orchestrator._apply_post_totp_token_refresh(
            browser=browser,
            success=True,
            totp_secret="S",
            access_token="old-at",
            auth_body={},
            warning="",
            email="a@example.com",
            mailbox=object(),
            password=None,
            password_used=False,
            device_id="d",
            proxy=None,
            chat_base="https://chatgpt.com",
            config={},
            timeout=60,
        )
    assert (at, ch) == ("new-at", "new-c")


# 2. Heartbeat navigation grace window + bring_to_front only on switch.
def test_heartbeat_recovers_transient_target_closed_within_grace():
    closed_page = MagicMock()
    closed_page.evaluate.side_effect = PlaywrightError(
        "TargetClosedError: Target page, context or browser has been closed"
    )
    live_page = MagicMock()
    live_page.evaluate.return_value = {"host": "chatgpt.com"}
    browser = MagicMock()
    browser.select_live_page.side_effect = [closed_page, closed_page, live_page]

    with patch.object(dom_fields.time, "sleep"):
        out = dom_fields._browser_heartbeat(browser, closed_page)
    assert out is live_page


def test_heartbeat_raises_after_grace_exhausted():
    bad_page = MagicMock()
    bad_page.evaluate.side_effect = PlaywrightError("TargetClosedError: Target page closed")
    browser = MagicMock()
    browser.select_live_page.return_value = bad_page

    with patch.object(dom_fields.time, "sleep") as sleep_mock:
        with pytest.raises(BrowserRegistrationError, match="browser_session_context_closed"):
            dom_fields._browser_heartbeat(browser, bad_page)
    assert sleep_mock.call_count == 3  # waits between retries, not after final failure


def test_select_live_page_brings_to_front_only_when_switched():
    s = PlaywrightBrowserSession(proxy=None, headless=True)
    p = MagicMock()
    p.is_closed.return_value = False
    p.url = "https://chatgpt.com/auth/login"
    s.context = MagicMock(pages=[p])
    s.page = p
    s.select_live_page()
    p.bring_to_front.assert_not_called()  # same page -> no redundant activation
    p2 = MagicMock()
    p2.is_closed.return_value = False
    p2.url = "https://auth.openai.com/email-verification"
    s.context.pages = [p, p2]
    s.select_live_page()
    assert s.page is p2
    p2.bring_to_front.assert_called_once()


# 3. Email field early break on persistent non-editable input + state log.
def test_email_field_not_editable_breaks_before_full_deadline():
    t0 = time.monotonic()
    fake_now = [t0]

    def now() -> float:
        return fake_now[0]

    def fake_wait(ms):
        fake_now[0] += ms / 1000.0

    field = MagicMock()
    field.is_visible.return_value = True
    field.is_editable.return_value = False
    field.get_attribute.side_effect = lambda name: "" if name == "disabled" else None

    page = MagicMock()
    page.url = "https://auth.openai.com/log-in?login_hint=secret@example.com"
    page.locator.return_value.first = field
    page.wait_for_timeout.side_effect = fake_wait

    with (
        patch.object(page_state.time, "monotonic", side_effect=now),
        patch.object(page_state, "_manual_challenge", return_value=False),
        patch("sms_tool.registration_drivers.browser_flow.dom_fields._hard_proxy_block", return_value=False),
        patch("sms_tool.registration_drivers.browser_flow.page_state.humanize_delay", return_value=0.5),
        patch(
            "sms_tool.registration_drivers.browser_flow.dom_fields._raise_if_registration_cancelled",
            return_value=None,
            create=True,
        ),
    ):
        with pytest.raises(BrowserRegistrationError, match="browser_email_field_not_editable"):
            page_state._ensure_signup_page_ready(page, timeout_seconds=45, config={})

    assert fake_now[0] - t0 <= 12.0  # early break ~10s, well before the 45s deadline


def test_post_otp_reload_probe_budget_is_bounded_to_30s():
    page = MagicMock()
    browser = MagicMock()
    browser.page = page
    machine = MagicMock()
    calls = []
    states = iter(["email_verification_stuck", "email_verification_stuck", "authenticated"])

    def probe(page, *, browser=None, timeout_seconds=0, config=None):
        calls.append(timeout_seconds)
        return next(states)

    with (
        patch.object(orchestrator.page_state, "_post_otp_registration_state", side_effect=probe),
        patch.object(orchestrator.dom_fields, "_prepare_session_page", return_value=page),
        patch.object(orchestrator.form_steps, "_maybe_dismiss_chatgpt_onboarding"),
    ):
        orchestrator._complete_post_otp_profile_and_navigate(
            page=page,
            browser=browser,
            machine=machine,
            full_name="Test User",
            birthdate="2000-01-01",
            chat_base="https://chatgpt.com",
            timeout=90,
            config={},
        )
    assert calls == [30, 30, 30]


# 4. Pre-TOTP fast probe config.
def test_pre_totp_probe_cfg_single_round_only_when_enrolling_2fa():
    cfg = {"registration": {"at_stability_probe_count": 3, "at_stability_probe_delay_seconds": 10}}
    fast = orchestrator._pre_totp_probe_cfg(cfg, True)
    assert fast["registration"]["at_stability_probe_count"] == 1
    assert fast["registration"]["at_stability_probe_delay_seconds"] == 0
    assert orchestrator._pre_totp_probe_cfg(cfg, False) is cfg


# 6. Country probe dedup / no clobber / richer error label.
def test_diagnostic_country_check_reuses_known_exit_and_never_clobbers():
    browser = MagicMock()
    geo_audit = {"exit_country": "IN", "source": "geo_probe"}
    pm = {"expected_country": ""}
    with patch("sms_tool.registration_drivers.external_sessions.verify_browser_proxy_country") as vp:
        out = orchestrator._verify_browser_egress_country(
            browser,
            driver_name="browser302",
            country_check="diagnostic",
            timeout=60,
            proxy_metadata=pm,
            geo_audit=geo_audit,
        )
    vp.assert_not_called()
    assert out is not None and out["actual_country"] == "IN"
    assert geo_audit["source"] == "geo_probe"

    geo2 = {"exit_country": "IN", "source": "geo_probe"}
    with patch(
        "sms_tool.registration_drivers.external_sessions.verify_browser_proxy_country",
        return_value={"ok": False, "error": "TimeoutError", "actual_country": ""},
    ):
        with pytest.raises(BrowserRegistrationError):
            orchestrator._verify_browser_egress_country(
                browser,
                driver_name="browser302",
                country_check="blocking",
                timeout=60,
                proxy_metadata={"expected_country": ""},
                geo_audit=geo2,
            )
    assert geo2["exit_country"] == "IN" and geo2["source"] == "geo_probe"


def test_probe_error_label_strips_urls_and_keeps_reason():
    page = MagicMock()
    page.goto.side_effect = RuntimeError("Timeout at wss://app.browser302.com/cdp/p302_secret/123 connection closed")
    out = verify_browser_proxy_country(SimpleNamespace(page=page), timeout_seconds=5)
    assert out["ok"] is False
    assert "RuntimeError" in out["error"] and "connection closed" in out["error"]
    assert "p302_secret" not in out["error"] and "wss://" not in out["error"]
