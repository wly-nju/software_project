"""Reproduce Pylint's detection of controlled defects in an isolated Lab 3 snapshot."""

from datetime import datetime, timezone
from decimal import Decimal
from difflib import unified_diff
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


HERE = Path(__file__).resolve().parent
LAB4 = HERE.parents[1]
ROOT = LAB4.parent
BASE = "9c603d7125580432650822647b414016d5ea6665"
REL = "src/ticketing/domain/common.py"
MUTATIONS = (
    (
        "INJ-01", "require_aware",
        "if value.tzinfo is None or value.utcoffset() is None:",
        "if value.tzinfo is None or timestamp.utcoffset() is None:",
        "E0602",
    ),
    (
        "INJ-02", "require_capacity",
        '    """Zero capacity is valid, but booleans and negative capacity are not."""\n',
        '    """Zero capacity is valid, but booleans and negative capacity are not."""\n'
        "    return\n",
        "W0101",
    ),
    (
        "INJ-03", "require_amount",
        "if not isinstance(value, Decimal) or not value.is_finite() or value < 0:",
        "if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:",
        None,
    ),
)


def unpack_baseline(target):
    result = subprocess.check_output(
        ["git", "archive", "--format=zip", BASE, "lab3/code/src", "lab3/code/pyproject.toml"],
        cwd=ROOT,
    )
    with ZipFile(BytesIO(result)) as archive:
        for item in archive.infolist():
            path = PurePosixPath(item.filename)
            if item.is_dir():
                continue
            if path.is_absolute() or ".." in path.parts or path.parts[:2] != ("lab3", "code"):
                raise ValueError(f"Unexpected baseline path: {path}")
            destination = target.joinpath(*path.parts[2:])
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(archive.read(item))


def probe(path):
    namespace = runpy.run_path(str(path))
    arguments = {
        "require_aware": datetime(2026, 12, 7, tzinfo=timezone.utc),
        "require_capacity": -1,
        "require_amount": Decimal("0"),
    }
    observations = {}
    for function, value in arguments.items():
        try:
            namespace[function](value)
        except (ValueError, NameError) as exc:
            observations[function] = type(exc).__name__
        else:
            observations[function] = "accepted"
    return observations


def main():
    scratch = LAB4 / ".work"
    scratch.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="pylint-", dir=scratch.resolve()) as isolated:
        project = Path(isolated)
        unpack_baseline(project)
        source = project / REL
        original = source.read_text(encoding="utf-8")
        baseline = probe(source)
        changed = original
        for _, _, snippet, replacement, _ in MUTATIONS:
            if changed.count(snippet) != 1:
                raise ValueError(f"Cannot locate the unique mutation target: {snippet}")
            changed = changed.replace(snippet, replacement, 1)
        source.write_bytes(changed.encode("utf-8"))
        injected = probe(source)
        assert baseline == {
            "require_aware": "accepted",
            "require_capacity": "DomainError",
            "require_amount": "accepted",
        }
        assert injected == {
            "require_aware": "NameError",
            "require_capacity": "accepted",
            "require_amount": "DomainError",
        }
        command = ["-m", "pylint", "src/ticketing", "--output-format=json2"]
        result = subprocess.run(
            [sys.executable, *command], cwd=project, capture_output=True, check=False,
            encoding="utf-8", env={**os.environ, "PYTHONPATH": str(project / "src"), "PYTHONUTF8": "1"},
        )
        report = json.loads(result.stdout)
        if report["statistics"]["modulesLinted"] == 0:
            raise RuntimeError("Pylint produced no module results")
        for row in report["messages"]:
            row["absolutePath"] = "<INJECTED>/" + row["path"].replace("\\", "/")
        (HERE / "injected_raw.json").write_bytes((json.dumps(report, indent=4) + "\n").encode("utf-8"))
        diff = unified_diff(
            original.splitlines(keepends=True), changed.splitlines(keepends=True),
            fromfile=f"a/{REL}", tofile=f"b/{REL}", n=1,
        )
        (HERE / "injected.diff").write_bytes("".join(diff).encode("utf-8"))
        observations = []
        for ident, function, _, _, expected_code in MUTATIONS:
            hits = [
                {**row, "path": row["path"].replace("\\", "/")}
                for row in report["messages"]
                if row["path"].replace("\\", "/") == REL
                and row["obj"].rsplit(".", 1)[-1] == function
            ]
            observations.append({
                "id": ident, "file": REL, "function": function,
                "baseline_result": baseline[function], "injected_result": injected[function],
                "expected_message_id": expected_code, "reports_at_function": hits,
            })
        evidence = {
            "commit": BASE, "pylint_version": version("pylint"), "python_version": sys.version.split()[0],
            "command": "python " + " ".join(command), "pylint_exit_code": result.returncode,
            "pylint_stderr": result.stderr, "mutated_file_sha256": sha256(source.read_bytes()).hexdigest(),
            "observations": observations,
        }
        (HERE / "injection_evidence.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n",
        )
    print(f"Verified three injected defects; Pylint produced {len(report['messages'])} reports.")


if __name__ == "__main__":
    main()
