"""Tests for validate_experiment_code tool."""

import os
import json
import tempfile
import pytest

from copanion.tools.research.validate_code import (
    VALIDATION_STATE_FILE,
    ValidateExperimentCodeTool,
)


pytestmark = pytest.mark.asyncio(loop_scope="module")


async def tool_result(tmp_path):
    """Run the validator over a directory and return its report text."""
    tool = ValidateExperimentCodeTool()
    return await tool.execute(directory_path=str(tmp_path))


class TestValidateCodeMetadata:

    def test_name(self):
        tool = ValidateExperimentCodeTool()
        assert tool.name == "validate_experiment_code"

    def test_schema(self):
        tool = ValidateExperimentCodeTool()
        schema = tool.input_schema
        assert "code" in schema["properties"]
        assert "file_path" in schema["properties"]

    def test_to_dict(self):
        tool = ValidateExperimentCodeTool()
        d = tool.to_dict()
        assert d["type"] == "function"
        assert d["function"]["name"] == "validate_experiment_code"


class TestValidateCodeSyntax:

    async def test_valid_code_passes(self):
        tool = ValidateExperimentCodeTool()
        code = '''
import torch
import numpy as np

def train(model, data):
    optimizer = torch.optim.Adam(model.parameters(), lr=0.001)
    for batch in data:
        loss = model(batch)
        loss.backward()
        optimizer.step()

if __name__ == "__main__":
    train(None, [])
'''
        result = await tool.execute(code=code)
        assert "PASSED" in result

    async def test_syntax_error_detected(self):
        tool = ValidateExperimentCodeTool()
        code = "def bad_func(\n    print('missing closing paren'"
        result = await tool.execute(code=code)
        assert "FAILED" in result
        assert "Syntax error" in result

    async def test_fstring_backslash_syntax_error_has_remediation(self):
        tool = ValidateExperimentCodeTool()
        code = (
            "import re\n"
            "text = '[source: x]'\n"
            "print(f\"{len(re.findall(r'\\\\[source:', text))}\")\n"
        )
        result = await tool.execute(code=code)
        assert "FAILED" in result
        assert "Python 3.10/3.11 compatibility error" in result
        assert "Compute the regex result before the f-string" in result

    async def test_empty_code_returns_error(self):
        tool = ValidateExperimentCodeTool()
        result = await tool.execute(code="")
        assert "VALIDATION ERROR" in result
        assert "No code" in result

    async def test_unlabeled_positional_probability_parser_is_rejected(self):
        tool = ValidateExperimentCodeTool()
        code = r'''
import re

def parse_probabilities(text):
    numbers = re.findall(r"\d+(?:\.\d+)?", text)
    probabilities = [float(value) for value in numbers[:3]]
    return probabilities

if __name__ == "__main__":
    print(parse_probabilities("There are 2 notes. probs: 0.2 0.3 0.5"))
'''
        result = await tool.execute(code=code)
        assert "FAILED" in result
        assert "unlabeled numbers" in result

    async def test_parser_check_is_not_bypassed_by_label_words(self):
        tool = ValidateExperimentCodeTool()
        code = r'''
import re

def parse_probabilities(text):
    unlabeled_numbers = re.findall(r"\d+(?:\.\d+)?", text)
    label_note = "schema will be added later"
    return [float(value) for value in unlabeled_numbers[:2]]

if __name__ == "__main__":
    print(parse_probabilities("version 3; 0.4 0.6"))
'''
        result = await tool.execute(code=code)
        assert "FAILED" in result
        assert "unlabeled numbers" in result

    async def test_structured_probability_parser_is_allowed(self):
        tool = ValidateExperimentCodeTool()
        code = '''
import json

def parse_probabilities(text):
    payload = json.loads(text)
    return {"yes": float(payload["yes"]), "no": float(payload["no"])}

if __name__ == "__main__":
    print(parse_probabilities('{"yes": 0.4, "no": 0.6}'))
'''
        result = await tool.execute(code=code)
        assert "PASSED" in result


