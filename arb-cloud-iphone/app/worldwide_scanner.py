"""Worldwide market discovery for the uncapped post-trial scanner."""
from collections import Counter
import logging

from app.global_scanner import (
    KEY_PATTERN, REGIONS, TRIAL_BOOKMAKERS, count_qualified_h2h,
    eligible_bookmakers, supported_sports,
)
from app.odds import OddsProviderError, build_h2h_candidates, fetch_json

logger = logging.getLogger("uvicorn.error")
EXCLUDED_BOOKMAKERS = {"tab", "tabtouch"}
MARKET_BATCH_SIZE = 10


def markets_by_key(event):
    counts = Counter()
    for bookmaker in event.get("bookmakers", []):
        if bookmaker.get("key") in EXCLUDED_BOOKMAKERS:
            continue
        for market in bookmaker.get("markets", []):
            key = market.get("key")
            if isinstance(key, str) and KEY_PATTERN.fullmatch(key):
                counts[key] += 1
    return counts


def scan_worldwide(key, catalog, *, fetch=fetch_json):
    """Fetch live and upcoming markets available to the configured provider account."""
    params = {"regions": ",".join(REGIONS), "dateFormat": "iso"}
    odds_params = {**params, "oddsFormat": "decimal"}
    outright_keys = {item.get("key") for item in catalog if isinstance(item, dict) and item.get("has_outrights")}
    for sport in supported_sports(catalog):
        coverage = Counter()
        errors = 0
        event_count = 0
        qualified = 0
        base = f"sports/{sport}"

        def request(path, query=None):
            nonlocal errors
            try:
                return fetch(key, path, query)[0]
            except OddsProviderError as exc:
                if exc.status_code == 429:
                    raise
                errors += 1
                logger.warning("WORLD_SCAN request failed for %s, status=%s", path, exc.status_code)
                return None

        if sport in outright_keys:
            futures = request(f"{base}/odds", {**odds_params, "markets": "outrights"})
            for event in futures or []:
                coverage.update(markets_by_key(event))

        events = request(f"{base}/events")
        for event in events or []:
            event_id = event.get("id")
            if not isinstance(event_id, str) or not KEY_PATTERN.fullmatch(event_id):
                continue
            event_count += 1
            event_path = f"{base}/events/{event_id}"
            inventory = request(f"{event_path}/markets", params)
            if inventory is None:
                continue
            discovered = sorted(markets_by_key(inventory))
            for offset in range(0, len(discovered), MARKET_BATCH_SIZE):
                batch = discovered[offset:offset + MARKET_BATCH_SIZE]
                odds = request(f"{event_path}/odds", {**odds_params, "markets": ",".join(batch)})
                if odds is not None:
                    coverage.update(markets_by_key(odds))
                    if "h2h" in batch:
                        eligible = eligible_bookmakers([odds], TRIAL_BOOKMAKERS.values())
                        qualified += count_qualified_h2h(build_h2h_candidates(eligible))

        logger.info("WORLD_SCAN competition=%s events=%s errors=%s qualified_h2h=%s markets=%s",
                    sport, event_count, errors, qualified, dict(sorted(coverage.items())))
