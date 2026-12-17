"""Git versions and reusable execution evidence for the five-stage workflow.

These helpers do not schedule experiments or own workflow state. The caller
stores their small return values on existing run records. Code/configuration
and asset dependencies must be included in the scoped implementation files;
the Git commit records provenance, while their bytes define reuse identity.
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid
from typing import Any, Mapping, Sequence


class EvidenceError(ValueError):
    """An actionable execution, provenance, or reuse problem."""


IDENTITY_FIELDS = ("implementation", "mechanism", "config", "entrypoint", "dataset",
                   "manifests", "evaluator", "metric_semantics", "seeds", "task_contract")
SCORING_FIELDS = {"evaluator", "metric_semantics", "core_scoring"}
_verification = ContextVar("light_verification", default=None)


@contextmanager
def verification_batch():
    """Deduplicate byte reads only within this synchronous verification pass."""
    if _verification.get() is not None:
        yield
        return
    token = _verification.set({})
    try:
        yield
    finally:
        _verification.reset(token)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def file_digest(path: Path) -> str:
    path = Path(path)
    before = file_signature(path)
    key = before if before[1] else (str(path.resolve()), before)
    cache = _verification.get()
    if cache is not None and key in cache:
        result = cache[key]
    else:
        checksum = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
        result = checksum.hexdigest()
    if file_signature(path) != before:
        raise EvidenceError(f"file changed during verification: {path}")
    if cache is not None:
        cache[key] = result
    return result


def _file(root: Path, value: str | Path) -> Path:
    path = Path(value)
    path = path if path.is_absolute() else root / path
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise EvidenceError(f"file escapes declared root {root}: {value}") from exc
    if not path.is_file():
        raise EvidenceError(f"missing file: {path}")
    return path.resolve()


def _git(root: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                            text=True, encoding="utf-8", env=env)
    if result.returncode:
        raise EvidenceError(f"git {args[0]}: {result.stderr.strip()}")
    return result.stdout.strip()


def verify_parent_checkout(repo_or_code_root: str | Path, parent_commit: str) -> dict[str, str]:
    """Verify the selected start without forbidding ordinary child commits.

    Exact-HEAD restoration remains valid for existing workspaces. After HEAD
    advances, accept only the branch-specific start pinned by restore_parent
    and its first-parent descendants. Mere ancestry in an unrelated checkout
    does not establish that it was started from the selected measured version.
    """
    root = Path(repo_or_code_root).resolve()
    parent = _git(root, "rev-parse", "--verify", "--end-of-options", f"{parent_commit}^{{commit}}")
    head = _git(root, "rev-parse", "HEAD^{commit}")
    result = {"parent_commit": parent, "checkout_commit": head}
    if head == parent:
        return result
    explanation = (f"selected parent_commit {parent} differs from checkout HEAD {head}; "
                   "use restore_parent for a new branch from that measured version, then keep "
                   "child commits on that branch. Do not relabel the candidate as parentless.")
    try:
        branch = _git(root, "symbolic-ref", "--quiet", "HEAD")
        if not branch.startswith("refs/heads/"):
            raise EvidenceError("checkout HEAD does not name a local branch")
        reference = "refs/m2/starts/" + branch.removeprefix("refs/heads/")
        # show-ref --verify is exact: a sibling or nested ref cannot supply
        # the start for a different branch sharing its name prefix.
        pinned, _ = _git(root, "show-ref", "--verify", reference).split(" ", 1)
    except EvidenceError as exc:
        raise EvidenceError(explanation) from exc
    if pinned != parent:
        raise EvidenceError(explanation + f" Branch start {reference} is {pinned}, not {parent}.")
    history = _git(root, "rev-list", "--first-parent", "--parents", f"{parent}..{head}").splitlines()
    # The oldest included commit must have the selected start as its first
    # parent. A merge's other parent can be a boundary without being that start.
    if not history or history[-1].split()[1:2] != [parent]:
        raise EvidenceError(explanation + " The selected start is not on HEAD's first-parent history.")
    return {**result, "start_ref": reference}


def snapshot_revision(repo: str | Path, files: Sequence[str], *,
                      parent_commit: str | None = None,
                      message: str = "M2 execution snapshot") -> dict[str, Any]:
    """Commit scoped working bytes using a temporary index; leave user state alone.

    The selected scientific parent stays fixed while a restored branch may
    receive ordinary child commits. checkout_commit records HEAD used to
    assemble the snapshot. A durable Git ref keeps it from garbage collection;
    no checkout, reset, main-index update, or branch movement occurs.
    """
    root = Path(repo).resolve()
    if Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise EvidenceError("snapshot repo must be the checkout root")
    if parent_commit:
        provenance = verify_parent_checkout(root, parent_commit)
        head = provenance["checkout_commit"]
    else:
        head = _git(root, "rev-parse", "HEAD^{commit}")
        provenance = {"parent_commit": head, "checkout_commit": head}
    if not files:
        raise EvidenceError("snapshot files must include the executed implementation and configuration")
    scoped = []
    for item in files:
        path = (root / item).resolve()
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError as exc:
            raise EvidenceError(f"snapshot path escapes checkout: {item}") from exc
        if relative == ".":
            raise EvidenceError("snapshot requires scoped code/configuration, not the entire workspace")
        if ".git" in Path(relative).parts:
            raise EvidenceError("Git metadata is not an implementation file")
        if not path.exists():
            _git(root, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", relative)
        scoped.append(relative)
    with tempfile.TemporaryDirectory(prefix="m2-git-index-") as temporary:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(temporary) / "index"))
        _git(root, "read-tree", head, env=env)
        _git(root, "--literal-pathspecs", "add", "-A", "--", *sorted(set(scoped)), env=env)
        tree = _git(root, "write-tree", env=env)
        reference = "refs/m2/snapshots/" + digest({"parent": head, "tree": tree})
        existing = _git(root, "for-each-ref", "--format=%(objectname)", reference)
        if existing:
            if _git(root, "rev-parse", f"{existing}^{{tree}}") != tree:
                raise EvidenceError("snapshot Git ref does not contain the expected implementation tree")
            commit = existing
        elif tree == _git(root, "rev-parse", f"{head}^{{tree}}"):
            commit = head
        else:
            commit_env = dict(env, GIT_AUTHOR_NAME="M2 snapshot", GIT_AUTHOR_EMAIL="m2@local",
                              GIT_COMMITTER_NAME="M2 snapshot", GIT_COMMITTER_EMAIL="m2@local")
            commit = _git(root, "commit-tree", tree, "-p", head, "-m", message, env=commit_env)
        if not existing:
            try:
                _git(root, "update-ref", reference, commit, "")
            except EvidenceError:
                # Concurrent captures of the same parent/tree share one version.
                winner = _git(root, "for-each-ref", "--format=%(objectname)", reference)
                if not winner or _git(root, "rev-parse", f"{winner}^{{tree}}") != tree:
                    raise
                commit = winner
    return {"commit": commit, **provenance, "files": sorted(set(scoped))}


def restore_parent(repo: str | Path, revision: str | Mapping[str, Any],
                   destination: str | Path, *, branch: str) -> dict[str, str]:
    """Create a candidate worktree and pin its selected start in Git metadata."""
    root, target = Path(repo).resolve(), Path(destination).resolve()
    if target.exists() or target.is_relative_to(root):
        raise EvidenceError("parent destination must be a new directory outside the source checkout")
    _git(root, "check-ref-format", "--branch", branch)
    reference = "refs/m2/starts/" + branch
    if reference in _git(root, "for-each-ref", "--format=%(refname)", reference).splitlines():
        raise EvidenceError(f"parent branch already has a recorded start: {reference}; choose a new branch")
    commit = revision["commit"] if isinstance(revision, Mapping) else revision
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
    _git(root, "worktree", "add", "-b", branch, str(target), commit)
    # Compare-and-create: never silently rebind a reused or concurrent branch.
    _git(root, "update-ref", reference, commit, "")
    return {"path": str(target), "commit": commit, "branch": branch, "start_ref": reference}


def _portable(value: Any, workspace: Path, code_root: Path) -> Any:
    if isinstance(value, str):
        roots = [(code_root, "@code")]
        roots.append((workspace, "@workspace"))
        for root, label in roots:
            for spelling in {str(root), root.as_posix()}:
                value = value.replace(spelling + "\\", label + "/").replace(spelling + "/", label + "/")
                if value == spelling:
                    value = label
        return value
    if isinstance(value, Mapping):
        return {_portable(str(key), workspace, code_root):
                _portable(item, workspace, code_root)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_portable(item, workspace, code_root) for item in value]
    return value


def capture_scoring(workspace: str | Path, *, evaluator_files: Sequence[str],
                    metric_semantics: Any) -> dict[str, Any]:
    """Capture declared scorer dependencies and existing package initializers."""
    root = Path(workspace).resolve()
    if not evaluator_files or isinstance(evaluator_files, (str, bytes)):
        raise EvidenceError("evaluator_files must contain the actual scoring dependencies")
    paths = {_file(root, value) for value in evaluator_files}
    for path in tuple(paths):
        if path.suffix == ".py":
            directory = path.parent
            while directory.is_relative_to(root):
                initializer = directory / "__init__.py"
                if initializer.is_file():
                    paths.add(_file(root, initializer))
                directory = directory.parent
    files, locations = {}, {}
    for path in sorted(paths, key=str):
        key = path.relative_to(root).as_posix()
        files[key], locations[key] = file_digest(path), str(path)
    identity = _portable({"evaluator": files, "metric_semantics": metric_semantics}, root, root)
    try:
        digest(identity)
    except (TypeError, ValueError) as exc:
        raise EvidenceError(f"scoring identity must be finite JSON: {exc}") from exc
    return {"identity": identity, "locations": {"evaluator": locations}}


def preserve_scoring(workspace: str | Path, execution: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the actual scorer bytes for later validation, outside model identity."""
    root = Path(workspace).resolve()
    files = execution["identity"]["evaluator"]
    # A short directory label avoids deep Windows paths. Complete hashes are
    # still checked for every file; a label collision never substitutes bytes.
    bundle = root / "runs/scorers" / digest(files)[:20]
    retained = {}
    for key, expected in files.items():
        source = _file(root, execution["locations"]["evaluator"][key])
        relative = source.relative_to(root)
        target = bundle / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                temporary = Path(stream.name)
                with source.open("rb") as original:
                    shutil.copyfileobj(original, stream)
            try:
                if file_digest(temporary) != expected:
                    raise EvidenceError(f"scoring source changed during capture: {source}")
                try:
                    os.replace(temporary, target)
                except OSError:
                    # Another dataset launch may have published this bundle
                    # and opened it on Windows. Accept only that exact winner.
                    if not target.is_file() or file_digest(target) != expected:
                        raise
            finally:
                temporary.unlink(missing_ok=True)
        if file_digest(target) != expected:
            raise EvidenceError(f"retained scoring evidence changed: {target}")
        retained[key] = target.relative_to(root).as_posix()
    return {"files": retained}


