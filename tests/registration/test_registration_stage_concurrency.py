import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from sms_tool.registration import concurrency as registration_concurrency
from sms_tool.registration.concurrency import RegistrationStageLease

STAGE_CFG = {"registration": {"stage_concurrency": {"auth": 1, "network": 2, "at_probe": 1, "cross_process": False}}}


def _gate_permits(semaphore: threading.BoundedSemaphore) -> int:
    """Remaining permits of a semaphore (CPython exposes it as ``_value``)."""
    return int(getattr(semaphore, "_value", -1))


def test_stage_groups_are_owned_by_concurrency_module():
    assert registration_concurrency.registration_stage_group("auth_flow") == "auth"
    assert registration_concurrency.registration_stage_group("access_token_probe") == "at_probe"
    assert registration_concurrency.registration_stage_group("payment_link") == "payment"
    assert registration_concurrency.registration_stage_group("completed") == ""


def test_ungated_stage_returns_no_lease():
    with patch.object(registration_concurrency, "CFG", STAGE_CFG):
        assert registration_concurrency.acquire_registration_stage("completed") is None


def test_stage_transitions_are_independently_leased_and_record_metrics():
    registration_concurrency.registration_stage_metrics(reset=True)
    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
    ):
        leases = []
        try:
            for stage in ("auth_flow", "email_otp_send", "access_token_probe"):
                lease = registration_concurrency.acquire_registration_stage(stage)
                assert isinstance(lease, RegistrationStageLease)
                leases.append(lease)
            # Every stage owns its own lease; none of them is aliased.
            assert len({id(item) for item in leases}) == 3
            assert [item.group for item in leases] == ["auth", "network", "at_probe"]
            assert all(not item.released for item in leases)
        finally:
            for lease in leases:
                lease.release()
        assert all(item.released for item in leases)

    metrics = registration_concurrency.registration_stage_metrics(reset=True)
    assert metrics["auth"]["transitions"] == 1
    assert metrics["network"]["transitions"] == 1
    assert metrics["at_probe"]["transitions"] == 1
    assert all(not row.get("over_releases") for row in metrics.values())


def test_lease_release_is_idempotent_and_reports_over_release():
    registration_concurrency.registration_stage_metrics(reset=True)
    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
    ):
        lease = registration_concurrency.acquire_registration_stage("email_otp_send")
        assert lease is not None
        assert lease is not None
        lease.release()
        lease.release()  # idempotent, must not raise
        assert lease.released

        # A second, fully independent lease may hand the permit back too late;
        # the over-release must be recorded rather than silently swallowed.
        rogue = RegistrationStageLease("network", lease._gate, None, 0.0)
        rogue.release()
        rogue.release()

    metrics = registration_concurrency.registration_stage_metrics(reset=True)
    assert metrics["network"]["over_releases"] >= 1


def test_lease_supports_context_manager():
    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
    ):
        gate = registration_concurrency._gate_for("auth")
        capacity = _gate_permits(gate)
        lease_scope = registration_concurrency.acquire_registration_stage("auth_flow")
        assert lease_scope is not None
        with lease_scope as lease:
            assert _gate_permits(gate) == capacity - 1
            assert not lease.released
        assert lease.released
        assert _gate_permits(gate) == capacity


def test_rate_limit_circuit_blocks_new_auth_admission():
    registration_concurrency.clear_registration_rate_limit()
    try:
        registration_concurrency.mark_registration_rate_limited(60)
        with patch.object(registration_concurrency, "CFG", STAGE_CFG):
            try:
                registration_concurrency.acquire_registration_stage("auth_flow")
            except RuntimeError as exc:
                assert "registration_rate_limit_circuit_open" in str(exc)
            else:
                raise AssertionError("rate-limit circuit did not block auth admission")
    finally:
        registration_concurrency.clear_registration_rate_limit()


def test_unpaired_stage_lease_does_not_leak_into_next_threadpool_task():
    """A gate held by one pool task must not satisfy the next task.

    ``ThreadPoolExecutor`` reuses worker threads and ``submit()`` does not copy
    the context, so a ``ContextVar`` recording "which gate do I own" leaks into
    the following task on the same worker. That task then believes it already
    holds the group and **skips acquisition entirely**, silently disabling the
    cap. Reproduced on CPython 3.13 with both single and multiple workers; the
    previous context-local ownership failed this with ``[1, 1]``.
    """
    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
    ):
        gate = registration_concurrency._gate_for("network")
        capacity = _gate_permits(gate)
        leaked: list[RegistrationStageLease] = []

        def task(index: int):
            if index == 0:
                # Deliberately leak: acquire without releasing. Any new call
                # site that forgets to release behaves like this.
                lease = registration_concurrency.acquire_registration_stage("email_otp_send")
                assert lease is not None
                leaked.append(lease)
                return None
            lease = registration_concurrency.acquire_registration_stage("email_otp_send")
            assert lease is not None
            held = _gate_permits(gate)
            lease.release()
            return held

        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                observed = list(pool.map(task, range(3)))
        finally:
            for lease in leaked:
                lease.release()

    # Tasks 1 and 2 must each take a permit of their own, so the leaked permit
    # from task 0 plus their own leaves `capacity - 2`.
    assert observed[1:] == [capacity - 2, capacity - 2], (
        "stage gate leaked across pool tasks: a later task skipped acquisition "
        f"(permits seen {observed[1:]}, expected {[capacity - 2, capacity - 2]})"
    )