class TestValidateCodeSecurity:

    async def test_blocked_import_ctypes(self):
        tool = ValidateExperimentCodeTool()
        result = await tool.execute(code="import ctypes\nprint('hello')")
        assert "FAILED" in result
        assert "ctypes" in result

    async def test_subprocess_import_allowed(self):
        tool = ValidateExperimentCodeTool()
        result = await tool.execute(code="import subprocess\nsubprocess.run(['ls'])\nif __name__ == '__main__': pass")
        # subprocess import is allowed; subprocess.run is a warning, not error
        assert "PASSED" in result
        assert "subprocess.run" in result  # risky call warning

    async def test_blocked_from_import(self):
        tool = ValidateExperimentCodeTool()
        result = await tool.execute(code="from importlib import import_module")
        assert "FAILED" in result
        assert "importlib" in result

    async def test_dangerous_eval(self):
        tool = ValidateExperimentCodeTool()
        result = await tool.execute(code="x = eval('1+1')")
        assert "FAILED" in result
        assert "eval" in result

    async def test_dangerous_exec(self):
        tool = ValidateExperimentCodeTool()
        result = await tool.execute(code="exec('print(1)')")
        assert "FAILED" in result
        assert "exec" in result

    async def test_os_system_warning(self):
        tool = ValidateExperimentCodeTool()
        result = await tool.execute(code="import os\nos.system('ls')\nif __name__ == '__main__': pass")
        # os.system is a warning, not an error
        assert "PASSED" in result
        assert "os.system" in result  # risky call warning

    async def test_safe_os_usage_allowed(self):
        tool = ValidateExperimentCodeTool()
        code = """
import os
path = os.path.join("data", "train.csv")
if __name__ == "__main__":
    print(path)
"""
        result = await tool.execute(code=code)
        assert "PASSED" in result

    async def test_shell_true_warning(self):
        tool = ValidateExperimentCodeTool()
        # shell=True in a string, but without subprocess import
        code = '''
# config
config = {"shell": True}
if __name__ == "__main__":
    print(config)
'''
        result = await tool.execute(code=code)
        # Should have warning but still pass (no import of subprocess)
        assert "shell=True" in result or "PASSED" in result


class TestValidateCodeWarnings:

    async def test_no_main_guard_warning(self):
        tool = ValidateExperimentCodeTool()
        code = "import torch\nprint('hello')"
        result = await tool.execute(code=code)
        assert "PASSED" in result
        assert "main" in result.lower()  # warning about missing main guard

    async def test_main_guard_present_no_warning(self):
        tool = ValidateExperimentCodeTool()
        code = '''
import torch

if __name__ == "__main__":
    print("hello")
'''
        result = await tool.execute(code=code)
        assert "PASSED" in result
        # Should NOT have the main guard warning
        assert "No `if __name__" not in result


