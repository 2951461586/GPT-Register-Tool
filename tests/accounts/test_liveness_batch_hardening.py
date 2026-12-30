"""Hardening tests for liveness batch proxy spread, budgets, and verdict accounting."""

from __future__ import annotations

from unittest.mock import patch

from sms_tool.accounts import account_recovery, recovery_batch, recovery_state


def test_prepare_liveness_targets_ignores_wpf_mirror_proxy_for_dedicated_routing():
    p1 = "http://u1:p@gw.example:8000"
    p2 = "http://u2:p@gw.example:8000"
    p3 = "http://u3:p@gw.example:8000"

    def fake_pool_for(_cfg, lane):
        return [p1, p2] if lane == "liveness" else [p3]

    accounts = [
        {"email": "a@example.com"},
        {"email": "b@example.com"},
        {"email": "c@example.com"},
    ]
    deps = ({"proxy": {}}, lambda _emails: accounts, fake_pool_for, lambda *_a: None)

    got_accounts, relogin_pool, dedicated = recovery_batch._prepare_liveness_targets(
        ["a", "b", "c"], relogin_on_401=True, proxy=p1, proxy_pool=f"{p1}\n{p2}", deps=deps
    )
    assert got_accounts == accounts
    assert dedicated is None  # pool[0] mirrored into --proxy is not a dedicated route
    assert set(relogin_pool) == {p1, p2, p3}

    affinity_acct = {"email": "a@example.com", "identity_context": {"proxy_affinity": {"host": "gw.example"}}}
    assert (
        recovery_batch._relogin_proxy_for_account(affinity_acct, proxy=dedicated, relogin_pool=relogin_pool, index=0)
        is None
    )
    assert recovery_batch._relogin_proxy_for_account(accounts[1], proxy=dedicated, relogin_pool=[p1, p2], index=1) == p2
    assert recovery_batch._relogin_proxy_for_account(accounts[2], proxy=dedicated, relogin_pool=[p1, p2], index=2) == p1

    # A genuinely separate explicit --proxy still wins for every relogin.
    assert (
        recovery_batch._relogin_proxy_for_account(
            affinity_acct, proxy="http://dedicated.example:9000", relogin_pool=relogin_pool, index=0
        )
        == "http://dedicated.example:9000"
    )


def test_relogin_codex_account_called_without_pinned_pool_head_for_affinity_accounts():
    p1 = "http://u1:p@gw.example:8000"
    p2 = "http://u2:p@gw.example:8000"
    account = {
        "email": "aff@example.com",
        "access_token": "dead",
        "identity_context": {"proxy_affinity": {"host": "gw.example", "port": 8000}},
    }
    with (
        patch.object(account_recovery, "CFG", {"proxy": {"pool": [p1, p2]}, "account_health": {}}),
        patch.object(account_recovery, "get_account_record", return_value=account),
        patch.object(
            account_recovery,
            "probe_account_liveness",
            return_value={"ok": False, "status": "token_invalid", "status_code": 401, "quota_status": "401失效"},
        ),
        patch.object(
            account_recovery,
            "relogin_codex_account",
            return_value={
                "ok": True,
                "probe": {"ok": True, "status_code": 200, "status": "active", "quota_status": "可用"},
            },
        ) as relogin,
        patch.object(account_recovery, "mark_quota_status", return_value=True),
    ):
        out = recovery_batch.refresh_local_quota_statuses(
            ["aff@example.com"], proxy=p1, proxy_pool=f"{p1}\n{p2}", relogin_on_401=True
        )
    assert out["ok"] is True
    assert relogin.call_args.kwargs["proxy"] is None  # resolve_account_proxy restores affinity inside


def test_concurrency_limited_relogin_does_not_write_relogin_failed():
    calls: list[tuple] = []

    def mark(email, status, quota_result=None, **kw):
        calls.append((email, status, quota_result, kw))
        return True

    out = recovery_batch._finalize_account_probe_result(
        email="queued@example.com",
        probe={"ok": False, "status": "token_invalid", "status_code": 401, "quota_status": "401失效"},
        relogin={"ok": False, "mode": "concurrency_limited", "error": "relogin_concurrency_limited"},
        liveness_401=True,
        relogin_attempted=False,
        mailbox_auth_invalid=False,
        mark_quota_status=mark,
        relogin_failure_quota_status=account_recovery._relogin_failure_quota_status,
        health_status_code=account_recovery._health_status_code,
        initial_probe={"status_code": 401, "error": "initial"},
        transient_relogin_modes=account_recovery._TRANSIENT_RELOGIN_MODES,
    )
    assert out["health_status"] == "relogin_concurrency_limited"
    assert out["initial_probe"]["error"] == "initial"
    assert len(calls) == 1 and calls[0][1] == "401失效"
    assert calls[0][2] is None  # quota_result=None -> status/error columns untouched by marker writer


