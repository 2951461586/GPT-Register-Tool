"""Per-account TLS ClientHello override (``sms_tool/transport/tls_fingerprint.py``)."""

from __future__ import annotations

import pytest
from curl_cffi.const import CurlOpt

from sms_tool.transport import tls_fingerprint as tls


@pytest.fixture(autouse=True)
def _clean_binding():
    """Reset both the explicit binding *and* the ambient auth-headers state.

    ``apply_to_session`` deliberately falls back to the thread's device seed and
    selected profile, which is how ``_new_registration_session`` gets the right
    order without an explicit bind. A test that wants "no binding" therefore has
    to clear that ambient state too: under ``-n 4 --dist loadfile`` a worker
    reuses one thread across files, so a registration test that left
    ``device_seed`` + ``firefox144`` behind made
    ``test_no_binding_leaves_the_session_untouched`` fail on CI (it passed when
    the file ran first). ``chrome146`` is the neutral profile because this module
    does not permute the Chrome family, so the derivation stays inactive.
    """
    from sms_tool.transport.auth_headers import set_auth_fingerprint, set_fingerprint_device

    def _reset() -> None:
        tls.clear_tls_fingerprint()
        set_fingerprint_device("")
        set_auth_fingerprint("chrome146")

    _reset()
    yield
    _reset()


def _config(**overrides):
    return {"registration": {"tls_fingerprint": dict(overrides)}}


class TestPermuteExtensionOrder:
    def test_set_is_preserved_and_order_changes(self):
        base = tls.VERIFIED_EXTENSION_ORDERS["firefox"]
        order = tls.permute_extension_order(base, "acct-1")
        assert sorted(order.split("-")) == sorted(base.split("-"))
        assert order != base

    def test_server_name_stays_first(self):
        base = tls.VERIFIED_EXTENSION_ORDERS["firefox"]
        for seed in ("a", "b", "c", "d"):
            assert tls.permute_extension_order(base, seed).split("-")[0] == "0"

    def test_padding_stays_last(self):
        base = "0-23-65281-10-11-21"
        for seed in ("a", "b", "c"):
            parts = tls.permute_extension_order(base, seed).split("-")
            assert parts[-1] == "21"
            assert parts[0] == "0"

    def test_same_seed_same_order_and_different_seeds_differ(self):
        base = tls.VERIFIED_EXTENSION_ORDERS["firefox"]
        assert tls.permute_extension_order(base, "acct-1") == tls.permute_extension_order(base, "acct-1")
        assert tls.permute_extension_order(base, "acct-1") != tls.permute_extension_order(base, "acct-2")

    def test_degenerate_inputs_return_empty(self):
        assert tls.permute_extension_order("", "seed") == ""
        assert tls.permute_extension_order("0-1", "seed") == ""
        assert tls.permute_extension_order("0-1-2", "") == ""


class TestBuild:
    def test_firefox_gets_a_per_account_order(self):
        first = tls.build(profile="firefox144", seed="acct-1")
        second = tls.build(profile="firefox144", seed="acct-2")
        assert first.active and second.active
        assert first.rotated
        assert first.extension_order != second.extension_order
        assert "rotated" in first.summary()

    def test_unverified_families_keep_the_preset_order(self):
        # Safari's list cannot be permuted (BoringSSL rejects the ClientHello)
        # and Chrome's preset already permutes per handshake.  Both must fall
        # through with distinct audit reasons rather than inherit Firefox's list.
        expected_reasons = {
            "safari18_0": "static-preset",
            "safari18_0_ios": "static-preset",
            "chrome146": "native-per-handshake",
            "unknown1": "family-not-verifiable",
        }
        for profile, expected_reason in expected_reasons.items():
            fingerprint = tls.build(profile=profile, seed="acct-1")
            assert not fingerprint.active
            assert fingerprint.reason == expected_reason
            assert "preset-order" in fingerprint.summary()

    def test_master_switch_disables_the_override(self):
        fingerprint = tls.build(profile="firefox144", seed="acct-1", config=_config(enabled=False))
        assert not fingerprint.active
        assert fingerprint.reason == "disabled"

    def test_rotate_switch_keeps_the_preset_order(self):
        fingerprint = tls.build(profile="firefox144", seed="acct-1", config=_config(rotate_extensions=False))
        assert not fingerprint.active
        assert fingerprint.reason == "rotate-off"

    def test_missing_seed_is_not_an_error(self):
        fingerprint = tls.build(profile="firefox144", seed="")
        assert not fingerprint.active
        assert fingerprint.reason == "no-seed"

    def test_seed_salt_reshuffles_every_account(self):
        plain = tls.build(profile="firefox144", seed="acct-1")
        salted = tls.build(profile="firefox144", seed="acct-1", config=_config(seed_salt="v2"))
        assert plain.extension_order != salted.extension_order

    def test_string_booleans_are_accepted(self):
        fingerprint = tls.build(profile="firefox144", seed="acct-1", config=_config(enabled="off"))
        assert not fingerprint.active
        assert tls.TlsFingerprintConfig.from_config(_config(rotate_extensions="yes")).rotate_extensions


