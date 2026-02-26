"""
Forex Factory Live News Scraper
Scans Forex Factory every 5 minutes and extracts ALL high-impact USD news events.
Stores them in the database so the frontend can display them in real time.
"""

import requests
from bs4 import BeautifulSoup
from datetime import datetime, timedelta
import logging
import re

logger = logging.getLogger(__name__)

# Headers to mimic a real browser
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Referer": "https://www.forexfactory.com/",
}

FF_URL = "https://www.forexfactory.com/calendar"

# Keywords mapping events to affected assets
ASSET_KEYWORDS = {
    "Gold": ["gold", "xau", "inflation", "cpi", "pce", "fomc", "fed", "rate", "gdp", "unemployment", "nfp", "payroll", "geopolit"],
    "Nasdaq": ["gdp", "pmi", "fomc", "fed", "rate", "employment", "nfp", "payroll", "retail", "consumer", "ism", "adp", "jolts"],
    "US30": ["gdp", "fomc", "fed", "rate", "nfp", "payroll", "pmi", "ism", "adp", "jolts", "retail", "consumer"],
    "USD": ["cpi", "pce", "fomc", "fed", "rate", "gdp", "nfp", "payroll", "unemployment", "claims", "pmi", "retail", "ism", "jolts", "adp"],
}


def classify_assets(title: str) -> str:
    """Return comma-separated list of affected assets based on title keywords."""
    title_lower = title.lower()
    assets = []
    for asset, keywords in ASSET_KEYWORDS.items():
        if any(kw in title_lower for kw in keywords):
            assets.append(asset)
    return "/".join(assets) if assets else "USD"


def parse_time(time_str: str, base_date: datetime) -> datetime:
    """Parse a time string from FF like '8:30am' into a datetime."""
    time_str = time_str.strip().lower()
    try:
        # Handle formats: '8:30am', '10:00am', '2:00pm', 'All Day', 'Tentative'
        if not time_str or time_str in ("all day", "tentative", "day", ""):
            return base_date.replace(hour=0, minute=0, second=0, microsecond=0)
        
        # Remove non-standard chars
        time_str = re.sub(r"[^\d:apm]", "", time_str)
        
        if "am" in time_str or "pm" in time_str:
            dt = datetime.strptime(time_str, "%I:%M%p") if ":" in time_str else datetime.strptime(time_str, "%I%p")
        else:
            dt = datetime.strptime(time_str, "%H:%M")
        
        return base_date.replace(hour=dt.hour, minute=dt.minute, second=0, microsecond=0)
    except Exception:
        return base_date.replace(hour=0, minute=0, second=0, microsecond=0)


def clean_value(val: str) -> str:
    """Clean a scraped value: remove non-breaking spaces, trim, etc."""
    if not val:
        return ""
    val = val.replace("\xa0", "").strip()
    return val if val else ""


def scrape_forex_factory() -> list:
    """
    Scrape the Forex Factory calendar for today's high-impact USD events.
    Returns a list of event dicts.
    """
    try:
        resp = requests.get(FF_URL, headers=HEADERS, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        logger.error(f"[Scraper] Failed to fetch Forex Factory: {e}")
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    events = []

    today = datetime.utcnow().date()
    base_date = datetime(today.year, today.month, today.day)

    # The FF calendar table has rows of class: calendar__row
    rows = soup.select("tr.calendar__row")

    if not rows:
        # Fallback: try alternative selectors
        rows = soup.select("tr[data-eventid]")

    current_time = base_date  # Track current time across rows (FF reuses date across same-time events)
    current_day = base_date

    for row in rows:
        try:
            # --- Date ---
            date_cell = row.select_one("td.calendar__date span")
            if date_cell and date_cell.text.strip():
                date_text = date_cell.text.strip()
                # FF format: "Thu Feb 27" or similar
                try:
                    parsed_date = datetime.strptime(date_text + f" {datetime.utcnow().year}", "%a %b %d %Y")
                    current_day = parsed_date
                except Exception:
                    pass

            # Only process today's events
            if current_day.date() != today:
                continue

            # --- Time ---
            time_cell = row.select_one("td.calendar__time")
            if time_cell:
                time_text = clean_value(time_cell.text)
                if time_text:
                    current_time = parse_time(time_text, current_day)

            # --- Currency ---
            currency_cell = row.select_one("td.calendar__currency")
            if not currency_cell:
                continue
            currency = clean_value(currency_cell.text)
            if currency != "USD":
                continue  # Only USD events

            # --- Impact ---
            impact_cell = row.select_one("td.calendar__impact span")
            if not impact_cell:
                continue
            impact_class = impact_cell.get("class", [])
            impact_class_str = " ".join(impact_class) if isinstance(impact_class, list) else str(impact_class)

            # Detect high impact: FF uses 'icon--ff-impact-red' for high
            if "impact-red" in impact_class_str or "high" in impact_class_str.lower():
                impact = "High"
            elif "impact-ora" in impact_class_str or "medium" in impact_class_str.lower():
                impact = "Medium"
            else:
                impact = "Low"

            # We only want High impact
            if impact != "High":
                continue

            # --- Title ---
            title_cell = row.select_one("td.calendar__event span.calendar__event-title")
            if not title_cell:
                title_cell = row.select_one("td.calendar__event")
            if not title_cell:
                continue
            title = clean_value(title_cell.text)
            if not title:
                continue

            # --- Actual, Forecast, Previous ---
            actual_cell = row.select_one("td.calendar__actual span")
            forecast_cell = row.select_one("td.calendar__forecast span")
            previous_cell = row.select_one("td.calendar__previous span")

            actual = clean_value(actual_cell.text if actual_cell else "")
            forecast = clean_value(forecast_cell.text if forecast_cell else "")
            previous = clean_value(previous_cell.text if previous_cell else "")

            category = classify_assets(title)

            events.append({
                "title": title,
                "currency": "USD",
                "impact": impact,
                "date_time": current_time,
                "actual": actual or None,
                "forecast": forecast or None,
                "previous": previous or None,
                "source": "ForexFactory",
                "category": category,
                "sentiment": None,
                "analysis": None,
            })

        except Exception as e:
            logger.warning(f"[Scraper] Error parsing row: {e}")
            continue

    logger.info(f"[Scraper] Found {len(events)} high-impact USD events for today.")
    return events


def upsert_news_events(db, events: list):
    """
    Insert new events or update existing ones (by title + date_time).
    This ensures we don't create duplicates and we update actual values as they arrive.
    """
    from .models import NewsEvent

    updated = 0
    inserted = 0

    for ev in events:
        existing = db.query(NewsEvent).filter(
            NewsEvent.title == ev["title"],
            NewsEvent.date_time == ev["date_time"]
        ).first()

        if existing:
            # Update actual value if it became available
            changed = False
            if ev["actual"] and existing.actual != ev["actual"]:
                existing.actual = ev["actual"]
                changed = True
            if ev["forecast"] and existing.forecast != ev["forecast"]:
                existing.forecast = ev["forecast"]
                changed = True
            if ev["previous"] and existing.previous != ev["previous"]:
                existing.previous = ev["previous"]
                changed = True
            if changed:
                updated += 1
        else:
            new_event = NewsEvent(**ev)
            db.add(new_event)
            inserted += 1

    db.commit()
    logger.info(f"[Scraper] DB update: {inserted} inserted, {updated} updated.")
    return inserted, updated
