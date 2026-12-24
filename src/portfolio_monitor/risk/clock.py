from __future__ import annotations

import calendar
import json
import sqlite3
import tomllib
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HORIZONS = {"monthly": 60, "weekly": 104}
ZONES = {"US": ZoneInfo("America/New_York"), "XKRX": ZoneInfo("Asia/Seoul")}
MARKETS = {"US": "US", "KR": "XKRX"}
SESSIONS = Path(__file__).with_name("sessions.toml")
DAY = timedelta(days=1)
LONGEST_BREAK = 14


class UnknownSession(Exception):
    pass


def period_end(day: date, horizon: str) -> date:
    if horizon == "weekly":
        return day - timedelta(days=day.weekday()) + timedelta(days=4)
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def period_start(end: date, horizon: str) -> date:
    return end - timedelta(days=4) if horizon == "weekly" else end.replace(day=1)


def last_completed(today: date, horizon: str) -> date:
    end = period_end(today, horizon)
    if end < today:
        return end
    return end - timedelta(days=7) if horizon == "weekly" else today.replace(day=1) - DAY


class ExchangeCalendar:
    def __init__(self, path: Path = SESSIONS):
        self.listed = {m: v for m, v in tomllib.loads(path.read_text(encoding="utf-8")).items() if m in ZONES}
        self.closed = {m: frozenset(v["closed"]) for m, v in self.listed.items()}
        self.recorded: dict[str, dict[date, bool]] = {m: {} for m in ZONES}
        self.read, self.texts = 0, {}

    def refresh(self, conn: sqlite3.Connection) -> None:
        for row in conn.execute("SELECT version_id, market, sessions FROM calendar_versions WHERE version_id > ? "
                                "ORDER BY version_id", (self.read,)):
            self.read = row["version_id"]
            market = MARKETS.get(row["market"])
            if market is None or self.texts.get(market) == row["sessions"]:
                continue
            self.texts[market] = row["sessions"]
            days = {datetime.fromisoformat(start).astimezone(ZONES[market]).date()
                    for start, _ in json.loads(row["sessions"])}
            day = min(days, default=None)
            while day is not None and day <= max(days):
                self.recorded[market][day] = day in days
                day += DAY

    def is_session(self, market: str, day: date) -> bool:
        if day in self.recorded[market]:
            return self.recorded[market][day]
        if day.weekday() >= 5:
            return False
        listed = self.listed[market]
        if not listed["first"] <= day <= listed["through"]:
            raise UnknownSession(f"{market} {day}")
        return day not in self.closed[market]

    def last_session(self, market: str, day: date, first: date) -> date | None:
        while day >= first:
            if self.is_session(market, day):
                return day
            day -= DAY
        return None

    def clock(self, horizon: str, end: date, count: int | None = None) -> list[tuple[date, date]]:
        points = []
        while len(points) <= (count or HORIZONS[horizon]):
            start = period_start(end, horizon)
            cutoff = self.last_session("XKRX", end, start)
            if cutoff is not None:
                us = self.last_session("US", cutoff - DAY, cutoff - LONGEST_BREAK * DAY)
                if us is None:
                    raise UnknownSession(f"US before {cutoff}")
                points.append((cutoff, us))
            end = last_completed(end, horizon)
        return points[::-1]

    def conflicts(self, market: str, traded: list[date], first: date, last: date) -> list[date]:
        found, day = set(traded), first
        out = []
        while day <= last:
            if self.is_session(market, day) != (day in found):
                out.append(day)
            day += DAY
        return out
