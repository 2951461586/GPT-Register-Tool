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

        def evaluate(self, _script, _arg=None):
            return {
                "name": True,
                "birth": True,
                "actions": [
                    {"kind": "type", "x": 1, "y": 2, "value": "John Doe"},
                    {"kind": "spin", "x": 3, "y": 4, "value": "07"},
                    {"kind": "click", "x": 5, "y": 6, "value": ""},
                ],
            }

    page = Page()
    with patch.object(form_steps.dom_fields, "_click_continue") as cont:
        form_steps._complete_profile(page, "John Doe", "1990-07-15")
    assert page.mouse.clicks == [(1.0, 2.0), (3.0, 4.0), (5.0, 6.0)]
    assert page.keyboard.presses == ["Control+A"]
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
