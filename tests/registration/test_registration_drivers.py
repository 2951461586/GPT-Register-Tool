import contextlib
import io
import json
import os
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sms_tool.registration.batch_runner import run_batch_impl
from sms_tool.config import ConfigError, validate_config, validate_registration_driver_config
from sms_tool.registration_drivers.base import normalize_registration_driver
from sms_tool.registration_drivers.browser_session import _playwright_proxy
from sms_tool.registration_drivers.playwright import build_browser_session_file
from sms_tool.registration.outcome import _browser_mailbox_snapshot
from sms_tool.registration import run_email


class RegistrationDriverTests(unittest.TestCase):
    @staticmethod
    def _session_kwargs():
        return {
            "proxy": None,
            "headless": True,
            "timeout_ms": 5_000,
            "locale": "en-US",
            "timezone_id": "America/New_York",
        }

    def test_protocol_is_default_and_reference_aliases_normalize(self):
        self.assertEqual(normalize_registration_driver(), "protocol")
        self.assertEqual(normalize_registration_driver(config={"registration": {"driver": "playwright"}}), "playwright")
        for alias in ("protocol", "api", "http"):
            with self.subTest(alias=alias):
                self.assertEqual(normalize_registration_driver(alias), "protocol")
        for alias in ("browser", "fingerprint", "fingerprint_browser", "roxybrowser"):
            with self.subTest(alias=alias):
                self.assertEqual(normalize_registration_driver(alias), "roxy")

    def test_the_pre_rename_camoufox_spelling_still_resolves(self):
        """Camoufox became Camoucat on 2026-12-08; old configs say camoufox."""
        self.assertEqual(normalize_registration_driver("camoufox"), "camoucat")
        self.assertEqual(normalize_registration_driver(config={"registration": {"driver": "camoufox"}}), "camoucat")

    def test_a_config_with_the_legacy_camoufox_section_still_validates(self):
        """The backend died on startup for every pre-rename config while this
        section key was rejected (WPF then reported 'no payload')."""
        validate_config(
            {
                "chatgpt": {},
                "registration": {"driver": "camoufox", "drivers": {"camoufox": {"humanize": False}}},
            }
        )
        with self.assertRaisesRegex(ConfigError, "unsupported registration driver config: mystery"):
            validate_config({"chatgpt": {}, "registration": {"drivers": {"mystery": {}}}})

    def test_driver_config_reads_the_pre_rename_section_and_env_var(self):
        from sms_tool.kernel.driver_env import driver_config

        legacy = {"registration": {"drivers": {"camoufox": {"humanize": False, "max_width": 1366}}}}
        self.assertEqual(dict(driver_config(legacy, "camoucat")), {"humanize": False, "max_width": 1366})
        with patch.dict(os.environ, {"CAMOUFOX_GEOIP": "false"}, clear=False):
            os.environ.pop("CAMOUCAT_GEOIP", None)
            self.assertIs(driver_config({}, "camoucat")["geoip"], False)

    def test_unknown_driver_is_not_silently_downgraded_to_protocol(self):
        with self.assertRaisesRegex(ValueError, "unsupported registration driver: mystery"):
            normalize_registration_driver("mystery")

        with self.assertRaisesRegex(ValueError, "unsupported registration driver: mystery"):
            normalize_registration_driver(config={"registration": {"driver": "mystery"}})

    def test_playwright_proxy_uses_canonical_credentials(self):
        self.assertEqual(
            _playwright_proxy("http://user:pass@example.test:8080"),
            {"server": "http://example.test:8080", "username": "user", "password": "pass"},
        )

    def test_browser_result_uses_canonical_session_contract(self):
        session = build_browser_session_file(
            {
                "email": "user@example.com",
                "password": "Password!1",
                "access_token": "at",
                "auth_session": {"user": {"email": "user@example.com"}},
                "registration_driver": "playwright",
            }
        )
        self.assertEqual(session["email"], "user@example.com")
        self.assertEqual(session["access_token"], "at")
        self.assertEqual(session["registration_driver"], "playwright")

    def test_browser_result_persists_mode_and_diagnostics(self):
        diagnostics = {"url": "https://chatgpt.com/", "title": "ChatGPT"}
        session = build_browser_session_file(
            {
                "email": "user@example.com",
                "registration_driver": "playwright",
                "registration_mode": "browser",
                "browser_diagnostics": diagnostics,
            }
        )
        self.assertEqual(session["registration_mode"], "browser")
        self.assertEqual(session["registration_driver"], "playwright")
        self.assertEqual(session["browser_diagnostics"], diagnostics)

    def test_browser_result_persists_sanitized_proxy_audit(self):
        audit = {"pool_index": 1, "expected_country": "US", "actual_country": "US", "scheme": "http"}
        session = build_browser_session_file(
            {
                "email": "user@example.com",
                "registration_driver": "cloak",
                "proxy_audit": audit,
            }
        )
        self.assertEqual(session["proxy_audit"], audit)

    def test_browser_result_preserves_mailbox_credentials_for_session_artifact(self):
        session = build_browser_session_file(
            {
                "email": "user@example.com",
                "access_token": "chatgpt-at",
                "mailbox": {
                    "email": "user@example.com",
                    "provider": "graph",
                    "token": "mailbox-token",
                    "refresh_token": "mailbox-refresh-token",
                },
            }
        )

        self.assertEqual(session["mailbox"]["token"], "mailbox-token")
        self.assertEqual(session["mailbox"]["refresh_token"], "mailbox-refresh-token")

    def test_browser_mailbox_snapshot_exposes_only_non_secret_metadata(self):
        mailbox = SimpleNamespace(
            email="user@example.com",
            source="pool",
            provider="graph",
            order_no="order-1",
            auth_mode="oauth_refresh",
            purchase_id="purchase-1",
            project_name="project-1",
            price="0.10",
            password="mail-password",
            login_password="login-password",
            refresh_token="mail-refresh-token",
            access_token="mail-access-token",
            token="provider-token",
            client_secret="client-secret",
            seen_message_id="message-1",
            message_content="verification code 123456",
            otp="123456",
            proxy="http://user:pass@proxy.test:8080",
        )

        snapshot = _browser_mailbox_snapshot(mailbox)

        self.assertEqual(
            snapshot,
            {
                "email": "user@example.com",
                "source": "pool",
                "provider": "graph",
                "order_no": "order-1",
                "auth_mode": "oauth_refresh",
                "purchase_id": "purchase-1",
                "project_name": "project-1",
                "price": "0.10",
            },
        )
        self.assertFalse(
            {
                "password",
                "login_password",
                "refresh_token",
                "access_token",
                "token",
                "client_secret",
                "seen_message_id",
                "message_content",
                "otp",
                "proxy",
            }
            & snapshot.keys()
        )

    def test_example_config_uses_runtime_roxy_api_default(self):
        config_path = Path(__file__).resolve().parents[2] / "config.example.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        # 50000 is the correct Roxy default (50100 was a stale port that pointed
        # at a dead endpoint); the example file must match the runtime default.
        self.assertEqual(
            config["registration"]["drivers"]["roxy"]["api_base"],
            "http://127.0.0.1:50000",
        )

    def test_browser_registration_rejects_protocol_and_unknown_driver(self):
        from sms_tool.registration_drivers.playwright import run_browser_registration

        mailbox = type("Mailbox", (), {"email": "user@example.com"})()
        config = {"chatgpt": {"chat_base_url": "https://chatgpt.com"}, "registration": {}}
        for driver in ("protocol", "not-a-driver"):
            with self.subTest(driver=driver):
                result = run_browser_registration(
                    driver_name=driver,
                    proxy=None,
                    password="Password!1",
                    mailbox=mailbox,
                    config=config,
                )
                self.assertFalse(result["success"])
                self.assertEqual(result["failure_class"], "configuration")

    @patch("sms_tool.registration.handlers.RegistrationEmailWorkflow")
    def test_run_email_forwards_registration_seams(self, workflow_cls):
        workflow_cls.return_value.run.return_value = {"success": True}
        persistence = object()
        post_process = lambda value: value
        mailbox = type("Mailbox", (), {"email": "user@example.com"})()
        result = run_email(
            mailbox=mailbox,
            registration_driver="protocol",
            runtime_config={"chatgpt": {}, "registration": {}},
            persistence=persistence,
            post_process_result=post_process,
        )
        self.assertTrue(result["success"])
        self.assertIs(workflow_cls.call_args.kwargs["persistence"], persistence)
        self.assertIs(workflow_cls.call_args.kwargs["post_process_result"], post_process)

    def test_browser_driver_credentials_accept_environment_overrides(self):
        config = {"registration": {"drivers": {"roxy": {}}}}
        with patch.dict(os.environ, {"ROXY_WORKSPACE_ID": "env-workspace"}, clear=False):
            self.assertEqual(validate_registration_driver_config(config, "roxy"), "roxy")

    @patch("sms_tool.registration_drivers.playwright.run_browser_registration")
    def test_run_email_dispatches_every_explicit_browser_driver(self, browser_run):
        browser_run.return_value = {"success": False, "error": "manual_challenge_required"}
        mailbox = type("Mailbox", (), {"email": "user@example.com"})()
        for driver in ("playwright", "roxy", "cloak", "camoucat"):
            with self.subTest(driver=driver):
                browser_run.reset_mock()
                result = run_email(
                    mailbox=mailbox,
                    registration_driver=driver,
                    runtime_config={
                        "chatgpt": {"auth_base_url": "https://auth.openai.com", "chat_base_url": "https://chatgpt.com"},
                        "registration": {
                            "driver": "protocol",
                            "drivers": {
                                "roxy": {"workspace_id": "7"},
                            },
                        },
                    },
                )
                self.assertEqual(result["error"], "manual_challenge_required")
                browser_run.assert_called_once()
                self.assertEqual(browser_run.call_args.kwargs["driver_name"], driver)
                self.assertIsNone(browser_run.call_args.kwargs["probe_fn"])

    @patch("sms_tool.registration_drivers.playwright.run_browser_registration")
    def test_run_email_rejects_missing_driver_credentials_before_browser_dispatch(self, browser_run):
        mailbox = type("Mailbox", (), {"email": "user@example.com"})()
        expected = {
            "roxy": "roxy_workspace_id_missing",
            "browser302": "browser302_api_key_missing",
        }
        for driver, error_code in expected.items():
            with self.subTest(driver=driver):
                browser_run.reset_mock()
                with self.assertRaisesRegex(ConfigError, f"^{error_code}$"):
                    run_email(
                        mailbox=mailbox,
                        registration_driver=driver,
                        runtime_config={
                            "chatgpt": {
                                "auth_base_url": "https://auth.openai.com",
                                "chat_base_url": "https://chatgpt.com",
                            },
                            "registration": {"driver": "protocol"},
                        },
                    )
                browser_run.assert_not_called()

    # run_browser_registration 现在在调用时才解析 session_factory 默认值
    # （external_sessions.create_browser_session），所以 patch 源模块对默认调用
    # 也真正生效；本测试仍显式传入 session_factory 作为稳定 seam。
    @patch("sms_tool.registration_drivers.external_sessions.create_browser_session")
    def test_missing_playwright_dependency_is_sanitized(self, session_cls):
        session_cls.side_effect = RuntimeError("browser_dependency_missing:playwright")
        mailbox = type(
            "Mailbox",
            (),
            {
                "email": "user@example.com",
                "provider": "graph",
                "password": "mail-password",
                "refresh_token": "mail-refresh-token",
                "token": "provider-token",
            },
        )()
        result = __import__(
            "sms_tool.registration_drivers.playwright", fromlist=["run_playwright_registration"]
        ).run_playwright_registration(
            proxy=None,
            password="Password!1",
            mailbox=mailbox,
            config={"chatgpt": {"chat_base_url": "https://chatgpt.com"}, "registration": {}},
            session_factory=session_cls,
        )
        self.assertFalse(result["success"])
        self.assertIn("browser_dependency_missing", result["error"])
        self.assertEqual(result["mailbox"], {"email": "user@example.com", "provider": "graph"})

    def test_explicit_protocol_driver_overrides_browser_config_in_batch(self):
        calls = []

        def run_email(**kwargs):
            calls.append(kwargs)
            return {"success": True, "email": kwargs["mailbox"].email}

        with patch(
            "sms_tool.registration.batch_runner.CFG",
            {
                "registration": {"driver": "roxy"},
                "email_registration": {},
            },
        ):
            result = run_batch_impl(
                count=1,
                workers=1,
                mailboxes=[SimpleNamespace(email="user@example.com")],
                registration_driver="protocol",
                run_email_func=run_email,
            )

        self.assertTrue(result[0]["success"])
        self.assertEqual(calls[0]["registration_driver"], "protocol")

    @patch("sms_tool.registration.batch_runner.infer_proxy_country", side_effect=["US", "DE"])
    @patch("sms_tool.registration.batch_runner.refresh_proxy_sid", side_effect=lambda value: value + "-sid")
    @patch(
        "sms_tool.registration.batch_runner.select_registration_proxy_pool", side_effect=lambda pool, _fallback: pool
    )
    def test_roxy_country_mismatch_keeps_pinned_proxy_on_retry(
        self,
        _select_pool,
        _refresh_sid,
        _infer_country,
    ):
        # Audit #4: a retry must NOT rotate to a different pool member -- that
        # egress churn is a ban trigger.  The account stays pinned to pool[0];
        # on retry only the sticky session id is refreshed.
        calls = []

        def run_email(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {
                    "success": False,
                    "error": "roxy_proxy_country_mismatch:country_mismatch:DE",
                    "failure_class": "network",
                }
            return {"success": True}

        result = run_batch_impl(
            count=1,
            workers=1,
            max_attempts=2,
            retry_delay_seconds=0,
            proxy_pool=["http://pool-a.test:8000", "http://pool-b.test:8000"],
            registration_driver="roxy",
            run_email_func=run_email,
        )

        self.assertTrue(result[0]["success"])
        # Both attempts stay on the pinned pool[0] egress (only the sid is
        # refreshed each time, which the patched refresh_proxy_sid makes a
        # no-op here).
        self.assertEqual(
            [call["proxy"] for call in calls],
            [
                "http://pool-a.test:8000-sid",
                "http://pool-a.test:8000-sid",
            ],
        )
        self.assertEqual(calls[0]["proxy_metadata"]["pool_index"], 0)
        self.assertEqual(calls[1]["proxy_metadata"]["pool_index"], 0)
        self.assertEqual(calls[0]["proxy_metadata"]["expected_country"], "US")
        self.assertNotIn("proxy", calls[0]["proxy_metadata"])


class BrowserWorkerLimitTests(unittest.TestCase):
    """``registration.browser_worker_limit`` is an optional extra cap.

    Unset/0 follows the requested worker count (UI allows 1-8); an explicit
    positive value still clamps. Regression guard for the old hardcoded 2.
    """

    def _run_batch(self, registration_cfg, *, workers=4, count=4, parties=None, hold=0.5):
        """Run one batch and measure *guaranteed* concurrency, not observed timing.

        ``peak`` alone is a race: the batch threads each do real work before
        ``run_email`` is reached, so on a loaded runner (CI runs the suite with
        ``-n 4 --dist loadfile``) four workers with a 0.05 s body peaked at 2-3
        and the assertion ``peak == 4`` failed for reasons that have nothing to
        do with ``browser_worker_limit``. A barrier makes the claim deterministic
        in both directions: the first ``parties`` calls must be alive at the same
        moment (barrier satisfied ⇒ at least N concurrent), and the hold keeps
        them alive long enough for ``peak`` to be the real ceiling.
        """
        parties = workers if parties is None else parties
        barrier = threading.Barrier(parties, timeout=20.0)
        state = {"entered": 0, "satisfied": False, "broken": False}
        lock = threading.Lock()
        active = 0
        peak = 0

        def run_email(**kwargs):
            nonlocal active, peak
            with lock:
                state["entered"] += 1
                index = state["entered"]
                active += 1
                peak = max(peak, active)
            if index <= parties:
                try:
                    barrier.wait()
                    with lock:
                        state["satisfied"] = True
                except threading.BrokenBarrierError:
                    with lock:
                        state["broken"] = True
            time.sleep(hold)
            with lock:
                active -= 1
            return {"success": True, "email": kwargs["mailbox"].email}

        mailboxes = [SimpleNamespace(email=f"user{i}@example.com") for i in range(count)]
        stdout = io.StringIO()
        with patch(
            "sms_tool.registration.batch_runner.CFG",
            {
                "registration": registration_cfg,
                "email_registration": {},
            },
        ):
            with contextlib.redirect_stdout(stdout):
                result = run_batch_impl(
                    count=count,
                    workers=workers,
                    mailboxes=mailboxes,
                    registration_driver="camoucat",
                    run_email_func=run_email,
                )
        return result, peak, stdout.getvalue(), state

    def test_unset_limit_follows_the_requested_worker_count(self):
        result, peak, out, state = self._run_batch({"driver": "camoucat"})
        self.assertTrue(state["satisfied"], "four workers were never concurrent")
        self.assertEqual(peak, 4)
        self.assertTrue(all(item["success"] for item in result))
        self.assertNotIn("Browser worker limit", out)

    def test_zero_limit_follows_the_requested_worker_count(self):
        _, peak, out, state = self._run_batch({"driver": "camoucat", "browser_worker_limit": 0})
        self.assertTrue(state["satisfied"], "four workers were never concurrent")
        self.assertEqual(peak, 4)
        self.assertNotIn("Browser worker limit", out)

    def test_explicit_limit_still_caps_workers(self):
        _, peak, out, state = self._run_batch({"driver": "camoucat", "browser_worker_limit": 3}, parties=3)
        self.assertTrue(state["satisfied"], "the three allowed workers were never concurrent")
        # ≥3 is proven by the satisfied barrier; ≤3 by the peak, because the hold
        # keeps every live worker inside ``run_email`` at the same time.
        self.assertEqual(peak, 3)
        self.assertIn("Browser worker limit: 4 -> 3", out)


if __name__ == "__main__":
    unittest.main()
