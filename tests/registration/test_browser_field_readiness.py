from unittest.mock import MagicMock, patch

import pytest

from sms_tool.registration_drivers.base import BrowserRegistrationError
from sms_tool.registration_drivers.browser_flow import dom_fields, form_steps


def test_email_selector_excludes_disabled_and_readonly_controls():
    for selector in dom_fields.EDITABLE_EMAIL_SELECTOR.split(", "):
        assert ":not(:disabled)" in selector
        assert ":not([readonly])" in selector
        assert ":not([aria-disabled='true'])" in selector


def test_fill_race_is_bounded_and_classified_without_forcing_input():
    page = MagicMock()
    page.locator.return_value.first.fill.side_effect = TimeoutError("disabled during hydration")
    with patch.object(form_steps.page_state, "_manual_challenge", return_value=False):
        with pytest.raises(BrowserRegistrationError, match="browser_email_field_not_editable"):
            form_steps._fill_email(page, "test@example.com")
    page.locator.return_value.first.fill.assert_called_once_with("test@example.com", timeout=5_000)
    page.evaluate.assert_not_called()


def test_fill_email_polls_state_with_one_evaluate_per_round():
    class Field:
        def wait_for(self, **_kwargs):
            return None

        def fill(self, _value, **_kwargs):
            return None

        def input_value(self):
            return "test@example.com"

    class Locator:
        first = Field()

    class Page:
        url = "https://chatgpt.com/auth/login"

        def __init__(self):
            self.evaluate_calls: list[str] = []

        def locator(self, _selector):
            return Locator()

        def evaluate(self, script):
            self.evaluate_calls.append(script)
            return {"href": "https://chatgpt.com/auth/login", "hasOtp": True, "hasPwd": False}

        def wait_for_timeout(self, _timeout):
            return None

    page = Page()
    with (
        patch.object(form_steps, "_safe_submit_email_form", return_value=True),
        patch.object(form_steps.time, "monotonic", side_effect=[0.0, 0.0, 1.0]),
    ):
        form_steps._fill_email(page, "test@example.com")

    # One evaluate covers href + OTP/password presence; no per-selector locator polls.
    assert len(page.evaluate_calls) == 1
    assert "hasOtp" in page.evaluate_calls[0]


def test_fallback_selectors_share_one_wait_budget():
    page = MagicMock()
    page.locator.return_value.first.wait_for.side_effect = TimeoutError()
    selectors = tuple(f"input[name='field{i}']" for i in range(8))
    assert dom_fields._first_visible(page, selectors, timeout_ms=1000) is None
    calls = page.locator.return_value.first.wait_for.call_args_list
    assert sum(call.kwargs["timeout"] for call in calls) <= 1000


class _Mouse:
    def __init__(self) -> None:
        self.clicks: list[tuple[float, float]] = []

    def click(self, x: float, y: float) -> None:
        self.clicks.append((x, y))


class _Keyboard:
    def __init__(self) -> None:
        self.presses: list[str] = []
        self.inserted: list[str] = []

    def press(self, key: str) -> None:
        self.presses.append(key)

    def insert_text(self, text: str) -> None:
        self.inserted.append(text)


def test_safe_submit_email_form_clicks_visible_rect_with_mouse():
    class Page:
        def __init__(self) -> None:
            self.mouse = _Mouse()

        def evaluate(self, _script, _arg=None):
            return {"ok": True, "x": 42, "y": 84}

    page = Page()
    assert form_steps._safe_submit_email_form(page, "a@example.com") is True
    assert page.mouse.clicks == [(42.0, 84.0)]


def test_complete_profile_replays_actions_with_mouse_and_keyboard():
    class Page:
        def __init__(self) -> None:
            self.mouse = _Mouse()
            self.keyboard = _Keyboard()

        def wait_for_timeout(self, _ms):
            return None

        def evaluate(self, _script, _arg=None):
            return {
                "name": True,
                "birth": True,
                "actions": [
                    {"kind": "type", "x": 1, "y": 2, "value": "John Doe", "hasExisting": True},
                    {"kind": "spin", "x": 3, "y": 4, "value": "07"},
                    {"kind": "click", "x": 5, "y": 6, "value": ""},
                ],
            }

    page = Page()
    with patch.object(form_steps.dom_fields, "_click_continue") as cont:
        form_steps._complete_profile(page, "John Doe", "1990-07-15")
    assert page.mouse.clicks == [(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)]
    assert page.keyboard.presses == ["Control+A", "Backspace"]
    assert page.keyboard.inserted == ["John Doe", "07"]
    cont.assert_called_once()


def test_click_continue_and_passwordless_use_mouse_when_rect_available():
    class Page:
        def __init__(self) -> None:
            self.mouse = _Mouse()

        def get_by_role(self, *_args, **_kwargs):
            raise RuntimeError("no role")

        def locator(self, *_args, **_kwargs):
            raise RuntimeError("no locator")

        def evaluate(self, _script):
            return {"ok": True, "x": 9, "y": 10}

    page = Page()
    dom_fields._click_continue(page)
    assert dom_fields._click_passwordless_otp(page) is True
    assert page.mouse.clicks == [(9.0, 10.0), (9.0, 10.0)]