def test_unpaired_stage_lease_does_not_leak_with_multiple_workers():
    """Same guarantee as above when the pool interleaves tasks across workers."""
    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
    ):
        gate = registration_concurrency._gate_for("network")
        capacity = _gate_permits(gate)
        leaked: list[RegistrationStageLease] = []

        def task(index: int):
            if index == 0:
                lease = registration_concurrency.acquire_registration_stage("email_otp_send")
                assert lease is not None
                leaked.append(lease)
                return None
            lease = registration_concurrency.acquire_registration_stage("email_otp_send")
            assert lease is not None
            held = _gate_permits(gate)
            lease.release()
            return held

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                observed = list(pool.map(task, range(4)))
        finally:
            for lease in leaked:
                lease.release()

    assert observed[1:] == [capacity - 2] * 3, f"permits seen {observed[1:]}"


def test_progress_object_owns_its_gate_and_releases_on_track_exit():
    """``RegistrationProgress`` must own the lease, not a context-local slot."""
    from sms_tool.registration import progress as registration_progress

    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
        patch.object(registration_progress, "_current") as current,
    ):
        progress = registration_progress.RegistrationProgress("a@example.com")
        current.get.return_value = progress
        try:
            registration_progress.registration_stage("auth_flow")
            assert progress._lease is not None
            assert progress._lease.group == "auth"
            registration_progress.registration_stage("email_otp_send")
            # Switching stages replaces the lease and releases the previous one.
            assert progress._lease.group == "network"
        finally:
            progress.release_stage_gate()
        assert progress._lease is None


def test_browser_slot_lease_switches_to_auth_at_auth_flow_transition():
    from sms_tool.registration import progress as registration_progress

    registration_concurrency.registration_stage_metrics(reset=True)
    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
        patch.object(registration_progress, "_current") as current,
    ):
        progress = registration_progress.RegistrationProgress("a@example.com")
        current.get.return_value = progress
        waited = registration_progress.admit_registration_stage("browser_slot")
        lease = progress._lease
        registration_progress.registration_stage("browser_slot")
        try:
            assert waited >= 0
            assert lease is not None and lease.group == "browser_slot"
            assert progress._lease is lease
            # AUTH_FLOW transition swaps the browser admission lease for ``auth``.
            registration_progress.registration_stage("auth_flow")
            assert lease.released
            assert progress._lease is not None and progress._lease.group == "auth"
            metrics = registration_concurrency.registration_stage_metrics(reset=True)
            assert metrics["browser_slot"]["transitions"] == 1
            assert metrics["auth"]["transitions"] == 1
        finally:
            progress.release_stage_gate()


def test_unmapped_progress_labels_keep_the_active_lease():
    """``access_token_stability_wait`` / ``auth_flow_retry`` must not drop held permits."""
    from sms_tool.registration import progress as registration_progress

    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
        patch.object(registration_progress, "_current") as current,
    ):
        progress = registration_progress.RegistrationProgress("a@example.com")
        current.get.return_value = progress
        try:
            registration_progress.registration_stage("access_token_probe")
            lease = progress._lease
            assert lease is not None
            registration_progress.registration_stage("access_token_stability_wait")
            assert progress._lease is lease and not lease.released

            progress.enter_stage_gate("auth_flow")
            auth_lease = progress._lease
            assert auth_lease is not None
            registration_progress.registration_stage("auth_flow_retry")
            assert progress._lease is auth_lease and not auth_lease.released
        finally:
            progress.release_stage_gate()


def test_lease_releases_its_own_cross_process_handle(tmp_path):
    from sms_tool.kernel.cross_process_gate import CrossProcessSemaphore

    cross = CrossProcessSemaphore("lease-owner-test", 2, base_dir=tmp_path)
    with (
        patch.object(registration_concurrency, "_cross_gate_for", return_value=cross),
        patch.object(registration_concurrency, "_stage_gates", {}),
        patch.object(
            registration_concurrency,
            "CFG",
            {"registration": {"stage_concurrency": {"network": 2}}},
        ),
    ):
        lease_a = registration_concurrency.acquire_registration_stage("email_otp_send")
        lease_b = registration_concurrency.acquire_registration_stage("email_otp_send")
        assert lease_a is not None and lease_b is not None
        assert len(cross._handles) == 2
        handle_b = lease_b._cross_handle
        lease_a.release()
        assert cross._handles == [handle_b]
        lease_b.release()
        assert cross._handles == []


