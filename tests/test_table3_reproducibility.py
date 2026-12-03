"""Check exact corrections, retained populations, and independent command execution."""

import importlib.util
import json
import statistics
import sys
import zipfile
from pathlib import Path

import pytest

from src.reproducibility.table3 import compare, inside, metrics, score_run, summarize, verify


def script(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def reference():
    return {
        "population": {"tables": 1, "targets": 2, "clean_cells": 2},
        "tables": {"t": {"rows": 1, "columns": 5, "clean_cells": 2}},
        "targets": [
            {"dataset": "t", "row": 0, "col": 0, "accepted": [""]},
            {"dataset": "t", "row": 0, "col": 1, "accepted": ["City", "CITY"]},
        ],
        "immune": [["t", 0, 2]],
        "types": {
            "typo-spelling": [["t", 0, 0]],
            "typo-formatting": [["t", 0, 1]],
            "inconsistency": [["t", 0, 1]],
        },
    }


def prediction(col, value):
    return {"dataset": "t", "row": 0, "col": col, "corrected_value": value}


def test_exact_values_empty_strings_and_wrong_replacements(reference):
    counts = score_run(
        [
            prediction(0, ""),
            prediction(1, "city"),
            prediction(2, "immune"),
            prediction(3, "edit"),
            prediction(4, None),
        ],
        reference,
        {"t": "complete"},
    )
    assert (counts["t"]["tp"], counts["t"]["fp"], counts["t"]["fn"]) == (1, 2, 1)
    assert counts["t"]["fp_clean"] == 1
    values, totals = metrics(counts)
    assert values["f1"] == 40
    assert values["fpr"] == 50
    assert totals["targets"] == 2
    assert values["recall_inconsistency"] == 0


def test_failed_empty_table_preserves_false_negatives(reference):
    tables = score_run([], reference, {"t": "failed"})
    assert metrics(tables)[1]["fn"] == 2
    with pytest.raises(ValueError, match="every benchmark table"):
        score_run([], reference, {})


def test_unchanged_original_earns_no_repair_credit(reference):
    reference["targets"][1]["original_value"] = "City"
    counts = score_run([], reference, {"t": "complete"})["t"]
    assert (counts["tp"], counts["fp"], counts["fn"]) == (0, 0, 2)
    assert counts["types"]["inconsistency"] == {"hit": 0, "gt": 1}


def test_group_requires_positive_improvement(reference):
    members = [
        dict(table="t", local_row=0, col=i, accepted=["A", "B"], original_value=value)
        for i, value in enumerate(["A", "B"])
    ]
    reference["targets"] = []
    reference["consistency_groups"] = [
        dict(
            id="group",
            scoring_rule="literal_unification",
            canonical_options=["A", "B"],
            members=members,
        )
    ]
    for edits, expected in [
        ([], (0, 1)),
        ([prediction(0, "B")], (1, 0)),
        ([prediction(0, "B"), prediction(1, "A")], (0, 1)),
    ]:
        counts = score_run(edits, reference, {"t": "complete"})["t"]
        assert (counts["tp"], counts["fn"]) == expected


def test_wrong_edit_overrides_an_accepted_original(reference):
    reference["targets"][1]["original_value"] = "City"
    counts = score_run([prediction(1, "wrong")], reference, {"t": "complete"})["t"]
    assert (counts["tp"], counts["fp"], counts["fn"]) == (0, 1, 2)
    accepted = score_run([prediction(1, "CITY")], reference, {"t": "complete"})["t"]
    assert (accepted["tp"], accepted["fp"], accepted["fn"]) == (1, 0, 1)


@pytest.mark.parametrize("execution", ["failed", "unknown"])
def test_unfinished_table_gets_no_implicit_correct_repairs(reference, execution):
    reference["targets"][1]["original_value"] = "City"
    counts = score_run([], reference, {"t": execution})["t"]
    assert (counts["tp"], counts["fp"], counts["fn"]) == (0, 0, 2)


def test_duplicate_or_outside_coordinates_are_rejected(reference):
    with pytest.raises(ValueError, match="Duplicate"):
        score_run([prediction(0, ""), prediction(0, "")], reference, {"t": "complete"})
    with pytest.raises(ValueError, match="outside"):
        score_run([prediction(5, "")], reference, {"t": "complete"})


@pytest.mark.parametrize(("replacement", "expected_fp"), [("B", 1), ("invalid", 1)])
def test_group_distance_increase_counts_once(replacement, expected_fp):
    from src.reproducibility.consistency_scoring import score_tables

    cells = [("t", i, 0) for i in range(4)]
    group = {
        "original": dict(zip(cells, ["A", "A", "A", "B"])),
        "legal": [dict.fromkeys(cells, {value}) for value in ("A", "B")],
        "d0": 1,
    }
    counts = {"t": {"tp": 0, "fp": 0, "fn": 0, "execution": "complete",
                    "types": {"inconsistency": {"hit": 0, "gt": 0}}}}
    edits = [{"dataset": "t", "row": 0, "col": 0, "corrected_value": replacement}]
    result = score_tables(counts, edits, {}, {"inconsistency": set()}, [group])["t"]
    assert (result["tp"], result["fp"], result["fn"]) == (0, expected_fp, 1)


def test_run_means_and_sample_sd_are_not_pooled():
    from src.reproducibility.table3 import METRICS

    manifest = {
        "methods": [{"method": "m", "category": "c"}],
        "runs": [{"method": "m", "identity": str(i), "point_view": i == 1} for i in (1, 2, 3)],
    }
    observations = {
        str(i): dict.fromkeys(METRICS, value) for i, value in [(1, 10), (2, 40), (3, 100)]
    }
    row = summarize(manifest, observations, "variability")[0]
    assert row["f1"] == 50
    assert row["sd_f1"] == pytest.approx(statistics.stdev([10, 40, 100]))
    assert summarize(manifest, observations, "point")[0]["f1"] == 10


def test_artifact_paths_and_checksums_are_enforced(tmp_path):
    with pytest.raises(ValueError, match="inside"):
        inside(tmp_path, "../outside")
    (tmp_path / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "sha256": {"a.json": "changed"}, "runs": []})
    )
    (tmp_path / "a.json").write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        verify(tmp_path)


