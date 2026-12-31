#!/usr/bin/env python3
"""Check the pinned Stripe.js build salt against js.stripe.com/v3/.

The salt is part of the ``payment_user_agent`` fingerprint. It rolls with every
Stripe.js release and a stale value lowers the Radar score silently, so this
probe compares the pinned constant with what Stripe actually serves today.

    python scripts/stripe_js_probe.py          # report, exit 1 on drift
    python scripts/stripe_js_probe.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sms_tool.payment.protocol_pay_common import STRIPE_JS_BUILD  # noqa: E402
from sms_tool.payment.stripe_js import check_build_drift  # noqa: E402
from sms_tool.transport import endpoints  # noqa: E402


def fetch_bundle(timeout: int = 20) -> str:
    from curl_cffi import requests as curl_requests

    response = curl_requests.get(f"{endpoints.STRIPE_JS_ORIGIN}/v3/", impersonate="chrome", timeout=timeout)
    if int(getattr(response, "status_code", 0) or 0) != 200:
        return ""
    return str(getattr(response, "text", "") or "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the pinned Stripe.js build salt with js.stripe.com/v3/.")
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args(argv)

    report = check_build_drift(fetch_bundle(), STRIPE_JS_BUILD)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"pinned: {report['pinned']}")
        print(f"live:   {report['live'] or '(unparsed)'}")
        if not report["parsed"]:
            print("could not parse the bundle (challenge page or network failure)")
        elif report["drift"]:
            print(f"DRIFT: update sms_tool/payment/protocol_pay_common.py STRIPE_JS_BUILD to {report['live']}")
        else:
            print("in sync")
    if not report["parsed"]:
        return 2
    return 0 if not report["drift"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
