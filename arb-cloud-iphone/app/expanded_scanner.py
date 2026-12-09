"""Post-trial, pre-match scanner with durable weekly request accounting."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import logging
from math import ceil, isfinite

from app.expanded_markets import ADDITIONAL, FEATURED, qualifying_quotes
from app.global_scanner import KEY_PATTERN, TRIAL_BOOKMAKERS, billing_week_start, supported_sports
from app.odds import OddsProviderError, _market_updated_at, fetch_json

logger = logging.getLogger("uvicorn.error")
AUTOMATION_LIMIT = 4_500_000
PROVIDER_RESERVE = 500_000
EXTRA_BOOKS = {"betr_au", "betright", "neds", "playup", "bet365_au", "swiftbet"}
BET365_SPORTS = {"aussierules_afl", "rugbyleague_nrl"}


def scan_expanded(con, key, catalog, usage, extra_books=(), *, fetch=fetch_json, clock=None):
    """Caller holds the worker's session advisory lock for this sweep."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    start = clock()
    week = billing_week_start(start)
    remaining = usage.get("requests_remaining")
    con.execute("""CREATE TABLE IF NOT EXISTS expanded_scan_usage (
        week_start TIMESTAMPTZ PRIMARY KEY,
        charged_credits BIGINT NOT NULL
    )""")
    row = con.execute(
        "SELECT charged_credits FROM expanded_scan_usage WHERE week_start=%s", (week,)
    ).fetchone()
    used = row[0] if row else 0

    def request(path, params, estimate):
        nonlocal remaining, used
        if (remaining is None or not isfinite(remaining) or remaining < PROVIDER_RESERVE + estimate
                or used + estimate > AUTOMATION_LIMIT or billing_week_start(clock()) != week):
            raise OddsProviderError("Expanded scanner quota or reserve reached.", 429)
        # Persist the upper estimate before sending the request, including timeouts.
        con.execute("""INSERT INTO expanded_scan_usage(week_start, charged_credits) VALUES (%s,%s)
            ON CONFLICT (week_start) DO UPDATE SET charged_credits =
            expanded_scan_usage.charged_credits + EXCLUDED.charged_credits""", (week, estimate))
        used += estimate
        remaining -= estimate
        try:
            result, reported = fetch(key, path, params)
        except OddsProviderError as error:
            if error.status_code == 429:
                raise
            logger.warning("EXPANDED_SCAN request failed path=%s status=%s", path, error.status_code)
            return None
        remaining = reported.get("requests_remaining")
        actual = reported.get("request_cost")
        if actual is None or not isfinite(actual) or actual < 0:
            raise OddsProviderError("Expanded scanner could not verify provider usage.", 503)
        if actual > estimate:
            delta = ceil(actual) - estimate
            con.execute("UPDATE expanded_scan_usage SET charged_credits=charged_credits+%s WHERE week_start=%s",
                        (delta, week))
            raise OddsProviderError("Expanded scanner exceeded its estimated request cost.", 429)
        return result

    approved = set(TRIAL_BOOKMAKERS) | (set(extra_books) & EXTRA_BOOKS)
    deadline = start + timedelta(hours=24)
    for sport in supported_sports(catalog):
        books = approved if sport in BET365_SPORTS else approved - {"bet365_au"}
        params = {"bookmakers": ",".join(sorted(books)), "dateFormat": "iso"}
        odds_params = {**params, "oddsFormat": "decimal"}
        book_groups = ceil(len(books) / 10)
        base = f"sports/{sport}"
        events = request(f"{base}/odds", {
            **odds_params, "markets": ",".join(FEATURED),
            "commenceTimeFrom": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "commenceTimeTo": deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }, len(FEATURED) * book_groups)
        for event in events or []:
            event_id = event.get("id")
            kickoff = _market_updated_at(event.get("commence_time"))
            if (not isinstance(event_id, str) or not KEY_PATTERN.fullmatch(event_id)
                    or kickoff is None or not clock() < kickoff <= deadline):
                continue
            payloads = [event]
            # Deep scans are concentrated on the last hour before kickoff.
            if kickoff - clock() <= timedelta(hours=1):
                event_path = f"{base}/events/{event_id}"
                inventory = request(f"{event_path}/markets", params, 1)
                markets = overlapping_markets(inventory, books)
                if markets:
                    payloads.append(request(f"{event_path}/odds", {
                        **odds_params, "markets": ",".join(markets),
                    }, len(markets) * book_groups))
            combined = {
                **event, "sport_key": sport,
                "bookmakers": [
                    bookmaker for payload in payloads if payload and payload.get("id") == event_id
                    for bookmaker in payload.get("bookmakers", [])
                ],
            }
            for candidate in qualifying_quotes(combined, clock(), books):
                logger.info("EXPANDED_QUOTE sport=%s event=%s candidate=%s", sport, event_id, candidate)


def overlapping_markets(inventory, books):
    counts = Counter()
    for bookmaker in (inventory or {}).get("bookmakers", []):
        if bookmaker.get("key") in books:
            counts.update({market.get("key") for market in bookmaker.get("markets", [])})
    return [market for market in ADDITIONAL if counts[market] >= 2]
