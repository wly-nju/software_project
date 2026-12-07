"""Keep out-of-range report filters out of the MySQL parameter binder."""

from datetime import datetime, timezone

import pytest

from ticketing.application.context import ApplicationError
from ticketing.application.reports import parse_time


@pytest.mark.parametrize(
    "value",
    ["0001-01-01T00:00:00+00:01", "9999-12-31T14:00:00-10:00"],
    ids=["below-utc-range", "above-utc-range"],
)
def test_report_time_rejects_utc_overflow_at_input(value):
    with pytest.raises(ApplicationError, match="UTC|范围"):
        parse_time(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-07T08:00:00+08:00", datetime(2026, 12, 7, tzinfo=timezone.utc)),
        ("2026-12-07T08:00:00", datetime(2026, 12, 7, 8, tzinfo=timezone.utc)),
        ("9999-12-31T22:59:00-01:00", datetime(9999, 12, 31, 23, 59, tzinfo=timezone.utc)),
    ],
    ids=["offset", "assume-utc", "representable-upper-edge"],
)
def test_report_time_preserves_requested_instant(value, expected):
    result = parse_time(value)
    assert result == expected


def test_report_time_still_reports_invalid_iso_format():
    with pytest.raises(ApplicationError, match="ISO"):
        parse_time("2026-02-30")
