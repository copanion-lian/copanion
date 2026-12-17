"""Bounded presentation of existing selection facts; never a parent-pool filter."""
from copy import deepcopy
import json

from memory import memory_context


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _population(population, parent_ids, comparison_key):
    groups = [g for g in population["groups"]
              if comparison_key is None or g["comparison_key"] == comparison_key]
    keys = ("context_id", "comparison_key", "objectives", "frontier_ids",
            "eligible_parent_ids", "active_ids", "external_reference_ids", "parent_ids", "root_visits")
    result = {k: deepcopy(population[k]) for k in
              ("parent_policy", "parent_pool_size", "selector", "uct_c", "seed")}
    result.update(groups=[], detail_required=True,
                  detail="inspect(candidate_id, comparison_key) for candidate evidence; context(full=true) for complete statistics, paths, exclusions and history.")
    optional = []
    for group in groups:
        brief = {k: deepcopy(group[k]) for k in keys}
        chosen = set(parent_ids) | set(group["parent_ids"])
        brief["stats"] = {k: deepcopy(v) for k, v in group["stats"].items() if k in chosen}
        # Large capture manifests and revision file lists are available via inspect.
        brief["parents"] = [{"candidate_id": p["candidate_id"], "vector": deepcopy(p["vector"]),
                             "inspect": {"candidate_id": p["candidate_id"], "scope": "search",
                                         "comparison_key": group["comparison_key"]}}
                            for p in group["parents"]]
        brief["detail_counts"] = {k: len(group.get(k, ())) for k in
                                  ("stats", "rewards", "selection_paths", "lineage_issues",
                                   "feedback_issues", "exclusions")}
        result["groups"].append(brief)
    selectable = [g for g in result["groups"] if g["active_ids"]]
    mirror = (selectable or result["groups"])[0] if len(selectable) == 1 or len(groups) == 1 else None
    if mirror is not None:
        result.update({k: deepcopy(v) for k, v in mirror.items() if k != "detail_counts"})
    else:
        result.update(eligible_parent_ids=[], active_ids=[], frontier_ids=[], parent_ids=[], parents=[], stats={}, root_visits=0)
        result["reason"] = ("multiple_comparison_contexts; select within a group, never across groups"
                            if selectable else population.get("reason", "no_selectable_search_evidence"))
    result["issue_counts"] = {k: len(population.get(k, ())) for k in ("issues", "scientific_lineage_issues")}
    # Retain exact small-view fields when they fit, but never sacrifice Memory to
    # repeat long UCT paths, per-candidate statistics or reward-event histories.
    for brief, group in zip(result["groups"], groups):
        target = result if brief is mirror else brief
        for key in ("first_settlement_index", "rewards", "stats", "selection_paths",
                    "lineage_issues", "feedback_issues", "exclusions", "inactive_reasons"):
            optional.append((target, key, group[key]))
    optional.append((result, "issues", population["issues"]))
    return result, optional


def compact_context(raw, *, query="", parent_ids=(), comparison_key=None, max_chars=16000):
    """Budget compact serialized JSON, including both population and Memory."""
    max_chars = int(max_chars)
    if max_chars < 1024:
        raise ValueError("max_chars must be at least 1024")
    population, optional = _population(raw["population"], parent_ids, comparison_key)
    groups = population["groups"]
    parents = parent_ids or [p for g in groups for p in g["parent_ids"]]
    budget = {"max_chars": max_chars, "serialized_chars": max_chars}
    # memory_context's existing minimum is 1024. Reserve the full envelope too;
    # scientific text is selected using its existing evidence-aware priorities.
    envelope = {"population": population, "memory": None, "budget": budget}
    overhead = len(compact_json(envelope)) - len("null")
    minimum = overhead + 1024
    if minimum > max_chars:
        raise ValueError(f"max_chars cannot hold the complete eligible-parent index and Memory; "
                         f"request at least {minimum} characters or full=true; no parents were excluded")
    population_limit = max(len(compact_json(population)), min(max_chars // 3, max_chars - 1024 - 100))
    for target, key, value in optional:
        previous = target.get(key)
        present = key in target
        target[key] = deepcopy(value)
        if len(compact_json(population)) > population_limit:
            if present:
                target[key] = previous
            else:
                del target[key]
    overhead = len(compact_json(envelope)) - len("null")
    envelope["memory"] = memory_context(raw["memory"], parent_ids=parents, query=query,
                                         comparison_key=comparison_key, max_chars=max_chars - overhead)
    # Account for the metadata's own serialized digits, not just its payloads.
    while budget["serialized_chars"] != len(compact_json(envelope)):
        budget["serialized_chars"] = len(compact_json(envelope))
    assert budget["serialized_chars"] <= max_chars
    return envelope
