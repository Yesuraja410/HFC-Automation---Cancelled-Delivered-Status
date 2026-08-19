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
    # Optional, ScrapingBee only — routes the request through a Malaysian
    # IP so ninjavan.co renders local time (MYT) instead of the proxy's
    # default locale, and tends to be treated as legitimate traffic rather
    # than flagged. Uses more credits (premium proxy). Defaults to true;
    # set to false if your plan doesn't include premium/geo-targeted proxies.
    use_my_proxy = true

3. Tick "Look up live Ninja Van status" in the Delivered Report tab.

ACCURACY NOTES FROM REAL-WORLD TESTING:
- Ninja Van's status only appears after an async call finishes inside the
  rendered page. If the proxy snapshots too early, the page can still show
  "Tracking ID is invalid" even for a genuinely valid number. Each lookup is
  retried up to three times with an increasing wait before being reported
  as invalid/failed — verified against real tracking numbers that came back
  this way even after one retry, then confirmed valid moments later in an
  actual browser.
- The proxy's headless browser renders times in UTC regardless of which
  country's exit IP the request is routed through (`country_code`/
  `use_my_proxy` changes the network egress location, not the rendering
  browser's system clock) — verified as a consistent, exact 8-hour offset
  from real Malaysia time. Rather than fight the proxy for this, the parser
  re-parses the rendered time as UTC and converts it to MYT itself.
- `use_my_proxy` still helps with the page being treated as legitimate
  traffic rather than flagged/degraded, which is a separate issue from the
  timezone one above.
- Lookups run concurrently (a handful at a time) rather than one-by-one with
  an artificial delay between each, since the delay was only ever needed to
  be polite to ninjavan.co directly — that's now the proxy's problem, not
  this app's.

