#!/usr/bin/env python3
"""NYSE cash-equity holidays, early closes, and last completed session."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
REGULAR_CLOSE_HOUR = 16
EARLY_CLOSE_HOUR = 13


def _nth_weekday(year, month, weekday, n):
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(weekday - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last_weekday(year, month, weekday):
    if month == 12:
        d = dt.date(year + 1, 1, 1) - dt.timedelta(days=1)
    else:
        d = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    d -= dt.timedelta(days=(d.weekday() - weekday) % 7)
    return d


def _easter(year):
    """Anonymous Gregorian algorithm; returns Easter Sunday."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def _observed_sat_fri_sun_mon(d):
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


def nyse_holidays(year):
    """Full-day NYSE holidays for ``year``, including observed dates that fall in-year."""
    holidays = set()

    new_year = dt.date(year, 1, 1)
    # NYSE does not observe New Year's Day on the prior Friday when Jan 1 is Saturday.
    if new_year.weekday() == 6:
        holidays.add(dt.date(year, 1, 2))
    elif new_year.weekday() != 5:
        holidays.add(new_year)

    holidays.add(_nth_weekday(year, 1, 0, 3))  # MLK Day
    holidays.add(_nth_weekday(year, 2, 0, 3))  # Washington's Birthday
    holidays.add(_easter(year) - dt.timedelta(days=2))  # Good Friday
    holidays.add(_last_weekday(year, 5, 0))  # Memorial Day
    holidays.add(_observed_sat_fri_sun_mon(dt.date(year, 6, 19)))  # Juneteenth
    holidays.add(_observed_sat_fri_sun_mon(dt.date(year, 7, 4)))  # Independence Day
    holidays.add(_nth_weekday(year, 9, 0, 1))  # Labor Day
    holidays.add(_nth_weekday(year, 11, 3, 4))  # Thanksgiving
    holidays.add(_observed_sat_fri_sun_mon(dt.date(year, 12, 25)))  # Christmas

    # Observed New Year's Day can land on Dec 31 of the prior year only when Jan 1 is Sunday.
    # Saturday Jan 1 is intentionally not observed.
    return {d for d in holidays if d.year == year}


def nyse_early_closes(year):
    """Weekday 1:00 PM ET early closes that are not full holidays."""
    holidays = nyse_holidays(year)
    early = set()

    july3 = dt.date(year, 7, 3)
    if july3.weekday() < 5 and july3 not in holidays:
        early.add(july3)

    thanksgiving = _nth_weekday(year, 11, 3, 4)
    early.add(thanksgiving + dt.timedelta(days=1))

    christmas_eve = dt.date(year, 12, 24)
    if christmas_eve.weekday() < 5 and christmas_eve not in holidays:
        early.add(christmas_eve)

    return early


def is_nyse_holiday(d):
    return d in nyse_holidays(d.year)


def is_nyse_early_close(d):
    return d in nyse_early_closes(d.year)


def is_nyse_trading_day(d):
    return d.weekday() < 5 and not is_nyse_holiday(d)


def session_close_hour(d):
    if not is_nyse_trading_day(d):
        return None
    return EARLY_CLOSE_HOUR if is_nyse_early_close(d) else REGULAR_CLOSE_HOUR


def previous_trading_day(d):
    d -= dt.timedelta(days=1)
    while not is_nyse_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def last_completed_session(now_utc=None):
    """Date (NY) of the most recent NYSE session whose close has passed."""
    now = (now_utc or dt.datetime.now(dt.timezone.utc)).astimezone(NY)
    d = now.date()
    close_hour = session_close_hour(d)
    if close_hour is None or now.hour < close_hour:
        return previous_trading_day(d)
    return d


def intended_session_date(now=None):
    """Session date a scheduled post-close job is for, even if GitHub delayed it overnight."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(NY)
    d = now.date()
    if now.hour < 12:
        d -= dt.timedelta(days=1)
    return d
