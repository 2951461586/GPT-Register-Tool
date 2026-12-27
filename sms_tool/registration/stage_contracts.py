"""Explicit per-stage input/output contracts for the email registration workflow.

2026-12-20 deep scan D9.  The runtime object keeps the six storage groups and
the flat compatibility view existing callers use, but every production stage now
declares which runtime fields it reads and which it produces.  The runner
records the pair (``last_stage_io``) and tests can drive a stage against a
contract without constructing the whole ``RegistrationEmailWorkflow``.

``Inputs`` / ``Outputs`` are frozen dataclasses generated per stage from the
declared field lists (``dataclasses.make_dataclass``) so there is one owner for
the field names.  ``tests/registration/test_stage_contracts.py`` pins that every
field exists on ``RegistrationRuntimeState`` and that each stage module's
runtime attribute accesses are covered by its contract.
"""

from __future__ import annotations

from dataclasses import dataclass, make_dataclass
from typing import Any

from .state import RegistrationState

#: stage -> (read fields, produced fields).  Field names are flat runtime fields
#: (each addresses the same storage as its group attribute).
STAGE_FIELD_SPECS: dict[RegistrationState, tuple[tuple[str, ...], tuple[str, ...]]] = {
    RegistrationState.SENTINEL: (
        ("mailbox", "proxy", "registration_mode", "session"),
        (
            "sentinel_data",
            "sentinel_token",
            "sentinel_authorize_token",
            "sentinel_so_token",
            "device_id",
            "session",
        ),
    ),
    RegistrationState.IDENTITY_READY: (
        ("mailbox", "proxy", "registration_mode", "sentinel_data", "sentinel_token", "session"),
        (
            "username",
            "password",
            "password_unknown",
            "full_name",
            "birthdate",
            "device_id",
            "session_logging_id",
            "flow_invocation_id",
            "document_navigation_id",
            "context",
            "session",
            "auth_base",
            "chat_base",
            "base_headers",
            "resume_checkpoint",
            "auth_flow_started",
            "sentinel_authorize_token",
            "sentinel_so_token",
        ),
    ),
    RegistrationState.AUTH_FLOW: (
        (
            "auth_base",
            "chat_base",
            "base_headers",
            "device_id",
            "flow_invocation_id",
            "proxy",
            "registration_mode",
            "session",
            "session_logging_id",
            "username",
        ),
        (
            "auth_flow_started",
            "csrf_token",
            "signup_state",
            "signup_dump",
            "signup_lane",
            "sentinel_authorize_token",
            "sentinel_so_token",
            "sentinel_token",
            "access_token",
            "existing_account",
            "session",
        ),
    ),
    RegistrationState.USER_REGISTER: (
        (
            "auth_base",
            "base_headers",
            "device_id",
            "password",
            "password_unknown",
            "registration_mode",
            "session",
            "signup_state",
            "username",
        ),
        (
            "reg_response",
            "reg_data",
            "signup_state",
            "existing_account",
            "password_unknown",
            "password_fallback_after_otp",
            "registration_mode",
            "session",
        ),
    ),
    RegistrationState.EMAIL_OTP_SEND: (
        (
            "auth_base",
            "base_headers",
            "device_id",
            "document_navigation_id",
            "email_cfg",
            "mailbox",
            "mailbox_service",
            "proxy",
            "registration_mode",
            "reg_data",
            "sentinel_data",
            "session",
            "session_logging_id",
            "signup_state",
        ),
        ("otp_issued_after", "otp_send_dump", "otp_external_url", "otp_data", "email_cfg"),
    ),
    RegistrationState.EMAIL_OTP_WAIT: (
        ("auth_base", "auth_flow_started", "email_cfg", "mailbox", "mailbox_service", "otp_data", "proxy"),
        ("email_code", "otp_data", "otp_issued_after"),
    ),
    RegistrationState.EMAIL_OTP_VALIDATE: (
        (
            "auth_base",
            "base_headers",
            "device_id",
            "document_navigation_id",
            "email_code",
            "otp_data",
            "reg_data",
            "session",
            "signup_state",
        ),
        ("otp_data", "signup_state", "reg_data", "session"),
    ),
    RegistrationState.CREATE_ACCOUNT: (
        (
            "auth_base",
            "base_headers",
            "birthdate",
            "chat_base",
            "csrf_token",
            "device_id",
            "document_navigation_id",
            "full_name",
            "mailbox",
            "password_unknown",
            "proxy",
            "sentinel_so_token",
            "sentinel_token",
            "session",
            "session_logging_id",
            "username",
        ),
        (
            "create_data",
            "create_ok",
            "existing_account",
            "existing_login_error",
            "existing_account_password_known",
            "auth_session",
            "auth_body",
            "access_token",
            "context",
            "login_session",
            "session",
        ),
    ),
    RegistrationState.AUTH_SESSION: (
        ("auth_base", "base_headers", "create_data", "create_ok", "session", "proxy", "device_id"),
        (
            "auth_session",
            "auth_body",
            "access_token",
            "at_probe",
            "oauth_result",
            "oauth_refresh_token",
            "id_token",
            "session_recovery_attempts",
            "session_recovery_started_at",
            "login_session",
            "session",
        ),
    ),
    RegistrationState.ACCESS_TOKEN_PROBE: (
        ("access_token", "auth_body", "auth_session", "session", "proxy", "device_id"),
        ("at_probe", "access_token", "session"),
    ),
    RegistrationState.TOTP_ENROLL: (
        ("access_token", "at_probe", "auth_session", "session", "proxy", "device_id"),
        ("totp_secret", "twofa_result"),
    ),
    RegistrationState.FINALIZE: (
        (
            "email_cfg",
            "password_fallback_after_otp",
            "access_token",
            "at_probe",
            "auth_base",
            "auth_body",
            "auth_session",
            "base_headers",
            "birthdate",
            "chat_base",
            "create_data",
            "create_ok",
            "csrf_token",
            "device_id",
            "email_code",
            "existing_account",
            "existing_account_password_known",
            "full_name",
            "id_token",
            "mailbox",
            "mailbox_service",
            "oauth_refresh_token",
            "oauth_result",
            "otp_data",
            "password",
            "password_unknown",
            "proxy",
            "reg_data",
            "registration_mode",
            "sentinel_so_token",
            "sentinel_token",
            "session",
            "session_logging_id",
            "totp_secret",
            "twofa_result",
            "username",
        ),
        (
            "success",
            "error",
            "registration_warning",
            "post_registration_ready",
            "password_unknown",
            "totp_secret",
            "twofa_result",
            "access_token",
            "oauth_refresh_token",
            "oauth_result",
            "id_token",
            "at_probe",
            "auth_session",
        ),
    ),
}

