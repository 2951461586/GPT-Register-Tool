"""Tax region and customer-data stages extracted from `stages.py`."""

from __future__ import annotations

from typing import Any
from ..payment.pp_link_helpers import DEFAULT_TIMEOUT, STRIPE_VERSION
from .constants import STRIPE_PAYMENT_PAGE_GET_URL_T
from .operations import UpiOperations
from .context import UpiStageContext


def _stage_tax_customer(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 4: Tax region + customer data sync ─────────────────────
    state.tax_body = {}
    if state.update_tax_region:
        state.emit("tax_region", "Stage 4: updating tax region to IN")
        state.tax_body = {
            "tax_region[country]": str(state.billing.get("country") or "IN"),
            "tax_region[postal_code]": str(state.billing.get("postal_code") or ""),
            "tax_region[state]": str(state.billing.get("state") or ""),
            "tax_region[city]": str(state.billing.get("city") or ""),
            "tax_region[line1]": str(state.billing.get("line1") or ""),
            "key": state.stripe_pk,
            "_stripe_version": STRIPE_VERSION,
            **ops._upi_elements_session_params(state.ctx),
        }
        if state.billing.get("line2"):
            state.tax_body["tax_region[line2]"] = str(state.billing["line2"])
        try:
            tax_resp = state.stripe.post(
                STRIPE_PAYMENT_PAGE_GET_URL_T.format(cs_id=state.cs_id),
                data=state.tax_body,
                timeout=DEFAULT_TIMEOUT,
            )
        except Exception as exc:
            state.emit("tax_region", f"tax region transport error (non-fatal): {type(exc).__name__}: {exc}")
            tax_resp = None
        if tax_resp is not None:
            ops._upi_dump_http(
                tax_resp,
                "stripe_tax_region",
                state.tax_body,
                "POST",
                STRIPE_PAYMENT_PAGE_GET_URL_T.format(cs_id=state.cs_id),
                force=tax_resp.status_code >= 400,
            )
            if tax_resp.status_code >= 400:
                state.emit(
                    "tax_region",
                    f"tax region update failed (non-fatal): {tax_resp.status_code} {tax_resp.text[:200]}",
                )
            else:
                state.emit("tax_region", "tax region updated")
                state.refreshed = tax_resp.json() or {}
                if isinstance(state.refreshed, dict) and state.refreshed:
                    state.init = state.refreshed
                    state.ctx = ops._upi_rebuild_ctx(state.ctx, state.init, state.fingerprint, state.stripe_js_id)

    return None


def _stage_repeat_tax(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 4.5 (Increment 2): re-init + re-tax before confirm ──────
    # The reference's ``init -> tax -> init -> tax`` order.  A second init
    # re-reads Stripe's price after the region change (the first tax
    # response can still carry the pre-update amount) and is measured to
    # make the approve step pass.  Both calls are non-fatal: a failed
    # re-read must not abort a run whose first tax already succeeded.
    if state.update_tax_region and ops._upi_repeat_tax_region(state.upi_cfg):
        state.emit("tax_region", "Stage 4.5: re-init + re-tax before confirm")
        try:
            state.refreshed_init = ops._upi_stripe_init(
                state.stripe, state.cs_id, state.stripe_pk, state.fingerprint, state.stripe_js_id
            )
        except Exception as exc:
            state.refreshed_init = None
            state.emit("tax_region", f"Stage 4.5 re-init skipped (non-fatal): {type(exc).__name__}: {exc}")
        if isinstance(state.refreshed_init, dict) and state.refreshed_init:
            state.init = state.refreshed_init
            state.ctx = ops._upi_rebuild_ctx(state.ctx, state.init, state.fingerprint, state.stripe_js_id)
            try:
                retax_resp = state.stripe.post(
                    STRIPE_PAYMENT_PAGE_GET_URL_T.format(cs_id=state.cs_id),
                    data=state.tax_body,
                    timeout=DEFAULT_TIMEOUT,
                )
                ops._upi_dump_http(
                    retax_resp,
                    "stripe_tax_region_2",
                    state.tax_body,
                    "POST",
                    STRIPE_PAYMENT_PAGE_GET_URL_T.format(cs_id=state.cs_id),
                    force=retax_resp.status_code >= 400,
                )
                if retax_resp.status_code < 400:
                    state.refreshed = retax_resp.json() or {}
                    if isinstance(state.refreshed, dict) and state.refreshed:
                        state.init = state.refreshed
                        state.ctx = ops._upi_rebuild_ctx(state.ctx, state.init, state.fingerprint, state.stripe_js_id)
                    state.emit("tax_region", "Stage 4.5: re-init + re-tax ok")
                else:
                    state.emit("tax_region", f"Stage 4.5 re-tax failed (non-fatal): {retax_resp.status_code}")
            except Exception as exc:
                state.emit("tax_region", f"Stage 4.5 re-tax error (non-fatal): {type(exc).__name__}: {exc}")

    if state.update_customer_data:
        state.emit("customer_data", "Stage 4: submitting IN customer_data")
        customer_body: dict[str, str] = {
            "customer_data[email]": str(state.billing.get("email") or ""),
            "customer_data[name]": str(state.billing.get("name") or ""),
            "customer_data[address][country]": str(state.billing.get("country") or "IN"),
            "customer_data[address][line1]": str(state.billing.get("line1") or ""),
            "customer_data[address][city]": str(state.billing.get("city") or ""),
            "customer_data[address][postal_code]": str(state.billing.get("postal_code") or ""),
            "expected_amount": str(state.ctx.get("checkout_amount") or 0),
            "key": state.stripe_pk,
            "_stripe_version": STRIPE_VERSION,
            **ops._upi_elements_session_params(state.ctx),
        }
        if state.billing.get("state"):
            customer_body["customer_data[address][state]"] = str(state.billing["state"])
        if state.billing.get("line2"):
            customer_body["customer_data[address][line2]"] = str(state.billing["line2"])
        try:
            cd_resp = state.stripe.post(
                STRIPE_PAYMENT_PAGE_GET_URL_T.format(cs_id=state.cs_id),
                data=customer_body,
                timeout=DEFAULT_TIMEOUT,
            )
            ops._upi_dump_http(
                cd_resp,
                "stripe_customer_data",
                customer_body,
                "POST",
                STRIPE_PAYMENT_PAGE_GET_URL_T.format(cs_id=state.cs_id),
                force=cd_resp.status_code >= 400,
            )
            if cd_resp.status_code >= 400:
                state.emit(
                    "customer_data", f"customer_data failed (non-fatal): {cd_resp.status_code} {cd_resp.text[:200]}"
                )
            else:
                state.emit("customer_data", "customer_data submitted")
        except Exception as exc:
            state.emit("customer_data", f"customer_data transport error (non-fatal): {type(exc).__name__}: {exc}")

    return None