def test_dirty_inputs_follow_original_row_and_header_order(tmp_path):
    module = script("run_table3.py")
    archive = tmp_path / "sources.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("pool/input.csv", "other,value\nx,BAD\ny,GOOD\n")
        bundle.writestr(
            "_ROW_MAP.json",
            json.dumps({"sources": [{"source": "input.csv", "exported_to_source": [2, 5]}]}),
        )
    reference = {
        "tables": {
            "t": {
                "rows": 1,
                "columns": 1,
                "headers": ["value"],
                "source": "input.csv",
                "original_rows": [5],
            }
        }
    }
    output = tmp_path / "inputs"
    module.prepare_inputs(reference, archive, output)
    assert (output / "t/dirty.csv").read_text() == "value\nGOOD\n"
    assert {p.name for p in output.rglob("*") if p.is_file()} == {"dirty.csv", "_manifest.json"}


def test_full_runner_executes_a_fresh_command_and_rejects_reusing_trial(tmp_path, reference):
    module = script("run_table3.py")
    program = tmp_path / "cleaner.py"
    program.write_text(
        "import json, pathlib, sys\ninputs, predictions, execution = map(pathlib.Path, sys.argv[1:])\nassert inputs.is_dir()\npredictions.write_text(json.dumps({'dataset':'t','row':0,'col':0,'corrected_value':''})+'\\n')\nexecution.write_text(json.dumps({'t':'complete'}))\n"
    )
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    plan = {
        "schema_version": 1,
        "methods": {
            "m": {
                "command": [
                    sys.executable,
                    str(program),
                    "{inputs}",
                    "{predictions}",
                    "{execution}",
                ]
            }
        },
    }
    manifest = {
        "methods": [{"method": "m", "category": "c"}],
        "runs": [{"identity": "m/run_01", "method": "m", "run": 1, "point_view": True}],
    }
    output = tmp_path / "fresh"
    result = module.run_plan(plan, manifest, reference, output, inputs)
    assert result["summaries"]["point"][0]["f1"] == pytest.approx(200 / 3)
    assert (
        json.loads((output / "methods/m/run_01/run_receipt.json").read_text())["status"]
        == "complete"
    )
    with pytest.raises(ValueError, match="already contains"):
        module.run_plan(plan, manifest, reference, output, inputs)


def test_comparison_reports_changed_values_and_population(tmp_path):
    from src.reproducibility.table3 import METRICS, write_csv

    row = {"method": "m", "repetitions": 1, **dict.fromkeys(METRICS, 50)}
    expected = tmp_path / "expected.csv"
    write_csv(expected, [row])
    assert compare([row], expected) == []
    different = {**row, "f1": 40}
    assert compare([different], expected)[0]["metric"] == "f1"