def capture_execution(workspace: str | Path, *, code_root: str | Path,
                      implementation_files: Sequence[str], mechanism: Any,
                      config: Any, entrypoint: Any, dataset: Any,
                      manifests: Mapping[str, str], evaluator_files: Sequence[str],
                      metric_semantics: Any, seeds: Sequence[Any],
                      task_contract: Any,
                      configuration_files: Sequence[str] = ()) -> dict[str, Any]:
    """Capture actual pre/post-run bytes, not Agent-provided checksums.

    Manifest keys are scientific split/role names. Evaluator files implement
    scoring saved raw outputs only; execution-side evaluation dependencies
    belong to implementation_files. Dataset identity includes its version and
    split semantics. Config can be empty when the entrypoint has no options.
    configuration_files marks the dataset-specific recipe dependencies within
    implementation_files; their bytes remain in every exact execution check.
    File roles come from the loader, never extensions or Agent-supplied hashes.
    """
    root, code = Path(workspace).resolve(), Path(code_root).resolve()
    errors: list[str] = []
    locations: dict[str, dict[str, str]] = {}

    def material(group: str, base: Path, paths: Mapping[str, str]) -> dict[str, str]:
        hashes, locations[group] = {}, {}
        if not paths:
            errors.append(f"missing {group} files")
        for key, value in paths.items():
            try:
                path = _file(base, value)
                if group != "manifests":
                    key = path.relative_to(base).as_posix()
                hashes[key] = file_digest(path)
                locations[group][key] = str(path)
            except (EvidenceError, OSError) as exc:
                errors.append(f"{group}.{key}: {exc}")
        return hashes

    implementation = material("implementation", code, {str(p): str(p) for p in implementation_files})
    configurations = {}
    if isinstance(configuration_files, (str, bytes)):
        raise EvidenceError("configuration_files must be a sequence of captured file paths")
    for value in configuration_files:
        path = _file(code, value).relative_to(code).as_posix()
        if path not in implementation:
            errors.append(f"configuration_files.{path}: must also be in implementation_files")
        else:
            configurations[path] = implementation[path]
    if configurations and not (implementation.keys() - configurations.keys()):
        errors.append("configuration_files cannot replace all shared implementation files")
    try:
        scoring = capture_scoring(root, evaluator_files=evaluator_files, metric_semantics=metric_semantics)
    except EvidenceError as exc:
        errors.append(str(exc))
        scoring = {"identity": {"evaluator": {}, "metric_semantics": metric_semantics}, "locations": {}}
    locations.update(scoring["locations"])
    identity = {"implementation": {"revision": digest(implementation), "files": implementation},
                "mechanism": mechanism, "config": config, "entrypoint": entrypoint,
                "dataset": dataset, "manifests": material("manifests", root, manifests),
                **scoring["identity"],
                "seeds": list(seeds), "task_contract": task_contract}
    if configurations:
        identity["implementation"]["configuration_files"] = configurations
    for field in IDENTITY_FIELDS:
        if field != "config" and not identity[field]:
            errors.append(f"missing identity.{field}")
    if config is None:
        errors.append("missing identity.config (use {} for no options)")
    identity = _portable(identity, root, code)
    try:
        digest(identity)
    except (TypeError, ValueError) as exc:
        errors.append(f"execution identity must be finite JSON: {exc}")
    if errors:
        raise EvidenceError("; ".join(errors))
    return {"identity": identity, "locations": locations}


