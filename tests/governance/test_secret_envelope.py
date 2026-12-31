"""Host-local sealed envelope: roundtrip, tamper detection, legacy plaintext."""

from __future__ import annotations

import json

import pytest

from sms_tool.kernel import secret_envelope


@pytest.fixture()
def isolated_key(tmp_path, monkeypatch):
    monkeypatch.setenv("GPT_REGISTER_CONFIG_DIR", str(tmp_path))
    return tmp_path / secret_envelope.KEY_FILENAME


def test_seal_roundtrip_creates_a_host_local_key(isolated_key):
    if not secret_envelope.available():
        pytest.skip("pynacl is not installed")
    token = secret_envelope.seal({"access_token": "at_x", "totp_secret": "SECRET"})
    assert token.startswith(secret_envelope.ENVELOPE_PREFIX)
    assert "at_x" not in token and "SECRET" not in token
    assert isolated_key.exists()
    assert secret_envelope.open_sealed(token) == {"access_token": "at_x", "totp_secret": "SECRET"}


def test_tampered_or_foreign_envelopes_raise(isolated_key):
    if not secret_envelope.available():
        pytest.skip("pynacl is not installed")
    token = secret_envelope.seal({"a": 1})
    with pytest.raises(secret_envelope.SecretEnvelopeError):
        secret_envelope.open_sealed(token[:-4] + "AAAA")
    with pytest.raises(secret_envelope.SecretEnvelopeError):
        secret_envelope.open_sealed("sealed:v1:not-base64!!")
    with pytest.raises(secret_envelope.SecretEnvelopeError):
        secret_envelope.open_sealed(json.dumps({"a": 1}))


def test_checkpoint_decoder_accepts_both_sealed_and_legacy_plaintext(isolated_key):
    from sms_tool.store.checkpoints import _decode_checkpoint_payload

    legacy = json.dumps({"email": "a@example.com", "access_token": "at_old"})
    assert _decode_checkpoint_payload(legacy)["access_token"] == "at_old"

    if secret_envelope.available():
        sealed = secret_envelope.seal({"email": "a@example.com", "access_token": "at_new"})
        assert _decode_checkpoint_payload(sealed)["access_token"] == "at_new"
        # A corrupt envelope degrades to {} instead of raising mid-resume.
        assert _decode_checkpoint_payload(secret_envelope.ENVELOPE_PREFIX + "garbage") == {}

    assert _decode_checkpoint_payload(None) == {}
    assert _decode_checkpoint_payload("not json") == {}
