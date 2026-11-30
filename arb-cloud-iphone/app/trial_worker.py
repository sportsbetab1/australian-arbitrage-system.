"""Free-tier best-effort, quota-guarded scanner. No bet placement."""
import json
import logging
import math
import os
import time
import threading
from datetime import datetime, timedelta, timezone
from app.odds import fetch_json, _market_updated_at
from app.global_scanner import SCAN_CONFIG, supported_sports
from scripts.trial_credit_ledger import connect, start, monitor, reserve, reconcile

logger = logging.getLogger("uvicorn.error")

BOOKMAKER_KEYS = (
    "sportsbet", "betfair_ex_au", "pointsbetau", "unibet", "dabble_au",
    "picklebet_au", "ladbrokes_au", "betr_au", "betright", "neds", "playup",
)
BET365_KEY = "bet365_au"
BET365_COMPETITIONS = {"aussierules_afl", "rugbyleague_nrl"}
MARKETS = ("h2h", "spreads", "totals")
MIN_NET_ROI = 0.015
OVERAGE_BUFFER = 50
# At most 48 six-credit scans fit under the 300-credit spendable budget.
INTERVAL_MINUTES = 30
INTERVAL = INTERVAL_MINUTES * 60
_started = False
_lock = threading.Lock()
_last_error = None

def enabled():
    return os.getenv("TRIAL_AUTO_SCAN", "").lower() == "true" and bool(os.getenv("ODDS_API_KEY")) and bool(os.getenv("TRIAL_DATABASE_URL"))

def bookmakers_for(sport_key):
    if sport_key in BET365_COMPETITIONS:
        return (*BOOKMAKER_KEYS, BET365_KEY)
    return BOOKMAKER_KEYS


def _market_line(key, outcomes, home, away):
    if len(outcomes) != 2:
        return None
    labels = {outcome.get("name") for outcome in outcomes}
    if key == "h2h":
        return (key, None) if labels == {home, away} else None
    expected = {"Over", "Under"} if key == "totals" else {home, away}
    if labels != expected:
        return None
    points = {outcome["name"]: outcome.get("point") for outcome in outcomes}
    # Half-point lines avoid pushes and split Asian handicap settlements.
    if any(type(point) not in (int, float) or not math.isfinite(point)
           or point % 1 != 0.5 for point in points.values()):
        return None
    if key == "totals":
        return (key, points["Over"]) if points["Over"] == points["Under"] else None
    return (key, points[home]) if points[home] == -points[away] else None


def qualifying_markets(event, now):
    """Return the best quoted pair per exact line for manual verification."""
    home, away = event.get("home_team"), event.get("away_team")
    if not home or not away or home == away:
        return []
    sport_key = str(event.get("sport_key", ""))
    soccer = sport_key.startswith("soccer_")
    approved_books = bookmakers_for(sport_key)
    quotes = {}
    for bookmaker in event.get("bookmakers", []):
        book = bookmaker.get("key")
        if book not in approved_books:
            continue
        commission = 0.06 if book == "betfair_ex_au" else 0
        for market in bookmaker.get("markets", []):
            key = market.get("key")
            if key not in MARKETS or (soccer and key == "h2h"):
                continue
            updated_at = _market_updated_at(market.get("last_update"))
            if updated_at is None or not -60 <= (now - updated_at).total_seconds() <= 180:
                continue
            outcomes = market.get("outcomes", [])
            line = _market_line(key, outcomes, home, away)
            if line is None:
                continue
            for outcome in outcomes:
                price = outcome.get("price")
                if type(price) not in (float, int) or not math.isfinite(price) or price <= 1:
                    continue
                books = quotes.setdefault(line, {}).setdefault(outcome["name"], {})
                effective = 1 + (price - 1) * (1 - commission)
                prior = books.get(book)
                if prior is None or effective > prior["effective_odds"]:
                    books[book] = {
                        "bookmaker": book,
                        "selection": outcome["name"],
                        "point": outcome.get("point"),
                        "decimal_odds": price,
                        "effective_odds": effective,
                        "commission_pct": commission * 100,
                        "quoted_at": updated_at.isoformat(),
                    }
    qualified = []
    for (key, line), sides in quotes.items():
        if len(sides) != 2:
            continue
        left, right = sides.values()
        pairs = (
            (1 / (1 / a["effective_odds"] + 1 / b["effective_odds"]) - 1, a, b)
            for book_a, a in left.items()
            for book_b, b in right.items()
            if book_a != book_b
        )
        best_roi, leg_a, leg_b = max(pairs, key=lambda pair: pair[0], default=(0, None, None))
        if best_roi >= MIN_NET_ROI:
            qualified.append({
                "market": key,
                "line": line,
                "net_roi": best_roi,
                "status": "quote_only",
                "legs": [leg_a, leg_b],
            })
    return qualified


