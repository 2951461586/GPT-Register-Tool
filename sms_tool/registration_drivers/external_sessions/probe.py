"""Browser egress audit with no credential-bearing output."""

import re
from typing import Any


# Navigate to the edge's own trace endpoint instead of cross-origin fetch():
# page-context fetch is blocked by page CSP connect-src / CORS / ipapi CF 403s.
# This runs right after session open and before the start_url navigation, so
# moving the initial page to a ~1 KB text document disturbs nothing downstream.
_TRACE_LOC_RE = re.compile(r"(?m)^loc=([A-Za-z]{2})\b")


def verify_browser_proxy_country(
    browser: Any, *, expected_country: str = "", timeout_seconds: int = 20
) -> dict[str, Any]:
    """Ask the live browser which country it egresses from via /cdn-cgi/trace.

    ``timeout_seconds`` bounds both the navigation and body read via Playwright
    timeouts (milliseconds), so an unresponsive endpoint cannot hang a run.
    """
    from ...transport import endpoints

    page: Any = getattr(browser, "page", None)
    if page is None:
        selector = getattr(browser, "select_live_page", None)
        page = selector() if callable(selector) else None
    if page is None:
        return {"ok": False, "error": "browser_page_unavailable", "actual_country": ""}
    trace_url = f"{endpoints.CHATGPT_BASE.rstrip('/')}/cdn-cgi/trace"
    try:
        budget_ms = min(20_000, max(1_000, int(timeout_seconds or 20) * 1000))
    except (TypeError, ValueError):
        budget_ms = 20_000
    try:
        page.goto(trace_url, wait_until="domcontentloaded", timeout=budget_ms)
        text = str(page.inner_text("body", timeout=budget_ms) or "")
    except Exception as exc:
        # Strip URLs (a CDP WSS URL can embed API keys) and collapse whitespace
        # so operators see timeout vs closed context instead of bare "Error".
        clean = re.sub(r"\S+://\S+", "<url>", str(exc or ""))
        clean = re.sub(r"\s+", " ", clean).strip()[:100]
        label = f"{type(exc).__name__}: {clean}" if clean else type(exc).__name__
        return {"ok": False, "error": label, "actual_country": ""}
    match = _TRACE_LOC_RE.search(text)
    actual = match.group(1).upper() if match else ""
    expected = str(expected_country or "").strip().upper()
    if not actual:
        return {"ok": False, "error": "browser_proxy_country_unavailable", "actual_country": ""}
    if expected and actual != expected:
        return {"ok": False, "error": f"country_mismatch:{actual}", "actual_country": actual}
    return {"ok": True, "actual_country": actual}
