"""Validate experiment code — AST parse + security scan.

Performs deterministic checks on LLM-generated experiment code before
execution. Catches syntax errors, dangerous imports, and unsafe patterns
that the LLM shouldn't self-evaluate.
"""

import ast
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from loguru import logger

from copanion.tools.base import BaseTool, create_json_schema, create_string_property


# Imports that indicate potentially dangerous operations
BLOCKED_IMPORTS: Set[str] = {
    "ctypes",
    "importlib",
    "pty",
}

# Dangerous function calls — always blocked (errors)
DANGEROUS_CALLS: Set[str] = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "os.execv",
    "os.execve",
    "os.fork",
    "os.kill",
    "os.spawn",
    "runpy.run_path",
}

# Risky but common calls — flagged as warnings, not errors
RISKY_CALLS: Set[str] = {
    "os.system",
    "os.popen",
    "os.remove",
    "os.rmdir",
    "os.unlink",
    "subprocess.call",
    "subprocess.run",
    "subprocess.Popen",
    "subprocess.check_output",
    "subprocess.check_call",
    "shutil.rmtree",
}

# Patterns flagged as warnings (not errors)
WARNING_PATTERNS = [
    (r"shell\s*=\s*True", "subprocess with shell=True is dangerous"),
    (r"rm\s+-rf", "rm -rf pattern found"),
    (r"chmod\s+777", "chmod 777 is overly permissive"),
]

VALIDATION_STATE_FILE = ".copanion_validation_state.json"


# ── Idle-GPU scheduling anti-patterns ──────────────────────────────────
# Signals that a GPU launcher refills freed device slots dynamically (a
# work-stealing pool, a poll-and-relaunch loop, or a shell ``wait -n``).
# When any of these is present the launcher is assumed to keep the pool
# saturated, so the barrier/wave check is skipped.
GPU_DYNAMIC_REFILL_MARKERS: Tuple[str, ...] = (
    "as_completed",
    ".imap",
    "imap_unordered",
    ".map(",
    "apply_async",
    ".poll(",
    "wait(timeout",
    "wait -n",
)

# Markers indicating a concurrent (non-blocking) child launch inside a loop
# body. Their presence means the loop is NOT the fake-parallel blocking
# ``subprocess.run`` sequential pattern.
GPU_CONCURRENT_LAUNCH_MARKERS: Tuple[str, ...] = (
    "popen",
    "processpoolexecutor",
    "threadpoolexecutor",
    "multiprocessing",
    ".submit(",
    "apply_async",
)

# Blocking subprocess entry points: each blocks the caller until the child
# exits, so rotating CUDA_VISIBLE_DEVICES around them yields fake parallelism.
GPU_BLOCKING_SUBPROCESS_CALLS: Set[str] = {
    "subprocess.run",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
}