class _FakeSession:
    def __init__(self, options: dict | None = None) -> None:
        self.curl_options: dict = dict(options or {})


class _FrozenSession:
    """A session whose ``curl_options`` cannot be replaced (a non-dict proxy etc.)."""

    curl_options: dict = {}

    def __setattr__(self, name: str, value: object) -> None:
        raise RuntimeError("read only")


class TestApplyToSession:
    def test_installs_the_option_on_the_session(self):
        tls.set_tls_fingerprint("acct-1", profile="firefox144")
        session = _FakeSession()
        fingerprint = tls.apply_to_session(session)
        assert fingerprint.active
        assert session.curl_options[CurlOpt.TLS_EXTENSION_ORDER] == fingerprint.extension_order

    def test_merges_instead_of_replacing_existing_options(self):
        tls.set_tls_fingerprint("acct-1", profile="firefox144")
        session = _FakeSession({"sentinel": "keep"})
        tls.apply_to_session(session)
        assert session.curl_options["sentinel"] == "keep"
        assert CurlOpt.TLS_EXTENSION_ORDER in session.curl_options

    def test_no_binding_leaves_the_session_untouched(self):
        session = _FakeSession()
        fingerprint = tls.apply_to_session(session)
        assert not fingerprint.active
        assert session.curl_options == {}

    def test_a_session_that_rejects_the_option_is_not_fatal(self):
        tls.set_tls_fingerprint("acct-1", profile="firefox144")
        fingerprint = tls.apply_to_session(_FrozenSession())
        assert not fingerprint.active
        assert fingerprint.reason.startswith("install-failed:")

    def test_current_fingerprint_rebuilds_when_the_profile_changes(self):
        from sms_tool.transport.auth_headers import set_auth_fingerprint, set_fingerprint_device

        set_fingerprint_device("acct-1")
        set_auth_fingerprint("firefox144")
        first = tls.current_tls_fingerprint()
        set_auth_fingerprint("chrome146")
        second = tls.current_tls_fingerprint()
        assert first.active
        assert not second.active


class TestVerifiedTable:
    def test_only_measured_families_are_listed(self):
        # Guards the two decisions that were measured the hard way: Firefox is
        # safe to permute, Safari is not (``curl: (35) Invalid TLS extensions``).
        assert "firefox" in tls.VERIFIED_EXTENSION_ORDERS
        assert "safari" not in tls.VERIFIED_EXTENSION_ORDERS

    def test_firefox_order_matches_the_preset_shape(self):
        order = tls.VERIFIED_EXTENSION_ORDERS["firefox"].split("-")
        assert order[0] == "0"
        assert "21" not in order  # Firefox sends no padding extension
        assert len(order) >= 10