def next_competition(sports, history):
    last_requested = dict(history)
    last_by_family = {}
    for sport, requested_at in history:
        family = sport.split("_", 1)[0]
        if family not in last_by_family or last_by_family[family] < requested_at:
            last_by_family[family] = requested_at
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return min(sports, key=lambda sport: (
        last_by_family.get(sport.split("_", 1)[0], oldest),
        last_requested.get(sport, oldest),
        sport,
    ))


def scan_once():
    global _last_error
    if not enabled():
        return
    key = os.environ["ODDS_API_KEY"]
    # Sports catalog is a zero-credit endpoint; do not start the clock if discovery fails.
    catalog, _ = fetch_json(key, "sports", {"all": "false"})
    sports = supported_sports(entry for entry in catalog
                              if isinstance(entry, dict) and not entry.get("has_outrights"))
    if not sports:
        _last_error = "No active supported competitions"
        return
    with connect() as con:
        state = monitor(con)
        if state["status"] in ("expired", "stopped", "budget_exhausted"):
            return
        # Rotate across competitions using the durable request history.
        from scripts.trial_credit_ledger import initialize
        initialize(con)
        latest = con.execute("SELECT MAX(reserved_at) FROM trial_requests").fetchone()[0]
        if latest is not None and (datetime.now(timezone.utc) - latest).total_seconds() < INTERVAL:
            return
        history = con.execute(
            "SELECT sport_key, MAX(reserved_at) FROM trial_requests GROUP BY sport_key"
        ).fetchall()
        sport = next_competition(sports, history)
        requested_books = bookmakers_for(sport)
        request_credits = len(MARKETS) * ((len(requested_books) + 9) // 10)
        if state["credits_remaining"] < OVERAGE_BUFFER + request_credits:
            return
        if state["status"] == "not_started":
            start(con)
        request_id = reserve(con, sport, estimated_credits=request_credits)
        if request_id is None:
            return
    try:
        scan_time = datetime.now(timezone.utc)
        deadline = scan_time + timedelta(hours=SCAN_CONFIG["event_window_hours"])
        events, usage = fetch_json(key, f"sports/{sport}/odds", {
            "bookmakers": ",".join(requested_books),
            "markets": ",".join(MARKETS),
            "oddsFormat": "decimal",
            "dateFormat": "iso",
            "commenceTimeFrom": scan_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "commenceTimeTo": deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        observed_at = datetime.now(timezone.utc)
        if not isinstance(events, list):
            raise ValueError("Invalid provider event list")
        game_logs = []
        for event in events:
            starts_at = _market_updated_at(event.get("commence_time"))
            if starts_at is None or not observed_at < starts_at <= deadline:
                continue
            books = sorted({book["key"] for book in event.get("bookmakers", [])
                            if book.get("key") in requested_books})
            game_logs.append({
                "scan_id": request_id,
                "event_id": event.get("id"),
                "home": event.get("home_team"),
                "away": event.get("away_team"),
                "starts_at": event.get("commence_time"),
                "approved_bookmaker_odds": bool(books),
                "approved_bookmakers": books,
                "qualified_markets": qualifying_markets(event, observed_at),
            })
        qualified = sum(len(game["qualified_markets"]) for game in game_logs)
        cost = usage.get("request_cost")
        # Unknown cost: keep full reservation. Abnormally high cost: stop further scanning.
        with connect() as con:
            reconcile(con, request_id, cost, qualified, "completed")
            if cost is not None and cost > request_credits:
                from scripts.trial_credit_ledger import stop
                stop(con)
                _last_error = "Unexpected provider request cost; scanner paused"
        for game in game_logs:
            logger.info("TRIAL_GAME %s", json.dumps(game))
        logger.info("TRIAL_SCAN %s", json.dumps({
            "scan_id": request_id, "competition": sport, "status": "completed",
            "games": len(game_logs), "qualified": qualified, "reported_credits": cost,
            "markets_requested": MARKETS,
            "bookmakers_requested": requested_books,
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
