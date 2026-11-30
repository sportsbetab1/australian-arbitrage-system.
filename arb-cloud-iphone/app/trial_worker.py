"""Free-tier best-effort, quota-guarded scanner. No bet placement."""
import json
import logging
import os
import time
import threading
from datetime import datetime, timezone
from app.odds import fetch_json, build_h2h_candidates
from app.global_scanner import TRIAL_REGIONS, TRIAL_REQUEST_RESERVATION, supported_sports, eligible_bookmakers
from scripts.trial_credit_ledger import connect, start, monitor, reserve, reconcile

logger = logging.getLogger("uvicorn.error")

ALLOWED = ("Sportsbet", "Betfair", "PointsBet", "Unibet", "Dabble", "Picklebet", "Ladbrokes")
OVERAGE_BUFFER = 50
# Thirty 10-credit requests fit in the spendable budget over 24 hours.
INTERVAL_MINUTES = 48
INTERVAL = INTERVAL_MINUTES * 60
_started = False
_lock = threading.Lock()
_last_error = None

def enabled():
    return os.getenv("TRIAL_AUTO_SCAN", "").lower() == "true" and bool(os.getenv("ODDS_API_KEY")) and bool(os.getenv("TRIAL_DATABASE_URL"))

def scan_once():
    global _last_error
    if not enabled():
        return
    key = os.environ["ODDS_API_KEY"]
    # Sports catalog is a zero-credit endpoint; do not start the clock if discovery fails.
    catalog, _ = fetch_json(key, "sports", {"all": "false"})
    sports = supported_sports(catalog)
    if not sports:
        _last_error = "No active supported competitions"
        return
    with connect() as con:
        state = monitor(con)
        if state["status"] in ("expired", "stopped", "budget_exhausted"):
            return
        # Keep the 50-credit provider-overage buffer after reserving this request.
        if state["credits_remaining"] < OVERAGE_BUFFER + TRIAL_REQUEST_RESERVATION:
            return
        # Rotate across competitions using the durable request history.
        from scripts.trial_credit_ledger import initialize
        initialize(con)
        latest = con.execute("SELECT MAX(reserved_at) FROM trial_requests").fetchone()[0]
        if latest is not None and (datetime.now(timezone.utc) - latest).total_seconds() < INTERVAL:
            return
        rows = con.execute("SELECT sport_key, COUNT(*) FROM trial_requests GROUP BY sport_key").fetchall()
        counts = dict(rows)
        sport = min(sports, key=lambda s: (counts.get(s, 0), s))
        if state["status"] == "not_started":
            start(con)
        request_id = reserve(con, sport, estimated_credits=TRIAL_REQUEST_RESERVATION)
        if request_id is None:
            return
    try:
        events, usage = fetch_json(key, f"sports/{sport}/odds", {
            "regions": ",".join(TRIAL_REGIONS), "markets": "h2h", "oddsFormat": "decimal",
            "dateFormat": "iso"
        })
        eligible_events = eligible_bookmakers(events, ALLOWED)
        candidates = build_h2h_candidates(eligible_events)
        qualified = 0
        for candidate in candidates:
            outcomes = candidate["outcomes"]
            if len(outcomes) != 2:
                continue
            effective = [1 + (float(x["odds"]) - 1) * (1 - float(x["commission_pct"]) / 100) for x in outcomes]
            if all(x > 1 for x in effective) and (1 / sum(1 / x for x in effective) - 1) * 100 >= 2:
                qualified += 1
        cost = usage.get("request_cost")
        # Unknown cost: keep full reservation. Abnormally high cost: stop further scanning.
        with connect() as con:
            reconcile(con, request_id, cost, qualified, "completed")
            if cost is not None and cost > TRIAL_REQUEST_RESERVATION:
                from scripts.trial_credit_ledger import stop
                stop(con)
                _last_error = "Unexpected provider request cost; scanner paused"
        eligible_ids = {event.get("id") for event in eligible_events}
        for event in events:
            logger.info("TRIAL_GAME %s", json.dumps({
                "scan_id": request_id,
                "event_id": event.get("id"),
                "home": event.get("home_team"),
                "away": event.get("away_team"),
                "starts_at": event.get("commence_time"),
                "approved_bookmaker_odds": event.get("id") in eligible_ids,
            }))
        logger.info("TRIAL_SCAN %s", json.dumps({
            "scan_id": request_id, "competition": sport, "status": "completed",
            "games": len(events), "qualified": qualified, "reported_credits": cost,
        }))
    except Exception as exc:
        _last_error = type(exc).__name__
        with connect() as con:
            reconcile(con, request_id, None, 0, "provider_error")
        logger.info("TRIAL_SCAN %s", json.dumps({
            "scan_id": request_id, "competition": sport, "status": "provider_error",
            "error": _last_error,
        }))

def _loop():
    global _last_error
    while enabled():
        try:
            scan_once()
        except Exception as exc:
            _last_error = type(exc).__name__
        time.sleep(INTERVAL)

def start_worker():
    global _started
    with _lock:
        if _started or not enabled():
            return
        _started = True
        threading.Thread(target=_loop, name="trial-odds-worker", daemon=True).start()

def worker_info():
    return {"scanner_enabled": enabled(), "last_error": _last_error, "interval_minutes": INTERVAL_MINUTES}
