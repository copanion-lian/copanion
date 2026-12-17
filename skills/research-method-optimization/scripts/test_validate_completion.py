"""Check optimization delegates to the shared contract-only validator."""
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
        self.exp = self.root / "problems/D1/experiments/E1"
        self.exp.mkdir(parents=True)
        self.path = self.exp / "experiment_contract.json"
        template = Path(__file__).resolve().parents[2] / "research-evaluation-setup/templates/experiment_contract.json"
        self.data = json.loads(template.read_text())
        self.data.pop("template")
        self.data["results"] = []
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data))

    def test_no_old_registries_required(self):
        self.assertEqual(validate_workspace(self.root), [])

    def test_scoped_caller_ignores_other_contracts(self):
        other = self.exp.parent / "E2"
        other.mkdir()
        (other / "experiment_contract.json").write_text("{}")
        self.assertEqual(validate_workspace(self.root, [self.exp]), [])
        self.assertTrue(validate_workspace(self.root))

    def test_required_contract_field(self):
        del self.data["protocol"]["configuration"]
        self.save()
        self.assertTrue(any("missing field configuration" in e for e in validate_workspace(self.root)))

    def test_history_existence_not_contents(self):
        template = Path(__file__).resolve().parents[2] / "research-evaluation-setup/templates/experiment_contract.json"
        row = json.loads(template.read_text())["results"][0]
        row["history"] = "history.json"
        row["evidence"] = {key: ["Not applicable: test"] for key in row["evidence"]}
        self.data["results"] = [row]
        self.save()
        self.assertTrue(any("path does not exist" in e for e in validate_workspace(self.root)))
        (self.root / "history.json").write_text("not JSON; do not parse")
        self.assertEqual(validate_workspace(self.root), [])

    def test_invalid_scopes(self):
        self.assertTrue(validate_workspace(self.root, []))
        self.assertTrue(validate_workspace(self.root, [self.root.parent]))
        self.assertTrue(validate_workspace(self.root, [self.root / "problems"]))