def test_timed_out_health_result_does_not_call_mark_quota():
    def boom(*_a, **_kw):
        raise AssertionError("timeout must not overwrite stored quota verdict")

    out = recovery_state.timed_out_health_result("late@example.com", "batch_timeout", mark_quota=boom)
    assert out["timed_out"] is True and out["persisted"] is False


def test_summary_buckets_are_mutually_exclusive_and_keep_initial_probe():
    def fake_mark(*_a, **_kw):
        return True

    with patch.object(recovery_batch, "_clear_promotion_marker_after_probe", return_value=None):
        ok_row = recovery_batch._finalize_account_probe_result(
            email="ok@example.com",
            probe={"ok": True, "status": "active", "status_code": 200, "quota_status": "可用"},
            relogin={"ok": True, "probe": {"ok": True, "status_code": 200}},
            liveness_401=True,
            relogin_attempted=True,
            mailbox_auth_invalid=False,
            mark_quota_status=fake_mark,
            relogin_failure_quota_status=account_recovery._relogin_failure_quota_status,
            health_status_code=account_recovery._health_status_code,
            initial_probe={"ok": False, "status": "token_invalid", "status_code": 401},
        )
        bad_row = recovery_batch._finalize_account_probe_result(
            email="bad@example.com",
            probe={"ok": False, "status": "token_invalid", "status_code": 401, "quota_status": "401失效"},
            relogin={"ok": False, "mode": "auto", "error": "all_relogin_methods_failed", "attempts": []},
            liveness_401=True,
            relogin_attempted=True,
            mailbox_auth_invalid=False,
            mark_quota_status=fake_mark,
            relogin_failure_quota_status=account_recovery._relogin_failure_quota_status,
            health_status_code=account_recovery._health_status_code,
            initial_probe={"ok": False, "status_code": 401},
        )
    timeout_row = recovery_state.timed_out_health_result("t@example.com", "batch_timeout", mark_quota=fake_mark)

    events: list[tuple] = []
    with patch.object(recovery_batch, "_emit_account_batch_event", side_effect=lambda *a, **k: events.append((a, k))):
        summary = recovery_batch._build_liveness_batch_summary(
            results=[ok_row, bad_row, timeout_row],
            accounts=[{"email": "ok@example.com"}, {"email": "bad@example.com"}, {"email": "t@example.com"}],
            run_id="r1",
            snapshot_path=__import__("pathlib").Path("snapshot.json"),
            item_is_account_deactivated=lambda item: False,
            probe_is_token_invalid=lambda probe: (
                int((probe or {}).get("status_code") or 0) == 401 or (probe or {}).get("status") == "token_invalid"
            ),
            looks_account_deactivated=lambda item: False,
        )

    assert summary["success"] == 1 and summary["at_invalid"] == 1 and summary["timed_out"] == 1
    assert summary["account_deactivated"] == 0 and summary["other_failed"] == 0
    assert summary["success"] + summary["at_invalid"] + summary["timed_out"] == 3
    assert summary["liveness_401"] == 2  # initial 401 count preserved separately
    assert ok_row["initial_probe"]["status_code"] == 401 and ok_row["probe"]["status_code"] == 200
    done_kw = [kw for args, kw in events if args[1] == "batch_completed"][0]
    assert done_kw["detail"] == "正常 1/3，AT失效 1，掉号 0，超时 1"


def test_auto_chain_total_deadline_stops_later_strategies():
    clock = {"t": 1000.0}

    class FakeTime:
        @staticmethod
        def monotonic():
            return clock["t"]

        @staticmethod
        def sleep(_s):
            pass

    def slow_chatgpt(*_a, **_kw):
        clock["t"] += 400.0
        return {"ok": False, "error": "existing_login_otp_poll_timeout", "tried_email_otps": ["111111"]}

    with (
        patch.object(account_recovery.time, "monotonic", FakeTime.monotonic),
        patch.object(account_recovery, "resolve_account_proxy", return_value="http://affinity:1"),
        patch.object(account_recovery, "_select_recovery_proxy", return_value=("http://affinity:1", [])),
        patch.object(account_recovery, "_recovery_proxy_candidates", return_value=["http://affinity:1"]),
        patch.object(account_recovery, "_recovery_allow_direct", return_value=False),
        patch.object(
            account_recovery,
            "relogin_refresh_token_account",
            return_value={"ok": False, "error": "missing_refresh_token"},
        ),
        patch.object(
            account_recovery, "relogin_web_session_account", return_value={"ok": False, "error": "web_failed"}
        ),
        patch.object(account_recovery, "relogin_chatgpt_email_account", side_effect=slow_chatgpt),
        patch.object(account_recovery, "relogin_local_codex_account") as codex,
        patch.object(account_recovery, "relogin_browser_session_account") as browser,
        patch.object(account_recovery, "proxy_pool_for", return_value=[]),
    ):
        result = account_recovery.relogin_codex_account({"email": "otp@example.com"}, mode="auto", timeout=300)

    assert result["ok"] is False and result["error"] == "all_relogin_methods_failed"
    codex.assert_not_called()
    browser.assert_not_called()


