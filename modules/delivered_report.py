"""
delivered_report.py
--------------------
Builds the Delivered Report:
  - Order Status in the selected set (defaults to Delivered + Shipped — many
    marketplace exports never flip a row to "Delivered" internally even after
    Ninja Van has actually delivered it, so Shipped orders are included by
    default and their real status comes from the live tracking lookup)
  - Keeps only the required columns
  - Adds Tracking Link, Last Day Delivery (+7 days, time preserved)
  - Adds placeholders for the live-tracking columns (filled in by tracking.py)
"""

import pandas as pd

OUTPUT_COLUMNS = [
    "Order ID",
    "Sold Amount",
    "Date",
    "Status",
    "Channel",
    "Courier",
    "Tracking Number",
]


def ninja_van_tracking_link(tracking_number: str) -> str:
    if not tracking_number or (isinstance(tracking_number, float) and pd.isna(tracking_number)):
        return ""
    tn = str(tracking_number).strip()
    if not tn:
        return ""
    # Domestic (Malaysia) tracking link — matches https://www.ninjavan.co/en-my/tracking
    return f"https://www.ninjavan.co/en-my/tracking?id={tn}"


DEFAULT_ORDER_STATUSES = ["delivered", "shipped"]


def build_delivered_report(
    df: pd.DataFrame, colmap: dict, channels: list = None, order_statuses: list = None
) -> pd.DataFrame:
    """
    df: raw HFC report
    colmap: dict field_key -> actual column name in df
    channels: optional list of Channel values to keep (case-insensitive, trimmed).
              If None or empty, all channels are kept. Pass e.g. ["Lazada-2", "Lazada-4"]
              to restrict the report to just those channels and skip everything else
              (e.g. Shopee-2).
    order_statuses: optional list of Order Status values to keep (case-insensitive,
              trimmed). Defaults to DEFAULT_ORDER_STATUSES (Delivered + Shipped) so
              orders the courier has actually delivered, but that the source system
              still shows as "Shipped", aren't silently dropped. Pass an explicit
              list (e.g. ["Delivered"]) to restrict further.
    """
    order_status_col = colmap["order_status"]
    wanted_statuses = {str(s).strip().lower() for s in (order_statuses or DEFAULT_ORDER_STATUSES)}

    work = df.copy()
    mask = work[order_status_col].astype(str).str.strip().str.lower().isin(wanted_statuses)

    if channels:
        wanted = {str(c).strip().lower() for c in channels}
        channel_col = colmap["channel"]
        mask &= work[channel_col].astype(str).str.strip().str.lower().isin(wanted)

    filtered = work.loc[mask].copy()

    out = pd.DataFrame()
    out["Order ID"] = filtered[colmap["order_id"]]
    out["Sold Amount"] = filtered[colmap["sold_amount"]]
    out["Date"] = pd.to_datetime(filtered[colmap["order_date"]], errors="coerce")
    out["Status"] = filtered[order_status_col]
    out["Channel"] = filtered[colmap["channel"]]
    out["Courier"] = filtered[colmap["courier"]]
    out["Tracking Number"] = filtered[colmap["tracking_number"]]

    if colmap.get("delivery_date") and colmap["delivery_date"] in filtered.columns:
        delivery_dt = pd.to_datetime(filtered[colmap["delivery_date"]], errors="coerce")
        delivery_dt = delivery_dt.fillna(out["Date"])
    else:
        delivery_dt = out["Date"]

    out["Tracking Link"] = out["Tracking Number"].apply(ninja_van_tracking_link)
    out["Last Day Delivery"] = delivery_dt + pd.Timedelta(days=7)

    out["Delivery Update in MP"] = ""
    out["Latest Update Date & Time"] = ""
    out["Latest Shipment Status"] = ""

    out = out.reset_index(drop=True)
    return out
