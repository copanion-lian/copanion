"""Standalone viewer checks: no training, controller imports or process probes.

Run directly with Python's unittest runner to avoid the project's LLM fixtures.
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("live_view", ROOT / "scripts/demo/live_view.py")
viewer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(viewer)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


class Study:
    def __init__(self, path):
        self.path, self.index = path, 0
        write(path / "study.json", {"goal": "Synthetic viewer test", "objectives": {"quality": "higher", "loss": "lower"}})

    def event(self, kind, **payload):
        self.index += 1
        row = dict(index=self.index, time=f"2026-11-25T00:{self.index // 60:02}:{self.index % 60:02}Z", kind=kind, **payload)
        with (self.path / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")

    def propose(self, cid, parent=None, role="proposed"):
        self.event("proposal", proposal=dict(candidate_id=cid, parent_id=parent, role=role, hypothesis=cid + " hypothesis", intervention="Synthetic intervention"))

    def result(self, cid, quality, dataset="one", scope="search", status="success", run=None):
        rid = run or f"run-{self.index}"
        value = dict(candidate_id=cid, run_id=rid, scope=scope, comparison_key="protocol-a",
                     comparison={"datasets": {"one": {}, "two": {}}, "seeds": [0], "objectives": {"quality": "higher", "loss": "lower"}},
                     method_identity=cid + "-code", revision="commit-" + cid, dataset_id=dataset, seed=0,
                     status=status, action="run", result_path=f"runs/{rid}/result.json",
                     metrics=[{"metric_id": "quality", "reported_value": quality}, {"metric_id": "loss", "reported_value": 100 - quality}],
                     completed_at="2026-11-25T00:00:00Z")
        path = self.path / value["result_path"]
        write(path, value)
        self.event("result", path=value["result_path"], sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        return path


class LiveViewerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="research-viewer-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.study = Study(self.base / "study")
        self.view = viewer.Viewer(self.study.path, self.base / "display")

    def poll(self):
        self.view.poll()
        self.assertIsNone(self.view.error)
        return self.view.payload()["data"]

    def test_partial_cells_retry_and_failure_do_not_create_methods_or_new_scores(self):
        self.study.propose("base", role="baseline")
        self.study.result("base", 20)
        self.assertFalse(any(e["kind"] == "result" for e in self.poll()["events"]))
        self.study.result("base", 30, dataset="two")
        data = self.poll()
        self.assertEqual(len([e for e in data["events"] if e["kind"] == "result"]), 1)
        self.assertEqual(data["meta"]["baselineScore"], 20)
        self.study.result("base", 99)
        self.study.result("base", 0, status="fail")
        data = self.poll()
        self.assertEqual(len(data["nodes"]), 1)
        self.assertEqual(len([e for e in data["events"] if e["kind"] == "result"]), 1)
        self.assertEqual(data["events"][-1]["status"], "attempt_failed")

    def test_parent_frontier_protocol_separation_and_original_baseline(self):
        self.study.propose("base", role="baseline")
        for ds in ("one", "two"):
            self.study.result("base", 20, dataset=ds)
        self.study.propose("child", "base", role="baseline")
        for ds in ("one", "two"):
            self.study.result("child", 30, dataset=ds)
        self.poll()
        data = self.view.payload("search:protocol-a|one/loss")["data"]
        self.assertEqual(data["meta"]["direction"], "lower")
        self.assertEqual(data["meta"]["frontier_ids"], ["child"])
        self.assertEqual(data["meta"]["baselineScore"], 80)
        self.assertEqual(data["nodes"][1]["parent"], "base")
        for ds in ("one", "two"):
            self.study.result("child", 90, dataset=ds, scope="full")
        self.poll()
        self.assertEqual(len(self.view.payload()["views"]), 8)
        full = self.view.payload("full:protocol-a|one/quality")["data"]
        self.assertEqual([e["score"] for e in full["events"] if e["kind"] == "result"], [90])
        self.assertIsNone(full["meta"]["baselineScore"])

    def test_half_written_tail_then_completion(self):
        self.study.propose("base")
        self.poll()
        revision = self.view.revision
        path = self.study.path / "events.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"index":2,"kind":"launch",')
        self.poll()
        self.assertEqual(self.view.revision, revision)
        with path.open("a", encoding="utf-8") as stream:
            stream.write('"plan":{"candidate_id":"base"}}\n')
        self.assertEqual(self.poll()["events"][-1]["status"], "launched")

    def test_tampered_result_retains_last_view_and_recovers(self):
        self.study.propose("base")
        self.study.result("base", 20)
        path = self.study.result("base", 20, dataset="two")
        self.poll()
        original, revision = path.read_bytes(), self.view.revision
        write(path, {"private": "should-not-be-published"})
        self.view.poll()
        self.assertIsNotNone(self.view.error)
        self.assertEqual(self.view.revision, revision)
        self.assertNotIn("should-not-be-published", json.dumps(self.view.payload()))
        path.write_bytes(original)
        self.poll()

    def test_truncated_ledger_retains_history_and_recovers(self):
        self.study.propose("base")
        self.poll()
        path = self.study.path / "events.jsonl"
        original, revision = path.read_bytes(), self.view.revision
        path.write_bytes(b"")
        self.view.poll()
        self.assertIsNotNone(self.view.error)
        self.assertEqual(self.view.revision, revision)
        path.write_bytes(original)
        self.poll()

    def test_unchanged_source_skips_normalization_and_source_is_read_only(self):
        self.study.propose("base")
        before = {p: p.read_bytes() for p in self.study.path.rglob("*") if p.is_file()}
        self.poll()
        with patch.object(viewer, "read_light", side_effect=AssertionError("Unexpected normalization")):
            self.poll()
        with patch.object(viewer, "project_view", side_effect=AssertionError("Unexpected projection")):
            self.view.payload()
        self.assertEqual(before, {p: p.read_bytes() for p in self.study.path.rglob("*") if p.is_file()})
        with self.assertRaises(ValueError):
            viewer.Viewer(self.study.path, self.study.path / "display")

    def test_missing_parent_cycle_empty_and_path_escape(self):
        self.assertEqual(self.poll()["nodes"], [])
        self.study.propose("child", "missing")
        data = self.poll()
        self.assertIsNone(data["nodes"][0]["parent"])
        self.assertIn("missing", data["nodes"][0]["issues"][0])
        self.study.propose("missing", "child")
        self.view.poll()
        self.assertIsNotNone(self.view.error)
        with self.assertRaises(ValueError):
            self.view.reader.json("../outside.json")

    def test_version_observations_survive_full_replacement_and_restart(self):
        source = self.base / "experiment"
        protocol = {"datasets": [{"dataset_id": "d", "evaluation": ["loss"]}],
                    "configuration": {"iteration": {"split": "dev"}, "full": {"split": "test"}},
                    "registration": {"methods": [{"method_id": "M", "role": "baseline"}], "metrics": [{"metric_id": "loss", "direction": "lower"}]}}
        write(source / "experiment_contract.json", {"protocol": protocol, "experiment_name": "Test"})
        path = source / "methods/M/method_versions.json"
        version = {"version_id": "v1", "parent_version_id": None, "result": {"evaluation_type": "iteration", "git_commit": "abc", "performance": [{"dataset_id": "d", "metric_id": "loss", "value": [2, 4]}]}}
        write(path, {"method_id": "M", "versions": [version]})
        v = viewer.Viewer(source, self.base / "version-display")
        v.poll()
        self.assertIsNone(v.error)
        first = deepcopy_json(v.snapshot)
        v.poll()
        self.assertEqual(v.snapshot, first)
        version["result"]["evaluation_type"] = "full"
        write(path, {"method_id": "M", "versions": [version]})
        v.poll()
        resumed = viewer.Viewer(source, self.base / "version-display")
        resumed.poll()
        self.assertEqual(len(resumed.snapshot["nodes"]), 1)
        self.assertEqual(len([e for e in resumed.snapshot["events"] if e["kind"] == "result"]), 2)
        self.assertTrue(all(e["timeBasis"] == "observed" for e in resumed.snapshot["events"]))

    def test_http_allowlist_etag_and_existing_archive(self):
        archive = ROOT / "examples/recommendation/artifacts/replay/replay-data.json"
        v = viewer.Viewer(archive, self.base / "archive-display")
        server = viewer.serve(v, 0, 3)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with urlopen(base + "/api/snapshot") as response:
                payload, tag = json.load(response), response.headers["ETag"]
            self.assertEqual(len(payload["views"]), 4)
            self.assertEqual(len(payload["data"]["nodes"]), 268)
            with self.assertRaises(HTTPError) as caught:
                urlopen(Request(base + "/api/snapshot", headers={"If-None-Match": tag}))
            self.assertEqual(caught.exception.code, 304)
            for path in ("/.env", "/study.json", "/../study.json", "/api/stop"):
                with self.assertRaises(HTTPError) as denied:
                    urlopen(base + path)
                self.assertEqual(denied.exception.code, 404)
        finally:
            server.shutdown()
            thread.join(timeout=3)
            server.server_close()


def deepcopy_json(value):
    return json.loads(json.dumps(value))


if __name__ == "__main__":
    unittest.main()