def test_auto_chain_passes_excluded_email_otps_to_codex_fallback():
    def chatgpt_fail(*_a, **_kw):
        return {
            "ok": False,
            "error": "existing_login_otp_validate:wrong",
            "tried_email_otps": ["654321"],
        }

    with (
        patch.object(account_recovery, "resolve_account_proxy", return_value="http://affinity:1"),
        patch.object(account_recovery, "_select_recovery_proxy", return_value=("http://affinity:1", [])),
        patch.object(account_recovery, "_recovery_proxy_candidates", return_value=["http://affinity:1"]),
        patch.object(account_recovery, "proxy_pool_for", return_value=[]),
        patch.object(
            account_recovery,
            "relogin_refresh_token_account",
            return_value={"ok": False, "error": "missing_refresh_token"},
        ),
        patch.object(
            account_recovery, "relogin_web_session_account", return_value={"ok": False, "error": "web_failed"}
        ),
        patch.object(account_recovery, "relogin_chatgpt_email_account", side_effect=chatgpt_fail),
        patch.object(
            account_recovery, "relogin_local_codex_account", return_value={"ok": True, "mode": "codex_oauth_pkce"}
        ) as codex,
    ):
        result = account_recovery.relogin_codex_account({"email": "otp@example.com"}, mode="auto", timeout=300)

    assert result["ok"] is True
    passed_account = codex.call_args.args[0]
    assert "654321" in passed_account["excluded_email_otps"]


def test_liveness_preloads_worker_lazy_imports_on_the_calling_thread(monkeypatch):
    """2026-12-29: 8 liveness workers lazily imported paypal.proxy
    (sms_payment_rs._native) and camoucat (numpy) at the same instant and
    deadlocked in CPython's import lock. The first import has to happen on the
    calling thread, before the worker pool starts."""
    import threading
    from pathlib import Path

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        recovery_batch,
        "_preload_liveness_worker_imports",
        lambda: calls.append(("preload", threading.current_thread().name)),
    )
    monkeypatch.setattr(
        recovery_batch,
        "_prepare_liveness_targets",
        lambda *args, **kwargs: ([{"email": "a@example.com"}], [], None),
    )
    monkeypatch.setattr(
        recovery_batch,
        "_liveness_snapshot_writer",
        lambda accounts, ordered, run_id, deps: (Path("snapshot.json"), lambda **kwargs: None),
    )
    monkeypatch.setattr(
        recovery_batch,
        "_execute_liveness_pool",
        lambda **kwargs: calls.append(("pool", threading.current_thread().name)),
    )
    monkeypatch.setattr(recovery_batch, "_prune_liveness_snapshots", lambda *args, **kwargs: None)
    monkeypatch.setattr(recovery_batch, "_emit_account_batch_event", lambda *args, **kwargs: None)

    recovery_batch.refresh_local_quota_statuses(["a@example.com"], workers=8)

    assert [name for name, _ in calls] == ["preload", "pool"]
    assert all(thread == threading.main_thread().name for _, thread in calls)