def verify_revision_files(code_root: str | Path, revision: Mapping[str, Any],
                          captures: Sequence[Mapping[str, Any]]) -> None:
    """Check the restore commit, not the child's possibly edited working files."""
    root = Path(code_root).resolve()
    repo = Path(_git(root, "rev-parse", "--show-toplevel"))
    code_path = Path(revision.get("code_path", "."))
    if code_path.is_absolute() or ".." in code_path.parts:
        raise EvidenceError("invalid candidate revision.code_path")
    required = {}
    for capture in captures:
        for name, expected in capture["identity"]["implementation"]["files"].items():
            path = (code_path / name).as_posix()
            if "\n" in path or "\r" in path or path in required and required[path] != expected:
                raise EvidenceError(f"Candidate captures have an ambiguous restore path: {path}")
            required[path] = expected
    # Stream each unique dependency with checkout filters (including CRLF).
    # Filtered batch output reports raw blob sizes, not converted byte lengths;
    # reading to EOF avoids that ambiguity and supports binary assets/spaces.
    for path, expected in required.items():
        checksum = hashlib.sha256()
        with subprocess.Popen(["git", "-C", str(repo), "cat-file", "--filters", f"{revision['commit']}:{path}"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env=dict(os.environ, GIT_ATTR_SOURCE=revision["commit"])) as process:
            for block in iter(lambda: process.stdout.read(1024 * 1024), b""):
                checksum.update(block)
            if process.wait() or checksum.hexdigest() != expected:
                raise EvidenceError(f"Selected candidate revision {revision['commit']} does not restore {path} "
                                    "with its measured bytes. Restore a snapshot covering all dataset recipes; "
                                    "do not drop configuration evidence or retrain merely to repair provenance.")


def _differences(expected: Any, actual: Any, prefix: str = "identity") -> list[str]:
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        result = []
        for key in sorted(set(expected) | set(actual)):
            name = f"{prefix}.{key}"
            if key not in actual:
                result.append(f"missing {name}")
            elif key not in expected:
                result.append(f"unexpected {name}")
            else:
                result.extend(_differences(expected[key], actual[key], name))
        return result
    return [] if expected == actual else [f"changed {prefix}"]


def verify_execution(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    return _differences(before.get("identity", {}), after.get("identity", {}))


def bind_artifacts(workspace: str | Path, paths: Mapping[str, str]) -> dict[str, Any]:
    root = Path(workspace).resolve()
    result = {}
    for role, value in paths.items():
        path = _file(root, value)
        result[role] = {"path": path.relative_to(root).as_posix(), "sha256": file_digest(path)}
    return result


def complete_execution(before: Mapping[str, Any], after: Mapping[str, Any], *,
                       workspace: str | Path, artifacts: Mapping[str, str],
                       metrics: Any) -> dict[str, Any]:
    """Call after successful execution and metric recomputation, before recording."""
    issues = verify_execution(before, after)
    if issues:
        raise EvidenceError("execution materials changed while running: " + "; ".join(issues))
    return {**before, "verified": True, "artifacts": bind_artifacts(workspace, artifacts),
            "metrics_sha256": digest(metrics)}


def reuse_decision(requested: Mapping[str, Any], prior_run: Mapping[str, Any], *,
                   source_workspace: str | Path) -> dict[str, Any]:
    """Explain score reuse, raw-output rescoring, or rerun; never launch work."""
    previous = prior_run.get("execution", {})
    if not isinstance(previous, Mapping):
        return {"action": "run", "reasons": ["missing valid execution record"]}
    expected, actual = requested.get("identity", {}), previous.get("identity", {})
    issues = [f"missing identity.{key}" for key in IDENTITY_FIELDS if key not in actual or key not in expected]
    if prior_run.get("status") != "success" or previous.get("verified") is not True:
        issues.append("prior run has no verified successful execution")
    differences = _differences(expected, actual)
    execution_changes = [issue for issue in differences if not any(
        f"identity.{key}" == issue.split(" ", 1)[1] or f"identity.{key}." in issue for key in SCORING_FIELDS)]
    issues.extend(execution_changes)
    artifacts = previous.get("artifacts", {})
    if "output" not in artifacts:
        issues.append("missing reusable output artifact")
    for role, artifact in artifacts.items():
        try:
            path = _file(Path(source_workspace).resolve(), artifact["path"])
            if file_digest(path) != artifact.get("sha256"):
                issues.append(f"changed artifact.{role} bytes")
        except (EvidenceError, OSError, KeyError, TypeError) as exc:
            issues.append(f"artifact.{role}: {exc}")
    if issues:
        return {"action": "run", "reasons": list(dict.fromkeys(issues + differences))}
    if differences:
        return {"action": "rescore_outputs", "reasons": differences}
    if metric_summary_issue(prior_run) or previous.get("metrics_sha256") is None:
        return {"action": "rescore_outputs", "reasons": ["missing or changed recorded metric values"]}
    return {"action": "reuse_scores", "reasons": []}


def metric_summary_issue(row):
    metrics = row.get("metrics", [])
    if not isinstance(metrics, list) or any(not isinstance(item, dict) for item in metrics):
        return "metrics must be a list of objects"
    expected = row.get("execution", {}).get("metrics_sha256")
    try:
        if expected is not None and expected != digest(metrics):
            return "metric values differ from captured evidence"
    except (ValueError, TypeError):
        return "invalid metric values"
    return None


def file_signature(path):
    value = Path(path).stat()
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns,
            value.st_ctime_ns, value.st_mode)


def share_verified_copy(source, target, source_before, target_before):
    """Share a completed, byte-verified immutable copy; retain it if unsupported.

    Call only after the scorer has exited and both recorded digests match.
    The temporary scoring copy isolates the original from scorer writes.
    Signatures bind the source before copying and target before final hashing.
    """
    source, target = Path(source), Path(target)
    if (source.is_symlink() or target.is_symlink()
            or source_before[0] != target_before[0]
            or file_signature(source) != source_before
            or file_signature(target) != target_before):
        return False
    temporary = target.with_name(target.name + ".share-" + uuid.uuid4().hex)
    try:
        os.link(source, temporary)
        current = file_signature(source)
        # Our link changes source ctime; content-related identity must not move.
        if (current[:4] != source_before[:4] or current[5] != source_before[5]
                or file_signature(target) != target_before):
            return False
        os.replace(temporary, target)
        return True
    except OSError:
        return False
    finally:
        temporary.unlink(missing_ok=True)

