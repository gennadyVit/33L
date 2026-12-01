import logging
import math
import os
from datetime import datetime, timedelta, timezone
from io import BytesIO
from azure.communication.email import EmailClient

import azure.functions as func
import pandas as pd
import pytz
import requests
from azure.storage.blob import BlobServiceClient

app = func.FunctionApp()

LAT, LON = 42.3656, -71.0096  # Logan Airport
EASTERN = pytz.timezone("America/New_York")
FORECAST_DAYS = 3
ACTIVE_HOURS = range(7, 24)  # 7 AM through 11 PM (excludes 12 AM - 6 AM)


RUNWAY_33L_TRUE_DEG = 315  # FAA AIP true bearing; METAR and OpenWeatherMap winds are true
MS_TO_KT = 1.944


def _direction_band(deg: float):
    """Original direction only rule, used when wind is 5 knots or more."""
    if 290 <= deg <= 360 or deg == 0:
        return "High", 100
    if 265 <= deg < 290:
        diff = abs(deg - 290)
        if diff <= 10:
            return "Possible", 80
        if diff <= 20:
            return "Possible", 65
        return "Possible", 50
    return "Unlikely", None


def wind_components_33l(deg: float, speed_ms: float, gust_ms: float | None = None):
    """Return (headwind_kt, crosswind_kt) on runway 33L. Negative headwind means tailwind.
    Crosswind uses the gust when given, per FAA Order 8400.9 ("including gusts")."""
    rad = math.radians(deg - RUNWAY_33L_TRUE_DEG)
    head = speed_ms * MS_TO_KT * math.cos(rad)
    cross = (gust_ms or speed_ms) * MS_TO_KT * abs(math.sin(rad))
    return head, cross


def likelihood_of_33l(deg: float, speed_ms: float | None = None,
                      gust_ms: float | None = None, wet: bool = False):
    """Map forecast wind to runway 33L departure likelihood.

    1. Unusable runway (FAA Order 8400.9 limits) -> Unlikely.
    2. Wind under 5 knots -> Possible: controllers pick the calm wind or noise program runway.
    3. Otherwise use the direction bands, extended to westerly winds (225 to 264 degrees),
       where Logan pairs runway 27 arrivals with 33L departures.
    Percentages in steps 2 and 3 are placeholders until calibrated against ATIS logs.
    """
    if speed_ms is None:  # backward compatible: direction only
        return _direction_band(deg)

    speed_kt = speed_ms * MS_TO_KT
    head, cross = wind_components_33l(deg, speed_ms, gust_ms)
    tailwind = 0.0 if speed_kt <= 3 else max(0.0, -head)  # 0 to 3 kt counts as calm
    # 225-264 deg: westerly flow — 33L is a departure runway (higher tailwind tolerance)
    westerly_departure = 225 <= deg < 265
    tail_limit = (0.0 if wet else 10.0) if westerly_departure else (0.0 if wet else 5.0)
    cross_limit = 15.0 if wet else 20.0
    if tailwind > tail_limit or cross > cross_limit:
        return "Unlikely", None

    if speed_kt < 5:
        return "Possible", 65

    band = _direction_band(deg)
    if band[0] == "Unlikely" and westerly_departure:
        return "Possible", 50
    return band


def fill_single_hour_gaps(df: pd.DataFrame) -> pd.DataFrame:
    """Upgrade isolated 'Unlikely' hours sandwiched between two noisy hours."""
    if df.empty:
        return df
    df = df.sort_values("forecast_time_local").reset_index(drop=True)
    noisy = {"High", "Possible"}
    for i in range(1, len(df) - 1):
        if df.loc[i, "likelihood"] != "Unlikely":
            continue
        prev_row, next_row = df.loc[i - 1], df.loc[i + 1]
        # Only fill if neighbors are within the same day and both noisy
        if prev_row["date"] != df.loc[i, "date"] or next_row["date"] != df.loc[i, "date"]:
            continue
        if prev_row["likelihood"] in noisy and next_row["likelihood"] in noisy:
            # Inherit the weaker of the two neighbors (conservative)
            inherited = "Possible" if "Possible" in (prev_row["likelihood"], next_row["likelihood"]) else "High"
            df.loc[i, "likelihood"] = inherited
            df.loc[i, "percentage_likelihood"] = min(
                prev_row["percentage_likelihood"] or 50,
                next_row["percentage_likelihood"] or 50,
            )
            df.loc[i, "noisy_window"] = True
    return df


def fetch_forecast(api_key: str):
    url = (
        "https://api.openweathermap.org/data/2.5/forecast"
        f"?lat={LAT}&lon={LON}&appid={api_key}&units=metric"
    )
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return resp.json()["list"]


