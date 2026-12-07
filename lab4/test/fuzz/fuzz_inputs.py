"""Generate structured inputs for amount validation and report timestamp binding."""

import argparse
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from importlib.metadata import version
import json
from pathlib import Path
from random import Random
import sys
from traceback import extract_tb

from hypothesis import find, given, seed, settings, strategies as st
from sqlalchemy.dialects import mysql

from ticketing.application.context import ApplicationError
from ticketing.application.reports import parse_time
from ticketing.domain.common import DomainError, require_amount
from ticketing.infrastructure.tables import TICKETS


BASELINE = "9c603d7125580432650822647b414016d5ea6665"
AMOUNT_SEED = 20261207
TIME_SEED = 20261208
SHRINK_SEED = 20261209
EXAMPLES = 2500
CAMPAIGN_SETTINGS = settings(max_examples=EXAMPLES, deadline=None, database=None)
REPORT_TIME_BINDER = TICKETS.c.created_at.type.bind_processor(mysql.dialect())
EXPECTED_INPUT_ERRORS = (ApplicationError, DomainError)

AMOUNTS = st.one_of(
    st.builds(
        lambda coefficient, exponent: Decimal(f"{coefficient}e{exponent}"),
        st.integers(-(10**24), 10**24),
        st.integers(-24, 6),
    ),
    st.decimals(min_value=Decimal("0"), max_value=Decimal("999999999999.999999"), places=6),
    st.sampled_from(tuple(map(Decimal, (
        "-0", "0", "-0.01", "0.000001", "0.0000001", "999999999999.999999", "1000000000000",
        "NaN", "sNaN", "Infinity", "-Infinity",
    )))),
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(),
    st.text(max_size=32),
)


def iso_text(day, hour, minute, offset_minutes):
    zone = timezone(timedelta(minutes=offset_minutes)) if offset_minutes is not None else None
    return datetime.combine(day, time(hour, minute, tzinfo=zone)).isoformat()


def timestamps(days):
    return st.builds(
        iso_text, days, st.integers(0, 23), st.integers(0, 59),
        st.one_of(st.none(), st.integers(-14 * 60, 14 * 60)),
    )


TIME_TEXTS = st.one_of(
    timestamps(st.dates()),
    timestamps(st.sampled_from((date.min, date.max))),
    st.dates().map(date.isoformat),
    st.sampled_from(("", "2026-02-30", "2026-12-07T25:00:00", "2026-12-07T07:00:00Z")),
    st.text(max_size=48),
)


def amount_fits_storage(value):
    """Independent integer-ratio oracle for nonnegative DECIMAL(18,6) values."""
    if not isinstance(value, Decimal) or not value.is_finite():
        return False
    numerator, denominator = value.as_integer_ratio()
    return 0 <= numerator < (10**12) * denominator and (numerator * 10**6) % denominator == 0


def check_amounts():
    counts = Counter()

    @seed(AMOUNT_SEED)
    @CAMPAIGN_SETTINGS
    @given(AMOUNTS)
    def run(amount):
        try:
            require_amount(amount)
        except DomainError:
            actual = False
        else:
            actual = True
        assert actual == amount_fits_storage(amount), repr(amount)
        counts["accepted" if actual else "business_rejected"] += 1

    run()
    return dict(counts)


def bind_time(value):
    """Run the report parser and the same MySQL parameter converter used for created_at."""
    original = parse_time(value)
    bound = REPORT_TIME_BINDER(original)
    expected = original.replace(tzinfo=None) - original.utcoffset()
    assert bound == expected and bound.tzinfo is None
    return bound


def time_outcome(value):
    try:
        bind_time(value)
    except EXPECTED_INPUT_ERRORS:
        return "business_rejected"
    except OverflowError:
        suffix = {date.min.year: "lower", date.max.year: "upper"}[parse_time(value).year]
        return f"overflow_{suffix}"
    return "accepted"


def check_times():
    counts, first_inputs = Counter(), {}

    @seed(TIME_SEED)
    @CAMPAIGN_SETTINGS
    @given(TIME_TEXTS)
    def run(value):
        outcome = time_outcome(value)
        counts[outcome] += 1
        if outcome.startswith("overflow_"):
            first_inputs.setdefault(outcome, value)

    run()
    crashes = []
    for outcome, first in sorted(first_inputs.items()):
        day = date.min if outcome == "overflow_lower" else date.max
        minimized = find(
            timestamps(st.just(day)), lambda value: time_outcome(value) == outcome,
            settings=CAMPAIGN_SETTINGS, random=Random(SHRINK_SEED),
        )
        crashes.append({"kind": outcome, "first_input": first, "minimized_input": minimized})
    return dict(counts), crashes


def replay_case(value):
    try:
        return {"outcome": "accepted", "utc": bind_time(value).isoformat()}
    except EXPECTED_INPUT_ERRORS as exc:
        return {"outcome": "business_rejected", "exception": type(exc).__name__, "message": str(exc)}
    except OverflowError as exc:
        site = extract_tb(exc.__traceback__)[-1]
        return {
            "outcome": "unexpected_exception", "exception": type(exc).__name__, "message": str(exc),
            "file": Path(site.filename).name, "line": site.lineno, "function": site.name,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, help="rerun the saved original and minimized inputs")
    args = parser.parse_args()
    if args.replay:
        source = json.loads(args.replay.read_text(encoding="utf-8"))
        results = []
        for crash in source["crashes"]:
            for input_name in ("first_input", "minimized_input"):
                value = crash[input_name]
                results.append({"kind": crash["kind"], "sample": input_name, "input": value, **replay_case(value)})
        output = {"replayed_inputs": results}
    else:
        money_counts = check_amounts()
        time_counts, crashes = check_times()
        output = {
            "baseline_commit": BASELINE,
            "python": sys.version.split()[0],
            "hypothesis": version("hypothesis"),
            "examples_per_target": EXAMPLES,
            "seeds": {"amount": AMOUNT_SEED, "timestamp": TIME_SEED, "shrink": SHRINK_SEED},
            "amount_outcomes": money_counts,
            "timestamp_outcomes": time_counts,
            "crashes": crashes,
        }
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