class ValidateExperimentCodeTool(BaseTool):
    """AST-parse and security-scan Python code before execution.

    Returns a structured validation report with errors and warnings.
    The agent should fix all errors before running code via execute_command.
    """

    # static analysis only; safe to parallelize.
    is_read_only = True

    @property
    def name(self) -> str:
        return "validate_experiment_code"

    @property
    def description(self) -> str:
        return (
            "Validate Python experiment code before execution. "
            "Performs AST parsing (syntax check), security scanning "
            "(dangerous imports, unsafe calls), and basic quality checks. "
            "Returns a report with errors and warnings. "
            "Fix all errors before running code via execute_command."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "code": create_string_property(
                    description="The Python code to validate (as a string)",
                ),
                "file_path": create_string_property(
                    description=(
                        "Optional: path to a Python file to validate instead of inline code. "
                        "If this is a directory, all Python files under it are validated."
                    ),
                ),
                "directory_path": create_string_property(
                    description="Optional: directory whose Python files should all be validated",
                ),
            },
            required=[],
            description=(
                "Validate experiment code. Provide 'code', 'file_path', or "
                "'directory_path'. Use directory_path for multi-script experiments."
            ),
        )

    async def execute(self, **kwargs) -> str:
        code = kwargs.get("code", "")
        file_path = kwargs.get("file_path", "")
        directory_path = kwargs.get("directory_path", "")

        if directory_path:
            return self._validate_directory(Path(directory_path))

        if file_path:
            path = Path(file_path)
            if path.is_dir():
                return self._validate_directory(path)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    code = f.read()
            except FileNotFoundError:
                return f"VALIDATION ERROR: File not found: {file_path}"
            except Exception as e:
                return f"VALIDATION ERROR: Cannot read file: {e}"

        if not code.strip():
            return "VALIDATION ERROR: No code provided. Pass either 'code' or 'file_path'."

        errors, warnings = self._validate_code(code, file_path=file_path)
        valid = len(errors) == 0
        if file_path:
            self._write_validation_state(
                Path(file_path).parent,
                [Path(file_path)],
                valid=valid,
                errors=errors,
                warnings=warnings,
            )
        logger.info(
            f"validate_experiment_code: {'PASS' if valid else 'FAIL'} "
            f"({len(errors)} errors, {len(warnings)} warnings)"
        )
        return self._format_report(errors, warnings, valid=valid)

    def _validate_directory(self, directory: Path) -> str:
        if not directory.exists():
            return f"VALIDATION ERROR: Directory not found: {directory}"
        if not directory.is_dir():
            return f"VALIDATION ERROR: Not a directory: {directory}"

        py_files = list(self._iter_python_files(directory))
        if not py_files:
            return f"VALIDATION ERROR: No Python files found under: {directory}"

        launcher_files = list(self._iter_launcher_files(directory))
        all_errors: List[str] = []
        all_warnings: List[str] = []
        for path in py_files:
            try:
                code = path.read_text(encoding="utf-8")
            except Exception as e:
                all_errors.append(f"{path}: Cannot read file: {e}")
                continue
            errors, warnings = self._validate_code(code, file_path=str(path))
            all_errors.extend(f"{path}: {err}" for err in errors)
            all_warnings.extend(f"{path}: {warn}" for warn in warnings)

        matrix_errors = self._check_matrix_compatibility(directory)
        all_errors.extend(matrix_errors)
        all_errors.extend(self._check_launcher_resume_integrity(directory))
        all_errors.extend(self._check_shell_launcher_integrity(directory))
        all_errors.extend(self._check_sibling_script_shadowing(directory))
        all_errors.extend(self._check_gpu_launcher_safety(directory, py_files, launcher_files))

        valid = len(all_errors) == 0
        self._write_validation_state(
            directory,
            py_files + launcher_files,
            valid=valid,
            errors=all_errors,
            warnings=all_warnings,
        )
        logger.info(
            f"validate_experiment_code: {'PASS' if valid else 'FAIL'} "
            f"({len(all_errors)} errors, {len(all_warnings)} warnings, "
            f"{len(py_files)} files)"
        )
        return self._format_report(all_errors, all_warnings, valid=valid)

    @staticmethod
    def _fingerprint_file(path: Path) -> Dict[str, Any]:
        try:
            stat = path.stat()
            digest = hashlib.sha1(path.read_bytes()).hexdigest()
            return {
                "path": str(path.resolve()),
                "mtime_ns": int(stat.st_mtime_ns),
                "size": int(stat.st_size),
                "sha1": digest,
            }
        except OSError as e:
            return {
                "path": str(path.resolve()),
                "error": str(e),
            }

    @classmethod
    def _write_validation_state(
        cls,
        root: Path,
        files: List[Path],
        *,
        valid: bool,
        errors: List[str],
        warnings: List[str],
    ) -> None:
        """Persist the latest validation result near the validated code.

        Shell execution can then enforce "fix validation errors before
        running" without depending on task-specific skill text. The marker is
        best-effort: validation reports should still be returned even if the
        filesystem state cannot be written.
        """
        try:
            root = root.resolve()
            state = {
                "tool": "validate_experiment_code",
                "status": "passed" if valid else "failed",
                "validated_at": time.time(),
                "root": str(root),
                "files": [cls._fingerprint_file(path) for path in files],
                "error_count": len(errors),
                "warning_count": len(warnings),
                "errors": errors[:20],
            }
            (root / VALIDATION_STATE_FILE).write_text(
                json.dumps(state, indent=2, sort_keys=True),
                encoding="utf-8",
            )
        except Exception as e:
            logger.debug(f"Could not write validation state marker under {root}: {e}")

    @staticmethod
    def _iter_python_files(directory: Path) -> Iterable[Path]:
        ignored_dirs = {
            ".git",
            ".cache",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",
            "__pycache__",
            "build",
            "cache",
            "checkpoints",
            "data",
            "dataset",
            "datasets",
            "dist",
            "external",
            "hf_cache",
            "models",
            "node_modules",
            "outputs",
            "results",
            "site-packages",
            "third_party",
            "tmp",
            "venv",
            ".venv",
            "wandb",
        }
        for path in sorted(directory.rglob("*.py")):
            rel_parts = path.relative_to(directory).parts
            if any(
                part in ignored_dirs
                or part.startswith(".ipynb_checkpoints")
                or part.startswith("tmp_")
                or part.endswith("_cache")
                for part in rel_parts
            ):
                continue
            yield path

    @staticmethod
    def _iter_launcher_files(directory: Path) -> Iterable[Path]:
        ignored_dirs = {
            ".git",
            "__pycache__",
            ".pytest_cache",
            ".mypy_cache",
            "build",
            "cache",
            "data",
            "dataset",
            "datasets",
            "dist",
            "external",
            "hf_cache",
            "models",
            "node_modules",
            "outputs",
            "results",
            "site-packages",
            "third_party",
            "tmp",
            "venv",
            ".venv",
            "wandb",
        }
        for pattern in ("*.sh", "*.bash"):
            for path in sorted(directory.rglob(pattern)):
                rel_parts = path.relative_to(directory).parts
                if any(
                    part in ignored_dirs
                    or part.startswith(".ipynb_checkpoints")
                    or part.startswith("tmp_")
                    or part.endswith("_cache")
                    for part in rel_parts
                ):
                    continue
                yield path

    def _validate_code(self, code: str, file_path: str = "") -> Tuple[List[str], List[str]]:
        errors: List[str] = []
        warnings: List[str] = []

        # 1. Syntax check via AST
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            errors.append(self._format_syntax_error(e))
            return errors, warnings

        errors.extend(self._check_fstring_backslash_compat(code))
        errors.extend(self._check_unhandled_external_dataset_calls(tree))
        errors.extend(self._check_external_dataset_hard_failures(code, tree))
        errors.extend(self._check_tuple_unpacked_return_shapes(tree))
        errors.extend(self._check_chat_template_system_role_fallback(code))
        errors.extend(self._check_positional_probability_parsers(code, tree))

        # 2. Security scan: imports
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    module_root = alias.name.split(".")[0]
                    if module_root in BLOCKED_IMPORTS:
                        errors.append(
                            f"Line {node.lineno}: Blocked import '{alias.name}' "
                            f"— {module_root} is not allowed in experiment code"
                        )
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    module_root = node.module.split(".")[0]
                    if module_root in BLOCKED_IMPORTS:
                        errors.append(
                            f"Line {node.lineno}: Blocked import from '{node.module}' "
                            f"— {module_root} is not allowed in experiment code"
                        )

        # 3. Security scan: dangerous function calls
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                call_name = self._get_call_name(node)
                if call_name and call_name in DANGEROUS_CALLS:
                    errors.append(
                        f"Line {node.lineno}: Dangerous call '{call_name}' "
                        f"— not allowed in experiment code"
                    )
                elif call_name and call_name in RISKY_CALLS:
                    warnings.append(
                        f"Line {node.lineno}: Risky call '{call_name}' "
                        f"— review before running"
                    )

        # 4. Pattern-based warnings (regex on source)
        for pattern, message in WARNING_PATTERNS:
            for match in re.finditer(pattern, code):
                # Find line number
                line_num = code[:match.start()].count("\n") + 1
                warnings.append(f"Line {line_num}: {message}")

        # 5. Quality checks
        # Check for main guard
        has_main_guard = "__name__" in code and "__main__" in code
        if not has_main_guard:
            warnings.append("No `if __name__ == '__main__'` guard — script may run on import")

        # Check for method/approach differentiation in experiment scripts.
        # Use broad vocabulary so we don't overfit to one naming convention.
        basename = os.path.basename(file_path) if file_path else ""
        if basename == "experiment.py":
            code_lower = code.lower()
            _method_synonyms = ("method", "approach", "strategy", "condition",
                                "variant", "technique", "mode", "baseline")
            has_method_arg = any(f"--{s}" in code for s in _method_synonyms)
            has_method_word = any(s in code_lower for s in _method_synonyms)
            has_method_dispatch = any(
                pat in code_lower
                for pat in (
                    "methods", "approaches", "strategies", "conditions",
                    "if method ==", "if args.method", "if approach ==",
                    "if args.approach", "if args.condition", "if args.mode",
                    "method_fn", "approach_fn",
                )
            )
            if not has_method_arg and not has_method_word and not has_method_dispatch:
                warnings.append(
                    "experiment.py has no --method/--approach argument or method dispatch. "
                    "A research paper must compare the proposed method against "
                    "baselines. Add a --method flag and implement each method "
                    "(proposed + baselines) as separate code paths."
                )

            # Representation-learning claims should be backed by a learned or
            # loaded representation. A random projection can be a valid
            # baseline, but calling it an SAE/sparse autoencoder creates
            # plausible-looking mechanistic evidence without the mechanism.
            if self._claims_sae_without_training_or_loading(code, tree):
                errors.append(
                    "experiment.py labels a component as an SAE/sparse autoencoder "
                    "but appears to implement it as a random projection without "
                    "training, fitting, or loading learned SAE weights. Implement "
                    "actual training/loading for the representation, or rename it "
                    "as a random-projection baseline and keep it out of claimed "
                    "SAE evidence."
                )

            if self._claims_sae_with_nonlearned_sparsifier(code):
                errors.append(
                    "experiment.py labels a method or representation as SAE/"
                    "sparse-autoencoder evidence, but the implementation appears "
                    "to use non-learned TopK/threshold sparsification over dense "
                    "features instead of training or loading a learned autoencoder. "
                    "Implement/load a learned encoder-decoder representation, or "
                    "rename this as a sparse TopK feature baseline and do not claim "
                    "SAE/mechanistic sparse-autoencoder evidence."
                )

            if self._has_literal_score_scaling_variant(code, tree):
                errors.append(
                    "experiment.py implements one or more method variants by "
                    "multiplying existing scores by fixed constants. Ablations, "
                    "interventions, and baselines must run distinct code paths or "
                    "change data/model/features, not post-hoc rescale another "
                    "method's scores."
                )

            if self._claims_learned_representation_without_evidence(code):
                errors.append(
                    "experiment.py names a method or variant as SAE/activation/"
                    "mechanistic evidence, but the source does not show model "
                    "activation extraction or learned-representation training/"
                    "loading. Use honest feature-baseline names, or implement "
                    "the claimed learned representation with real activations "
                    "and trained/loaded weights."
                )

            if self._writes_only_nested_results_jsonl(code):
                errors.append(
                    "experiment.py writes the canonical raw metrics file as "
                    "`results/results.jsonl`. The auto-research pipeline expects "
                    "`experiment/results.jsonl` for stage validation and result "
                    "analysis. Write durable aggregate JSONL rows to "
                    "`SCRIPT_DIR / 'results.jsonl'`; use `results/` only for "
                    "auxiliary per-case CSVs, summaries, and figures."
                )

        return errors, warnings

    @staticmethod
    def _check_positional_probability_parsers(
        code: str,
        tree: ast.AST,
    ) -> List[str]:
        """Reject high-confidence unlabeled-number probability extraction.

        This intentionally targets only parser functions that combine a regex
        numeric scrape with positional indexing and no label/schema binding.
        General numeric analysis remains valid.
        """
        errors: List[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            name = node.name.lower()
            if not any(token in name for token in ("parse", "extract", "prob")):
                continue
            segment = ast.get_source_segment(code, node) or ""
            lowered = segment.lower()
            scraped_names: Set[str] = set()
            regex_patterns: List[str] = []
            for child in ast.walk(node):
                if not isinstance(child, (ast.Assign, ast.AnnAssign)):
                    continue
                value = child.value
                if not isinstance(value, ast.Call):
                    continue
                call_name = ValidateExperimentCodeTool._get_call_name(value)
                if call_name not in {"re.findall", "re.finditer"}:
                    continue
                pattern = (
                    value.args[0].value
                    if value.args and isinstance(value.args[0], ast.Constant)
                    and isinstance(value.args[0].value, str)
                    else ""
                )
                if not any(token in pattern for token in (r"\d", "[0-9]")):
                    continue
                regex_patterns.append(pattern)
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        scraped_names.add(target.id)
            positional_use = any(
                isinstance(child, ast.Subscript)
                and isinstance(child.value, ast.Name)
                and child.value.id in scraped_names
                and isinstance(child.slice, (ast.Constant, ast.Slice))
                for child in ast.walk(node)
            )
            probability_context = any(
                token in lowered for token in ("probability", "probabilities", "prob", "distribution")
            )
            structured_calls = {
                ValidateExperimentCodeTool._get_call_name(child)
                for child in ast.walk(node)
                if isinstance(child, ast.Call)
            }
            label_aware = (
                bool({"json.loads", "model_validate"} & structured_calls)
                or any(call_name.endswith(".model_validate") for call_name in structured_calls if call_name)
                or any("(?P<" in pattern for pattern in regex_patterns)
            )
            if scraped_names and positional_use and probability_context and not label_aware:
                errors.append(
                    f"Line {node.lineno}: probability parser `{node.name}` scrapes "
                    "unlabeled numbers and assigns them by position. Use a "
                    "schema/label-aware parser; unrelated numbers in explanatory "
                    "text must not become headline probabilities."
                )
        return errors

    @staticmethod
    def _writes_only_nested_results_jsonl(code: str) -> bool:
        nested_patterns = (
            r"\bRESULTS_DIR\s*/\s*['\"]results\.jsonl['\"]",
            r"os\.path\.join\(\s*RESULTS_DIR\s*,\s*['\"]results\.jsonl['\"]",
            r"\bresults_dir\s*/\s*['\"]results\.jsonl['\"]",
            r"os\.path\.join\(\s*results_dir\s*,\s*['\"]results\.jsonl['\"]",
        )
        has_nested = any(re.search(pattern, code) for pattern in nested_patterns)
        if not has_nested:
            return False
        canonical_patterns = (
            r"\bSCRIPT_DIR\s*/\s*['\"]results\.jsonl['\"]",
            r"os\.path\.join\(\s*SCRIPT_DIR\s*,\s*['\"]results\.jsonl['\"]",
            r"Path\(__file__\)[^\n;]*\)\s*/\s*['\"]results\.jsonl['\"]",
            r"Path\(__file__\)[^\n;]*\.parent\s*/\s*['\"]results\.jsonl['\"]",
        )
        has_canonical = any(
            re.search(pattern, code)
            for pattern in canonical_patterns
        )
        return not has_canonical

    @staticmethod
    def _claims_sae_without_training_or_loading(code: str, tree: ast.AST) -> bool:
        lower = code.lower()
        if "sae" not in lower and "sparse autoencoder" not in lower and "autoencoder" not in lower:
            return False
        random_projection_markers = (
            "standard_normal",
            "random.normal",
            "randn",
            "np.random",
            "default_rng",
        )
        has_random_projection = any(marker in lower for marker in random_projection_markers)
        if not has_random_projection:
            return False
        learned_markers = (
            ".backward(",
            "optimizer.step",
            ".fit(",
            "partial_fit(",
            "load_state_dict",
            "torch.load",
            "sae.from_pretrained",
            "autoencoder.from_pretrained",
            "sae_lens",
            "sparsify",
            "dictionary_learning",
            "trainer(",
            "train_autoencoder",
            "train_sae",
        )
        if any(marker in lower for marker in learned_markers):
            return False

        class_or_func_names = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                class_or_func_names.append(node.name.lower())
        return any("sae" in name or "autoencoder" in name for name in class_or_func_names)

    @staticmethod
    def _claims_sae_with_nonlearned_sparsifier(code: str) -> bool:
        lower = code.lower()
        if "sae" not in lower and "sparse autoencoder" not in lower and "autoencoder" not in lower:
            return False

        sparsifier_markers = (
            "argpartition",
            ".topk(",
            "torch.topk",
            "topk",
            "sparse_encode",
            "np.maximum",
            "torch.maximum",
            "zeros_like",
            "out[row",
            "out[",
        )
        if not any(marker in lower for marker in sparsifier_markers):
            return False

        # Model loading is not SAE loading. A claimed sparse-autoencoder
        # representation needs learned representation evidence of its own.
        learned_sae_markers = (
            ".backward(",
            "optimizer.step",
            "load_state_dict",
            "torch.load",
            "safetensors",
            "sae.from_pretrained",
            "autoencoder.from_pretrained",
            "sae_lens",
            "sparsify",
            "dictionary_learning",
            "trainer(",
            "train_autoencoder",
            "train_sae",
            "reconstruction_loss",
        )
        return not any(marker in lower for marker in learned_sae_markers)

    @staticmethod
    def _has_literal_score_scaling_variant(code: str, tree: ast.AST) -> bool:
        lower = code.lower()
        if not re.search(r"\b(ablation|intervention|baseline|variant|method)\b", lower):
            return False

        score_names = {"score", "scores", "metric", "metrics", "result", "results"}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if not any(
                isinstance(target, ast.Name) and target.id in score_names
                for target in node.targets
            ):
                continue
            value = node.value
            if not isinstance(value, ast.BinOp) or not isinstance(value.op, (ast.Mult, ast.Div)):
                continue
            sides = (value.left, value.right)
            has_score_ref = any(
                isinstance(side, ast.Name) and side.id in score_names
                for side in sides
            )
            has_literal_constant = any(
                isinstance(side, ast.Constant)
                and isinstance(side.value, (int, float))
                and side.value not in {0, 1}
                for side in sides
            )
            if has_score_ref and has_literal_constant:
                return True
        return False

    @staticmethod
    def _claims_learned_representation_without_evidence(code: str) -> bool:
        lower = code.lower()
        # Only flag terms that specifically assert mechanistic-interpretability /
        # learned-representation evidence. Generic modeling terms such as
        # "hidden_state" (POMDP/game-theory private state, RNN/HMM latent state,
        # simulation private information) are intentionally NOT markers here: they
        # are unrelated to model-activation extraction and caused false positives
        # that hard-blocked legitimate simulation/RL experiments.
        claim_markers = (
            "dg_sae",
            "sae_",
            "_sae",
            "sparse autoencoder",
            "activation_probe",
            "mechanistic",
            "circuit",
        )
        if not any(marker in lower for marker in claim_markers):
            return False
        evidence_markers = (
            "hidden_states",
            "output_hidden_states",
            "register_forward_hook",
            "autoprocessor",
            "automodel",
            "from_pretrained",
            "sae_lens",
            "sparsify",
            "load_state_dict",
            "torch.load",
            ".backward(",
            "optimizer.step",
            "train_sae",
            "train_autoencoder",
        )
        return not any(marker in lower for marker in evidence_markers)

    @classmethod
    def _check_gpu_launcher_safety(
        cls,
        directory: Path,
        py_files: List[Path],
        launcher_files: List[Path],
    ) -> List[str]:
        """Reject GPU orchestration that lacks binding, progress, or caps.

        The check is deliberately primitive and framework-level: if generated
        experiment code launches child GPU work, each child must be bound with
        CUDA_VISIBLE_DEVICES, the batch must expose progress, and there must be
        a timeout/deadline path. This prevents hand-rolled matrix launchers
        from silently stacking many GPU jobs on one device for hours.
        """
        errors: List[str] = []
        progress_markers = ("progress_file", "progress.json", '"done"', "'done'", '"failed"', "'failed'")
        timeout_markers = (
            "timeout=",
            ".wait(timeout",
            ".communicate(timeout",
            "deadline",
            "max_runtime",
            "time_limit",
            "kill(",
            "terminate(",
        )
        for path in py_files:
            try:
                code = path.read_text(encoding="utf-8")
                tree = ast.parse(code)
            except Exception:
                continue
            lower = code.lower()
            if cls._looks_like_gpu_launcher(code, tree):
                if "cuda_visible_devices" not in lower:
                    errors.append(
                        f"{path}: GPU subprocess launcher does not bind child "
                        "processes with CUDA_VISIBLE_DEVICES. Use a small scheduler "
                        "that owns per-GPU slots/locks and passes a per-child env "
                        "mapping so concurrent cells cannot pile onto the same GPU."
                    )
                if not any(marker in lower for marker in timeout_markers):
                    errors.append(
                        f"{path}: GPU subprocess launcher lacks a visible per-cell "
                        "timeout/deadline/termination path. Long-running cells must "
                        "have a bounded runtime and cleanup path before execution."
                    )
                if not any(marker in lower for marker in progress_markers):
                    errors.append(
                        f"{path}: GPU subprocess launcher lacks a machine-readable "
                        "progress file with success/failure counts. Write fields "
                        "such as completed_success, completed_failed, pending, "
                        "active, and elapsed_s so the framework can distinguish "
                        "real progress from heartbeat rewrites."
                    )
            # Idle-GPU scheduling anti-patterns. These run for any GPU-relevant
            # subprocess script, not only orchestration-marker launchers,
            # because the fake-parallel blocking loop frequently lacks those
            # markers and would otherwise slip past the gate above.
            if "cuda_visible_devices" in lower or re.search(
                r"\b(cuda|gpu|nvidia-smi|torchrun|accelerate|deepspeed)\b", lower
            ):
                sequential_err = cls._check_sequential_gpu_loop(code, tree)
                if sequential_err:
                    errors.append(f"{path}: {sequential_err}")
                wave_err = cls._check_barrier_wave_gpu_loop(code, tree)
                if wave_err:
                    errors.append(f"{path}: {wave_err}")

        for path in launcher_files:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            lower = text.lower()
            launches_gpu = re.search(r"\b(cuda|gpu|nvidia-smi)\b", lower) and re.search(
                r"\b(python|torchrun|accelerate|deepspeed)\b",
                lower,
            )
            if not launches_gpu:
                continue
            if "cuda_visible_devices" not in lower:
                errors.append(
                    f"{path}: shell GPU launcher starts Python GPU work without "
                    "CUDA_VISIBLE_DEVICES binding. Bind each child process to "
                    "an explicit visible device or call a validated Python "
                    "scheduler that does so."
                )
            if re.search(r"[;&]\s*$", text, flags=re.MULTILINE) and not any(
                marker in lower for marker in ("wait -n", "timeout ", "trap ", "kill ")
            ):
                errors.append(
                    f"{path}: shell GPU launcher backgrounds work without a "
                    "visible wait/timeout/cleanup policy. Add bounded waits and "
                    "failure accounting before execution."
                )
        return errors

    @classmethod
    def _looks_like_gpu_launcher(cls, code: str, tree: ast.AST) -> bool:
        lower = code.lower()
        if not re.search(r"\b(cuda|gpu|nvidia-smi|torchrun|accelerate|deepspeed)\b", lower):
            return False
        launcher_calls = {
            "subprocess.Popen",
            "subprocess.run",
            "subprocess.call",
            "subprocess.check_call",
            "subprocess.check_output",
        }
        has_child_launch = any(
            isinstance(node, ast.Call)
            and (cls._get_call_name(node) in launcher_calls)
            for node in ast.walk(tree)
        )
        orchestration_markers = (
            "threadpoolexecutor",
            "processpoolexecutor",
            "multiprocessing",
            "queue(",
            "active_jobs",
            "pending",
            "cells",
            "matrix",
        )
        return has_child_launch and any(marker in lower for marker in orchestration_markers)

    @staticmethod
    def _iter_loops(tree: ast.AST) -> List[ast.AST]:
        """Return every ``for``/``while`` node in the tree (any nesting)."""
        return [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.For, ast.While, ast.AsyncFor))
        ]

    @staticmethod
    def _loop_drains_all_children(loop: ast.AST) -> bool:
        """True when the loop body joins a COLLECTION of child handles.

        A nested loop or comprehension that calls ``.wait()`` /
        ``.communicate()`` / ``.result()`` over a set of handles is the "wait
        for the whole wave" barrier shape. A single ``proc.wait()`` that is not
        iterated over a collection does not count, so a correct final drain
        after a work-stealing pool is not matched. ``.join()`` is intentionally
        excluded — it collides with ``str.join`` / ``os.path.join`` /
        ``Thread.join`` and would false-positive.
        """
        drain_attrs = {"wait", "communicate", "result"}

        def has_drain_call(node: ast.AST) -> bool:
            return any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr in drain_attrs
                for n in ast.walk(node)
            )

        for inner in ast.walk(loop):
            if inner is loop:
                continue
            if isinstance(inner, (ast.For, ast.While, ast.AsyncFor)) and has_drain_call(inner):
                return True
            if isinstance(inner, (ast.ListComp, ast.SetComp, ast.GeneratorExp)) and has_drain_call(inner):
                return True
        return False

    @staticmethod
    def _loop_rotates_cuda_visible_devices(loop: ast.AST) -> bool:
        """True if the loop assigns CUDA_VISIBLE_DEVICES to a NON-constant value.

        A rotating assignment (``str(i % G)``, ``gpu_ids[i]``, ``str(gid)``, …)
        signals a multi-GPU sweep. A constant assignment (``= "0"``) is
        intentional single-GPU sequential work and must NOT be flagged as fake
        parallelism.
        """
        for node in ast.walk(loop):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not isinstance(target, ast.Subscript):
                    continue
                key = target.slice
                if isinstance(key, ast.Index):  # Python < 3.9
                    key = key.value
                if (
                    isinstance(key, ast.Constant)
                    and str(key.value) == "CUDA_VISIBLE_DEVICES"
                    and not isinstance(node.value, ast.Constant)
                ):
                    return True
        return False

    @classmethod
    def _check_sequential_gpu_loop(cls, code: str, tree: ast.AST) -> Optional[str]:
        """Detect fake parallelism in a GPU sweep launcher.

        A BLOCKING subprocess call (``subprocess.run`` / ``call`` /
        ``check_call`` / ``check_output``) inside a loop that rotates
        ``CUDA_VISIBLE_DEVICES``, with no concurrent launch, only ever keeps
        ONE GPU busy: the blocking call waits for each child to exit before the
        next device is assigned, so the rotation is cosmetic.
        """
        for loop in cls._iter_loops(tree):
            segment = ast.get_source_segment(code, loop) or ""
            seg_lower = segment.lower()
            if "cuda_visible_devices" not in seg_lower:
                continue
            if any(marker in seg_lower for marker in GPU_CONCURRENT_LAUNCH_MARKERS):
                continue
            if not cls._loop_rotates_cuda_visible_devices(loop):
                # Constant CUDA_VISIBLE_DEVICES = intentional single-GPU
                # sequential work, not a fake-parallel multi-GPU sweep.
                continue
            has_blocking = any(
                isinstance(node, ast.Call)
                and cls._get_call_name(node) in GPU_BLOCKING_SUBPROCESS_CALLS
                for node in ast.walk(loop)
            )
            if has_blocking:
                return (
                    f"line {getattr(loop, 'lineno', '?')}: GPU launcher runs "
                    "children with a BLOCKING subprocess call (subprocess.run/"
                    "call/check_call/check_output) inside a loop that rotates "
                    "CUDA_VISIBLE_DEVICES. The call blocks until each child "
                    "exits, so only ONE GPU is ever busy and the remaining "
                    "devices idle for the whole sweep. Launch children "
                    "concurrently \u2014 subprocess.Popen (non-blocking) or "
                    "ProcessPoolExecutor(max_workers=G) \u2014 and start the "
                    "next pending config on each GPU as soon as its child exits."
                )
        return None

    @classmethod
    def _check_barrier_wave_gpu_loop(cls, code: str, tree: ast.AST) -> Optional[str]:
        """Detect fixed "wave"/barrier GPU scheduling.

        A loop that launches a batch of concurrent children and then waits for
        ALL of them before the next iteration idles every freed GPU until the
        slowest child in the wave finishes. Skipped when the launcher shows a
        dynamic-refill signal (work-stealing pool, poll-and-relaunch loop, or
        ``wait -n``), which keeps the pool saturated.
        """
        lower = code.lower()
        if any(marker in lower for marker in GPU_DYNAMIC_REFILL_MARKERS):
            return None
        for loop in cls._iter_loops(tree):
            segment = ast.get_source_segment(code, loop) or ""
            seg_lower = segment.lower()
            launches_concurrently = (
                "popen" in seg_lower
                or ".submit(" in seg_lower
                or "apply_async" in seg_lower
            )
            if not launches_concurrently:
                continue
            if cls._loop_drains_all_children(loop):
                return (
                    f"line {getattr(loop, 'lineno', '?')}: GPU launcher "
                    "schedules in fixed waves \u2014 it launches a batch of "
                    "children and then waits for ALL of them (a loop or "
                    "comprehension over .wait()/.communicate()/.result()) before "
                    "starting the next batch. One slow straggler idles every "
                    "other GPU until the wave ends. Schedule dynamically: keep "
                    "an active set and launch a replacement as soon as any "
                    "single child exits (e.g. concurrent.futures.as_completed "
                    "or a poll-and-relaunch loop)."
                )
        return None

    @classmethod
    def _check_unhandled_external_dataset_calls(cls, tree: ast.AST) -> List[str]:
        """Require generated dataset download/probe calls to be recoverable.

        Experiment scripts often rely on remote dataset registries. Those calls
        can fail for ordinary reasons: gated repositories, missing configs,
        renamed splits, temporary network errors, or schema changes. Treating
        such calls as infallible causes the agent to enter run-fix-run loops.
        This check is intentionally provider-agnostic at the policy level but
        currently recognizes the Hugging Face `datasets` entry points Copanion
        commonly generates.
        """
        risky_calls = {"load_dataset", "datasets.load_dataset", "get_dataset_config_names"}
        errors: List[str] = []

        def wrapper_protects_callbacks(call_name: str) -> bool:
            return bool(
                call_name
                and re.search(r"(try|safe|fallback|recover)", call_name, flags=re.IGNORECASE)
            )

        def walk(node: ast.AST, try_depth: int, protected_depth: int) -> None:
            if isinstance(node, ast.Try):
                for child in node.body:
                    walk(child, try_depth + 1, protected_depth)
                for handler in node.handlers:
                    walk(handler, try_depth, protected_depth)
                for child in node.orelse:
                    walk(child, try_depth, protected_depth)
                for child in node.finalbody:
                    walk(child, try_depth, protected_depth)
                return

            if isinstance(node, ast.Call):
                call_name = cls._get_call_name(node)
                if call_name in risky_calls and try_depth <= 0 and protected_depth <= 0:
                    errors.append(
                        f"Line {getattr(node, 'lineno', '?')}: external dataset call "
                        f"`{call_name}` is not inside try/except. Dataset downloads "
                        "and probes must handle gated datasets, missing configs/splits, "
                        "network errors, and empty results before execution; add a "
                        "concrete fallback path or skip-with-metadata behavior."
                    )
                child_protected_depth = protected_depth + 1 if wrapper_protects_callbacks(call_name) else protected_depth
                for child in ast.iter_child_nodes(node):
                    walk(child, try_depth, child_protected_depth)
                return

            for child in ast.iter_child_nodes(node):
                walk(child, try_depth, protected_depth)

        walk(tree, 0, 0)
        return errors

    @classmethod
    def _check_external_dataset_hard_failures(cls, code: str, tree: ast.AST) -> List[str]:
        """Reject external dataset loaders that still abort the whole run.

        A try/except wrapper is only useful if the generated script can recover
        when a remote dataset is gated, renamed, empty, or temporarily
        unavailable. Catching the exception and raising ``RuntimeError`` after
        all variants fail recreates the same brittle E2E behavior, just one
        stack frame later. This check is intentionally generic: it looks for
        external dataset calls plus hard-fail raises in dataset-loader
        functions unless the source also contains an explicit nonfatal
        skip/unavailable/fallback path.
        """
        risky_calls = {"load_dataset", "datasets.load_dataset", "get_dataset_config_names"}
        if not any(
            isinstance(node, ast.Call) and cls._get_call_name(node) in risky_calls
            for node in ast.walk(tree)
        ):
            return []

        lower = code.lower()
        nonfatal_markers = (
            "skip",
            "skipped",
            "unavailable",
            "nonfatal",
            "synthetic",
            "fallback_examples",
            "fallback_records",
            "fallback_rows",
            '"status"',
            "'status'",
            '"available"',
            "'available'",
        )
        has_nonfatal_path = any(marker in lower for marker in nonfatal_markers)

        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        def called_function_names(node: ast.AST) -> Set[str]:
            names: Set[str] = set()
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    name = cls._get_call_name(child)
                    if not name:
                        continue
                    names.add(name.split(".")[-1])
            return names

        external_funcs: Set[str] = set()
        for name, node in functions.items():
            if any(
                isinstance(child, ast.Call) and cls._get_call_name(child) in risky_calls
                for child in ast.walk(node)
            ):
                external_funcs.add(name)

        changed = True
        while changed:
            changed = False
            for name, node in functions.items():
                if name in external_funcs:
                    continue
                if called_function_names(node) & external_funcs:
                    external_funcs.add(name)
                    changed = True

        loader_name_re = re.compile(
            r"(load|download|dataset|probe|fetch|materiali[sz]e|prepare)",
            flags=re.IGNORECASE,
        )

        errors: List[str] = []
        for name in sorted(external_funcs):
            if not loader_name_re.search(name):
                continue
            node = functions.get(name)
            if node is None:
                continue
            for child in ast.walk(node):
                if not isinstance(child, ast.Raise):
                    continue
                if not cls._raise_looks_like_external_data_hard_fail(child):
                    continue
                if has_nonfatal_path:
                    continue
                errors.append(
                    f"Line {getattr(child, 'lineno', '?')}: external dataset loader "
                    f"`{name}` can hard-fail after remote data errors. Generated "
                    "experiment data loaders must not abort the whole stage when "
                    "a remote dataset is gated, renamed, missing, empty, or "
                    "temporarily unavailable. Write skip/unavailable metadata or "
                    "use a concrete local/synthetic fallback before execution."
                )
        return errors

    @staticmethod
    def _raise_looks_like_external_data_hard_fail(node: ast.Raise) -> bool:
        exc = node.exc
        if exc is None:
            return True
        def expr_name(expr: ast.AST) -> str:
            parts: List[str] = []
            while isinstance(expr, ast.Attribute):
                parts.append(expr.attr)
                expr = expr.value
            if isinstance(expr, ast.Name):
                parts.append(expr.id)
            parts.reverse()
            return ".".join(parts)

        if isinstance(exc, ast.Call):
            name = expr_name(exc.func)
            if name in {"RuntimeError", "Exception", "SystemExit"}:
                return True
        if isinstance(exc, ast.Name) and exc.id in {"RuntimeError", "Exception", "SystemExit"}:
            return True
        return False

    @classmethod
    def _check_tuple_unpacked_return_shapes(cls, tree: ast.AST) -> List[str]:
        """Catch generated helpers whose return shape disagrees with callers.

        A common LLM bug is:

        ``ds, errors = safe_load_dataset(...)`` while ``safe_load_dataset``
        returns ``load_dataset(...)`` on success and ``(None, errors)`` on
        failure. Static syntax validation passes, then execution crashes with
        ``ValueError: too many values to unpack``. This check stays generic by
        only flagging local functions that are tuple/list-unpacked by callers
        and have an incompatible return path.
        """
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        if not functions:
            return []

        expected_unpacks: Dict[str, Set[int]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if not isinstance(node.value, ast.Call):
                continue
            call_name = cls._get_call_name(node.value)
            if not call_name:
                continue
            func_name = call_name.split(".")[-1]
            if func_name not in functions:
                continue
            for target in node.targets:
                if isinstance(target, (ast.Tuple, ast.List)):
                    expected_unpacks.setdefault(func_name, set()).add(len(target.elts))

        if not expected_unpacks:
            return []

        def local_returns(func: ast.AST) -> List[ast.Return]:
            returns: List[ast.Return] = []

            class Visitor(ast.NodeVisitor):
                def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
                    if node is func:
                        self.generic_visit(node)

                def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:  # noqa: N802
                    if node is func:
                        self.generic_visit(node)

                def visit_Lambda(self, node: ast.Lambda) -> None:  # noqa: N802
                    return

                def visit_Return(self, node: ast.Return) -> None:  # noqa: N802
                    returns.append(node)

            Visitor().visit(func)
            return returns

        errors: List[str] = []
        for func_name, expected_lengths in sorted(expected_unpacks.items()):
            func = functions[func_name]
            tuple_lengths: Set[int] = set()
            non_tuple_lines: List[int] = []
            for ret in local_returns(func):
                value = ret.value
                if isinstance(value, (ast.Tuple, ast.List)):
                    tuple_lengths.add(len(value.elts))
                else:
                    non_tuple_lines.append(getattr(ret, "lineno", 0))

            incompatible_lengths = sorted(
                length for length in tuple_lengths if length not in expected_lengths
            )
            if incompatible_lengths or (tuple_lengths and non_tuple_lines):
                details: List[str] = []
                if incompatible_lengths:
                    details.append(
                        f"tuple lengths {incompatible_lengths} but callers unpack "
                        f"{sorted(expected_lengths)} value(s)"
                    )
                if non_tuple_lines:
                    details.append(
                        "non-tuple return path(s) at line(s) "
                        f"{[line for line in non_tuple_lines if line]}"
                    )
                errors.append(
                    f"Function `{func_name}` is unpacked as a tuple/list by callers, "
                    f"but has inconsistent return shape: {'; '.join(details)}. "
                    "Return the same tuple/list arity on every path or change callers "
                    "to handle the returned object explicitly."
                )
        return errors

    @classmethod
    def _check_matrix_compatibility(cls, directory: Path) -> List[str]:
        """Check that a generated experiment matrix can call experiment.py.

        This is intentionally structural: if experiment.py declares literal
        choices such as VALID_DATASETS or VALID_METHODS, matrix values for the
        corresponding axes should be accepted by those choices. It catches
        common generated-code drift where planning writes a matrix with stale
        dataset/method names and code generation later changes argparse choices.
        """
        experiment_py = directory / "experiment.py"
        matrix_json = directory / "matrix.json"
        if not experiment_py.is_file() or not matrix_json.is_file():
            return []

        try:
            code = experiment_py.read_text(encoding="utf-8")
            tree = ast.parse(code)
        except Exception as exc:
            return [f"{matrix_json}: cannot inspect experiment.py for matrix compatibility: {exc}"]

        choices = cls._extract_literal_choice_sets(tree)
        if not choices:
            return []

        try:
            matrix = json.loads(matrix_json.read_text(encoding="utf-8"))
        except Exception as exc:
            return [f"{matrix_json}: invalid JSON matrix: {exc}"]
        cells = matrix.get("cells") if isinstance(matrix, dict) else None
        if not isinstance(cells, list):
            return [f"{matrix_json}: matrix must contain a list field named 'cells'"]

        errors: List[str] = []
        for key in ("model", "dataset", "method", "condition", "variant", "baseline"):
            bad = sorted(
                {
                    str(cell.get(key, ""))
                    for cell in cells
                    if isinstance(cell, dict)
                    and cls._looks_like_placeholder_value(str(cell.get(key, "")))
                }
            )
            if bad:
                errors.append(
                    f"{matrix_json}: {key} contains placeholder/unresolved values "
                    f"{bad[:5]}. Resolve to concrete runnable identifiers or remove "
                    "those cells before experiment execution."
                )

        axis_to_choices = {
            "dataset": choices.get("datasets"),
            "method": choices.get("methods"),
            "variant": choices.get("methods"),
            "baseline": choices.get("methods"),
        }
        for axis, valid_values in axis_to_choices.items():
            if not valid_values:
                continue
            invalid = sorted(
                {
                    str(cell.get(axis))
                    for cell in cells
                    if isinstance(cell, dict)
                    and axis in cell
                    and str(cell.get(axis)) not in valid_values
                }
            )
            if invalid:
                errors.append(
                    f"{matrix_json}: {axis} values {invalid[:8]} are not accepted "
                    f"by experiment.py choices {sorted(valid_values)[:12]}."
                )

        # Many generated matrices use "condition" as the method axis. Only
        # enforce this when the condition values look method-like, so ordinary
        # prompt/data conditions remain valid for non-method matrices.
        valid_methods = choices.get("methods")
        if valid_methods:
            condition_values = [
                str(cell.get("condition"))
                for cell in cells
                if isinstance(cell, dict) and cell.get("condition") is not None
            ]
            if condition_values and cls._condition_values_look_like_methods(condition_values):
                invalid_conditions = sorted(
                    {value for value in condition_values if value not in valid_methods}
                )
                if invalid_conditions:
                    errors.append(
                        f"{matrix_json}: condition appears to be the method axis, "
                        f"but values {invalid_conditions[:8]} are not accepted by "
                        f"experiment.py method choices {sorted(valid_methods)[:12]}."
                    )
        return errors

    @classmethod
    def _check_launcher_resume_integrity(cls, directory: Path) -> List[str]:
        """Check resumable experiment launchers for silent partial-run reuse.

        Generated experiment launchers often do a pilot/smoke run first and
        then a full matrix. If the resume key ignores the requested sample
        budget, a tiny pilot row can be mistaken for a completed full run. The
        check is structural and applies to Python launcher scripts under the
        validated experiment directory, not just a single blessed filename.
        """
        errors: List[str] = []
        ignored_parts = {
            "data",
            "datasets",
            "external",
            "third_party",
            "tmp",
            "venv",
            ".venv",
            "__pycache__",
        }
        launcher_name_re = re.compile(
            r"^(run|launch|sweep|eval|evaluate|experiment_runner).*\.py$"
        )
        for launcher in sorted(directory.rglob("*.py")):
            if launcher.name == "experiment.py":
                continue
            try:
                rel_parts = launcher.relative_to(directory).parts
            except Exception:
                rel_parts = launcher.parts
            if any(
                part in ignored_parts or part.endswith("_cache")
                for part in rel_parts
            ):
                continue
            try:
                code = launcher.read_text(encoding="utf-8")
            except Exception as exc:
                errors.append(f"{launcher}: cannot inspect launcher integrity: {exc}")
                continue

            lower = code.lower()
            is_launcher = (
                bool(launcher_name_re.match(launcher.name))
                and "experiment.py" in lower
                and "subprocess." in lower
            )
            # Historical launchers were usually called run_matrix.py, but
            # generated agents also create names like run_experiments_fg.py.
            # If a script shells out to experiment.py, it is a launcher even
            # when it uses a novel filename.
            if not is_launcher:
                continue

            has_matrix_loop = any(
                marker in lower
                for marker in (
                    "for model in",
                    "for method in",
                    "for seed in",
                    "for dataset in",
                    "for i,",
                    "enumerate(jobs",
                    "for job in jobs",
                    "itertools.product",
                )
            )
            has_progress_signal = (
                "progress.json" in lower
                or "progress_path" in lower
                or "write_progress" in lower
            )
            if has_matrix_loop and not has_progress_signal:
                errors.append(
                    f"{launcher}: experiment launcher runs a matrix via subprocess "
                    "but never updates progress.json. Long-running launchers must "
                    "atomically write progress with done/total/label before launch, "
                    "while each child is running, and after each child exits so "
                    "wait monitors and stage validators cannot be fooled by stale "
                    "progress from an earlier run."
                )
            if re.search(r"open\([^)]*run_log[^)]*,\s*['\"]w['\"]", code):
                errors.append(
                    f"{launcher}: launcher truncates the run log at start. "
                    "Long experiment launchers should append durable logs or use "
                    "a versioned log file so interrupted runs can be diagnosed "
                    "and resumed."
                )
            if has_matrix_loop and "results.jsonl" in lower:
                destructive_results = (
                    re.search(r"open\([^)]*results[^)]*,\s*['\"]w['\"]", code)
                    or "unlink()" in lower
                    or "remove(results" in lower
                    or "results.unlink" in lower
                )
                if destructive_results:
                    errors.append(
                        f"{launcher}: launcher destructively clears results before "
                        "running a matrix. Append durable rows and resume missing "
                        "cells instead of deleting partial results."
                    )
            if (
                has_matrix_loop
                and "results.jsonl" in lower
                and not any(
                    marker in lower
                    for marker in ("completed", "seen_keys", "resume", "skip existing")
                )
            ):
                errors.append(
                    f"{launcher}: launcher writes/uses results.jsonl but shows no "
                    "resume logic. Read existing result rows and skip already "
                    "completed cells, or write a new explicitly versioned results "
                    "file for intentional clean reruns."
                )

            if "results_path" in lower and "completed_keys" in lower and "max_examples" in lower:
                sample_budget_markers = (
                    "row.get('num_examples'",
                    'row.get("num_examples"',
                    "row['num_examples']",
                    'row["num_examples"]',
                    "row.get('max_examples'",
                    'row.get("max_examples"',
                    "row['max_examples']",
                    'row["max_examples"]',
                )
                if not any(marker in code for marker in sample_budget_markers):
                    errors.append(
                        f"{launcher}: resumable completion keys appear to ignore "
                        "`num_examples`/`max_examples` even though the launcher varies "
                        "sample budget. Include sample budget in the completed-cell key "
                        "or compare it before skipping a matrix job, otherwise smoke-test "
                        "rows can be mistaken for full experiment runs."
                    )

            if has_progress_signal and (
                "subprocess.popen" in lower or "subprocess.run" in lower
            ):
                try:
                    tree = ast.parse(code)
                except SyntaxError:
                    tree = None

                def stmt_calls_name(stmt: ast.AST, name: str) -> bool:
                    for child in ast.walk(stmt):
                        if not isinstance(child, ast.Call):
                            continue
                        call_name = cls._get_call_name(child)
                        if call_name and call_name.split(".")[-1] == name:
                            return True
                    return False

                has_unconditional_initial_progress = False
                missing_loop_launch_progress = False
                blocks_on_wait_without_polling_heartbeat = False
                uses_wave_barrier_scheduling = False
                if tree is not None:
                    for node in ast.walk(tree):
                        if not isinstance(node, ast.FunctionDef) or node.name != "main":
                            continue
                        calls = [
                            cls._get_call_name(child)
                            for child in ast.walk(node)
                            if isinstance(child, ast.Call)
                        ]
                        has_blocking_wait = any(
                            call_name and call_name.split(".")[-1] == "wait"
                            for call_name in calls
                        )
                        has_blocking_run = any(
                            call_name and call_name == "subprocess.run"
                            for call_name in calls
                        )
                        has_poll_loop = any(
                            call_name and call_name.split(".")[-1] == "poll"
                            for call_name in calls
                        )
                        if (has_blocking_wait or has_blocking_run) and not has_poll_loop:
                            blocks_on_wait_without_polling_heartbeat = True
                        if (
                            ("n_gpus" in lower or "max_workers" in lower or "concurrency" in lower)
                            and "procs" in lower
                            and ("zip(procs" in lower or "for p in procs" in lower)
                            and ("wave" in lower or "range(0, total" in lower)
                        ):
                            uses_wave_barrier_scheduling = True
                        for stmt in node.body:
                            if stmt_calls_name(stmt, "Popen") or stmt_calls_name(stmt, "run"):
                                break
                            if (
                                isinstance(stmt, ast.Expr)
                                and isinstance(stmt.value, ast.Call)
                                and cls._get_call_name(stmt.value)
                                and cls._get_call_name(stmt.value).split(".")[-1] == "write_progress"
                            ):
                                has_unconditional_initial_progress = True
                                break
                        for loop in ast.walk(node):
                            if not isinstance(loop, (ast.For, ast.While)):
                                continue
                            first_popen_index = None
                            for index, stmt in enumerate(loop.body):
                                if isinstance(stmt, (ast.For, ast.While)):
                                    continue
                                if stmt_calls_name(stmt, "Popen") or stmt_calls_name(stmt, "run"):
                                    first_popen_index = index
                                    break
                            if first_popen_index is None:
                                continue
                            has_progress_before_launch = any(
                                not isinstance(stmt, (ast.For, ast.While))
                                and stmt_calls_name(stmt, "write_progress")
                                for stmt in loop.body[:first_popen_index]
                            )
                            if not has_progress_before_launch:
                                missing_loop_launch_progress = True
                                break

                if not has_unconditional_initial_progress:
                    errors.append(
                        f"{launcher}: background launcher should initialize progress "
                        "before starting subprocesses. Write a progress file with "
                        "`done=0`, `total`, and a label before the first `Popen` so "
                        "watchdogs can distinguish active work from a stalled launch."
                    )
                if missing_loop_launch_progress:
                    errors.append(
                        f"{launcher}: long-running launcher should update progress "
                        "before each subprocess launch inside matrix loops. Write a "
                        "`running ...` heartbeat with the current job label before "
                        "`Popen`, then update again when the child exits, so monitors "
                        "do not mistake active long cells for hung jobs."
                    )
                if blocks_on_wait_without_polling_heartbeat:
                    errors.append(
                        f"{launcher}: launcher blocks on `wait()` without a polling "
                        "heartbeat loop. For long-running child processes, poll the "
                        "child periodically and refresh `progress.json` while it is "
                        "still running, then record the final status after exit."
                    )
                if uses_wave_barrier_scheduling:
                    errors.append(
                        f"{launcher}: launcher appears to use fixed wave/barrier "
                        "scheduling for multiple GPU or worker slots. Refill freed "
                        "slots dynamically as child processes finish; otherwise one "
                        "slow straggler can leave other GPUs idle until the whole wave "
                        "completes."
                    )
        return errors

    @classmethod
    def _check_shell_launcher_integrity(cls, directory: Path) -> List[str]:
        """Check shell experiment launchers for destructive or opaque runs.

        Generated agents sometimes write ``run_matrix.sh`` instead of a Python
        launcher. These scripts still need durable, resumable behavior: partial
        results must not be deleted on restart, and progress should exist
        before the first long-running experiment command starts.
        """
        errors: List[str] = []
        ignored_parts = {
            "data",
            "datasets",
            "external",
            "third_party",
            "tmp",
            "venv",
            ".venv",
            "__pycache__",
        }
        for launcher in sorted(directory.rglob("run_matrix.sh")):
            try:
                rel_parts = launcher.relative_to(directory).parts
            except Exception:
                rel_parts = launcher.parts
            if any(
                part in ignored_parts or part.endswith("_cache")
                for part in rel_parts
            ):
                continue
            try:
                code = launcher.read_text(encoding="utf-8")
            except Exception as exc:
                errors.append(f"{launcher}: cannot inspect shell launcher integrity: {exc}")
                continue

            if re.search(r"(?m)^\s*(?::\s*>\s*|>\s*)[\"']?results\.jsonl[\"']?\s*$", code) or re.search(
                r"(?m)^\s*(?:rm\s+-f|truncate\s+-s\s+0)\s+[\"']?results\.jsonl[\"']?", code
            ):
                errors.append(
                    f"{launcher}: matrix launcher destructively clears results.jsonl. "
                    "Long-running experiment launchers must append durable rows and "
                    "resume missing cells instead of deleting partial results."
                )

            if "progress.json" in code and "experiment.py" in code:
                first_progress = code.find("progress.json")
                first_experiment = -1
                for match in re.finditer(r"experiment\.py", code):
                    line_start = code.rfind("\n", 0, match.start()) + 1
                    line = code[line_start: code.find("\n", match.start()) if "\n" in code[match.start():] else len(code)]
                    stripped = line.strip()
                    # Ignore variable definitions and comments such as
                    # PY='conda run ... experiment.py'. They do not launch
                    # work; the first actual command may appear later via $PY.
                    if not stripped or stripped.startswith("#"):
                        continue
                    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", stripped):
                        continue
                    first_experiment = match.start()
                    break
                if first_experiment >= 0 and (first_progress < 0 or first_progress > first_experiment):
                    errors.append(
                        f"{launcher}: shell matrix launcher should initialize progress.json "
                        "before the first experiment.py command so monitors can distinguish "
                        "active work from a stalled launch."
                    )
        return errors

    @staticmethod
    def _check_sibling_script_shadowing(directory: Path) -> List[str]:
        """Catch path drift where a sibling script shadows a validated dir.

        If code generation validates ``foo/`` but also writes ``foo.py`` next
        to it, the canonical script may be split between two locations. That
        lets a tiny wrapper inside ``foo/`` pass validation while the real code
        sits outside the directory that downstream stages execute from or
        validate. The rule is structural and intentionally not tied to a
        specific task name.
        """
        sibling = directory.parent / f"{directory.name}.py"
        if not sibling.is_file():
            return []
        inner_scripts = sorted(directory.glob("*.py"))
        if not inner_scripts:
            return []
        sibling_size = sibling.stat().st_size
        largest_inner = max((p.stat().st_size for p in inner_scripts), default=0)
        if sibling_size <= max(512, largest_inner * 2):
            return []
        return [
            f"{directory}: possible script path shadowing: sibling file "
            f"`{sibling.name}` ({sibling_size} bytes) is much larger than "
            f"Python file(s) inside validated directory `{directory.name}/` "
            f"(largest {largest_inner} bytes). Move the canonical executable "
            "script into the validated directory or validate the parent "
            "directory; do not use a small wrapper to execute code outside the "
            "validated tree."
        ]

    @staticmethod
    def _extract_literal_choice_sets(tree: ast.AST) -> Dict[str, Set[str]]:
        choices: Dict[str, Set[str]] = {}
        name_map = {
            "valid_datasets": "datasets",
            "datasets": "datasets",
            "valid_methods": "methods",
            "methods": "methods",
            "valid_conditions": "conditions",
            "conditions": "conditions",
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            names = [
                target.id.lower()
                for target in node.targets
                if isinstance(target, ast.Name)
            ]
            matched = [name_map[name] for name in names if name in name_map]
            if not matched:
                continue
            try:
                value = ast.literal_eval(node.value)
            except Exception:
                continue
            if not isinstance(value, (set, list, tuple)):
                continue
            strings = {str(item) for item in value if isinstance(item, str)}
            for key in matched:
                if strings:
                    choices.setdefault(key, set()).update(strings)
        return choices

    @staticmethod
    def _looks_like_placeholder_value(value: str) -> bool:
        if not value:
            return False
        lower = value.lower()
        return bool(
            re.search(r"<[^>]+>", value)
            or re.search(
                r"\b(todo|tbd|placeholder|replace[_ -]?me|dummy|example|"
                r"public_[a-z0-9_]*_or_[a-z0-9_]*|[a-z0-9_]+_or_[a-z0-9_]+)\b",
                lower,
            )
        )

    @staticmethod
    def _condition_values_look_like_methods(values: List[str]) -> bool:
        if not values:
            return False
        markers = {
            "method",
            "baseline",
            "probe",
            "detector",
            "ablation",
            "intervention",
            "sae",
            "dense",
            "sparse",
            "embedding",
            "drift",
            "full",
            "control",
            "variant",
            "approach",
        }
        methodish = 0
        for value in values:
            tokens = {token for token in re.split(r"[^a-z0-9]+", value.lower()) if token}
            if tokens & markers or any(token.startswith("no") for token in tokens):
                methodish += 1
        return methodish >= max(2, len(values) // 2)

    @staticmethod
    def _check_fstring_backslash_compat(code: str) -> List[str]:
        """Catch f-string expression forms that fail on Python <= 3.11.

        Some experiment environments still use Python 3.10/3.11, where a
        backslash inside an f-string expression is a SyntaxError even when
        newer interpreters can parse it. Generated verifier scripts often hit
        this through inline raw regex literals. Treat it as an error so the
        script is portable to the target runtime.
        """
        errors: List[str] = []
        fstring_prefix = re.compile(r"(?i)(^|[^A-Za-z0-9_])(?:fr|rf|f)[\"']")
        raw_string_in_expr = re.compile(r"(?i)\{[^{}]*(?:^|[^A-Za-z0-9_])r[\"'][^\"']*\\")
        for line_no, line in enumerate(code.splitlines(), start=1):
            if fstring_prefix.search(line) and raw_string_in_expr.search(line):
                errors.append(
                    "Python 3.10/3.11 compatibility error at line "
                    f"{line_no}: f-string expression contains a raw string "
                    "literal with a backslash.\n"
                    f"    {line}\n"
                    "Remediation: Compute the regex result before the "
                    "f-string, or use str.format()/plain concatenation."
                )
        return errors

    @staticmethod
    def _check_chat_template_system_role_fallback(code: str) -> List[str]:
        """Catch HF chat-template code that will crash on system-role-free models."""
        if "apply_chat_template" not in code:
            return []
        if not re.search(r"['\"]role['\"]\s*:\s*['\"]system['\"]", code):
            return []
        has_except = "except" in code
        has_fallback = any(
            marker in code
            for marker in (
                "TemplateError",
                "System role not supported",
                "fallback",
                "fold",
            )
        )
        if has_except and has_fallback:
            return []
        return [
            "HuggingFace chat-template code uses a system-role message without "
            "fallback handling. Some instruct models (for example Gemma) reject "
            "system roles. Catch TemplateError/ValueError and fold the system "
            "prompt into the first user message before calling apply_chat_template."
        ]

    @staticmethod
    def _get_call_name(node: ast.Call) -> str:
        """Extract the full dotted name from an AST Call node."""
        func = node.func
        parts = []
        while isinstance(func, ast.Attribute):
            parts.append(func.attr)
            func = func.value
        if isinstance(func, ast.Name):
            parts.append(func.id)
        parts.reverse()
        return ".".join(parts)

    @staticmethod
    def _format_syntax_error(error: SyntaxError) -> str:
        """Return an actionable syntax error without assuming a task domain."""
        line = (error.text or "").rstrip("\n")
        parts = [f"Syntax error at line {error.lineno}: {error.msg}"]
        if line:
            parts.append(f"    {line}")
            if error.offset and error.offset > 0:
                parts.append(f"    {' ' * (error.offset - 1)}^")
        if "f-string expression part cannot include a backslash" in error.msg:
            parts.append(
                "Python 3.10/3.11 compatibility error. "
                "Remediation: do not put raw regex strings or escaped backslashes "
                "inside an f-string expression. Compute the regex result before "
                "the f-string, or use str.format()/plain concatenation."
            )
        return "\n".join(parts)

    @staticmethod
    def _format_report(
        errors: List[str], warnings: List[str], valid: bool
    ) -> str:
        """Format the validation report."""
        lines = []

        if valid:
            lines.append("✅ VALIDATION PASSED")
        else:
            lines.append("❌ VALIDATION FAILED — fix errors before running")

        if errors:
            lines.append(f"\n**Errors ({len(errors)}):**")
            for err in errors:
                lines.append(f" - {err}")

        if warnings:
            lines.append(f"\n**Warnings ({len(warnings)}):**")
            for warn in warnings:
                lines.append(f" - {warn}")

        if not errors and not warnings:
            lines.append("\nNo issues found.")

        return "\n".join(lines)