#: Stage order pinned by ``handlers.run`` (plus the two bootstrap stages).
PRODUCTION_STAGE_ORDER = (
    RegistrationState.SENTINEL,
    RegistrationState.IDENTITY_READY,
    RegistrationState.AUTH_FLOW,
    RegistrationState.USER_REGISTER,
    RegistrationState.EMAIL_OTP_SEND,
    RegistrationState.EMAIL_OTP_WAIT,
    RegistrationState.EMAIL_OTP_VALIDATE,
    RegistrationState.CREATE_ACCOUNT,
    RegistrationState.AUTH_SESSION,
    RegistrationState.ACCESS_TOKEN_PROBE,
    RegistrationState.TOTP_ENROLL,
    RegistrationState.FINALIZE,
)

#: Which stage module each stage's handler lives in (pins contract coverage).
STAGE_MODULES = {
    RegistrationState.SENTINEL: "identity_stages",
    RegistrationState.IDENTITY_READY: "identity_stages",
    RegistrationState.AUTH_FLOW: "auth_stages",
    RegistrationState.USER_REGISTER: "register_stages",
    RegistrationState.EMAIL_OTP_SEND: "otp_stages",
    RegistrationState.EMAIL_OTP_WAIT: "otp_stages",
    RegistrationState.EMAIL_OTP_VALIDATE: "otp_stages",
    RegistrationState.CREATE_ACCOUNT: "account_stages",
    RegistrationState.AUTH_SESSION: "account_stages",
    RegistrationState.ACCESS_TOKEN_PROBE: "account_stages",
    RegistrationState.TOTP_ENROLL: "finalize",
    RegistrationState.FINALIZE: "finalize",
}


@dataclass(frozen=True)
class StageContract:
    """Declared field sets and the generated frozen dataclass types."""

    stage: RegistrationState
    reads: tuple[str, ...]
    writes: tuple[str, ...]
    inputs_cls: type
    outputs_cls: type

    def capture_inputs(self, runtime: Any) -> Any:
        return self.inputs_cls(**{name: getattr(runtime, name) for name in self.reads})

    def capture_outputs(self, runtime: Any) -> Any:
        return self.outputs_cls(**{name: getattr(runtime, name) for name in self.writes})


@dataclass(frozen=True)
class StageIO:
    """One recorded stage execution (inputs snapshot + outputs snapshot)."""

    stage: RegistrationState
    inputs: Any
    outputs: Any


def _build_contract(stage: RegistrationState) -> StageContract:
    reads, writes = STAGE_FIELD_SPECS[stage]
    prefix = stage.value.title().replace("_", "")
    inputs_cls = make_dataclass(
        f"{prefix}Inputs",
        [(name, Any) for name in reads],
        frozen=True,
        slots=True,
        namespace={"__module__": __name__},
    )
    outputs_cls = make_dataclass(
        f"{prefix}Outputs",
        [(name, Any) for name in writes],
        frozen=True,
        slots=True,
        namespace={"__module__": __name__},
    )
    return StageContract(
        stage=stage,
        reads=tuple(reads),
        writes=tuple(writes),
        inputs_cls=inputs_cls,
        outputs_cls=outputs_cls,
    )


STAGE_CONTRACTS: dict[RegistrationState, StageContract] = {stage: _build_contract(stage) for stage in STAGE_FIELD_SPECS}


def contract_for(stage: RegistrationState) -> StageContract:
    return STAGE_CONTRACTS[stage]


__all__ = [
    "PRODUCTION_STAGE_ORDER",
    "STAGE_CONTRACTS",
    "STAGE_FIELD_SPECS",
    "STAGE_MODULES",
    "StageContract",
    "StageIO",
    "contract_for",
]