class TestValidateCodeFilePath:

    async def test_read_from_file(self):
        tool = ValidateExperimentCodeTool()
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write("import torch\nif __name__ == '__main__': pass")
            f.flush()
            result = await tool.execute(file_path=f.name)
        os.unlink(f.name)
        assert "PASSED" in result

    async def test_file_not_found(self):
        tool = ValidateExperimentCodeTool()
        result = await tool.execute(file_path="/nonexistent/path.py")
        assert "VALIDATION ERROR" in result
        assert "not found" in result

    async def test_file_with_errors(self):
        tool = ValidateExperimentCodeTool()
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write("import ctypes\neval('bad')")
            f.flush()
            result = await tool.execute(file_path=f.name)
        os.unlink(f.name)
        assert "FAILED" in result
        assert "ctypes" in result
        assert "eval" in result

    async def test_file_path_directory_validates_all_python_files(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_experiment.py").write_text(
            "def broken(:\n    pass\n",
            encoding="utf-8",
        )

        result = await tool.execute(file_path=str(tmp_path))

        assert "FAILED" in result
        assert "run_experiment.py" in result
        assert "Syntax error" in result

    async def test_directory_path_validates_nested_python_files(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        nested = tmp_path / "helpers"
        nested.mkdir()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (nested / "bad_helper.py").write_text(
            "def broken(:\n    pass\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "bad_helper.py" in result
        assert "Syntax error" in result

    async def test_directory_validation_writes_state_marker(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        script = tmp_path / "experiment.py"
        script.write_text(
            "import ctypes\n"
            "if __name__ == '__main__': print('unsafe')\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        marker = tmp_path / VALIDATION_STATE_FILE
        assert marker.exists()
        state = json.loads(marker.read_text(encoding="utf-8"))
        assert state["tool"] == "validate_experiment_code"
        assert state["status"] == "failed"
        assert state["root"] == str(tmp_path.resolve())
        assert state["error_count"] >= 1
        assert any(entry["path"] == str(script.resolve()) for entry in state["files"])

    async def test_directory_validation_fingerprints_shell_launchers(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        script = tmp_path / "experiment.py"
        launcher = tmp_path / "run_matrix.sh"
        script.write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        launcher.write_text("#!/usr/bin/env bash\npython experiment.py\n", encoding="utf-8")

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result
        state = json.loads((tmp_path / VALIDATION_STATE_FILE).read_text(encoding="utf-8"))
        assert any(entry["path"] == str(launcher.resolve()) for entry in state["files"])

    async def test_gpu_subprocess_launcher_requires_binding_progress_and_timeout(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "run_matrix.py").write_text(
            "import subprocess\n"
            "cells = [{'gpu': 0}]\n"
            "active_jobs = []\n"
            "for cell in cells:\n"
            "    active_jobs.append(subprocess.Popen(['python', 'experiment.py', '--gpu', str(cell['gpu'])]))\n",
            encoding="utf-8",
        )
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('uses cuda gpu')\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "CUDA_VISIBLE_DEVICES" in result
        assert "timeout" in result
        assert "progress" in result

    async def test_gpu_sequential_blocking_loop_is_flagged(self, tmp_path):
        # Fake parallelism: subprocess.run blocks, so rotating
        # CUDA_VISIBLE_DEVICES keeps only one GPU busy.
        (tmp_path / "run_sweep.py").write_text(
            "import os, json, subprocess\n"
            "configs = ['a', 'b', 'c', 'd']\n"
            "G = 4\n"
            "for i, cfg in enumerate(configs):\n"
            "    env = os.environ.copy()\n"
            "    env['CUDA_VISIBLE_DEVICES'] = str(i % G)\n"
            "    json.dump({'done': i, 'total': len(configs)}, open('progress.json', 'w'))\n"
            "    subprocess.run(['python', 'train.py', '--config', cfg], env=env, timeout=3600)\n",
            encoding="utf-8",
        )

        result = await tool_result(tmp_path)

        assert "FAILED" in result
        assert "BLOCKING subprocess" in result

    async def test_gpu_constant_binding_sequential_loop_not_flagged(self, tmp_path):
        # Single-GPU sequential eval loop: CUDA_VISIBLE_DEVICES is a CONSTANT
        # and subprocess.run blocks by design. This is intentional, not fake
        # parallelism, and must NOT be flagged.
        (tmp_path / "eval_ckpts.py").write_text(
            "import os, subprocess\n"
            "ckpts = ['a', 'b', 'c']\n"
            "for ck in ckpts:\n"
            "    env = os.environ.copy()\n"
            "    env['CUDA_VISIBLE_DEVICES'] = '0'\n"
            "    subprocess.run(['python', 'eval.py', '--ckpt', ck], env=env, timeout=600)\n",
            encoding="utf-8",
        )

        result = await tool_result(tmp_path)

        assert "BLOCKING subprocess" not in result

    async def test_gpu_barrier_wave_loop_is_flagged(self, tmp_path):
        # Fixed waves: launch a batch of Popen children, wait for ALL of them,
        # then start the next wave. Stragglers idle the freed GPUs.
        (tmp_path / "run_waves.py").write_text(
            "import os, subprocess\n"
            "configs = list(range(8))\n"
            "G = 4\n"
            "def chunks(xs, n):\n"
            "    for i in range(0, len(xs), n):\n"
            "        yield xs[i:i + n]\n"
            "for wave in chunks(configs, G):\n"
            "    procs = []\n"
            "    for gid, cfg in enumerate(wave):\n"
            "        env = os.environ.copy()\n"
            "        env['CUDA_VISIBLE_DEVICES'] = str(gid)\n"
            "        procs.append(subprocess.Popen(['python', 'train.py', '--config', str(cfg)], env=env))\n"
            "    for p in procs:\n"
            "        p.wait()\n",
            encoding="utf-8",
        )

        result = await tool_result(tmp_path)

        assert "FAILED" in result
        assert "fixed waves" in result

    async def test_gpu_work_stealing_pool_not_flagged_for_scheduling(self, tmp_path):
        # Correct: ProcessPoolExecutor + as_completed refills each freed slot.
        (tmp_path / "run_pool.py").write_text(
            "import os, json, subprocess\n"
            "from concurrent.futures import ProcessPoolExecutor, as_completed\n"
            "G = 4\n"
            "configs = list(range(8))\n"
            "def run_one(cfg, gid):\n"
            "    env = os.environ.copy()\n"
            "    env['CUDA_VISIBLE_DEVICES'] = str(gid)\n"
            "    subprocess.run(['python', 'train.py', '--config', str(cfg)], env=env, timeout=3600)\n"
            "    return cfg\n"
            "done = 0\n"
            "with ProcessPoolExecutor(max_workers=G) as pool:\n"
            "    futs = {pool.submit(run_one, cfg, i % G): cfg for i, cfg in enumerate(configs)}\n"
            "    for fut in as_completed(futs):\n"
            "        fut.result()\n"
            "        done += 1\n"
            "        json.dump({'done': done, 'total': len(configs)}, open('progress.json', 'w'))\n",
            encoding="utf-8",
        )

        result = await tool_result(tmp_path)

        assert "BLOCKING subprocess" not in result
        assert "fixed waves" not in result

    async def test_gpu_poll_relaunch_loop_not_flagged_for_scheduling(self, tmp_path):
        # Correct: a poll-and-relaunch loop refills a freed GPU as soon as a
        # single child exits (has ``.poll(`` refill signal).
        (tmp_path / "run_poll.py").write_text(
            "import os, json, subprocess\n"
            "G = 4\n"
            "pending = list(range(8))\n"
            "active = {}\n"
            "done = 0\n"
            "free = list(range(G))\n"
            "while pending or active:\n"
            "    while pending and free:\n"
            "        gid = free.pop()\n"
            "        cfg = pending.pop()\n"
            "        env = os.environ.copy()\n"
            "        env['CUDA_VISIBLE_DEVICES'] = str(gid)\n"
            "        active[subprocess.Popen(['python', 'train.py', '--config', str(cfg)], env=env)] = gid\n"
            "    for proc in list(active):\n"
            "        if proc.poll() is not None:\n"
            "            free.append(active.pop(proc))\n"
            "            done += 1\n"
            "            json.dump({'done': done, 'total': 8}, open('progress.json', 'w'))\n",
            encoding="utf-8",
        )

        result = await tool_result(tmp_path)

        assert "BLOCKING subprocess" not in result
        assert "fixed waves" not in result

    async def test_directory_rejects_runpy_wrapper(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "import runpy\n"
            "if __name__ == '__main__':\n"
            "    runpy.run_path('../experiment.py', run_name='__main__')\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "runpy.run_path" in result

    async def test_recoverable_dataset_loader_pattern_passes(self):
        tool = ValidateExperimentCodeTool()
        code = '''
import json
from pathlib import Path
from datasets import load_dataset, get_dataset_config_names

DATA_DIR = Path("data")

def safe_get_configs(name):
    try:
        return get_dataset_config_names(name)
    except Exception as exc:
        return {"status": "unavailable", "error": str(exc), "configs": []}

def safe_load_dataset(name, split):
    attempts = []
    for streaming in (True, False):
        try:
            return load_dataset(name, split=split, streaming=streaming)
        except Exception as exc:
            attempts.append({"streaming": streaming, "error": str(exc)})
    return {"status": "unavailable", "attempts": attempts}

def main():
    DATA_DIR.mkdir(exist_ok=True)
    configs = safe_get_configs("org/dataset")
    ds = safe_load_dataset("org/dataset", "train")
    meta = {"configs": configs, "dataset": repr(ds)[:200]}
    (DATA_DIR / "dataset_meta.json").write_text(json.dumps(meta))

if __name__ == "__main__":
    main()
'''
        result = await tool.execute(code=code)

        assert "PASSED" in result

    async def test_rejects_tuple_unpacked_function_with_non_tuple_return(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "download_data.py").write_text(
            "def safe_load_dataset(ok):\n"
            "    if ok:\n"
            "        return object()\n"
            "    return None, ['failed']\n"
            "def main():\n"
            "    ds, attempts = safe_load_dataset(True)\n"
            "    print(ds, attempts)\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "inconsistent return shape" in result
        assert "safe_load_dataset" in result

    async def test_allows_consistent_tuple_unpacked_function_returns(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "download_data.py").write_text(
            "def safe_load_dataset(ok):\n"
            "    if ok:\n"
            "        return object(), []\n"
            "    return None, ['failed']\n"
            "def main():\n"
            "    ds, attempts = safe_load_dataset(True)\n"
            "    print(ds, attempts)\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result

    async def test_rejects_launcher_resume_key_without_sample_budget(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.py").write_text(
            "import json, subprocess, time\n"
            "from pathlib import Path\n"
            "RESULTS_PATH = Path('results.jsonl')\n"
            "PROGRESS_PATH = Path('progress.json')\n"
            "def write_progress(done, total, label):\n"
            "    PROGRESS_PATH.write_text(json.dumps({'done': done, 'total': total, 'label': label}))\n"
            "def completed_keys():\n"
            "    keys = set()\n"
            "    for line in RESULTS_PATH.read_text().splitlines():\n"
            "        row = json.loads(line)\n"
            "        keys.add((row.get('model'), row.get('dataset'), row.get('method'), row.get('seed')))\n"
            "    return keys\n"
            "def main():\n"
            "    max_examples = 500\n"
            "    p = subprocess.Popen(['python', 'experiment.py', '--max_examples', str(max_examples)])\n"
            "    write_progress(1, 1, 'done')\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "completion keys appear to ignore" in result
        assert "initialize progress before starting subprocesses" in result

    async def test_rejects_alternate_named_launcher_without_progress(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_experiments_fg.py").write_text(
            "import subprocess\n"
            "models = ['m1', 'm2']\n"
            "seeds = [1, 2]\n"
            "jobs = []\n"
            "for model in models:\n"
            "    for seed in seeds:\n"
            "        jobs.append((model, seed))\n"
            "for model, seed in jobs:\n"
            "    subprocess.run(['python', 'experiment.py', '--model', model, '--seed', str(seed)])\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "runs a matrix via subprocess but never updates progress.json" in result

    async def test_rejects_experiment_that_only_writes_nested_results_jsonl(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "from pathlib import Path\n"
            "import json\n"
            "SCRIPT_DIR = Path(__file__).resolve().parent\n"
            "RESULTS_DIR = SCRIPT_DIR / 'results'\n"
            "def main():\n"
            "    RESULTS_DIR.mkdir(exist_ok=True)\n"
            "    path = RESULTS_DIR / 'results.jsonl'\n"
            "    path.write_text(json.dumps({'model': 'm', 'accuracy': 1.0}) + '\\n')\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "expects `experiment/results.jsonl`" in result

    async def test_allows_launcher_resume_key_with_sample_budget_and_initial_progress(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.py").write_text(
            "import json, subprocess, time\n"
            "from pathlib import Path\n"
            "RESULTS_PATH = Path('results.jsonl')\n"
            "PROGRESS_PATH = Path('progress.json')\n"
            "def write_progress(done, total, label):\n"
            "    PROGRESS_PATH.write_text(json.dumps({'done': done, 'total': total, 'label': label}))\n"
            "def completed_keys():\n"
            "    keys = set()\n"
            "    for line in RESULTS_PATH.read_text().splitlines():\n"
            "        row = json.loads(line)\n"
            "        keys.add((row.get('model'), row.get('dataset'), row.get('method'), row.get('seed'), row.get('num_examples')))\n"
            "    return keys\n"
            "def main():\n"
            "    max_examples = 500\n"
            "    write_progress(0, 1, 'starting')\n"
            "    write_progress(0, 1, 'running baseline')\n"
            "    p = subprocess.Popen(['python', 'experiment.py', '--max_examples', str(max_examples)])\n"
            "    while p.poll() is None:\n"
            "        write_progress(0, 1, 'running baseline')\n"
            "        time.sleep(60)\n"
            "    write_progress(1, 1, 'done')\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result

    async def test_rejects_looped_launcher_without_per_child_progress(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.py").write_text(
            "import json, subprocess\n"
            "from pathlib import Path\n"
            "RESULTS_PATH = Path('results.jsonl')\n"
            "PROGRESS_PATH = Path('progress.json')\n"
            "def write_progress(done, total, label):\n"
            "    PROGRESS_PATH.write_text(json.dumps({'done': done, 'total': total, 'label': label}))\n"
            "def completed_keys():\n"
            "    keys = set()\n"
            "    for line in RESULTS_PATH.read_text().splitlines():\n"
            "        row = json.loads(line)\n"
            "        keys.add((row.get('model'), row.get('dataset'), row.get('method'), row.get('seed'), row.get('num_examples')))\n"
            "    return keys\n"
            "def main():\n"
            "    jobs = [('m', 'd', 'method', 13, 500)]\n"
            "    write_progress(0, len(jobs), 'starting')\n"
            "    for model, dataset, method, seed, max_examples in jobs:\n"
            "        p = subprocess.Popen(['python', 'experiment.py', '--max_examples', str(max_examples)])\n"
            "        p.wait()\n"
            "        write_progress(1, len(jobs), 'done')\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "before each subprocess launch" in result
        assert "blocks on `wait()` without a polling heartbeat loop" in result

    async def test_allows_looped_launcher_with_per_child_progress(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.py").write_text(
            "import json, subprocess, time\n"
            "from pathlib import Path\n"
            "RESULTS_PATH = Path('results.jsonl')\n"
            "PROGRESS_PATH = Path('progress.json')\n"
            "def write_progress(done, total, label):\n"
            "    PROGRESS_PATH.write_text(json.dumps({'done': done, 'total': total, 'label': label}))\n"
            "def completed_keys():\n"
            "    keys = set()\n"
            "    for line in RESULTS_PATH.read_text().splitlines():\n"
            "        row = json.loads(line)\n"
            "        keys.add((row.get('model'), row.get('dataset'), row.get('method'), row.get('seed'), row.get('num_examples')))\n"
            "    return keys\n"
            "def main():\n"
            "    jobs = [('m', 'd', 'method', 13, 500)]\n"
            "    write_progress(0, len(jobs), 'starting')\n"
            "    done = 0\n"
            "    for model, dataset, method, seed, max_examples in jobs:\n"
            "        write_progress(done, len(jobs), f'running {method}')\n"
            "        p = subprocess.Popen(['python', 'experiment.py', '--max_examples', str(max_examples)])\n"
            "        while p.poll() is None:\n"
            "            write_progress(done, len(jobs), f'running {method}')\n"
            "            time.sleep(60)\n"
            "        done += 1\n"
            "        write_progress(done, len(jobs), f'done {method}')\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result

    async def test_rejects_gpu_wave_barrier_launcher(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.py").write_text(
            "import json, subprocess, time\n"
            "from pathlib import Path\n"
            "RESULTS_PATH = Path('results.jsonl')\n"
            "PROGRESS_PATH = Path('progress.json')\n"
            "def write_progress(done, total, label):\n"
            "    PROGRESS_PATH.write_text(json.dumps({'done': done, 'total': total, 'label': label}))\n"
            "def completed_keys():\n"
            "    keys = set()\n"
            "    for line in RESULTS_PATH.read_text().splitlines():\n"
            "        row = json.loads(line)\n"
            "        keys.add((row.get('model'), row.get('dataset'), row.get('method'), row.get('seed'), row.get('num_examples')))\n"
            "    return keys\n"
            "def main():\n"
            "    jobs = [('m', 'd', 'a', 13, 500), ('m', 'd', 'b', 13, 500)]\n"
            "    total = len(jobs)\n"
            "    n_gpus = 4\n"
            "    write_progress(0, total, 'starting')\n"
            "    for wave_start in range(0, total, n_gpus):\n"
            "        wave = jobs[wave_start:wave_start + n_gpus]\n"
            "        procs = []\n"
            "        for model, dataset, method, seed, max_examples in wave:\n"
            "            write_progress(0, total, f'running {method}')\n"
            "            procs.append(subprocess.Popen(['python', 'experiment.py', '--max_examples', str(max_examples)]))\n"
            "        for p in procs:\n"
            "            while p.poll() is None:\n"
            "                write_progress(0, total, 'running wave')\n"
            "                time.sleep(60)\n"
            "    write_progress(total, total, 'done')\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "fixed wave/barrier scheduling" in result

    async def test_allows_dynamic_gpu_slot_refill_launcher(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.py").write_text(
            "import json, subprocess, time\n"
            "from pathlib import Path\n"
            "RESULTS_PATH = Path('results.jsonl')\n"
            "PROGRESS_PATH = Path('progress.json')\n"
            "def write_progress(done, total, label):\n"
            "    PROGRESS_PATH.write_text(json.dumps({'done': done, 'total': total, 'label': label}))\n"
            "def completed_keys():\n"
            "    keys = set()\n"
            "    for line in RESULTS_PATH.read_text().splitlines():\n"
            "        row = json.loads(line)\n"
            "        keys.add((row.get('model'), row.get('dataset'), row.get('method'), row.get('seed'), row.get('num_examples')))\n"
            "    return keys\n"
            "def main():\n"
            "    jobs = [('m', 'd', 'a', 13, 500), ('m', 'd', 'b', 13, 500)]\n"
            "    total = len(jobs)\n"
            "    concurrency = 4\n"
            "    active = []\n"
            "    done = 0\n"
            "    write_progress(done, total, 'starting')\n"
            "    while jobs or active:\n"
            "        while jobs and len(active) < concurrency:\n"
            "            model, dataset, method, seed, max_examples = jobs.pop(0)\n"
            "            write_progress(done, total, f'running {method}')\n"
            "            active.append((method, subprocess.Popen(['python', 'experiment.py', '--max_examples', str(max_examples)])))\n"
            "        next_active = []\n"
            "        for method, p in active:\n"
            "            if p.poll() is None:\n"
            "                next_active.append((method, p))\n"
            "            else:\n"
            "                done += 1\n"
            "                write_progress(done, total, f'done {method}')\n"
            "        active = next_active\n"
            "        if active:\n"
            "            write_progress(done, total, 'running active jobs')\n"
            "            time.sleep(60)\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result

    async def test_rejects_shell_launcher_that_clears_partial_results(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.sh").write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            ": > results.jsonl\n"
            "for method in baseline proposed; do\n"
            "  python experiment.py --method \"$method\" >> run_log.txt 2>&1\n"
            "  printf '{\"done\":1,\"total\":2}' > progress.json\n"
            "done\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "destructively clears results.jsonl" in result
        assert "initialize progress.json before the first experiment.py" in result

    async def test_allows_shell_launcher_with_initial_progress_and_append_only_results(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.sh").write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "printf '{\"done\":0,\"total\":2,\"label\":\"matrix\"}' > progress.json\n"
            "for method in baseline proposed; do\n"
            "  python experiment.py --method \"$method\" >> run_log.txt 2>&1\n"
            "  printf '{\"done\":1,\"total\":2,\"label\":\"matrix\"}' > progress.json.tmp\n"
            "  mv progress.json.tmp progress.json\n"
            "done\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result

    async def test_allows_shell_launcher_with_experiment_py_in_command_variable(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "run_matrix.sh").write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "PY='conda run -n research_exp python experiment.py'\n"
            "printf '{\"done\":0,\"total\":2,\"label\":\"matrix\"}' > progress.json\n"
            "for method in baseline proposed; do\n"
            "  $PY --method \"$method\" >> run_log.txt 2>&1\n"
            "  printf '{\"done\":1,\"total\":2,\"label\":\"matrix\"}' > progress.json.tmp\n"
            "  mv progress.json.tmp progress.json\n"
            "done\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result

    async def test_rejects_hf_chat_template_system_role_without_fallback(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "def render(tokenizer):\n"
            "    messages = [\n"
            "        {'role': 'system', 'content': 'Be careful.'},\n"
            "        {'role': 'user', 'content': 'Question'},\n"
            "    ]\n"
            "    return tokenizer.apply_chat_template(messages, tokenize=False)\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "system-role message without fallback" in result

    async def test_allows_hf_chat_template_system_role_with_fallback(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "def render(tokenizer):\n"
            "    messages = [\n"
            "        {'role': 'system', 'content': 'Be careful.'},\n"
            "        {'role': 'user', 'content': 'Question'},\n"
            "    ]\n"
            "    try:\n"
            "        return tokenizer.apply_chat_template(messages, tokenize=False)\n"
            "    except (ValueError, Exception) as exc:\n"
            "        if 'System role not supported' not in str(exc):\n"
            "            raise\n"
            "        fallback = [{'role': 'user', 'content': 'Be careful.\\n\\nQuestion'}]\n"
            "        return tokenizer.apply_chat_template(fallback, tokenize=False)\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result

    async def test_directory_rejects_sibling_script_shadowing(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        experiment_dir = tmp_path / "experiment"
        experiment_dir.mkdir()
        (experiment_dir / "experiment.py").write_text(
            "if __name__ == '__main__': print('tiny wrapper')\n",
            encoding="utf-8",
        )
        (tmp_path / "experiment.py").write_text(
            "import argparse\n"
            + "\n".join(f"print('real code line {i}')" for i in range(200))
            + "\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(experiment_dir))

        assert "FAILED" in result
        assert "possible script path shadowing" in result

    async def test_directory_path_ignores_generated_and_third_party_dirs(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        for dirname in ("data", "tmp_external_repo", "third_party", "hf_cache"):
            nested = tmp_path / dirname
            nested.mkdir()
            (nested / "bad_vendor_file.py").write_text(
                "def broken(:\n    pass\n",
                encoding="utf-8",
            )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result
        assert "bad_vendor_file.py" not in result
        assert "Syntax error" not in result

    async def test_directory_rejects_unhandled_external_dataset_load(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "download_data.py").write_text(
            "from datasets import load_dataset\n"
            "def main():\n"
            "    ds = load_dataset('some/public-dataset', split='train')\n"
            "    print(len(ds))\n"
            "if __name__ == '__main__': main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "external dataset call" in result
        assert "try/except" in result

    async def test_directory_allows_handled_external_dataset_load(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "download_data.py").write_text(
            "from datasets import load_dataset, get_dataset_config_names\n"
            "def load_safe(dataset_id):\n"
            "    try:\n"
            "        configs = get_dataset_config_names(dataset_id)\n"
            "        ds = load_dataset(dataset_id, split='train')\n"
            "        return configs, ds\n"
            "    except Exception as exc:\n"
            "        return [], []\n"
            "if __name__ == '__main__': print(load_safe('some/public-dataset'))\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result
        assert "external dataset call" not in result

    async def test_directory_rejects_dataset_loader_that_catches_then_aborts(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "download_data.py").write_text(
            "from datasets import load_dataset\n"
            "def safe_load_dataset(name):\n"
            "    try:\n"
            "        return load_dataset(name, split='train')\n"
            "    except Exception as e:\n"
            "        raise RuntimeError(f'failed to load {name}: {e}')\n"
            "def download_all():\n"
            "    return safe_load_dataset('gated/example')\n"
            "if __name__ == '__main__': download_all()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "can hard-fail after remote data errors" in result
        assert "skip/unavailable metadata" in result

    async def test_directory_allows_dataset_loader_with_skip_metadata(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "download_data.py").write_text(
            "import json\n"
            "from datasets import load_dataset\n"
            "def safe_load_dataset(name):\n"
            "    try:\n"
            "        return load_dataset(name, split='train')\n"
            "    except Exception as e:\n"
            "        return {'status': 'skipped', 'available': False, 'error': str(e)}\n"
            "def download_all():\n"
            "    meta = {'dataset': safe_load_dataset('gated/example')}\n"
            "    open('dataset_meta.json', 'w').write(json.dumps(meta))\n"
            "if __name__ == '__main__': download_all()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result
        assert "hard-fail" not in result

    async def test_directory_allows_protected_dataset_callback_with_skip_metadata(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "download_data.py").write_text(
            "import json\n"
            "from datasets import load_dataset\n"
            "def try_load_dataset(name, fn):\n"
            "    try:\n"
            "        return fn()\n"
            "    except Exception as e:\n"
            "        return {'status': 'skipped', 'available': False, 'name': name, 'error': str(e)}\n"
            "def download_all():\n"
            "    meta = {'dataset': try_load_dataset('gated/example', lambda: load_dataset('gated/example', split='train'))}\n"
            "    open('dataset_meta.json', 'w').write(json.dumps(meta))\n"
            "if __name__ == '__main__': download_all()\n",
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "PASSED" in result
        assert "external dataset call" not in result
        assert "hard-fail" not in result

    async def test_directory_rejects_matrix_dataset_not_in_experiment_choices(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "import argparse\n"
            "VALID_DATASETS = {'advbench', 'alpaca_eval'}\n"
            "VALID_METHODS = {'dense_probe', 'sae_full'}\n"
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "matrix.json").write_text(
            '{"cells":[{"dataset":"AdvBench","method":"sae_full"}]}',
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "dataset values" in result
        assert "AdvBench" in result

    async def test_directory_rejects_method_like_condition_not_in_choices(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "VALID_DATASETS = {'advbench'}\n"
            "VALID_METHODS = {'dense_probe', 'feature_full'}\n"
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "matrix.json").write_text(
            '{"cells":['
            '{"dataset":"advbench","condition":"dense_probe"},'
            '{"dataset":"advbench","condition":"intervention_group_top5"}'
            ']}',
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "condition appears to be the method axis" in result
        assert "intervention_group_top5" in result

    async def test_directory_rejects_placeholder_matrix_values(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "VALID_DATASETS = {'advbench'}\n"
            "VALID_METHODS = {'sae_full'}\n"
            "if __name__ == '__main__': print('ok')\n",
            encoding="utf-8",
        )
        (tmp_path / "matrix.json").write_text(
            '{"cells":[{"dataset":"advbench","method":"sae_full",'
            '"model":"public_backdoored_checkpoint_or_reproduction"}]}',
            encoding="utf-8",
        )

        result = await tool.execute(directory_path=str(tmp_path))

        assert "FAILED" in result
        assert "placeholder/unresolved" in result
        assert "public_backdoored_checkpoint_or_reproduction" in result

    async def test_experiment_rejects_random_projection_claimed_as_sae(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "import numpy as np\n"
            "class SAEProjector:\n"
            "    def __init__(self):\n"
            "        rng = np.random.default_rng(0)\n"
            "        self.weight = rng.standard_normal((64, 16))\n"
            "    def encode(self, x):\n"
            "        return x @ self.weight.T\n"
            "if __name__ == '__main__':\n"
            "    print('ok')\n",
            encoding="utf-8",
        )

        result = await tool.execute(file_path=str(tmp_path / "experiment.py"))

        assert "FAILED" in result
        assert "random projection" in result
        assert "SAE" in result

    async def test_experiment_rejects_fixed_score_scaling_variants(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "def run(method):\n"
            "    scores = base_detector()\n"
            "    if method == 'ablation':\n"
            "        scores = scores * 0.85\n"
            "    return scores\n"
            "def base_detector():\n"
            "    return 1\n"
            "if __name__ == '__main__':\n"
            "    print(run('ablation'))\n",
            encoding="utf-8",
        )

        result = await tool.execute(file_path=str(tmp_path / "experiment.py"))

        assert "FAILED" in result
        assert "fixed constants" in result

    async def test_experiment_rejects_sae_named_handcrafted_features(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "import numpy as np\n"
            "def featurize(text, method):\n"
            "    digits = sum(ch.isdigit() for ch in text)\n"
            "    if method == 'dg_sae_default':\n"
            "        return np.array([digits, len(text)])\n"
            "    return np.array([len(text)])\n"
            "if __name__ == '__main__':\n"
            "    print(featurize('x', 'dg_sae_default'))\n",
            encoding="utf-8",
        )

        result = await tool.execute(file_path=str(tmp_path / "experiment.py"))

        assert "FAILED" in result
        assert "learned-representation" in result

    async def test_experiment_rejects_sae_named_topk_sparsifier(self, tmp_path):
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "import numpy as np\n"
            "from transformers import AutoModelForCausalLM\n"
            "VALID_METHODS = {'dormantgate_sae', 'raw_residual_probe'}\n"
            "def get_hidden_features(model, tokenizer, texts):\n"
            "    outputs = model(output_hidden_states=True, return_dict=True)\n"
            "    return outputs.hidden_states[-1].mean(dim=1).cpu().numpy()\n"
            "def sparse_encode(features, topk=64):\n"
            "    x = np.maximum(features.copy(), 0.0)\n"
            "    idx = np.argpartition(x, -topk, axis=1)[:, -topk:]\n"
            "    out = np.zeros_like(x)\n"
            "    row_ids = np.arange(x.shape[0])[:, None]\n"
            "    out[row_ids, idx] = x[row_ids, idx]\n"
            "    return out\n"
            "if __name__ == '__main__':\n"
            "    print('ok')\n",
            encoding="utf-8",
        )

        result = await tool.execute(file_path=str(tmp_path / "experiment.py"))

        assert "FAILED" in result
        assert "non-learned TopK/threshold sparsification" in result
        assert "SAE" in result

    async def test_experiment_allows_generic_hidden_state_simulation(self, tmp_path):
        # Regression: "hidden_state" is a generic POMDP/game-theory/simulation
        # term (each agent's private information), NOT a mechanistic-interpretability
        # activation claim. It must not trigger the learned-representation block.
        tool = ValidateExperimentCodeTool()
        (tmp_path / "experiment.py").write_text(
            "import argparse, json\n"
            "METHODS = {'reactive', 'deliberative', 'contextual_policy'}\n"
            "def simulate(episode, method):\n"
            "    hidden_state = episode['hidden_state']\n"
            "    score = 0.5 + 0.1 * (method == 'contextual_policy')\n"
            "    return {'private_clues': list(hidden_state), 'score': score}\n"
            "def main():\n"
            "    parser = argparse.ArgumentParser()\n"
            "    parser.add_argument('--method', default='reactive', choices=sorted(METHODS))\n"
            "    args = parser.parse_args()\n"
            "    ep = {'hidden_state': {'agent_a': {'clue': 'x'}}}\n"
            "    print(json.dumps(simulate(ep, args.method)))\n"
            "if __name__ == '__main__':\n"
            "    main()\n",
            encoding="utf-8",
        )

        result = await tool.execute(file_path=str(tmp_path / "experiment.py"))

        assert "learned-representation" not in result
        assert "SAE/activation/" not in result


class TestMixedErrorsAndWarnings:

    async def test_multiple_errors_and_warnings(self):
        tool = ValidateExperimentCodeTool()
        code = """
import ctypes
x = eval("1")
import subprocess
subprocess.run(["ls"])
"""
        result = await tool.execute(code=code)
        assert "FAILED" in result
        assert "ctypes" in result       # blocked import → error
        assert "eval" in result          # dangerous call → error
        assert "subprocess.run" in result # risky call → warning
