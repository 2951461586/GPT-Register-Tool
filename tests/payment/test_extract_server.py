"""Offline unit tests for the external Paylink Extraction Server (提链服务器) adapter."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import requests

from sms_tool.pay_link.extract_server import (
    ExtractLinkServerConfig,
    extract_link_via_server,
    query_extract_server_cdk,
    resolve_extract_server_config,
)
from sms_tool.payment import link_manager as manager


class ExtractServerConfigTests(unittest.TestCase):
    def test_defaults_to_fail_closed_only_mode_when_unconfigured(self):
        cfg = resolve_extract_server_config({"chatgpt": {}, "protocol_payments": {}}, environ={})
        self.assertEqual(cfg.mode, "only")
        self.assertTrue(cfg.active)
        self.assertFalse(cfg.configured)
        self.assertTrue(cfg.applies_to("pix"))

    def test_explicit_off_mode_disables_server(self):
        cfg = resolve_extract_server_config(
            {"chatgpt": {}, "protocol_payments": {"extract_link_server": {"enabled": False, "mode": "off"}}},
            environ={},
        )
        self.assertEqual(cfg.mode, "off")
        self.assertFalse(cfg.active)
        self.assertFalse(cfg.applies_to("pix"))

    def test_env_base_and_cdk_configure_server(self):
        cfg = resolve_extract_server_config(
            {"chatgpt": {}, "protocol_payments": {}},
            environ={
                "EXTRACT_LINK_API_BASE": "https://paylink.example.test/",
                "EXTRACT_LINK_CDK": "cdk-demo-token",
                "EXTRACT_LINK_TYPE": "pix",
                "EXTRACT_LINK_WORKERS": "6",
                "EXTRACT_LINK_TIMEOUT": "45",
            },
        )
        self.assertEqual(cfg.mode, "only")
        self.assertTrue(cfg.active)
        self.assertTrue(cfg.configured)
        self.assertEqual(cfg.api_base, "https://paylink.example.test")
        self.assertEqual(cfg.request_url(), "https://paylink.example.test/api/v1/extract")
        self.assertEqual(cfg.default_type, "pix")
        self.assertEqual(cfg.workers, 6)
        self.assertEqual(cfg.timeout_seconds, 45)
        self.assertTrue(cfg.applies_to("pix"))

    def test_config_method_filter_and_mode_aliases(self):
        cfg = resolve_extract_server_config(
            {
                "chatgpt": {},
                "protocol_payments": {
                    "extract_link_server": {
                        "enabled": True,
                        "mode": "server",
                        "api_base": "https://paylink.example.test",
                        "cdk": "cdk-secret",
                        "endpoint": "v2/extract",
                        "methods": ["pix", "paypal"],
                        "pass_proxy": False,
                        "verify_tls": False,
                    }
                },
            },
            environ={},
        )
        self.assertEqual(cfg.mode, "only")
        self.assertEqual(cfg.request_url(), "https://paylink.example.test/v2/extract")
        self.assertTrue(cfg.applies_to("pix"))
        self.assertTrue(cfg.applies_to("paypal"))
        self.assertFalse(cfg.applies_to("momo"))
        self.assertFalse(cfg.pass_proxy)
        self.assertFalse(cfg.verify_tls)


class ExtractServerClientTests(unittest.TestCase):
    def test_security_gate_fails_closed_when_missing_config(self):
        cfg = ExtractLinkServerConfig(mode="only", api_base="", cdk="")
        result = extract_link_via_server("pix", "eyJ.tok.sig", config=cfg)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "extract_server_not_configured")
        self.assertEqual(result["status_code"], 501)
        self.assertFalse(result["retryable"])

    def test_rejects_non_http_api_base(self):
        cfg = ExtractLinkServerConfig(mode="only", api_base="file:///etc/passwd", cdk="cdk-1")
        result = extract_link_via_server("pix", "tok", config=cfg)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "extract_server_invalid_url")

    def test_parses_nested_data_and_extracted_links_shapes(self):
        cfg = ExtractLinkServerConfig(mode="only", api_base="https://paylink.example.test", cdk="cdk-test")
        captured: dict[str, Any] = {}

        def transport(url, payload, headers, timeout, verify_tls):
            captured["url"] = url
            captured["payload"] = payload
            captured["headers"] = headers
            captured["timeout"] = timeout
            captured["verify_tls"] = verify_tls
            return 200, {
                "success": True,
                "data": {
                    "extracted_links": [{"pay_url": "https://checkout.example.test/pix/123", "qr_data": "00020101"}],
                    "currency": "BRL",
                    "order_id": "ord_1",
                },
            }

        result = extract_link_via_server(
            "pix",
            "at-sample",
            proxy="http://u:p@proxy.example.test:8080",
            auth_context={"email": "user@example.test"},
            config=cfg,
            transport=transport,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["url"], "https://checkout.example.test/pix/123")
        self.assertEqual(result["qr_data"], "00020101")
        self.assertEqual(result["source"], "extract_link_server")
        self.assertEqual(result["order_id"], "ord_1")
        self.assertEqual(captured["url"], "https://paylink.example.test/api/v1/extract")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer cdk-test")
        self.assertEqual(captured["headers"]["X-CDK-Token"], "cdk-test")
        self.assertEqual(captured["payload"]["email"], "user@example.test")

    def test_http_errors_and_secret_scrubbing(self):
        cdk = "CDK_SUPER_SECRET_999"
        tok = "AT_SUPER_SECRET_888"
        cfg = ExtractLinkServerConfig(mode="only", api_base="https://paylink.example.test", cdk=cdk)

        for status_code, expected_code, expected_retryable in (
            (401, "extract_server_auth_failed", False),
            (429, "extract_server_rate_limited", True),
            (501, "extract_server_not_configured", False),
            (503, "extract_server_unavailable", True),
        ):
            with self.subTest(status_code=status_code):
                res = extract_link_via_server(
                    "paypal",
                    tok,
                    config=cfg,
                    transport=lambda *_: (status_code, {"error": f"bad cdk={cdk} tok={tok}"}),
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["error_code"], expected_code)
                self.assertEqual(res["retryable"], expected_retryable)
                self.assertNotIn(cdk, res["error"])
                self.assertNotIn(tok, res["error"])

    def test_timeout_and_transport_exceptions_are_classified_and_scrubbed(self):
        cdk = "CDK_SENSITIVE_XYZ"
        tok = "TOKEN_SENSITIVE_ABC"
        cfg = ExtractLinkServerConfig(mode="only", api_base="https://paylink.example.test", cdk=cdk, timeout_seconds=12)

        with patch("sms_tool.pay_link.extract_server.requests.post", side_effect=requests.Timeout(f"timeout {cdk}")):
            res = extract_link_via_server("paypal", tok, config=cfg)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "timed_out")
        self.assertEqual(res["error_code"], "extract_server_timeout")
        self.assertTrue(res["retryable"])
        self.assertNotIn(cdk, res["error"])

        with patch(
            "sms_tool.pay_link.extract_server.requests.post",
            side_effect=requests.ConnectionError(f"conn refused {tok}"),
        ):
            res2 = extract_link_via_server("paypal", tok, config=cfg)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["error_code"], "extract_server_transport_error")
        self.assertTrue(res2["retryable"])
        self.assertNotIn(tok, res2["error"])


class ExtractServerManagerRoutingTests(unittest.TestCase):
    def test_manager_routes_all_methods_through_extract_server(self):
        cfg = {
            "chatgpt": {},
            "protocol_payments": {
                "extract_link_server": {
                    "enabled": True,
                    "mode": "only",
                    "api_base": "https://paylink.example.test",
                    "cdk": "cdk-route-test",
                }
            },
        }
        for method, url in (
            ("paypal", "https://www.paypal.com/agreements/approve?ba_token=BA-TEST"),
            ("kakao", "https://pay.openai.com/c/pay/cs_test_kakao"),
            ("pix", "https://checkout.example.test/pix/123"),
            ("direct_card", "https://chatgpt.com/checkout/openai_llc/oaics_test"),
        ):
            with (
                self.subTest(method=method),
                tempfile.TemporaryDirectory() as tmp,
                patch("sms_tool.pay_link.persistence._state_path", return_value=Path(tmp) / "runs.jsonl"),
                patch(
                    "sms_tool.pay_link.registry.extract_link_via_server",
                    return_value={
                        "ok": True,
                        "status": "completed",
                        "payment_method": method,
                        "source": "extract_link_server",
                        "url": url,
                        "link_type": f"{method}_extract_server",
                    },
                ) as remote_exec,
            ):
                result = manager.generate_payment_link("at-token", payment_method=method, runtime_config=cfg)
            self.assertTrue(result["ok"])
            self.assertEqual(result["source"], "extract_link_server")
            self.assertEqual(result["url"], url)
            self.assertEqual(result["manager_state"], "completed")
            remote_exec.assert_called_once()

    def test_unconfigured_server_fails_closed(self):
        cfg = {
            "chatgpt": {},
            "protocol_payments": {
                "extract_link_server": {
                    "enabled": True,
                    "mode": "only",
                    "api_base": "",
                    "cdk": "",
                }
            },
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("sms_tool.pay_link.persistence._state_path", return_value=Path(tmp) / "runs.jsonl"),
        ):
            result = manager.generate_payment_link("at-token", payment_method="paypal", runtime_config=cfg)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "extract_server_not_configured")
        self.assertEqual(result["manager_state"], "failed")

    def test_disabled_server_reports_disabled(self):
        cfg = {
            "chatgpt": {},
            "protocol_payments": {
                "extract_link_server": {
                    "enabled": False,
                    "mode": "off",
                    "api_base": "",
                    "cdk": "",
                }
            },
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("sms_tool.pay_link.persistence._state_path", return_value=Path(tmp) / "runs.jsonl"),
        ):
            result = manager.generate_payment_link("at-token", payment_method="pix", runtime_config=cfg)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "extract_server_disabled")
        self.assertEqual(result["manager_state"], "failed")

    def test_default_dataclass_mode_and_pooled_session_reuse(self):
        from types import SimpleNamespace
        from sms_tool.pay_link import extract_server as srv
        from sms_tool.paypal.extract import PPLinkExtractor

        self.assertEqual(ExtractLinkServerConfig().mode, "only")
        s1 = srv._pooled_http_session()
        s2 = srv._pooled_http_session()
        self.assertIs(s1, s2)

        cfg = ExtractLinkServerConfig(mode="only", api_base="https://paylink.example.test", cdk="cdk-1")
        with patch.object(
            s1,
            "post",
            return_value=SimpleNamespace(
                status_code=200,
                text='{"ok":true,"url":"https://pay.example.test/1"}',
                json=lambda: {"ok": True, "url": "https://pay.example.test/1"},
            ),
        ) as pooled_post:
            res = extract_link_via_server("paypal", "tok-1", config=cfg)
        self.assertTrue(res["ok"])
        self.assertEqual(res["url"], "https://pay.example.test/1")
        pooled_post.assert_called_once()

        # Also verify PPLinkExtractor forwards device_id + fingerprint_profile, normalizes socks5h, and closes handles
        seen_new_session: list[tuple[str, dict[str, Any]]] = []
        closed_handles: list[str] = []

        class _TrackedSession:
            def __init__(self, label: str):
                self.label = label
                self.headers: dict[str, str] = {}
                self.proxies: dict[str, str] = {}

            def close(self):
                closed_handles.append(self.label)

        def fake_new_session(proxy: str = "", **kwargs: Any):
            seen_new_session.append((proxy, kwargs))
            return _TrackedSession(f"sess-{len(seen_new_session)}")

        with patch("sms_tool.paypal.extract._new_session", side_effect=fake_new_session):
            ext = PPLinkExtractor(
                "at-pp",
                approve_proxy="socks5://user:pw@exit.example.test:1080",
                stripe_init_proxy="socks5://user:pw@stripe.example.test:1080",
                device_id="did-pp-123",
                fingerprint_profile="firefox155",
            )
            approve_sess = ext._approve_session()
            ext.approve_proxy = "socks5://user:pw@rotated.example.test:1080"
            ext._approve_session()
            self.assertEqual(approve_sess.proxies["https"], "socks5h://user:pw@rotated.example.test:1080")
            ext._set_stripe_proxy("socks5://user:pw@stripe2.example.test:1080")
            ext._reset_workflow_context()

        self.assertEqual(seen_new_session[0][0], "socks5h://user:pw@exit.example.test:1080")
        self.assertEqual(seen_new_session[0][1]["device_id"], "did-pp-123")
        self.assertEqual(seen_new_session[0][1]["profile_name"], "firefox155")
        self.assertEqual(sorted(closed_handles), ["sess-1", "sess-2"])


class ExtractServerQuotaTests(unittest.TestCase):
    """``query_extract_server_cdk`` diagnostics: never a prerequisite, never leaks the CDK."""

    def _cfg(self) -> ExtractLinkServerConfig:
        return ExtractLinkServerConfig(api_base="https://paylink.example.test", cdk="cdk-demo-token")

    def test_unconfigured_server_reports_not_configured(self):
        result = query_extract_server_cdk(runtime_config={"chatgpt": {}, "protocol_payments": {}}, options={})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "extract_server_not_configured")
        self.assertEqual(result["operation"], "query_cdk_quota")

    def test_quota_request_uses_the_cdk_endpoint_and_redacts_echoed_cdk(self):
        seen: list[tuple[Any, ...]] = []

        def transport(url: str, payload: Any, headers: dict[str, str], timeout: int, verify: bool):
            seen.append((url, payload, headers, timeout, verify))
            return 200, {"data": {"remaining": 12, "cdk": "cdk-demo-token"}}

        result = query_extract_server_cdk(config=self._cfg(), transport=transport)
        self.assertTrue(result["ok"])
        self.assertEqual(result["quota"]["data"]["remaining"], 12)
        self.assertEqual(result["quota"]["data"]["cdk"], "[REDACTED]")
        url, payload, headers, _, _ = seen[0]
        self.assertEqual(url, "https://paylink.example.test/api/cdk?code=cdk-demo-token")
        self.assertIsNone(payload)
        self.assertEqual(headers["X-CDK-Token"], "cdk-demo-token")

    def test_http_404_is_a_plain_http_error_not_a_fallback(self):
        result = query_extract_server_cdk(config=self._cfg(), transport=lambda *_: (404, {"error": "no such endpoint"}))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "extract_server_http_error")
        self.assertEqual(result["status_code"], 404)
        self.assertNotIn("payment_method", result)

    def test_timeout_is_retryable(self):
        def transport(*_):
            raise requests.Timeout("slow")

        result = query_extract_server_cdk(config=self._cfg(), transport=transport)
        self.assertEqual(result["error_code"], "extract_server_timeout")
        self.assertTrue(result["retryable"])


class ExtractServerQuotaCommandTests(unittest.TestCase):
    """The desktop reads one IPC frame; the CLI reads pretty JSON and a non-zero exit."""

    def _context(self):
        from sms_tool.commands import payment as payment_commands

        return payment_commands.PaymentCommandContext(
            read_email_file=lambda _: [],
            payment_method=lambda _args: "paypal",
            resolve_access_token=lambda _args: ("", None),
            payment_stage_args=lambda *a, **k: (None, None, None, None),
            promotion_proxy_arg=lambda *a, **k: None,
            stage_country_overrides=lambda *a, **k: {},
            payment_country=lambda *a, **k: "US",
            protocol_proxy_pool=lambda: [],
            has_explicit_payment_proxy=lambda _args: False,
            runtime_config={"chatgpt": {}, "protocol_payments": {}},
        )

    def _run(self, *, report: dict[str, Any], desktop_ipc: bool) -> str:
        import contextlib
        import io
        from argparse import Namespace

        from sms_tool.commands import payment as payment_commands

        class _StubLinkManager:
            def query_extract_server_cdk(self, *, runtime_config=None):
                return report

        buffer = io.StringIO()
        with (
            patch.object(payment_commands, "_link_manager", return_value=_StubLinkManager()),
            contextlib.redirect_stdout(buffer),
        ):
            payment_commands.extract_server_quota(Namespace(desktop_ipc=desktop_ipc), self._context())
        return buffer.getvalue()

    def test_desktop_ipc_emits_one_single_line_frame(self):
        from sms_tool.desktop.ipc import IPC_PREFIX

        output = self._run(report={"ok": True, "quota": {"remaining": 42}}, desktop_ipc=True)
        lines = [line for line in output.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith(IPC_PREFIX))
        self.assertIn('"remaining":42', lines[0])

    def test_failed_query_exits_non_zero(self):
        with self.assertRaises(SystemExit) as raised:
            self._run(report={"ok": False, "error_code": "extract_server_not_configured"}, desktop_ipc=True)
        self.assertEqual(raised.exception.code, 1)


if __name__ == "__main__":
    unittest.main()
