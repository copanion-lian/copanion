"""Contract-only field/path validation: no scientific or version registry checks."""
import json
import tempfile
import unittest
from pathlib import Path
from validate_completion import validate_workspace


class ContractValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "problems/D1/experiments/E1/experiment_contract.json"
        self.path.parent.mkdir(parents=True)
        template = Path(__file__).resolve().parents[1] / "templates/experiment_contract.json"
        self.data = json.loads(template.read_text())
        self.data.pop("template")
        history = self.root / "history.json"
        history.write_text("Not JSON: contents must not be inspected")
        row = self.data["results"][0]
        row["history"] = "history.json"
        for key in row["evidence"]:
            row["evidence"][key] = ["Not applicable: fixture"]

    def check(self):
        self.path.write_text(json.dumps(self.data))
        return validate_workspace(self.root)

    def test_contract_only_and_no_scalar_semantic_checks(self):
        self.data["results"][0]["evaluation_type"] = "iteration"
        self.data["results"][0]["selected_version_id"] = "unknown"
        self.assertEqual(self.check(), [])

    def test_missing_nested_field(self):
        del self.data["results"][0]["evidence"]["training_code"]
        self.assertTrue(any("missing field training_code" in x for x in self.check()))

    def test_absent_results_and_null_iteration(self):
        self.data["results"] = []
        self.data["protocol"]["configuration"]["iteration"] = None
        self.assertEqual(self.check(), [])

    def test_missing_path(self):
        self.data["results"][0]["evidence"]["inference_outputs"] = ["runs/missing.npy"]
        self.assertTrue(any("path does not exist" in x for x in self.check()))

    def test_existing_paths_and_external_notes(self):
        self.data["results"][0]["evidence"]["training_code"] = [str(self.root / "history.json"), "https://example.org/code", "缺失：未保留"]
        self.assertEqual(self.check(), [])

    def test_symlink_escape(self):
        with tempfile.TemporaryDirectory() as external:
            (self.root / "escape").symlink_to(external, target_is_directory=True)
            self.data["results"][0]["history"] = "escape"
            self.assertTrue(any("outside workspace" in x for x in self.check()))

    def test_configuration_markdown_path(self):
        self.data["protocol"]["configuration"]["full"]["execution"] = "Use `code/missing.yaml`."
        self.assertTrue(any("path does not exist" in x for x in self.check()))

    def test_reference_definition(self):
        metric = self.data["protocol"]["registration"]["metrics"][0]
        metric["source_ref"] = {"experiment_id": "E0", "element_id": "METRIC1"}
        del metric["definition"]
        del metric["direction"]
        self.assertEqual(self.check(), [])
        del metric["source_ref"]["element_id"]
        self.assertTrue(any("missing field element_id" in x for x in self.check()))

    def test_filters_and_location_fallback(self):
        self.path.write_text(json.dumps(self.data))
        old = self.path.parent / "design/experiment_contract.json"
        old.parent.mkdir()
        self.path.rename(old)
        self.assertEqual(validate_workspace(self.root, "D1", "E1"), [])
        self.assertTrue(validate_workspace(self.root, "D1", "E2"))

    def test_malformed_contract(self):
        self.path.write_text("{")
        self.assertTrue(any("cannot read contract JSON" in x for x in validate_workspace(self.root)))
