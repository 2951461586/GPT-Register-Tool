"""Stage-owned registration state with a compatibility view for flat callers.

Checkpoint and result schemas remain flat. New handlers can consume one group
instead of depending on the entire workflow's mutable state.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Any, Mapping

from .stage_contracts import contract_for
from .state import RegistrationContext


@dataclass(repr=False)
class RegistrationResources:
    proxy: str = ""
    mailbox: Any = None
    mailbox_service: Any = None
    context: RegistrationContext | None = None
    session: Any = None
    login_session: Any = None
    auth_base: str = ""
    chat_base: str = ""
    base_headers: dict[str, Any] = field(default_factory=dict)
    resume_checkpoint: dict[str, Any] = field(default_factory=dict)
    resume_checkpoint_loaded: bool = False


@dataclass(repr=False)
class RegistrationIdentity:
    username: str = ""
    password: str = ""
    password_unknown: bool = False
    # Opt-in ``registration.password_step_otp_fallback``: user/register hit
    # invalid_auth_step on email-verification, so this run finishes via email
    # OTP and sets s.password on the created account after AT is obtained.
    password_fallback_after_otp: bool = False
    full_name: str = ""
    birthdate: str = ""
    registration_mode: str = ""
    device_id: str = ""
    session_logging_id: str = ""
    flow_invocation_id: str = ""
    # Page-level id the 2026-10-23 HAR sends on passwordless/send-otp,
    # email-otp/validate and create_account (the same value on all three).
    document_navigation_id: str = ""


@dataclass(repr=False)
class RegistrationAuth:
    sentinel_data: Mapping[str, Any] = field(default_factory=dict)
    sentinel_token: str = ""
    sentinel_authorize_token: str = ""
    sentinel_so_token: str = ""
    auth_flow_started: int = 0
    csrf_token: str = ""
    signup_state: dict[str, Any] = field(default_factory=dict)
    reg_data: dict[str, Any] = field(default_factory=dict)
    # 🔴 ``resume_email_verification`` was **deleted** on 2026-09-16.  Its only
    # writer was the ``invalid_auth_step`` + ``email-verification`` recovery
    # branch in ``user_register``, which went away when password-first
    # registration adopted fail-fast; the flag was then permanently ``False``
    # and both of its reads were dead.  Do not add it back: the capability it
    # offered (resume the OTP step for an address the server already has) is
    # worthless -- it does not skip ``create_account``, and for an existing
    # address the OTP round trip lands on ``/about-you`` with no NextAuth
    # session (measured 2026-09-14, 5/5).  ``RegistrationRuntimeState`` rejects
    # unknown keyword arguments, so reintroducing it needs a deliberate change
    # here, and ``tests/registration/test_user_register_response_contract.py`` pins that.


@dataclass(repr=False)
class RegistrationOtp:
    email_cfg: dict[str, Any] = field(default_factory=dict)
    email_code: str = ""
    otp_data: dict[str, Any] = field(default_factory=dict)
    # ``registration.otp_external_url_branch`` (default off): the validated
    # transaction's own answer was ``page.type=external_url`` or a callback
    # continue_url, so the OAuth callback was already followed and POSTing
    # ``create_account`` next is what turb guards against -- it answers
    # ``invalid_auth_step`` for a transaction the server considers finished.
    # Empty means "not that shape", so the default path is unchanged.
    otp_external_url: str = ""


@dataclass(repr=False)
class RegistrationAccount:
    create_data: dict[str, Any] = field(default_factory=dict)
    create_ok: bool = False
    existing_account: bool = False
    # Why the existing-account re-login failed, when it did. Kept separate from
    # ``error`` because ``_registration_outcome`` must not overwrite a real
    # create_account error with it, but must surface it when the only other
    # explanation left is the generic "no access token" fallback.
    existing_login_error: str = ""
    # ``create_account`` answered ``user_already_exists`` *and* we hold the
    # account's own password (an explicit ``--password`` or one persisted by an
    # earlier run of ours).  ``password_unknown`` is about persistence hygiene
    # and is set for every ``user_already_exists``; this flag answers the
    # different question the login probe needs -- is a password login even
    # possible?  Without it the probe's positive verdict has nothing to submit.
    existing_account_password_known: bool = False
    auth_session: dict[str, Any] = field(default_factory=dict)
    auth_body: dict[str, Any] = field(default_factory=dict)
    access_token: str = ""
    oauth_refresh_token: str = ""
    id_token: str = ""
    at_probe: dict[str, Any] = field(default_factory=dict)
    session_recovery_attempts: int = 0
    session_recovery_started_at: int = 0


@dataclass(repr=False)
class RegistrationOutcome:
    success: bool = False
    error: str = ""
    registration_warning: str = ""
    post_registration_ready: bool = False
    totp_secret: str = ""
    twofa_result: dict[str, Any] = field(default_factory=dict)


@dataclass(repr=False)
class RegistrationStageLocal:
    """Stage-local scratch fields: written and consumed inside one stage module.

    Moved out of the six cross-stage groups (2026-12-20 D9 follow-up).  They
    keep flat compatibility properties so existing callers/tests read the same
    ``runtime.<field>`` names; ``tests/registration/test_stage_contracts.py``
    pins that they stay out of the cross-stage groups.
    """

    # ``client_auth_session_dump[after_signup_state]`` summary and its lane verdict
    # (``auth_state.signup_lane_verdict``: login / signup / unknown).
    signup_dump: dict[str, Any] = field(default_factory=dict)
    signup_lane: str = ""
    reg_response: Any = None
    otp_issued_after: int = 0
    # ``client_auth_session_dump[after_otp_send]`` summary (dispatch evidence).
    otp_send_dump: dict[str, Any] = field(default_factory=dict)
    oauth_result: dict[str, Any] = field(default_factory=dict)


_GROUPS = {
    "resources": RegistrationResources,
    "identity": RegistrationIdentity,
    "auth": RegistrationAuth,
    "otp": RegistrationOtp,
    "account": RegistrationAccount,
    "outcome": RegistrationOutcome,
    "stage_local": RegistrationStageLocal,
}
_FIELD_GROUPS = {item.name: group for group, cls in _GROUPS.items() for item in fields(cls)}


class RegistrationRuntimeState:
    """Grouped storage; legacy flat properties address the same single value."""

    if TYPE_CHECKING:
        # Flat compatibility view. The real attributes are attached at import time by
        # the ``_compat_property`` loop below (a one-way migration seam for legacy flat
        # callers). Declared here, per group, so static analysis can see the same fields
        # the handlers and tests address as ``runtime.<field>``.
        # resources
        proxy: str
        mailbox: Any
        mailbox_service: Any
        context: RegistrationContext | None
        session: Any
        login_session: Any
        auth_base: str
        chat_base: str
        base_headers: dict[str, Any]
        resume_checkpoint: dict[str, Any]
        resume_checkpoint_loaded: bool
        username: str
        password: str
        password_unknown: bool
        password_fallback_after_otp: bool
        full_name: str
        birthdate: str
        registration_mode: str
        device_id: str
        session_logging_id: str
        flow_invocation_id: str
        document_navigation_id: str
        sentinel_data: Mapping[str, Any]
        sentinel_token: str
        sentinel_authorize_token: str
        sentinel_so_token: str
        auth_flow_started: int
        csrf_token: str
        signup_state: dict[str, Any]
        reg_response: Any
        reg_data: dict[str, Any]
        signup_dump: dict[str, Any]
        signup_lane: str
        otp_issued_after: int
        email_cfg: dict[str, Any]
        email_code: str
        otp_data: dict[str, Any]
        otp_send_dump: dict[str, Any]
        otp_external_url: str
        create_data: dict[str, Any]
        create_ok: bool
        existing_account: bool
        existing_login_error: str
        existing_account_password_known: bool
        auth_session: dict[str, Any]
        auth_body: dict[str, Any]
        access_token: str
        oauth_result: dict[str, Any]
        oauth_refresh_token: str
        id_token: str
        at_probe: dict[str, Any]
        session_recovery_attempts: int
        session_recovery_started_at: int
        success: bool
        error: str
        registration_warning: str
        post_registration_ready: bool
        totp_secret: str
        twofa_result: dict[str, Any]

    def stage_inputs(self, state: Any) -> Any:
        """Explicit ``Inputs`` snapshot for one stage (declared reads only)."""
        return contract_for(state).capture_inputs(self)

    def stage_outputs(self, state: Any) -> Any:
        """Explicit ``Outputs`` snapshot for one stage (declared writes only)."""
        return contract_for(state).capture_outputs(self)

    def __init__(self, **values: Any) -> None:
        unknown = values.keys() - _FIELD_GROUPS.keys()
        if unknown:
            raise TypeError(f"unknown registration state fields: {', '.join(sorted(unknown))}")
        self.resources = RegistrationResources()
        self.identity = RegistrationIdentity()
        self.auth = RegistrationAuth()
        self.otp = RegistrationOtp()
        self.account = RegistrationAccount()
        self.outcome = RegistrationOutcome()
        self.stage_local = RegistrationStageLocal()
        for name, value in values.items():
            setattr(self, name, value)


def _compat_property(group: str, name: str) -> property:
    return property(
        lambda state: getattr(getattr(state, group), name),
        lambda state, value: setattr(getattr(state, group), name, value),
    )


# One-way migration seam, not duplicate state. Remove these properties only
# after all flat callers (including downstream integrations) have migrated.
for _name, _group in _FIELD_GROUPS.items():
    setattr(RegistrationRuntimeState, _name, _compat_property(_group, _name))
