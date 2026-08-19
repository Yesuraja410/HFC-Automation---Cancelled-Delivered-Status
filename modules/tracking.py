"""
tracking.py
-----------
Live lookup of Ninja Van shipment status via a JS-rendering proxy service
(ScrapingBee or Browserless).

WHY THIS EXISTS — READ BEFORE CHANGING THE PARSING LOGIC:
Ninja Van's tracking page (https://www.ninjavan.co/en-my/tracking?id=...)
does not embed the tracking result in the HTML it returns to a plain HTTP
GET — the status is filled in by JavaScript after the page loads in a real
browser. An earlier version of this module tried to regex a JSON blob out
of the raw HTML and never found anything, so every lookup always returned
"Lookup Failed - Check Manually". This version instead asks a third-party
rendering proxy to load the page in a real (server-side) browser and hand
back the fully-rendered text, which is what a human sees.

This was verified against the live site (19 Aug 2026) — for a given
tracking number, the rendered page's visible text always contains four
consecutive non-blank lines in this order:

    <Status headline>          e.g. "Pending Pickup", "On Vehicle for Delivery"
    <Tracking Number>          exactly the number that was searched for
    <Latest event description> e.g. "Order created", "Parcel is being delivered"
    <Date/time [, location]>   e.g. "Today, 9:35 am" or "18 Aug, 9:12 am, Station X"

The parser below finds the line matching the tracking number and reads the
three lines around it — this is robust to marketing copy/FAQ text changing
elsewhere on the page, since it doesn't depend on any fixed wording, only
on the tracking number appearing verbatim next to its own status block.

WHY A RENDERING PROXY AND NOT A HEADLESS BROWSER (E.G. PLAYWRIGHT) DIRECTLY:
Running Playwright/Selenium requires installing a real Chromium binary (and
its OS-level dependencies) on whatever machine runs this app. That works
fine on your own server/VM/Docker, but Streamlit Community Cloud's free
tier cannot install browser binaries at all. A rendering-proxy API call is
just a plain HTTPS request — it works identically on Community Cloud, your
laptop, or anywhere else Python runs. The trade-off is that the proxy
service is a paid product (most have a free tier for light/testing usage).

SETUP:
1. Sign up for ScrapingBee (https://www.scrapingbee.com) or Browserless
   (https://www.browserless.io) and grab an API key. Both have a free tier
   sufficient for testing at low volume.
2. Add it to `.streamlit/secrets.toml` (do not commit this file):

    [scraping_proxy]
    provider = "scrapingbee"   # or "browserless"
    api_key = "your-api-key-here"

3. Tick "Look up live Ninja Van status" in the Delivered Report tab.

STILL BEST-EFFORT:
Ninja Van can change their page layout or block automated/proxy traffic at
any time — there is no SLA or guarantee here. Every lookup is wrapped in
try/except so a failure never crashes the report; it just leaves that row
as "Lookup Failed - Check Manually" (or a clearer message if the proxy
itself isn't configured).
"""

import time

import requests

try:
    from bs4 import BeautifulSoup
    _HAS_BS4 = True
except ImportError:  # pragma: no cover
    _HAS_BS4 = False

TRACKING_URL = "https://www.ninjavan.co/en-my/tracking?id={tn}"

LOOKUP_FAILED = "Lookup Failed - Check Manually"
LOOKUP_SKIPPED = "Not Checked (lookup disabled)"
PROXY_NOT_CONFIGURED = "Lookup Unavailable - add [scraping_proxy] to secrets.toml (see modules/tracking.py)"
INVALID_TRACKING_ID = "Invalid Tracking ID (per Ninja Van)"

# Headline text -> bucket, based on Ninja Van's own published status list
# (from the tracking page's FAQ). Matched case-insensitively; unrecognised
# headlines fall through to "Unknown - Check Manually" rather than being
# silently miscategorised.
DELIVERED_HEADLINES = {"delivery completed", "delivered"}
IN_TRANSIT_HEADLINES = {
    "on vehicle for delivery",
    "out for delivery",
    "driver en-route to pick up",
    "arrived at sorting facility",
    "cross border transit",
    "transferred to logistics partner",
    "arrived at collection point",
    "pick up successful",
    "successfully cleared customs",
}
NOT_PICKED_UP_HEADLINES = {
    "pending pickup",
    "pending pick up",
    "pending pick up at distribution point",
    "pending handover to ninja van",
}
NEEDS_ATTENTION_HEADLINES = {
    "pick up failed",
    "pending redelivery",
    "delivery on hold",
    "returned to sender",
    "order cancelled",
    "held at customs facility",
}


