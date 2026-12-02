"""Verify public scorer column identities, immunity, and correction semantics."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCORER = Path(__file__).resolve().parents[1] / "benchmark/eval_cleanbench.py"


def write_jsonl(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def scorer_module():
    spec = importlib.util.spec_from_file_location("public_scorer", SCORER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_public_scorer_accepts_released_excel_headers(tmp_path):
    base = {"dataset": "pbi_500", "source": "284201113_Sortowanie KPI Ecom.csv"}
    path = tmp_path / "predictions.jsonl"
    # Row 26 is a false positive and row 12 is ambiguous. Both spellings
    # must identify the same cell before deduplication and immunity checks.
    write_jsonl(
        path,
        [
            {**base, "row": row, "column": column, "corrected_value": value}
            for row, value in [(26, "Returns"), (12, "Sales revenue")]
            for column in ["KPI_Name ", "KPI_Name"]
        ],
    )
    result = subprocess.run(
        [sys.executable, str(SCORER), "--predictions", str(path), "--task", "end_to_end"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "TP: 0\nFP: 1\n" in result.stdout


def test_exact_headers_take_precedence_over_trimmed_aliases():
    names = scorer_module().ColumnNames({("pool", "table.csv"): ["Total", "Total ", " "]})
    for raw in ["Total", "Total ", " "]:
        assert names.resolve("pool", "table.csv", raw) == raw
    with pytest.raises(SystemExit, match="Ambiguous column") as error:
        names.resolve("pool", "table.csv", " Total ")
    assert "['Total', 'Total ']" in str(error.value)


def test_skip_immunity_does_not_mask_a_row(tmp_path):
    base = {"dataset": "pbi_500", "source": "x.csv"}
    write_jsonl(
        tmp_path / "benchmark_cell.json", [{**base, "row": 0, "column": "name", "status": "error"}]
    )
    write_jsonl(tmp_path / "ignored.jsonl", [])
    write_jsonl(
        tmp_path / "neutral_cells.jsonl",
        [
            {"kind": "skip", "source": "x.csv", "row": 0, "column": "city"},
            {"kind": "skip", "source": "x.csv", "row": 1, "column": ""},
            {"kind": "exclude_csv", "source": "x.csv"},
        ],
    )
    scorer = scorer_module()
    index = scorer._load_ignore_index(tmp_path / "ignored.jsonl", scorer.ColumnNames({}))
    assert index.contains(("pbi_500", "x.csv", 0, "city"))
    assert not index.contains(("pbi_500", "x.csv", 0, "name"))
    assert not index.contains(("pbi_500", "x.csv", 1, "name"))


def test_detached_benchmark_supports_detection_and_requires_reference_for_repairs(tmp_path):
    base = {"dataset": "pbi_500", "source": "x.csv", "column": "name"}
    write_jsonl(
        tmp_path / "benchmark_cell.json",
        [
            {**base, "row": 0, "status": "error", "corrected_value": "Alex"},
            {**base, "row": 1, "status": "ambiguous", "corrected_value": None},
        ],
    )
    write_jsonl(tmp_path / "ignored.jsonl", [{**base, "row": 2, "scope": "rows"}])
    write_jsonl(
        tmp_path / "predictions.jsonl",
        [
            {**base, "row": 0, "corrected_value": "Wrong"},
            {**base, "row": 1},
            {**base, "row": 2},
        ],
    )
    command = [
        sys.executable, str(SCORER), "--benchmark-dir", str(tmp_path),
        "--predictions", str(tmp_path / "predictions.jsonl"), "--task",
    ]
    detected = subprocess.run(command + ["detection"], check=True, capture_output=True, text=True)
    assert "TP: 1\nFP: 0\nFN: 0\n" in detected.stdout
    rejected = subprocess.run(command + ["end_to_end"], capture_output=True, text=True)
    assert rejected.returncode != 0
    assert "Table 3 end-to-end scoring requires" in rejected.stderr
    assert not rejected.stdout


@pytest.mark.parametrize(
    ("task", "edit", "execution", "expected"),
    [
        ("end_to_end", None, None, (1, 0, 1)),
        ("end_to_end", "wrong", None, (1, 1, 1)),
        ("end_to_end", "New York", None, (2, 0, 0)),
        ("end_to_end", None, "failed", (1, 0, 1)),
        ("end_to_end", None, "unknown", (1, 0, 1)),
        ("detection", None, None, (1, 0, 1)),
    ],
)
def test_ordinary_errors_require_explicit_repairs(tmp_path, task, edit, execution, expected):
    reference_dir = tmp_path / "reproducibility/table3"
    reference_dir.mkdir(parents=True)
    reference = {
        "tables": {"x": {"source_path": "pbi_500/x.csv", "original_rows": [0, 1],
                         "headers": ["city"], "rows": 2, "columns": 1, "clean_cells": 0}},
        "targets": [{"dataset": "x", "row": i, "col": 0, "accepted": [value]}
                    for i, value in enumerate(["New York", "Seattle"])],
        "immune": [],
        "consistency_groups": [],
        "types": {kind: [] for kind in ("typo-spelling", "typo-formatting", "inconsistency")},
    }
    (reference_dir / "reference.json").write_text(json.dumps(reference))
    tmp_path = tmp_path / "benchmark"
    tmp_path.mkdir()
    base = {"dataset": "pbi_500", "source": "x.csv", "column": "city"}
    write_jsonl(
        tmp_path / "benchmark_cell.json",
        [
            {
                **base,
                "row": 0,
                "status": "error",
                "original_value": "NY",
                "corrected_value": ["NY", "New York"],
            },
            {
                **base,
                "row": 1,
                "status": "error",
                "original_value": "Seatle",
                "corrected_value": "Seattle",
            },
        ],
    )
    write_jsonl(tmp_path / "ignored.jsonl", [])
    predictions = [{**base, "row": 1, "corrected_value": "Seattle"}]
    if edit is not None:
        predictions.append({**base, "row": 0, "corrected_value": edit})
    write_jsonl(tmp_path / "predictions.jsonl", predictions)
    command = [
        sys.executable,
        str(SCORER),
        "--benchmark-dir",
        str(tmp_path),
        "--predictions",
        str(tmp_path / "predictions.jsonl"),
        "--task",
        task,
    ]
    if execution:
        (tmp_path / "execution.json").write_text(json.dumps({"x": execution}))
        command.extend(["--execution", str(tmp_path / "execution.json")])
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    for key, count in zip(("TP", "FP", "FN"), expected):
        assert f"{key}: {count}\n" in result.stdout