STILL BEST-EFFORT:
Ninja Van can change their page layout or block automated/proxy traffic at
any time — there is no SLA or guarantee here. Every lookup is wrapped in
try/except so a failure never crashes the report; it just leaves that row
as "Lookup Failed - Check Manually" (or a clearer message if the proxy
itself isn't configured).
"""

import concurrent.futures
import datetime
import re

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
        use_my_proxy = cfg.get("use_my_proxy", True)
        return {
            "provider": cfg.get("provider", "").strip().lower(),
            "api_key": cfg.get("api_key", "").strip(),
            "use_my_proxy": bool(use_my_proxy),
        }
    except (KeyError, TypeError):
        return {}


def _fetch_rendered_text(
    url: str, provider: str, api_key: str, wait_ms: int, use_my_proxy: bool, timeout: int = 30
) -> str:
    """Ask the configured rendering proxy to load `url` in a real browser and
    return its visible text (tags stripped, one chunk of text per line)."""
    if provider == "scrapingbee":
        params = {"api_key": api_key, "url": url, "render_js": "true", "wait": str(wait_ms)}
        if use_my_proxy:
            # Routes through a Malaysian IP so the page renders MYT (not the
            # proxy default, observed to be UTC) and reads as legitimate
            # local traffic. Costs more credits (premium proxy).
            params["country_code"] = "my"
            params["premium_proxy"] = "true"
        resp = requests.get("https://app.scrapingbee.com/api/v1/", params=params, timeout=timeout)
    elif provider == "browserless":
        resp = requests.post(
            "https://production-sfo.browserless.io/content",
            params={"token": api_key},
            json={"url": url, "waitForTimeout": wait_ms},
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


def _convert_utc_when_to_myt(when: str, now_utc: datetime.datetime = None) -> str:
    """Ninja Van's page renders relative times ("Today", "Yesterday") and
    absolute ones ("18 Aug") based on the *rendering browser's* clock, which
    on the proxy side runs in UTC regardless of which country's IP the
    request was routed through — routing via country_code=my changes the
    exit IP, not the headless browser's system timezone, so it does not fix
    this. Observed consistently: proxy-reported times are exactly 8 hours
    behind the real Malaysia time (MYT = UTC+8) shown when checking the same
    tracking number in an actual browser. This re-parses the string as UTC,
    shifts it to MYT, and re-renders "Today"/"Yesterday" relative to the
    real current Malaysia date, so a UTC day boundary crossing doesn't leave
    a stale label."""
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc)
    myt = datetime.timezone(datetime.timedelta(hours=8))
    now_myt = now_utc.astimezone(myt)

    parts = [p.strip() for p in when.split(",")]
    if len(parts) < 2:
        return when  # unexpected shape — leave as-is rather than guess

    day_word, time_part = parts[0], parts[1]
    location_suffix = ", " + ", ".join(parts[2:]) if len(parts) > 2 else ""

    time_match = re.match(r"(\d{1,2}):(\d{2})\s*(am|pm)", time_part.strip(), re.IGNORECASE)
    if not time_match:
        return when

    hour, minute, ampm = int(time_match.group(1)), int(time_match.group(2)), time_match.group(3).lower()
    hour24 = (hour % 12) + (12 if ampm == "pm" else 0)

    dw = day_word.strip().lower()
    if dw == "today":
        utc_date = now_utc.date()
    elif dw == "yesterday":
        utc_date = now_utc.date() - datetime.timedelta(days=1)
    else:
        try:
            parsed = datetime.datetime.strptime(f"{day_word.strip()} {now_utc.year}", "%d %b %Y")
            utc_date = parsed.date()
            if (now_utc.date() - utc_date).days < -2:  # e.g. "31 Dec" parsed just after New Year
                utc_date = utc_date.replace(year=utc_date.year - 1)
        except ValueError:
            return when  # unrecognised date format — leave as-is

    utc_dt = datetime.datetime(utc_date.year, utc_date.month, utc_date.day, hour24, minute, tzinfo=datetime.timezone.utc)
    myt_dt = utc_dt.astimezone(myt)

    if myt_dt.date() == now_myt.date():
        day_label = "Today"
    elif myt_dt.date() == now_myt.date() - datetime.timedelta(days=1):
        day_label = "Yesterday"
    else:
        day_label = f"{myt_dt.day} {myt_dt.strftime('%b')}"

    display_hour = ((myt_dt.hour - 1) % 12) + 1
    time_label = f"{display_hour}:{myt_dt.minute:02d} {'am' if myt_dt.hour < 12 else 'pm'}"

    return f"{day_label}, {time_label}{location_suffix}"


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

    try:
        when = _convert_utc_when_to_myt(when)
    except Exception:  # noqa: BLE001 — never let a display-formatting bug fail the whole lookup
        pass

    return {
        "status": f"{headline} - {event}".strip(" -"),
        "last_event_time": when,
        "bucket": classify_headline(headline),
        "error": None,
    }


# Results that mean "the render probably happened before Ninja Van's async
# status call finished, or the proxy hit a transient anti-bot/rate-limit
# response" — worth retrying with a longer wait before being reported as a
# genuine failure/invalid ID. Verified against two tracking numbers that
# came back this way even after one retry, then confirmed valid moments
# later in a real browser — this is proxy flakiness, not bad data.
_RETRYABLE_STATUSES = {INVALID_TRACKING_ID, LOOKUP_FAILED}
_RETRY_WAITS_MS = (6000, 11000, 18000)


def fetch_tracking_status(tracking_number: str, secrets=None, timeout: int = 40) -> dict:
    if not tracking_number or (isinstance(tracking_number, float)):
        return {"status": LOOKUP_FAILED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": "empty tracking number"}

    tracking_number = str(tracking_number).strip()
    if not tracking_number:
        return {"status": LOOKUP_FAILED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": "empty tracking number"}

    cfg = _get_proxy_config(secrets)
    if not cfg.get("provider") or not cfg.get("api_key"):
        return {"status": PROXY_NOT_CONFIGURED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": "scraping_proxy not configured"}

    url = TRACKING_URL.format(tn=tracking_number)

    # Up to three attempts with increasing wait — only continues past the
    # first if the result looked like a race/transient block (invalid/not
    # found) rather than a real error. Most tracking numbers resolve on the
    # first try; this protects against the handful that don't.
    last_result = None
    for wait_ms in _RETRY_WAITS_MS:
        try:
            rendered_text = _fetch_rendered_text(
                url, cfg["provider"], cfg["api_key"], wait_ms=wait_ms, use_my_proxy=cfg.get("use_my_proxy", True), timeout=timeout
            )
            last_result = _parse_status_block(rendered_text, tracking_number)
        except requests.exceptions.RequestException as e:
            last_result = {"status": LOOKUP_FAILED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": str(e)}
        except Exception as e:  # noqa: BLE001
            last_result = {"status": LOOKUP_FAILED, "last_event_time": "", "bucket": "Unknown - Check Manually", "error": str(e)}

        if last_result["status"] not in _RETRYABLE_STATUSES:
            return last_result

    return last_result


def enrich_delivered_report(
    df,
    tracking_col: str = "Tracking Number",
    progress_callback=None,
    secrets=None,
    max_workers: int = 5,
):
    """Looks up every tracking number's live status concurrently (a handful
    at a time) rather than one-by-one — there's no need to be polite to
    ninjavan.co directly any more since the proxy service is what actually
    talks to them, so serial pacing here only made this slower for nothing.
    """
    total = len(df)
    tracking_numbers = df[tracking_col].tolist()
    results = [None] * total
    completed = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        future_to_idx = {
            pool.submit(fetch_tracking_status, tn, secrets): i for i, tn in enumerate(tracking_numbers)
        }
        for future in concurrent.futures.as_completed(future_to_idx):
            idx = future_to_idx[future]
            results[idx] = future.result()
            completed += 1
            if progress_callback:
                progress_callback(completed, total)

    df = df.copy()
    df["Latest Shipment Status"] = [r["status"] for r in results]
    df["Latest Update Date & Time"] = [r["last_event_time"] for r in results]
    df["Delivery Update in MP"] = [r["bucket"] for r in results]
    return df
