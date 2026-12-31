#!/usr/bin/env python3
"""Account-less (T0) protocol-payment canary.

Runs the five synthetic checks (egress, sentinel mint, anonymous auth shape,
Stripe reachability, Stripe.js build salt) with no account and no card, so the
synthetic half of the payment chain can be watched on a schedule.

    python scripts/payment_canary.py            # text report, exit 1 on a fail
    python scripts/payment_canary.py --json
    python scripts/payment_canary.py --proxy http://user:pass@host:port
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sms_tool.config import load_merged_config  # noqa: E402
from sms_tool.payment.canary import format_report, run_t0  # noqa: E402
from sms_tool.proxy import registry as proxy_registry  # noqa: E402


def _candidate_proxy(config, explicit: str) -> str:
    if explicit:
        return explicit
    try:
        pool = list(proxy_registry.resolve_registration(config) or [])
    except (OSError, ValueError, TypeError):
        pool = []
    return str(pool[0]) if pool else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Account-less (T0) protocol-payment canary.")
    parser.add_argument("--proxy", default="", help="explicit proxy (default: first registration-lane exit)")
    parser.add_argument("--timeout", type=int, default=12, help="per-request timeout in seconds")
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    args = parser.parse_args(argv)

    config = load_merged_config()
    report = run_t0(proxy=_candidate_proxy(config, args.proxy), timeout=max(5, int(args.timeout or 12)))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
