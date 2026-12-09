from datetime import datetime, timedelta, timezone

import pytest

from app.expanded_markets import qualifying_quotes
from app.expanded_scanner import scan_expanded
from app.global_scanner import supported_sports
from app.odds import OddsProviderError


NOW = datetime(2026, 12, 9, 8, tzinfo=timezone.utc)
START = (NOW + timedelta(minutes=20)).isoformat()
EVENT = {
    "id": "test-game", "sport_key": "soccer_epl", "commence_time": START,
    "home_team": "Home", "away_team": "Away",
}
BOOKS = {"sportsbet", "ladbrokes_au"}


def book(key, *markets):
    return {"key": key, "markets": [
        {"key": name, "outcomes": outcomes, "last_update": NOW.isoformat()}
        for name, outcomes in markets
    ]}


def outcome(name, point=None, team=None, price=2.10):
    return {"name": name, "price": price, "point": point, "description": team}


def test_sport_discovery_adds_priority_leagues_and_excludes_outrights():
    keys = [
        "americanfootball_nfl", "americanfootball_ncaaf", "icehockey_nhl",
        "baseball_mlb", "mma_mixed_martial_arts", "basketball_wnba",
        "basketball_euroleague", "basketball_ncaab", "aussierules_aflw",
    ]
    catalog = [{"key": key, "active": True} for key in keys]
    catalog += [
        {"key": "basketball_nba_winner", "has_outrights": True},
        {"key": "icehockey_ahl"}, {"key": "basketball_nba", "active": False},
    ]
    assert supported_sports(catalog) == sorted(keys)


def test_qualifies_exact_lines_and_separates_teams_periods_and_books():
    sportsbet = book(
        "sportsbet", ("btts", [outcome("Yes"), outcome("No", price=1.70)]),
        ("spreads", [outcome("Home", -2.5)]),
        ("team_totals", [outcome("Over", 1.5, "Home")]),
        ("totals_h1", [outcome("Over", 0.5)]),
        ("totals", [outcome("Over", 1)]),
        ("h2h", [outcome("Home"), outcome("Away")]),
    )
    ladbrokes = book(
        "ladbrokes_au", ("btts", [outcome("Yes", price=1.70), outcome("No")]),
        ("alternate_spreads", [outcome("Away", 2.5)]),
        ("alternate_team_totals", [outcome("Under", 1.5, "Away")]),
        ("totals", [outcome("Under", 0.5), outcome("Under", 1)]),
        ("h2h", [outcome("Home"), outcome("Away")]),
    )
    candidates = qualifying_quotes({**EVENT, "bookmakers": [sportsbet, ladbrokes]}, NOW, BOOKS)
    assert {(item["market"], item["line"]) for item in candidates} == {("btts", None), ("spreads", -2.5)}
    assert all(item["status"] == "quote_only" for item in candidates)
    assert not qualifying_quotes({**EVENT, "bookmakers": [sportsbet, ladbrokes]}, NOW, {"sportsbet"})


class UsageLedger:
    def __init__(self):
        self.used = 0

    def execute(self, query, params=()):
        if query.startswith("INSERT"):
            self.used += params[1]
        return self

    def fetchone(self):
        return (self.used,)


def test_sweep_bills_bulk_and_only_fetches_overlapping_additional_markets(caplog):
    caplog.set_level("INFO")
    ledger = UsageLedger()
    calls = []

    def fetch(key, path, params):
        calls.append((path, params))
        if path.endswith("/markets"):
            payload = {"bookmakers": [
                book("sportsbet", ("btts", []), ("team_totals", [])),
                book("ladbrokes_au", ("btts", [])), book("tab", ("team_totals", [])),
            ]}
        elif "/events/" in path:
            payload = {**EVENT, "bookmakers": [
                book("sportsbet", ("btts", [outcome("Yes"), outcome("No", price=1.70)])),
                book("ladbrokes_au", ("btts", [outcome("Yes", price=1.70), outcome("No")])),
            ]}
        else:
            payload = [EVENT]
        return payload, {"requests_remaining": 900_000, "request_cost": 1}

    scan_expanded(ledger, "test", [{"key": "soccer_epl"}], {"requests_remaining": 900_000},
                  ["tab", "tabtouch"], fetch=fetch, clock=lambda: NOW)
    assert ledger.used == 5
    assert calls[0][1]["markets"] == "h2h,spreads,totals"
    assert calls[-1][1]["markets"] == "btts"
    assert "tab" not in calls[0][1]["bookmakers"].split(",")
    assert "EXPANDED_QUOTE" in caplog.text

    with pytest.raises(OddsProviderError, match="quota or reserve"):
        scan_expanded(ledger, "test", [{"key": "soccer_epl"}], {"requests_remaining": 500_002},
                      fetch=fetch, clock=lambda: NOW)
    assert len(calls) == 3
