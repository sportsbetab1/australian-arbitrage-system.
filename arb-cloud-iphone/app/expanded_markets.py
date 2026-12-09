"""Find comparable, pre-match binary quotes for operator verification."""
from collections import defaultdict
from math import isfinite

from app.global_scanner import MIN_NET_ROI
from app.odds import _market_updated_at

FEATURED = ("h2h", "spreads", "totals")
ADDITIONAL = (
    "alternate_spreads", "alternate_totals", "team_totals", "alternate_team_totals",
    "spreads_h1", "alternate_spreads_h1", "totals_h1", "alternate_totals_h1",
    "team_totals_h1", "alternate_team_totals_h1", "btts",
)
# Alternate and featured prices on the same exact line settle as the same market.
MARKET_TYPES = {key: key.removeprefix("alternate_") for key in FEATURED + ADDITIONAL}


def qualifying_quotes(event, now, approved_books):
    start = _market_updated_at(event.get("commence_time"))
    home, away = event.get("home_team"), event.get("away_team")
    if not home or not away or home == away or start is None or start <= now:
        return []
    soccer = event.get("sport_key", "").startswith("soccer_")
    quotes = defaultdict(lambda: defaultdict(dict))
    for bookmaker in event.get("bookmakers", []):
        book = bookmaker.get("key")
        if book not in approved_books:
            continue
        commission = 6 if book == "betfair_ex_au" else 0
        for market in bookmaker.get("markets", []):
            market_type = MARKET_TYPES.get(market.get("key"))
            updated = _market_updated_at(market.get("last_update"))
            if not market_type or updated is None or not -60 <= (now - updated).total_seconds() <= 180:
                continue
            if market_type in ("h2h", "btts"):
                expected = {home, away} if market_type == "h2h" else {"Yes", "No"}
                names = [item.get("name") for item in market.get("outcomes", [])]
                if (soccer and market_type == "h2h") or len(names) != 2 or set(names) != expected:
                    continue
            for outcome in market.get("outcomes", []):
                selection = outcome.get("name")
                price = outcome.get("price")
                identity = line_identity(market_type, outcome, home, away)
                if identity is None or type(price) not in (int, float) or not isfinite(price) or price <= 1:
                    continue
                books = quotes[identity][selection]
                effective = 1 + (price - 1) * (1 - commission / 100)
                if book not in books or effective > books[book]["effective_odds"]:
                    books[book] = {
                        "bookmaker": book, "selection": selection, "point": outcome.get("point"),
                        "odds": price, "effective_odds": effective, "commission_pct": commission,
                        "quoted_at": updated.isoformat(),
                    }
    candidates = []
    for (market, team, line), sides in quotes.items():
        if len(sides) != 2:
            continue
        left, right = sides.values()
        pairs = (
            (net_roi(a["effective_odds"], b["effective_odds"]), a, b)
            for book_a, a in left.items() for book_b, b in right.items() if book_a != book_b
        )
        roi, first, second = max(pairs, key=lambda pair: pair[0], default=(0, None, None))
        if roi >= MIN_NET_ROI:
            candidates.append({
                "market": market, "team": team, "line": line, "net_roi": roi,
                "status": "quote_only", "legs": [first, second],
            })
    return candidates


def line_identity(market, outcome, home, away):
    if market in ("h2h", "btts"):
        return market, None, None
    selection, point = outcome.get("name"), outcome.get("point")
    if type(point) not in (int, float) or not isfinite(point) or point % 1 != 0.5:
        return None
    if market.startswith("spreads"):
        if selection in (home, away):
            return market, None, point if selection == home else -point
        return None
    if selection not in ("Over", "Under"):
        return None
    team = outcome.get("description") if market.startswith("team_totals") else None
    if market.startswith("team_totals") and team not in (home, away):
        return None
    return market, team, point


def net_roi(first_odds, second_odds):
    total_stake = 500
    first_stake = round(total_stake * second_odds / (first_odds + second_odds), 2)
    payout = min(first_stake * first_odds, (total_stake - first_stake) * second_odds)
    return (payout - total_stake) / total_stake
