#!/usr/bin/env python3
"""Allow the screener refresh on the matching NYSE close slot; always allow manual runs."""
from __future__ import annotations

import os
import sys

from nyse_calendar import (
    intended_session_date,
    is_nyse_early_close,
    is_nyse_holiday,
    is_nyse_trading_day,
)

EARLY_CRON = "15 13 * * 1-5"
REGULAR_CRON = "15 16 * * 1-5"


def decide(event_name, schedule, session_date=None):
    if event_name != "schedule":
        return True, "manual or non-schedule trigger; running refresh"

    session_date = session_date or intended_session_date()
    if session_date.weekday() >= 5:
        return False, "%s is a weekend; skipping" % session_date.isoformat()
    if is_nyse_holiday(session_date):
        return False, "%s is an NYSE holiday; skipping" % session_date.isoformat()
    if not is_nyse_trading_day(session_date):
        return False, "%s is not an NYSE trading day; skipping" % session_date.isoformat()

    if is_nyse_early_close(session_date):
        if schedule == EARLY_CRON:
            return True, "%s is an NYSE early close; running the 1:15 PM ET refresh" % session_date.isoformat()
        return False, "%s is an NYSE early close; skipping the 4:15 PM ET slot" % session_date.isoformat()

    if schedule == REGULAR_CRON:
        return True, "%s is a regular NYSE session; running the 4:15 PM ET refresh" % session_date.isoformat()
    if schedule == EARLY_CRON:
        return False, "%s is a regular NYSE session; skipping the 1:15 PM ET slot" % session_date.isoformat()
    return False, "unrecognized schedule %r; skipping" % schedule


def _write_output(run, reason):
    print(reason)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write("run=%s\n" % ("true" if run else "false"))
            f.write("reason=%s\n" % reason.replace("\n", " "))


def main():
    event_name = os.environ.get("EVENT_NAME") or os.environ.get("GITHUB_EVENT_NAME") or ""
    schedule = os.environ.get("SCHEDULE") or ""
    run, reason = decide(event_name, schedule)
    _write_output(run, reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