def classify_headline(headline: str) -> str:
    """Bucket a Ninja Van status headline into Delivered / In Transit / etc."""
    h = (headline or "").strip().lower()
    if h in DELIVERED_HEADLINES:
        return "Delivered"
    if h in IN_TRANSIT_HEADLINES:
        return "In Transit"
    if h in NOT_PICKED_UP_HEADLINES:
        return "Not Yet Picked Up"
    if h in NEEDS_ATTENTION_HEADLINES:
        return "Needs Attention"
    return "Unknown - Check Manually"


def _get_proxy_config(secrets) -> dict:
    if not secrets:
        return {}
    try:
        cfg = secrets["scraping_proxy"]
        return {"provider": cfg.get("provider", "").strip().lower(), "api_key": cfg.get("api_key", "").strip()}
    except (KeyError, TypeError):
        return {}


def _fetch_rendered_text(url: str, provider: str, api_key: str, timeout: int = 30) -> str:
    """Ask the configured rendering proxy to load `url` in a real browser and
    return its visible text (tags stripped, one chunk of text per line)."""
    if provider == "scrapingbee":
        resp = requests.get(
            "https://app.scrapingbee.com/api/v1/",
            params={"api_key": api_key, "url": url, "render_js": "true", "wait": "3000"},
            timeout=timeout,
        )
    elif provider == "browserless":
        resp = requests.post(
            "https://production-sfo.browserless.io/content",
            params={"token": api_key},
            json={"url": url, "waitForTimeout": 3000},
            timeout=timeout,
        )
    else:
        raise ValueError(f"Unknown scraping_proxy provider {provider!r} (expected 'scrapingbee' or 'browserless')")

    resp.raise_for_status()
    html = resp.text

    if _HAS_BS4:
        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text("\n")
    else:  # very rough fallback if bs4 isn't installed
        import re as _re

        text = _re.sub(r"<[^>]+>", "\n", html)

    return text


def _parse_status_block(rendered_text: str, tracking_number: str) -> dict:
    """Find the tracking number in the rendered text and read the status
    headline / latest event / timestamp from the three lines around it."""
    lines = [l.strip() for l in rendered_text.splitlines()]
    lines = [l for l in lines if l]

    tn_norm = tracking_number.strip().upper()
    idx = next((i for i, l in enumerate(lines) if l.upper() == tn_norm), None)

    if idx is None:
        if any("tracking id is invalid" in l.lower() for l in lines):
            return {"status": INVALID_TRACKING_ID, "last_event_time": "", "bucket": "Needs Attention", "error": None}
        return {
            "status": LOOKUP_FAILED,
            "last_event_time": "",
            "bucket": "Unknown - Check Manually",
            "error": "tracking number not found in rendered page (layout may have changed, or request was blocked)",
        }

    headline = lines[idx - 1] if idx >= 1 else ""
    event = lines[idx + 1] if idx + 1 < len(lines) else ""
    when = lines[idx + 2] if idx + 2 < len(lines) else ""

    return {
        "status": f"{headline} - {event}".strip(" -"),
        "last_event_time": when,
        "bucket": classify_headline(headline),
        "error": None,
    }


def fetch_tracking_status(tracking_number: str, secrets=None, timeout: int = 30) -> dict:
    if not tracking_number or (isinstance(tracking_number, float)):
        return {"status": LOOKUP_FAILED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": "empty tracking number"}

    tracking_number = str(tracking_number).strip()
    if not tracking_number:
        return {"status": LOOKUP_FAILED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": "empty tracking number"}

    cfg = _get_proxy_config(secrets)
    if not cfg.get("provider") or not cfg.get("api_key"):
        return {"status": PROXY_NOT_CONFIGURED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": "scraping_proxy not configured"}

    url = TRACKING_URL.format(tn=tracking_number)
    try:
        rendered_text = _fetch_rendered_text(url, cfg["provider"], cfg["api_key"], timeout=timeout)
        return _parse_status_block(rendered_text, tracking_number)
    except requests.exceptions.RequestException as e:
        return {"status": LOOKUP_FAILED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"status": LOOKUP_FAILED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": str(e)}


def enrich_delivered_report(
    df, tracking_col: str = "Tracking Number", delay_seconds: float = 0.5, progress_callback=None, secrets=None
):
    total = len(df)
    statuses = []
    times = []
    buckets = []

    for i, tn in enumerate(df[tracking_col].tolist()):
        result = fetch_tracking_status(tn, secrets=secrets)
        statuses.append(result["status"])
        times.append(result["last_event_time"])
        buckets.append(result["bucket"])

        if progress_callback:
            progress_callback(i + 1, total)

        time.sleep(delay_seconds)

    df = df.copy()
    df["Latest Shipment Status"] = statuses
    df["Latest Update Date & Time"] = times
    df["Delivery Update in MP"] = buckets
    return df
