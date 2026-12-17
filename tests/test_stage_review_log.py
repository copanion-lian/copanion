import asyncio
import json

import pytest

from copanion.core.completion.reflection import ReflectionInput, SelfReflection


@pytest.fixture(autouse=True)
def isolated_log_root(tmp_path, monkeypatch):
    monkeypatch.setenv("COPANION_LOG_DIR", str(tmp_path))


def records(workspace):
    paths = list((workspace / "agent-logs" / "reviews").glob("*.jsonl"))
    assert len(paths) == 1
    return [json.loads(line) for line in paths[0].read_text().splitlines()]


def review_input(workspace):
    return ReflectionInput(
        task="Review", final_response="Ready", scope="skill",
        workspace=str(workspace / "workspace"), stage_name="research-code-generation",
        skill_criteria="Verify implementation against source files.",
    )


@pytest.mark.parametrize("status", ["success", "fail"])
def test_review_log_is_incremental_and_preserves_full_transcript(tmp_path, status):
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace" / "main.py").write_text("print('完整文件内容')")
    payload = {"status": status, "review_text": "1. 完整证据。" + "evidence " * 2000}
    tool_call = {"id": "read1", "name": "read_file", "input": {"path": "main.py"}}

    class LLM:
        calls = 0

        async def call(self, **kwargs):
            self.calls += 1
            # The request is visible before any response arrives.
            saved = records(tmp_path)
            assert saved[-1]["event"] == "llm_request"
            assert saved[-1]["request"] == kwargs
            if self.calls == 1:
                return {"content": "", "tool_calls": [tool_call]}
            return {"content": json.dumps(payload, ensure_ascii=False)}

    service = SelfReflection(
        llm_client_provider=LLM, temperature_provider=lambda: 0,
    )
    result = asyncio.run(service.judge(review_input(tmp_path)))
    saved = records(tmp_path)
    assert [item["event"] for item in saved] == [
        "review_started", "llm_request", "llm_response", "tool_request",
        "tool_result", "llm_request", "llm_response", "parsed_review", "review_completed",
    ]
    assert len({item["review_id"] for item in saved}) == 1
    assert saved[1]["request"]["messages"] == [{
        "role": "user", "content": service._build_user_content(review_input(tmp_path)),
    }]
    assert saved[4]["result"]["content"] == "print('完整文件内容')"
    assert saved[-2]["review"] == payload
    assert json.loads(saved[-1]["verdict"]["review"]) == payload
    assert result.is_complete == (status == "success")
    assert not (tmp_path / "workspace" / "agent-logs").exists()


def test_review_log_captures_schema_retry(tmp_path):
    replies = iter(["not json", '{"status":"fail","review_text":"1. Missing evidence."}'])

    class LLM:
        async def call(self, **kwargs):
            return {"content": next(replies)}

    service = SelfReflection(llm_client_provider=LLM, temperature_provider=lambda: 0)
    asyncio.run(service.judge(review_input(tmp_path)))
    saved = records(tmp_path)
    assert saved[2]["response"]["content"] == "not json"
    assert saved[3]["round_id"] == "schema_retry"
    assert saved[-1]["verdict"]["is_complete"] is False


@pytest.mark.parametrize("outcome", ["error", "cancel", "timeout"])
def test_review_log_survives_interrupted_calls(tmp_path, outcome):
    class LLM:
        async def call(self, **kwargs):
            if outcome == "error":
                raise RuntimeError("provider unavailable")
            if outcome == "cancel":
                raise asyncio.CancelledError
            await asyncio.sleep(10)

    service = SelfReflection(
        llm_client_provider=LLM, temperature_provider=lambda: 0,
        timeout_provider=lambda: 0.02 if outcome == "timeout" else 0,
    )
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(service.judge(review_input(tmp_path)))
    else:
        asyncio.run(service.judge(review_input(tmp_path)))
    saved = records(tmp_path)
    assert saved[1]["event"] == "llm_request"
    assert saved[-1]["event"] == ("review_error" if outcome == "error" else "review_cancelled")


def test_log_failure_does_not_change_review(tmp_path):
    (tmp_path / "agent-logs").write_text("not a directory")

    class LLM:
        async def call(self, **kwargs):
            return {"content": '{"status":"fail","review_text":"1. Missing source."}'}

    service = SelfReflection(llm_client_provider=LLM, temperature_provider=lambda: 0)
    result = asyncio.run(service.judge(review_input(tmp_path)))
    assert not result.is_complete
    assert json.loads(result.review)["review_text"] == "1. Missing source."


def test_task_reflection_does_not_create_review_log(tmp_path):
    class LLM:
        async def call(self, **kwargs):
            return {"content": '{"is_complete": true}'}

    service = SelfReflection(llm_client_provider=LLM, temperature_provider=lambda: 0)
    asyncio.run(service.judge(ReflectionInput(task="task", final_response="Done", workspace=str(tmp_path))))
    assert not (tmp_path / "agent-logs").exists()


def test_review_uses_agent_log_dir_before_environment(tmp_path):
    from pathlib import Path
    from copanion.core.context import Context

    log_root = tmp_path / "configured_logs"

    class LLM:
        async def call(self, **kwargs):
            return {"content": '{"status":"success","review_text":"1. Verified."}'}

    service = SelfReflection(
        llm_client_provider=LLM, temperature_provider=lambda: 0,
        log_dir_provider=lambda: str(log_root),
    )
    asyncio.run(service.judge(review_input(tmp_path)))
    assert records(log_root)[-1]["event"] == "review_completed"
    task_log, _ = Context().build_task_log_entry(
        task="task", outcome="done", success=True, steps=1, tool_calls=1,
        duration_seconds=1, log_dir=str(log_root),
    )
    assert Path(task_log).parent.parent == log_root / "agent-logs"
    assert not (tmp_path / "agent-logs").exists()
    assert not (tmp_path / "workspace" / "agent-logs").exists()