def test_preload_tolerates_a_missing_optional_browser_stack(monkeypatch):
    """A missing camoucat must not abort the batch up front: the browser
    fallback raises its own ``browser_dependency_missing`` where it is used."""
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "camoucat" or name.startswith("camoucat."):
            raise ImportError("camoucat not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    recovery_batch._preload_liveness_worker_imports()


def test_preload_loads_numpy_first_and_bounds_the_camoucat_gpu_probe(monkeypatch):
    """2026-12-29: numpy's 20 MB OpenBLAS DLL is mapped by a single import before
    camoucat's cascade, and a dead host GPU cannot burn camoucat's 30 s launch
    probe default (measured 50-150 s per fallback attempt on this host)."""
    import os
    import sys

    monkeypatch.delenv("CAMOUCAT_GPU_PROBE_TIMEOUT_S", raising=False)
    recovery_batch._preload_liveness_worker_imports()
    assert os.environ["CAMOUCAT_GPU_PROBE_TIMEOUT_S"] == str(recovery_batch._BROWSER_GPU_PROBE_TIMEOUT_SECONDS)
    assert "numpy" in sys.modules

    # An operator-set value wins (never overwritten).
    monkeypatch.setenv("CAMOUCAT_GPU_PROBE_TIMEOUT_S", "3")
    recovery_batch._preload_liveness_worker_imports()
    assert os.environ["CAMOUCAT_GPU_PROBE_TIMEOUT_S"] == "3"


def test_browser_fallback_skips_an_uninstalled_driver_without_spending_budget(monkeypatch):
    import threading
    import time
    from unittest.mock import Mock

    monkeypatch.setattr(recovery_batch, "_browser_fallback_available", lambda driver: False)
    monkeypatch.setattr(
        recovery_batch,
        "_probe_liveness_with_retries",
        lambda *args, **kwargs: {"ok": False, "status": "unknown", "error": "proxy connect aborted"},
    )
    fetch = Mock()

    probe = recovery_batch._probe_account_with_browser_fallback(
        {"email": "a@example.com"},
        email="a@example.com",
        proxy=None,
        probe_timeout=90,
        account_deadline=time.monotonic() + 60,
        fresh_probes=None,
        browser_slots=threading.BoundedSemaphore(1),
        is_permanently_deactivated=lambda account: False,
        is_token_revoked_drop=lambda account: False,
        account_identity=lambda account: {"browser_identity": {"driver": "camoucat"}},
        browser_fetch_for_account=fetch,
        probe_account_liveness=lambda *args, **kwargs: {"ok": False},
        known_at_invalid=False,
    )

    assert probe["browser_fallback"] == "dependency_missing"
    fetch.assert_not_called()


def test_browser_fallback_budget_is_capped_below_the_account_budget(monkeypatch):
    """A probe_timeout of 90 s must not hand the browser fallback 90 s: the
    fallback gets at most ``_BROWSER_FALLBACK_BUDGET_SECONDS``."""
    import contextlib
    import threading
    import time

    monkeypatch.setattr(recovery_batch, "_browser_fallback_available", lambda driver: True)
    monkeypatch.setattr(
        recovery_batch,
        "_probe_liveness_with_retries",
        lambda *args, **kwargs: {"ok": False, "status": "unknown", "error": "proxy connect aborted"},
    )
    seen: dict[str, float] = {}

    @contextlib.contextmanager
    def fake_fetch(account, *, proxy, timeout):
        seen["timeout"] = timeout
        yield None

    probe = recovery_batch._probe_account_with_browser_fallback(
        {"email": "a@example.com"},
        email="a@example.com",
        proxy=None,
        probe_timeout=90,
        account_deadline=time.monotonic() + 300,
        fresh_probes=None,
        browser_slots=threading.BoundedSemaphore(1),
        is_permanently_deactivated=lambda account: False,
        is_token_revoked_drop=lambda account: False,
        account_identity=lambda account: {"browser_identity": {"driver": "camoucat"}},
        browser_fetch_for_account=fake_fetch,
        probe_account_liveness=lambda *args, **kwargs: {"ok": False},
        known_at_invalid=False,
    )

    assert seen["timeout"] == recovery_batch._BROWSER_FALLBACK_BUDGET_SECONDS
    assert probe["browser_fallback"] == "unavailable"


def test_cli_main_imports_numpy_before_bootstrap_and_proxy_normalization():
    """2026-12-29: on Windows, the first ``import numpy`` (OpenBLAS DLL load)
    deadlocks in ``ExtensionFileLoader.create_module`` when a background thread
    already exists. ``main()`` normalizes proxy args right before running the
    liveness command, which spawns ``registration-cancel-listener`` under
    ``--desktop-ipc``; numpy must therefore be imported at the top of ``main``
    before either call."""
    import ast
    from pathlib import Path

    tree = ast.parse(Path("sms_tool/cli.py").read_text(encoding="utf-8"))
    main_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")

    numpy_import_line = next(
        n.lineno
        for stmt in main_fn.body
        if isinstance(stmt, ast.Try)
        for n in ast.walk(stmt)
        if isinstance(n, ast.Import) and any(a.name == "numpy" for a in n.names)
    )
    call_lines = {
        stmt.value.func.id: stmt.lineno
        for stmt in main_fn.body
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Name)
    }
    assert numpy_import_line < call_lines["_bootstrap_runtime"]
    assert numpy_import_line < call_lines["_normalize_proxy_args"]
