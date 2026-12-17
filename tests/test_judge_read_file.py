"""The reviewer uses the ordinary reader, including pagination and documents."""
import asyncio
import json
import re

import pytest

from copanion.core.completion.reflection import ReflectionInput, SelfReflection
from copanion.tools.file.tools import ReadFileTool


def service(client=None):
    return SelfReflection(llm_client_provider=lambda: client, temperature_provider=lambda: 0)


def read(svc, workspace, **args):
    return asyncio.run(svc._run_judge_tool(
        {"id": "read", "name": "read_file", "input": args}, 0, str(workspace),
    ))["content"]


def test_schema_is_ordinary_read_file(tmp_path):
    inp = ReflectionInput(task="Review", final_response="Ready", scope="skill",
                          workspace=str(tmp_path), skill_criteria="Inspect the evidence")
    assert service()._build_tools(inp) == [ReadFileTool(base_path=str(tmp_path)).to_dict()]


def test_large_file_can_be_read_to_end_through_judge_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("COPANION_LOG_DIR", str(tmp_path / "logs"))
    # The old reader permanently hid this tail beyond 50,000 bytes.
    (tmp_path / "papers.json").write_text("a" * 55000 + "TAIL_EVIDENCE")

    class Client:
        calls = 0

        async def call(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return {"tool_calls": [{"id": "first", "name": "read_file",
                                        "input": {"path": "papers.json"}}]}
            text = kwargs["messages"][-1]["content"]
            if "TAIL_EVIDENCE" not in text:
                match = re.search(r"offset=(\d+)", text)
                assert match, "Every partial page must provide a continuation offset"
                return {"tool_calls": [{"id": f"next-{self.calls}", "name": "read_file",
                                        "input": {"path": "papers.json", "offset": int(match[1])}}]}
            assert "TAIL_EVIDENCE" in kwargs["messages"][-1]["content"]
            return {"content": json.dumps({"status": "success", "review_text": "1. Verified tail evidence."})}

    svc = service(Client())
    inp = ReflectionInput(task="Review", final_response="Ready", scope="skill",
                          workspace=str(tmp_path), skill_criteria="Verify tail evidence")
    assert asyncio.run(svc.judge(inp)).is_complete
    logs = list((tmp_path / "logs").rglob("*.jsonl"))
    assert len(logs) == 1
    records = [json.loads(line) for line in logs[0].read_text().splitlines()]
    results = [r["result"]["content"] for r in records if r["event"] == "tool_result"]
    assert "TAIL_EVIDENCE" in results[-1]


def test_read_absolute_skill_reference_and_relative_evidence(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "evidence.md").write_text("local evidence")
    template = tmp_path / "skill" / "templates" / "record.json"
    template.parent.mkdir(parents=True)
    template.write_text('{"required": "id"}')
    svc = service()
    assert read(svc, workspace, path="evidence.md") == "local evidence"
    assert read(svc, workspace, path=str(template)) == template.read_text()


def test_pdf_page_parameters_reach_normal_reader(tmp_path, monkeypatch):
    (tmp_path / "paper.pdf").write_bytes(b"placeholder")
    calls = []

    def fake_pdf(self, path, **kwargs):
        calls.append((path, kwargs))
        return "Text extracted from page 2"

    monkeypatch.setattr(ReadFileTool, "_read_pdf", fake_pdf)
    output = read(service(), tmp_path, path="paper.pdf", start_page=2, end_page=2)
    assert "Text extracted from page 2" in output
    assert calls == [(str(tmp_path / "paper.pdf"), {"start_page": 2, "end_page": 2})]


def test_reader_errors_remain_tool_feedback(tmp_path):
    svc = service()
    assert read(svc, tmp_path, path="missing.md").startswith("Error:")
    (tmp_path / "evidence.md").write_text("test")
    assert read(svc, tmp_path, path="evidence.md", offset=-1).startswith("Error:")
    result = asyncio.run(svc._run_judge_tool(
        {"id": "bad", "name": "execute_command", "input": {"command": "pwd"}},
        0, str(tmp_path),
    ))
    assert "not available" in result["content"]


@pytest.mark.parametrize("evidence, expected", [("matched", True), ("mismatch", False)])
def test_review_can_follow_registration_chain_to_raw_evidence(tmp_path, monkeypatch, evidence, expected):
    monkeypatch.setenv("COPANION_LOG_DIR", str(tmp_path / "logs"))
    # A stage review follows experiment -> design -> method -> version -> run
    # records before inspecting the decisive raw measurement.
    for i in range(8):
        (tmp_path / f"record-{i}.txt").write_text(
            f"Read record-{i + 1}.txt" if i < 7 else evidence
        )

    class Client:
        next_record = 0

        async def call(self, **kwargs):
            if self.next_record < 8 and kwargs.get("tools"):
                i = self.next_record
                self.next_record += 1
                return {"tool_calls": [{"id": f"read-{i}", "name": "read_file",
                                        "input": {"path": f"record-{i}.txt"}}]}
            inspected = [m.get("content", "") for m in kwargs["messages"] if m.get("role") == "tool"]
            status = "success" if "matched" in inspected else "fail"
            return {"content": json.dumps({"status": status, "review_text": "1. Raw evidence " + evidence})}

    result = asyncio.run(service(Client()).judge(ReflectionInput(
        task="Verify selected results against raw evidence", final_response="Ready",
        scope="skill", workspace=str(tmp_path), skill_criteria="Inspect the registered run evidence",
    )))
    assert result.is_complete is expected


def test_review_read_limit_requests_a_final_verdict_without_more_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("COPANION_LOG_DIR", str(tmp_path / "logs"))
    (tmp_path / "evidence.txt").write_text("not decisive")

    class Client:
        reads = 0
        final_calls = 0

        async def call(self, **kwargs):
            if kwargs.get("tools"):
                self.reads += 1
                return {"tool_calls": [{"id": f"read-{self.reads}", "name": "read_file",
                                        "input": {"path": "evidence.txt"}}]}
            self.final_calls += 1
            assert "exhausted your file-read budget" in kwargs["messages"][-1]["content"]
            return {"content": '{"status":"fail","review_text":"1. Evidence is still insufficient."}'}

    client = Client()
    svc = service(client)
    monkeypatch.setattr(svc, "MAX_TOOL_LOOPS", 2)
    result = asyncio.run(svc.judge(ReflectionInput(
        task="Review", final_response="Ready", scope="skill",
        workspace=str(tmp_path), skill_criteria="Verify evidence",
    )))
    assert not result.is_complete
    assert client.reads == 2
    assert client.final_calls == 1
