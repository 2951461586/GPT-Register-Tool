"""Stripe.js build salt: one owner for the pinned value and its drift probe.

``payment_user_agent: stripe.js/<salt>`` is part of the fingerprint Stripe
Radar scores, and the salt rolls with every Stripe.js release. A stale salt is
not a hard failure: it silently lowers the score until the confirm step starts
answering ``card_declined``/``request_rejected`` for cards that used to pass.
The reference project pins its own copy per module and adds a canary check
("``stripe_js`` mainRevision vs 代码运行时用值") for exactly that reason.

The salt is the literal next to the ``/*! STRIPE_JS_BUILD_SALT <salt>*/``
annotation in ``js.stripe.com/v3/``. :func:`extract_build_salt` reads it, and
``scripts/stripe_js_probe.py`` compares it with :data:`.protocol_pay_common.STRIPE_JS_BUILD`.
"""

from __future__ import annotations

import re
from typing import Any

#: The annotation Stripe.js ships next to the salt (checked against js.stripe.com/v3/).
_BUILD_SALT_RE = re.compile(r"STRIPE_JS_BUILD_SALT\s+([0-9a-f]{10})")


def extract_build_salt(source: str) -> str:
    """The build salt announced by a Stripe.js bundle, or ``""`` when absent."""
    match = _BUILD_SALT_RE.search(str(source or ""))
    return match.group(1) if match else ""


def check_build_drift(source: str, pinned: str) -> dict[str, Any]:
    """Compare a fetched Stripe.js bundle with the pinned salt.

    ``ok`` is false when the bundle could not be parsed at all (a redirect to a
    challenge page is not evidence that the salt changed), so a probe failure
    and a real drift stay distinguishable in the report.
    """
    live = extract_build_salt(source)
    return {
        "pinned": str(pinned or ""),
        "live": live,
        "parsed": bool(live),
        "drift": bool(live) and live != str(pinned or ""),
        "ok": bool(live) and live == str(pinned or ""),
    }


__all__ = ["check_build_drift", "extract_build_salt"]