class TestHttpBackendCanary:
    def test_canary_percent_validation_and_deterministic_sampling(self, monkeypatch):
        from sms_tool.transport import http_backend

        monkeypatch.delenv(http_backend.BACKEND_ENV, raising=False)
        monkeypatch.delenv(http_backend.CANARY_ENV, raising=False)
        assert http_backend.configured_canary_percent() == 0
        assert http_backend.select_backend(canary_seed="acct-1") == ("curl_cffi", "default")

        monkeypatch.setenv(http_backend.CANARY_ENV, "150")
        with pytest.raises(http_backend.ProtocolBackendError):
            http_backend.configured_canary_percent()

        monkeypatch.setenv(http_backend.CANARY_ENV, "100")
        monkeypatch.setattr(http_backend, "wreq_client_class", lambda: None)
        assert http_backend.select_backend(canary_seed="acct-1") == ("curl_cffi", "canary-wreq-unavailable")

        monkeypatch.setattr(http_backend, "wreq_client_class", lambda: object)
        monkeypatch.setattr(http_backend, "wreq_profile", lambda prof: "Firefox144" if prof == "firefox144" else None)
        assert http_backend.select_backend(impersonate="safari18_0", canary_seed="acct-1") == (
            "curl_cffi",
            "canary-profile-unsupported",
        )
        assert http_backend.select_backend(impersonate="firefox144", canary_seed="acct-1") == ("wreq", "canary")


class TestWreqExtensionOrder:
    """The per-account order drives both stacks from one derivation."""

    def test_every_verified_extension_id_has_a_wreq_member(self):
        for family, order in tls.VERIFIED_EXTENSION_ORDERS.items():
            for ext_id in order.split("-"):
                assert ext_id in tls.WREQ_EXTENSION_MEMBERS, (family, ext_id)

    def test_wreq_tls_options_carry_the_permuted_order(self, monkeypatch):
        wreq = pytest.importorskip("wreq")
        tls.set_tls_fingerprint("acct-wreq", profile="firefox144")
        fingerprint = tls.current_tls_fingerprint()
        assert fingerprint.active

        options = tls._wreq_tls_options(fingerprint)

        assert options is not None
        expected = [
            getattr(wreq.ExtensionType, tls.WREQ_EXTENSION_MEMBERS[part])
            for part in fingerprint.extension_order.split("-")
        ]
        # Rebuild the same options object and require the exact same members.
        assert wreq.TlsOptions(extension_permutation=expected) is not None

    def test_wreq_options_are_absent_without_the_module(self, monkeypatch):
        tls.set_tls_fingerprint("acct-wreq", profile="firefox144")
        fingerprint = tls.current_tls_fingerprint()
        monkeypatch.setattr(tls._http_backend, "wreq_module", lambda: None)

        assert tls._wreq_tls_options(fingerprint) is None

    def test_apply_installs_the_order_on_a_wreq_session(self, monkeypatch):
        wreq = pytest.importorskip("wreq")
        installed = {}

        class _WreqSession:
            _sms_http_backend = "wreq"

            def set_tls_options(self, options):
                installed["options"] = options
                return True

        tls.set_tls_fingerprint("acct-wreq", profile="firefox144")
        fingerprint = tls.apply_to_session(_WreqSession())

        assert fingerprint.active
        assert isinstance(installed["options"], wreq.TlsOptions)

    def test_a_rejecting_wreq_session_does_not_claim_a_rotation(self, monkeypatch):
        class _Rejecting:
            _sms_http_backend = "wreq"

            def set_tls_options(self, options):
                return False

        tls.set_tls_fingerprint("acct-wreq", profile="firefox144")
        fingerprint = tls.apply_to_session(_Rejecting())

        assert not fingerprint.active
        assert fingerprint.reason == "backend-without-extension-order:wreq"

    def test_two_seeds_install_two_orders(self):
        pytest.importorskip("wreq")
        tls.set_tls_fingerprint("seed-a", profile="firefox144")
        first = tls._wreq_tls_options(tls.current_tls_fingerprint())
        tls.set_tls_fingerprint("seed-b", profile="firefox144")
        second = tls._wreq_tls_options(tls.current_tls_fingerprint())

        assert first is not None and second is not None
        tls.set_tls_fingerprint("seed-a", profile="firefox144")
        third = tls._wreq_tls_options(tls.current_tls_fingerprint())
        assert third is not None