def test_cross_process_false_string_disables_cross_gate():
    with (
        patch.object(
            registration_concurrency,
            "CFG",
            {"registration": {"stage_concurrency": {"auth": 1, "cross_process": "false"}}},
        ),
        patch.object(registration_concurrency, "_cross_gates", {}),
    ):
        assert registration_concurrency._cross_gate_for("auth") is None


def test_browser_orchestrator_admits_before_opening_session():
    import inspect
    from sms_tool.registration_drivers.browser_flow import orchestrator

    source = inspect.getsource(orchestrator.run_browser_registration)
    assert source.index('admit_registration_stage("browser_slot")') < source.index(
        "with flow_steps._browser_session_scope("
    )


def test_track_registration_releases_gate_even_when_the_call_fails():
    from sms_tool.registration import progress as registration_progress

    with (
        patch.object(registration_concurrency, "CFG", STAGE_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
    ):
        gate = registration_concurrency._gate_for("auth")
        capacity = _gate_permits(gate)
        captured: list[registration_progress.RegistrationProgress] = []

        @registration_progress.track_registration
        def failing():
            progress = registration_progress._current.get()
            assert progress is not None
            captured.append(progress)
            registration_progress.registration_stage("auth_flow")
            raise RuntimeError("boom")

        try:
            failing()
        except RuntimeError:
            pass
        else:
            raise AssertionError("track_registration swallowed the failure")

        assert captured and captured[0]._lease is None
        assert _gate_permits(gate) == capacity, "gate leaked when the tracked call failed"


CROSS_CFG = {"registration": {"stage_concurrency": {"auth": 1}}}


def test_a_cross_process_gate_failure_warns_and_is_retried_after_a_window(caplog):
    """A transient lock error must not disable the cross-process cap forever.

    The failure used to be cached as ``None`` for the rest of the process, so one
    bad look at the lock directory silently dropped the desktop+CLI cap and left
    no trace.  Now it warns, remembers the failure for a bounded window, and
    tries again.
    """
    with (
        patch.object(registration_concurrency, "CFG", CROSS_CFG),
        patch.object(registration_concurrency, "_cross_gates", {}),
        patch.object(registration_concurrency, "_cross_gate_retry_at", {}),
        patch.object(registration_concurrency, "CrossProcessSemaphore", side_effect=OSError("no lock dir")) as ctor,
        caplog.at_level("WARNING", logger="sms_tool.registration.concurrency"),
    ):
        assert registration_concurrency._cross_gate_for("auth") is None
        assert registration_concurrency._cross_gate_for("auth") is None
        assert ctor.call_count == 1, "a failed gate must not be rebuilt on every stage transition"
        assert "cross-process lock" in caplog.text
        assert "OSError" in caplog.text

        registration_concurrency._cross_gate_retry_at[("auth", 1)] = 0.0  # window elapsed
        assert registration_concurrency._cross_gate_for("auth") is None
        assert ctor.call_count == 2, "the failure must expire instead of lasting the process lifetime"


def test_a_later_success_clears_the_failure_window():
    fake_gate = object()
    with (
        patch.object(registration_concurrency, "CFG", CROSS_CFG),
        patch.object(registration_concurrency, "_cross_gates", {}),
        patch.object(registration_concurrency, "_cross_gate_retry_at", {}),
        patch.object(
            registration_concurrency,
            "CrossProcessSemaphore",
            side_effect=[OSError("no lock dir"), fake_gate],
        ) as ctor,
    ):
        assert registration_concurrency._cross_gate_for("auth") is None
        registration_concurrency._cross_gate_retry_at[("auth", 1)] = 0.0
        assert registration_concurrency._cross_gate_for("auth") is fake_gate
        assert ("auth", 1) not in registration_concurrency._cross_gate_retry_at
        assert ctor.call_count == 2


def test_the_in_process_cap_still_applies_when_the_cross_process_gate_fails():
    """Losing the outer layer must not lose the inner one."""
    with (
        patch.object(registration_concurrency, "CFG", CROSS_CFG),
        patch.object(registration_concurrency, "_stage_gates", {}),
        patch.object(registration_concurrency, "_cross_gates", {}),
        patch.object(registration_concurrency, "_cross_gate_retry_at", {}),
        patch.object(registration_concurrency, "CrossProcessSemaphore", side_effect=OSError("no lock dir")),
    ):
        lease = registration_concurrency.acquire_registration_stage("auth_flow")
        assert isinstance(lease, RegistrationStageLease)
        assert lease.released is False
        lease.release()
        assert lease.released is True