def build_dataframe(entries):
    """Convert 3-hour API entries into hourly rows, 3 days ahead, 7 AM-midnight."""
    run_time = datetime.now(timezone.utc)
    today_local = datetime.now(EASTERN).date()
    cutoff_date = today_local + timedelta(days=FORECAST_DAYS)

    rows = []
    for entry in entries:
        dt_utc = datetime.fromtimestamp(entry["dt"], tz=timezone.utc)
        dt_local = dt_utc.astimezone(EASTERN)

        if dt_local.date() > cutoff_date:
            continue

        wind_deg = entry["wind"]["deg"]
        wind_speed = entry["wind"].get("speed")
        wind_gust = entry["wind"].get("gust")
        wet = bool(entry.get("rain", {}).get("3h") or entry.get("snow", {}).get("3h"))
        usage, pct = likelihood_of_33l(wind_deg, wind_speed, wind_gust, wet)

        # Each API entry covers 3 hours - emit one row per hour
        for hour_offset in range(3):
            hour_local = dt_local + timedelta(hours=hour_offset)
            if hour_local.hour not in ACTIVE_HOURS:
                continue
            if hour_local.date() > cutoff_date:
                continue

            rows.append({
                "forecast_run_utc": run_time,
                "forecast_time_local": hour_local.replace(tzinfo=None),
                "date": hour_local.strftime("%Y-%m-%d"),
                "day": hour_local.strftime("%A"),
                "hour_label": hour_local.strftime("%I:00 %p"),
                "hour_24": hour_local.hour,
                "wind_deg": wind_deg,
                "wind_speed_ms": wind_speed,
                "wind_gust_ms": wind_gust,
                "wet_runway": wet,
                "likelihood": usage,
                "percentage_likelihood": pct,
                "noisy_window": usage in ("Possible", "High"),
            })
    return pd.DataFrame(rows)


def write_to_blob(df: pd.DataFrame):
    conn_str = os.environ["AzureWebJobsStorage"]
    container = os.environ.get("BLOB_CONTAINER", "forecasts")
    service = BlobServiceClient.from_connection_string(conn_str)

    buf = BytesIO()
    df.to_parquet(buf, index=False)
    data = buf.getvalue()

    service.get_blob_client(container, "predictions_latest.parquet") \
        .upload_blob(data, overwrite=True)

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M")
    service.get_blob_client(container, f"history/{stamp}.parquet") \
        .upload_blob(data, overwrite=True)


def send_email(df: pd.DataFrame) -> None:
    conn_str = os.environ["ACS_CONNECTION_STRING"]
    sender = os.environ["SENDER_EMAIL"]
    recipient = os.environ["RECIPIENT_EMAIL"]

    client = EmailClient.from_connection_string(conn_str)

    display_cols = ['date', 'day', 'hour_label', 'likelihood', 'percentage_likelihood', 'wind_deg', 'wind_speed_ms'] #, 'hour_24', 'forecast_time_local']
    filtered = df[df['likelihood'].isin(['High', 'Possible'])].sort_values('forecast_time_local')[display_cols].reset_index(drop=True)

    # Build HTML table with explicit colors so dark mode email clients don't invert it
    th_style = 'border:1px solid #555;padding:6px 8px;background-color:#1a1a2e;color:#e0e0e0;'
    header = ''.join(f'<th style="{th_style}">{c}</th>' for c in filtered.columns)
    rows_html = ''
    prev_date = None
    for i, (_, row) in enumerate(filtered.iterrows()):
        border_top = 'border-top:3px double #888;' if prev_date and row['date'] != prev_date else ''
        bg = '#2a2a3e' if i % 2 == 0 else '#222233'
        td_style = f'border:1px solid #555;padding:6px 8px;background-color:{bg};color:#e0e0e0;{border_top}'
        cells = ''.join(f'<td style="{td_style}">{v}</td>' for v in row)
        rows_html += f'<tr>{cells}</tr>'
        prev_date = row['date']
    html = f'<table style="border-collapse:collapse;font-family:sans-serif;font-size:14px;"><thead><tr>{header}</tr></thead><tbody>{rows_html}</tbody></table>'

    message = {
        "senderAddress": sender,
        "recipients": {"to": [{"address": recipient}]},
        "content": {
            "subject": f"33L Forecast {datetime.now(EASTERN).strftime('%a %b %d')}",
            "html": f"<h2>33L Overhead Forecast</h2>{html}"
        }
    }

    poller = client.begin_send(message)
    result = poller.result()  # block until sent; raises on failure
    logging.info("Email sent, message id: %s", result.get("id"))


@app.timer_trigger(
    schedule="0 0 11 * * *",   # 11:00 UTC = 7 AM EDT / 6 AM EST
    arg_name="timer",
    run_on_startup=False,
    use_monitor=True,
)
def predict_overhead(timer: func.TimerRequest) -> None:
    logging.info("Forecast run starting")
    api_key = os.environ["OPENWEATHER_API_KEY"]
    entries = fetch_forecast(api_key)
    df = build_dataframe(entries)
    df = fill_single_hour_gaps(df)
    logging.info("Built dataframe with %d rows", len(df))
    write_to_blob(df)
    try:
        send_email(df)
    except Exception:
        logging.exception("Email send failed — forecast still written to blob")
    logging.info("Forecast run complete")