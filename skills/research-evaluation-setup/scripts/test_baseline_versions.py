"""Regression checks for baseline version provenance and selected results."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from baseline_versions import validate_baseline_versions


class BaselineVersionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.experiment = self.root / "problems/D1/experiments/E1"
        self.home = self.experiment / "baselines/M2"
        self.version_path = self.home / "versions/M2-V1"
        self.version_path.mkdir(parents=True)
        (self.version_path / "method.md").write_text("# Baseline reproduction\n")
        self.output = "problems/D1/runs/E1/baselines/M2/M2-V1/full/R001"
        self.evidence = self.output + "/D1/repeat_1"
        (self.root / self.evidence).mkdir(parents=True)
        self.commit = "a" * 40
        self.run = {
            "run_id": "R001", "evaluation_git_commit": "b" * 40,
            "evaluation_type": "full", "evaluation_time": "2026-10-25T12:00:00Z",
            "evaluation_result": {"D1": {"ACC": [0.8], "evidence": [self.evidence]}},
        }
        summary = copy.deepcopy(self.run)
        summary.pop("evaluation_git_commit")
        summary["evaluation_result"]["D1"].pop("evidence")
        self.index = {
            "method_id": "M2", "method_name": "Reference",
            "current_version_id": "M2-V1", "selected_version_id": "M2-V1",
            "versions": [{
                "version_id": "M2-V1", "parent_version_id": None,
                "version_description": "Initial reproduction",
                "version_git_commit": self.commit,
                "version_path": str(self.version_path.relative_to(self.root)),
                "version_evaluation": summary,
            }],
        }
        self.result = {
            "method_id": "M2", "version_id": "M2-V1", "parent_version_id": None,
            "version_git_commit": self.commit, "selected_run": "R001", "runs": [self.run],
        }
        self.methods = [{
            "method_id": "M2", "method_name": "Reference", "role": "baseline",
            "status": "completed", "description": "Reference", "references": "P1",
            "document_path": str((self.version_path / "method.md").relative_to(self.root)),
            "implementation_path": ["problems/D1/code"],
        }]
        self.selected = [{
            "method_id": "M2", "role": "baseline",
            "selected_results": {"D1": {"ACC": [0.8]}},
            "run_info": {"method_git_commit": self.commit,
                         "evaluation_git_commit": "b" * 40,
                         "evaluation_type": "full", "selected_run": self.output},
        }]

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def check(self):
        self.write(self.home / "M2.json", self.index)
        self.write(self.version_path / "results.json", self.result)
        return validate_baseline_versions(self.root, self.experiment, self.methods, self.selected)

    def test_valid_selected_reproduction(self):
        self.assertEqual(self.check(), [])

    def test_pending_and_failed_history_without_results(self):
        self.index["selected_version_id"] = None
        self.index["versions"][0].update(version_git_commit=None, version_evaluation=None)
        self.result.update(version_git_commit=None, selected_run=None, runs=[])
        self.methods[0]["status"] = "pending"
        self.selected[0].update(selected_results=None, run_info=None)
        self.assertEqual(self.check(), [])

    def test_new_repair_can_preserve_prior_selected_full_version(self):
        directory = self.home / "versions/M2-V2"
        directory.mkdir()
        (directory / "method.md").write_text("# Repair in progress\n")
        version = {
            "version_id": "M2-V2", "parent_version_id": "M2-V1",
            "version_description": "Repair loader", "version_git_commit": None,
            "version_path": str(directory.relative_to(self.root)),
            "version_evaluation": None,
        }
        self.index["versions"].append(version)
        self.index["current_version_id"] = "M2-V2"
        self.methods[0].update(status="active", document_path=str(
            (directory / "method.md").relative_to(self.root)))
        self.write(directory / "results.json", {
            "method_id": "M2", "version_id": "M2-V2", "parent_version_id": "M2-V1",
            "version_git_commit": None, "selected_run": None, "runs": [],
        })
        self.assertEqual(self.check(), [])

    def test_parent_cycle_rejected(self):
        self.index["versions"][0]["parent_version_id"] = "M2-V1"
        self.result["parent_version_id"] = "M2-V1"
        self.assertTrue(any("ancestry cycle" in e for e in self.check()))

    def test_stale_summary_rejected(self):
        self.index["versions"][0]["version_evaluation"]["evaluation_result"]["D1"]["ACC"] = [0.9]
        self.assertTrue(any("summary must match" in e for e in self.check()))

    def test_commit_mismatch_rejected(self):
        self.result["version_git_commit"] = "c" * 40
        self.assertTrue(any("version_git_commit disagrees" in e for e in self.check()))

    def test_iteration_cannot_be_final_selection(self):
        self.run["evaluation_type"] = "iteration"
        self.index["versions"][0]["version_evaluation"]["evaluation_type"] = "iteration"
        self.assertTrue(any("requires a selected full run" in e for e in self.check()))

    def test_experiment_cannot_select_different_evidence_or_commit(self):
        self.selected[0]["run_info"]["method_git_commit"] = "c" * 40
        self.selected[0]["run_info"]["selected_run"] = "problems/D1/experiments"
        errors = self.check()
        self.assertTrue(any("commits/type" in e for e in errors))
        self.assertTrue(any("contain the selected run" in e for e in errors))

    def test_missing_version_registry_rejected(self):
        self.assertTrue(any("cannot read registry" in e for e in validate_baseline_versions(
            self.root, self.experiment, self.methods, self.selected)))

    def test_evidence_alignment_rejected(self):
        self.run["evaluation_result"]["D1"]["ACC"].append(0.9)
        self.assertTrue(any("aligned with evidence" in e for e in self.check()))
