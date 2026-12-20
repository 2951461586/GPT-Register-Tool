"""Fake-DOM tests for ``registration_drivers/browser_flow/page_state.py`` (2026-12-20 deep scan D1).

``browser`` was the least-covered package (47.9%) and ``page_state`` sat at
41.4% because every decision was only reachable through a live Playwright page.
The one-shot snapshot reducer is now a pure function (``_classify_auth_snapshot``)
and the probes are exercised against a fake page (no browser, no egress).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from sms_tool.registration_drivers.browser_flow import page_state
from sms_tool.registration_drivers.base import BrowserRegistrationError


class FakePage:
    def __init__(
        self, *, state: Any = None, url: str = "https://auth.openai.com/email-verification", raises: bool = False
    ):
        self._state = {} if state is None else state
        self.url = url
        self._raises = raises
        self.evaluate_calls = 0
        self.waits = 0

    def evaluate(self, script: str) -> Any:
        self.evaluate_calls += 1
        if self._raises:
            raise RuntimeError("page closed")
        return self._state

    def wait_for_timeout(self, ms: int) -> None:
        self.waits += 1


class TestClassifyAuthSnapshot:
    @pytest.mark.parametrize("state", [None, "x", 1, []])
    def test_non_mapping_is_unknown(self, state):
        assert page_state._classify_auth_snapshot(state) == "unknown"

    def test_empty_mapping_is_unknown(self):
        assert page_state._classify_auth_snapshot({}) == "unknown"

    def test_challenge_wins_over_everything(self):
        snapshot = {"url": "https://auth.openai.com/log-in/password", "challenge": True, "password": True}
        assert page_state._classify_auth_snapshot(snapshot) == "challenge"

    @pytest.mark.parametrize(
        "url",
        [
            "https://auth.openai.com/log-in/password",
            "https://auth.openai.com/login/password",
            "https://chatgpt.com/log-in/password",
        ],
    )
    def test_login_password_by_path(self, url):
        assert page_state._classify_auth_snapshot({"url": url, "password": True}) == "login_password"

    def test_login_password_by_autocomplete(self):
        snapshot = {
            "url": "https://auth.openai.com/x",
            "password": True,
            "passwordAutocomplete": "current-password",
        }
        assert page_state._classify_auth_snapshot(snapshot) == "login_password"

    def test_plain_password_after_login_password_checks(self):
        snapshot = {"url": "https://auth.openai.com/create-account/password", "password": True, "otp": True}
        # otp is checked before plain password in this reducer.
        assert page_state._classify_auth_snapshot(snapshot) == "otp"
        assert page_state._classify_auth_snapshot({"url": "https://auth.openai.com/x", "password": True}) == "password"

    def test_otp(self):
        assert (
            page_state._classify_auth_snapshot({"url": "https://auth.openai.com/email-verification", "otp": True})
            == "otp"
        )

    @pytest.mark.parametrize("path", ["/about-you", "/profile", "/create-account/password"])
    def test_profile_with_profile_path(self, path):
        snapshot = {"url": f"https://auth.openai.com{path}", "profile": True}
        assert page_state._classify_auth_snapshot(snapshot) == "profile"

    def test_profile_without_profile_path_falls_through(self):
        snapshot = {"url": "https://auth.openai.com/email-verification", "profile": True}
        assert page_state._classify_auth_snapshot(snapshot) == "unknown"

    @pytest.mark.parametrize(
        "url", ["https://chatgpt.com/", "https://chatgpt.com/c/abc", "https://chat.chatgpt.com/home"]
    )
    def test_authenticated_chatgpt_non_auth_path(self, url):
        assert page_state._classify_auth_snapshot({"url": url}) == "authenticated"

    def test_chatgpt_auth_path_is_not_authenticated(self):
        assert page_state._classify_auth_snapshot({"url": "https://chatgpt.com/auth/login"}) == "unknown"
        assert page_state._classify_auth_snapshot({"url": "https://chatgpt.com/auth/login", "email": True}) == "email"

    def test_openai_auth_host_falls_to_email_or_unknown(self):
        assert page_state._classify_auth_snapshot({"url": "https://auth.openai.com/email-verification"}) == "unknown"
        assert (
            page_state._classify_auth_snapshot({"url": "https://auth.openai.com/email-verification", "email": True})
            == "email"
        )

    def test_external_host_is_not_authenticated(self):
        assert page_state._classify_auth_snapshot({"url": "https://accounts.google.com/x", "email": True}) == "email"


class TestQuickAuthState:
    def test_returns_classified_snapshot(self):
        page = FakePage(state={"url": "https://auth.openai.com/email-verification", "otp": True})
        assert page_state._quick_auth_state(page) == "otp"

    def test_evaluate_failure_is_unknown(self):
        assert page_state._quick_auth_state(FakePage(raises=True)) == "unknown"

    def test_non_mapping_snapshot_is_unknown(self):
        assert page_state._quick_auth_state(FakePage(state="not-a-dict")) == "unknown"


class TestEmailVerificationRoute:
    def test_auth_openai_email_verification(self):
        assert page_state._email_verification_route(FakePage(url="https://auth.openai.com/email-verification/")) is True

    def test_other_route(self):
        assert page_state._email_verification_route(FakePage(url="https://auth.openai.com/about-you")) is False
        assert page_state._email_verification_route(FakePage(url="https://chatgpt.com/email-verification")) is False

    def test_broken_url_attribute_is_false(self):
        class Broken:
            @property
            def url(self):
                raise ValueError("bad")

        assert page_state._email_verification_route(Broken()) is False


class TestProfileCompletionRequired:
    def test_profile_requires_completion(self):
        assert page_state._profile_completion_required("profile") is True

    def test_authenticated_is_done(self):
        assert page_state._profile_completion_required("authenticated") is False

    @pytest.mark.parametrize(
        ("state", "message"),
        [
            ("challenge", "manual_challenge_required"),
            ("identity_provider", "browser_unexpected_identity_provider"),
            ("login_password", "browser_existing_account"),
            ("email_verification", "browser_email_verification_stuck"),
            ("email_verification_stuck", "browser_email_verification_stuck"),
            ("unknown", "browser_registration_state_unknown"),
        ],
    )
    def test_terminal_states_raise(self, state, message):
        with pytest.raises(BrowserRegistrationError) as excinfo:
            page_state._profile_completion_required(state)
        assert str(excinfo.value) == message


class TestWaitForRegistrationState:
    def _clock(self, *values: float):
        it = iter(values)
        return patch.object(page_state.time, "monotonic", side_effect=lambda: next(it))

    def test_otp_returns_immediately_without_transition_wait(self):
        page = FakePage(state={"url": "https://auth.openai.com/email-verification", "otp": True})
        with self._clock(0.0, 0.0):
            assert page_state._wait_for_registration_state(page, timeout_seconds=5) == "otp"

    def test_transition_wait_reports_email_verification_route(self):
        page = FakePage(state={"url": "https://auth.openai.com/email-verification", "otp": True})
        with self._clock(0.0, 0.0):
            state = page_state._wait_for_registration_state(page, timeout_seconds=5, wait_for_otp_transition=True)
        assert state == "email_verification"

    def test_transition_wait_reports_authenticated_chatgpt(self):
        page = FakePage(state={"url": "https://chatgpt.com/", "otp": False}, url="https://chatgpt.com/")
        with self._clock(0.0, 0.0):
            state = page_state._wait_for_registration_state(page, timeout_seconds=5, wait_for_otp_transition=True)
        assert state == "authenticated"

    def test_transition_wait_reports_unexpected_identity_provider(self):
        page = FakePage(
            state={"url": "https://accounts.google.com/o/oauth2/auth", "otp": True},
            url="https://accounts.google.com/o/oauth2/auth",
        )
        with self._clock(0.0, 0.0):
            state = page_state._wait_for_registration_state(page, timeout_seconds=5, wait_for_otp_transition=True)
        assert state == "identity_provider"

    def test_unknown_page_times_out_to_unknown(self):
        page = FakePage(raises=True, url="https://auth.openai.com/x")
        with self._clock(0.0, 0.0, 100.0):
            state = page_state._wait_for_registration_state(page, timeout_seconds=1)
        assert state == "unknown"

    def test_passing_no_page_after_deadline_is_unknown(self):
        page = FakePage(raises=True, url="")
        with self._clock(10.0, 10.0, 50.0):
            assert page_state._wait_for_registration_state(page, timeout_seconds=0) == "unknown"

    def test_heartbeat_failure_is_logged_not_fatal(self):
        page = FakePage(state={"url": "https://chatgpt.com/", "otp": False})
        with (
            self._clock(0.0, 0.0),
            patch.object(page_state.dom_fields, "_browser_heartbeat", side_effect=RuntimeError("stale"), create=True),
        ):
            state = page_state._wait_for_registration_state(page, timeout_seconds=5, browser=object())
        assert state == "authenticated"

    def test_cancellation_propagates(self):
        page = FakePage(state={"url": "https://chatgpt.com/"})
        with (
            patch.object(
                page_state,
                "_raise_if_registration_cancelled",
                side_effect=BrowserRegistrationError("registration_cancelled"),
            ),
            pytest.raises(BrowserRegistrationError) as excinfo,
        ):
            page_state._wait_for_registration_state(page, timeout_seconds=5)
        assert str(excinfo.value) == "registration_cancelled"


class TestWaitAfterOtpSubmit:
    def test_no_otp_fields_means_accepted(self):
        page = FakePage(state={})
        with patch.object(page_state.dom_fields, "_otp_fields", return_value=None):
            assert page_state._wait_after_otp_submit(page, timeout_seconds=5) == "accepted"

    def test_invalid_marker_returns_invalid(self):
        page = FakePage(state={})
        with (
            patch.object(page_state.dom_fields, "_otp_fields", return_value=object()),
            patch.object(
                page_state.dom_fields,
                "_otp_page_state",
                return_value={"inputs": [{"aria_invalid": "true"}], "errors": []},
            ),
        ):
            assert page_state._wait_after_otp_submit(page, timeout_seconds=5) == "invalid"

    def test_require_transition_sees_authenticated(self):
        page = FakePage(state={"url": "https://chatgpt.com/", "otp": False})
        with (
            patch.object(page_state, "_raise_if_registration_cancelled"),
            patch.object(page_state.dom_fields, "_otp_fields", return_value=object()),
        ):
            assert page_state._wait_after_otp_submit(page, timeout_seconds=5, require_transition=True) == "accepted"
