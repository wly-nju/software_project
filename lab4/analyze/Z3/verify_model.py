"""Check a bounded refund schedule and the modeled portions of three Python validators."""

import ast
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
import sys

from z3 import And, Bool, BoolVal, Distinct, If, Implies, Int, Not, Solver, get_version_string, sat, unsat


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
PYLINT = HERE.parent / "Pylint"


def check(query_id, assumptions, violation, variables):
    solver = Solver()
    solver.add(*assumptions)
    if solver.check() != sat:
        raise ValueError(f"Unsatisfiable assumptions in {query_id}")
    solver.add(violation)
    status = solver.check()
    row = {"id": query_id, "result": str(status)}
    if status == sat:
        witness = solver.model()
        row["counterexample"] = {
            name: str(witness.eval(expr, model_completion=True)) for name, expr in variables.items()
        }
    elif status != unsat:
        raise RuntimeError(f"{query_id}: {solver.reason_unknown()}")
    return row


def refund_checks():
    """Model one pending, partial, successful ordinary refund for a pre-end cancellation."""
    receipt, snapshot, lock = (Int(name) for name in ("receipt_step", "snapshot_step", "lock_step"))
    paid, ordinary = Int("paid_cents"), Int("ordinary_cents")
    common = [
        Distinct(receipt, snapshot, lock),
        *(And(step >= 0, step <= 2) for step in (receipt, snapshot, lock)),
        snapshot < lock,
        paid == 1000,
        ordinary == 700,
    ]
    recorded = receipt < lock
    queries = []
    for query_id, visible_before, extra in (
        ("REFUND-BASE", snapshot, []),
        ("REFUND-RECEIPT-FIRST", snapshot, [receipt < snapshot]),
        ("REFUND-BATCH-FIRST", snapshot, [lock < receipt]),
        ("REFUND-CURRENT-READ", lock, []),
    ):
        applied = And(recorded, receipt < visible_before)
        superseded = Not(applied)
        remaining = paid - If(applied, ordinary, 0)
        consistent = Implies(recorded, And(Not(superseded), applied, remaining == paid - ordinary))
        queries.append(check(query_id, [*common, *extra], Not(consistent), {
            "receipt_step": receipt, "snapshot_step": snapshot, "lock_step": lock,
            "ordinary_receipt_recorded": recorded, "ordinary_receipt_applied": applied,
            "ordinary_case_superseded": superseded, "batch_refund_cents": remaining,
            "batch_expected_cents": paid - ordinary,
        }))
    return queries


def guard_condition(statement):
    if not isinstance(statement, ast.If) or statement.orelse or len(statement.body) != 1:
        raise ValueError("Unexpected validator structure")
    error = statement.body[0]
    if not isinstance(error, ast.Raise) or not isinstance(error.exc, ast.Call):
        raise ValueError("Expected a validator to raise DomainError")
    if ast.unparse(error.exc.func) != "DomainError":
        raise ValueError("Unexpected validator error type")
    return ast.unparse(statement.test)


def validator_checks(source, source_kind):
    """Translate only the supported source guards, rejecting unmodeled code changes."""
    bodies = {
        node.name: node.body[1:]
        for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)
    }
    [date_guard] = bodies["require_aware"]
    receiver = {
        "value.tzinfo is None or value.utcoffset() is None": "value",
        "value.tzinfo is None or timestamp.utcoffset() is None": "timestamp",
    }[guard_condition(date_guard)]

    capacity_body = bodies["require_capacity"]
    early_return = len(capacity_body) == 2 and isinstance(capacity_body[0], ast.Return)
    [capacity_guard] = capacity_body[int(early_return):]
    if guard_condition(capacity_guard) != "not isinstance(value, int) or isinstance(value, bool) or value < 0":
        raise ValueError("Unexpected capacity guard")
    if early_return and capacity_body[0].value is not None:
        raise ValueError("Expected a bare return")

    sign_guard, storage_guard = bodies["require_amount"]
    rejects_zero = {
        "not isinstance(value, Decimal) or not value.is_finite() or value < 0": False,
        "not isinstance(value, Decimal) or not value.is_finite() or value <= 0": True,
    }[guard_condition(sign_guard)]
    if guard_condition(storage_guard) != (
        "value >= Decimal('1000000000000') or value != value.quantize(Decimal('0.000001'))"
    ):
        raise ValueError("Unexpected amount storage guard")

    tzinfo, offset = Bool("has_tzinfo"), Bool("has_valid_offset")
    undefined_name = And(tzinfo, BoolVal(receiver == "timestamp"))
    accepts_date = And(tzinfo, offset, Not(undefined_name))
    capacity = Int("capacity")  # Input restricted to plain integers.
    accepts_capacity = If(BoolVal(early_return), BoolVal(True), capacity >= 0)
    cents = Int("amount_cents")  # Decimal inputs in integral cents and default precision.
    accepts_amount = And(cents > 0 if rejects_zero else cents >= 0, cents < 100_000_000_000_000)
    return [
        check(f"{source_kind}-DATE", [tzinfo, offset], Not(accepts_date), {
            "has_tzinfo": tzinfo, "has_valid_offset": offset, "undefined_name": undefined_name,
        }),
        check(f"{source_kind}-CAPACITY", [capacity < 0], accepts_capacity, {"capacity": capacity}),
        check(f"{source_kind}-AMOUNT", [cents == 0], Not(accepts_amount), {"amount_cents": cents}),
    ]


def validation_sources():
    fixture = runpy.run_path(str(PYLINT / "run_injections.py"))
    ref = f"{fixture['BASE']}:lab3/code/{fixture['REL']}"
    original = subprocess.check_output(["git", "show", ref], cwd=REPO, encoding="utf-8")
    mutated = original
    for _, _, snippet, replacement, _ in fixture["MUTATIONS"]:
        if mutated.count(snippet) != 1:
            raise ValueError("Could not match a unique mutation target")
        mutated = mutated.replace(snippet, replacement, 1)
    digest = sha256(mutated.encode("utf-8")).hexdigest()
    expected = json.loads((PYLINT / "injection_evidence.json").read_text(encoding="utf-8"))
    if digest != expected["mutated_file_sha256"]:
        raise ValueError("The variant differs from the Pylint and LLM fixture")
    return fixture["BASE"], original, mutated, digest


def main():
    baseline, original, mutated, digest = validation_sources()
    results = {
        "baseline_commit": baseline,
        "z3": get_version_string(),
        "python": sys.version.split()[0],
        "injected_file_sha256": digest,
        "queries": refund_checks() + validator_checks(original, "BASE") + validator_checks(mutated, "INJECTED"),
    }
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