def test_human_focus_and_type_clicks_before_insert_and_clears_existing():
    events: list[tuple] = []

    class Field:
        def bounding_box(self):
            return {"x": 10, "y": 20, "width": 100, "height": 40}

        def input_value(self):
            return "old"

        def fill(self, *_args, **_kwargs):
            events.append(("fill",))

    class Page:
        mouse = type("M", (), {"click": lambda _s, x, y: events.append(("click", x, y))})()
        keyboard = type(
            "K",
            (),
            {
                "press": lambda _s, k: events.append(("press", k)),
                "insert_text": lambda _s, t: events.append(("insert", t)),
            },
        )()

    with patch.object(form_steps.random, "random", return_value=0.5):
        form_steps._human_focus_and_type(Page(), Field(), "new@example.com")

    assert events[0] == ("click", 60.0, 40.0)
    assert events[1:] == [("press", "Control+A"), ("press", "Backspace"), ("insert", "new@example.com")]


def test_human_focus_and_type_falls_back_to_fill_without_usable_box():
    class Field:
        def bounding_box(self):
            return {"x": 0, "y": 0, "width": 2, "height": 2}

        def fill(self, text, **kwargs):
            self.filled = (text, kwargs)

    class Page:
        mouse = object()
        keyboard = object()

    field = Field()
    form_steps._human_focus_and_type(Page(), field, "a@b.c", timeout=123)
    assert field.filled == ("a@b.c", {"timeout": 123})


def test_prefer_password_signup_mode_config_and_env(monkeypatch):
    monkeypatch.delenv("BROWSER302_PREFER_PASSWORD", raising=False)
    assert form_steps._prefer_password_signup_mode({}) is False
    assert form_steps._prefer_password_signup_mode({"registration": {"browser_prefer_password_mode": True}}) is True
    monkeypatch.setenv("BROWSER302_PREFER_PASSWORD", "1")
    assert form_steps._prefer_password_signup_mode(None) is True

    class Field:
        def bounding_box(self):
            return {"x": 0, "y": 0, "width": 50, "height": 20}

        def input_value(self):
            return ""

    class Page:
        mouse = type("M", (), {"click": lambda *_a: None})()
        keyboard = type(
            "K",
            (),
            {"press": lambda *_a: None, "insert_text": lambda *_a: None},
        )()

    with (
        patch.object(form_steps.dom_fields, "_click_passwordless_otp") as otp_click,
        patch.object(form_steps.dom_fields, "_first_visible", return_value=Field()),
        patch.object(form_steps.dom_fields, "_click_continue"),
    ):
        assert (
            form_steps._fill_password_if_present(
                Page(), "Secret!1", config={"registration": {"browser_prefer_password_mode": True}}
            )
            is True
        )
        otp_click.assert_not_called()


def test_try_enter_signup_password_page_navigates_same_origin_with_referer():
    calls: list[tuple] = []

    class Page:
        url = "https://auth.openai.com/email-verification?auth_page=abc"

        def goto(self, url, **kwargs):
            calls.append((url, kwargs))

    assert form_steps._try_enter_signup_password_page(Page(), timeout_ms=12000) is True
    assert calls == [
        (
            "https://auth.openai.com/create-account/password",
            {
                "wait_until": "domcontentloaded",
                "timeout": 12000,
                "referer": "https://auth.openai.com/email-verification?auth_page=abc",
            },
        )
    ]


def test_prefer_password_does_not_fall_back_to_passwordless_when_field_missing():
    class Page:
        pass

    with (
        patch.object(form_steps.dom_fields, "_click_passwordless_otp") as otp_click,
        patch.object(form_steps.dom_fields, "_first_visible", return_value=None),
        patch.object(form_steps.page_state, "_quick_auth_state", return_value="unknown"),
    ):
        assert (
            form_steps._fill_password_if_present(
                Page(), "Secret!1", config={"registration": {"browser_prefer_password_mode": True}}
            )
            is False
        )
        otp_click.assert_not_called()


def test_post_registration_dwell_env_overrides_config_default(monkeypatch):
    from sms_tool.registration_drivers.browser_flow import session as flow_session

    monkeypatch.setenv("BROWSER302_POST_REG_DWELL", "3,6")
    with (
        patch.object(flow_session.random, "uniform", return_value=4.5) as uniform,
        patch.object(flow_session.time, "sleep") as sleep,
    ):
        seconds = flow_session._post_registration_dwell(
            {"registration": {"post_registration_dwell_seconds_range": "18,45"}}
        )
    assert seconds == 4.5
    uniform.assert_called_once_with(3.0, 6.0)
    sleep.assert_called_once_with(4.5)


def test_wait_for_post_password_state_polls_until_password_form_unmounts():
    """A stale "password" answer right after submit skips the OTP poll entirely."""
    from sms_tool.registration_drivers.browser_flow import orchestrator

    class Page:
        def wait_for_timeout(self, _ms):
            return None

    states = iter(["password", "password", "otp"])
    with patch.object(
        orchestrator, "_wait_and_validate_user_register_state", side_effect=lambda *a, **k: next(states)
    ) as waiter:
        assert orchestrator._wait_for_post_password_state(Page(), browser=None, timeout=15, config={}) == "otp"
    assert waiter.call_count == 3
