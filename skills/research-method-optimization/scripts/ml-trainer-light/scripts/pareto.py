"""Rebuildable Search Pareto representatives and parent suggestions, not workflow.

Inputs are aggregated candidate measurements and existing ordered analysis events.
Nothing is persisted, no experiment is launched, and no Full/stop decision is made.
UCT schedules expansion of a bounded measured pool through the full lineage.
Its reward is Pareto novelty, not a scientific score or a workflow decision.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import defaultdict


def nondominated(vectors: dict[str, tuple[float, ...]]) -> list[str]:
    """Return every non-dominated ID, including equal vectors (higher is better)."""
    frontier, seen = [], set()
    # Descending lexicographic order visits every possible dominator first.
    for key, vector in sorted(vectors.items(), key=lambda item: item[1], reverse=True):
        if vector in seen or not any(all(a >= b for a, b in zip(other, vector)) for other in seen):
            frontier.append(key)
            seen.add(vector)
    return sorted(frontier)


def _crowding_order(vectors):
    """Normalized crowding; cover distinct vectors before taking exact copies."""
    copies = defaultdict(list)
    for key, vector in sorted(vectors.items()):
        copies[vector].append(key)
    distances = dict.fromkeys(copies, 0.0)
    for axis in range(len(next(iter(copies)))):
        ordered = sorted(copies, key=lambda v: (v[axis], v))
        low, high = ordered[0][axis], ordered[-1][axis]
        if low == high:
            continue  # Constant objectives convey no diversity, even at endpoints.
        scale = max(abs(low), abs(high))
        span = high / scale - low / scale  # Avoid overflow for finite extremes.
        distances[ordered[0]] = distances[ordered[-1]] = math.inf
        for before, current, after in zip(ordered, ordered[1:], ordered[2:]):
            distances[current] += (after[axis] / scale - before[axis] / scale) / span
    return [key for _, _, key in sorted(
        (copy, -distances[vector], key)
        for vector, keys in copies.items() for copy, key in enumerate(keys))]


def _active_pool(vectors, size):
    """Fill successive Pareto layers; truncate only the boundary layer."""
    if size is None or len(vectors) <= size:
        return sorted(vectors)
    remaining, active = dict(vectors), []
    while remaining and len(active) < size:
        layer = nondominated(remaining)
        slots = size - len(active)
        if len(layer) > slots:
            active.extend(_crowding_order({k: remaining[k] for k in layer})[:slots])
            break
        active.extend(layer)
        for key in layer:
            del remaining[key]
    return sorted(active)


def _context(row, fallback):
    objectives = row.get("objectives", fallback)
    comparison = row.get("comparison_key")
    if not isinstance(comparison, str) or not comparison:
        return None, "missing_comparison_key"
    if (not isinstance(objectives, dict) or not objectives
            or any(not isinstance(key, str) or direction not in ("higher", "lower")
                   for key, direction in objectives.items())):
        return None, "invalid_objective_schema"
    return (comparison, tuple(sorted(objectives.items()))), None


def _vector(row, schema):
    if row.get("scope") != "search":
        return None, "not_search"
    if row.get("status") != "success" or row.get("valid") is not True:
        return None, "no_valid_measurement"
    vector = row.get("vector")
    if not isinstance(vector, dict) or set(vector) != {key for key, _ in schema}:
        return None, "incomplete_or_different_objectives"
    values = []
    for key, direction in schema:
        value = vector[key]
        if isinstance(value, bool) or not isinstance(value, (float, int)):
            return None, "non_finite_or_non_numeric_measurement"
        try:
            value = float(value)
        except OverflowError:
            return None, "non_finite_or_non_numeric_measurement"
        if not math.isfinite(value):
            return None, "non_finite_or_non_numeric_measurement"
        values.append(value if direction == "higher" else -value)
    return tuple(values), None


def _signature(row, vector):
    return (vector, row.get("parent_id"), row.get("parent_eligible", True),
            json.dumps(row.get("method_identity") or row.get("revision", {}), sort_keys=True))


def _rewards(initial, events, schema, excluded, *, origins, context, lineage):
    """Replay then-visible joint settlements; never infer past reward from final F."""
    history = dict(initial)
    settled, rewards, issues = set(), [], []
    for event_id, rows in events:
        # A candidate is one exploration, not one seed/retry/cache access.
        by_id = defaultdict(list)
        for row in rows:
            if row["candidate_id"] not in excluded and row.get("parent_eligible", True):
                by_id[row["candidate_id"]].append(row)
        completed, failed = {}, {}
        for key, versions in by_id.items():
            valid = [(row, _vector(row, schema)[0]) for row in versions]
            valid = [(row, vector) for row, vector in valid if vector is not None]
            if valid:
                completed[key] = valid[0]
            else:
                failure = next((row for row in versions
                                if row.get("scope") == "search" and row.get("status") == "fail"), None)
                if failure is not None:
                    failed[key] = failure
        new = {key: pair for key, pair in completed.items() if key not in settled}
        joint = dict(history)
        joint.update({key: vector for key, (_, vector) in completed.items()})
        frontier_vectors = {joint[key] for key in nondominated(joint)}
        old_vectors = set(history.values())
        # Rescored old candidates are comparison evidence in this joint batch,
        # not new scientific proposals sharing a novelty reward with a child.
        old_vectors.update(vector for key, (_, vector) in completed.items()
                           if context not in origins[key][1])
        contributors = defaultdict(list)
        for key, (_, vector) in new.items():
            if vector in frontier_vectors and vector not in old_vectors:
                contributors[vector].append(key)
        for key in sorted(set(new) | (set(failed) - settled)):
            row, vector = new.get(key, (failed.get(key), None))
            parent = row.get("parent_id")
            if parent:
                origin_event, origin_contexts = origins[key]
                reason = None
                if len(origin_contexts) != 1:
                    reason = "ambiguous_first_settlement_protocol"
                elif origin_event != event_id or context not in origin_contexts:
                    reason = "already_settled_in_another_comparison_context"
                elif not isinstance(parent, str):
                    reason = "invalid_lineage_at_settlement"
                elif parent not in joint:
                    reason = "ancestor_not_comparable_at_settlement"
                elif key not in lineage or parent not in lineage:
                    reason = "invalid_lineage_at_settlement"
                elif any(ancestor not in joint for ancestor in lineage[parent]):
                    reason = "ancestor_not_comparable_at_settlement"
                if reason:
                    issues.append({"event_id": event_id, "candidate_id": key,
                                   "parent_id": parent, "reason": reason})
                else:
                    rewards.append({
                        "event_id": event_id, "candidate_id": key, "parent_id": parent,
                        "reward": (1.0 / len(contributors[vector])
                                   if key in contributors.get(vector, ()) else 0.0),
                        "outcome": "measured" if vector is not None else "engineering_failure",
                    })
            settled.add(key)
        # Later valid recovery can add a scientific result, not another bandit pull.
        history = joint
    return rewards, issues


def _lineage(rows, conflicts, *, missing_reason="missing_parent_in_comparison_context"):
    """Recover context-local root paths, never turn a broken parent into a root."""
    by_id = defaultdict(list)
    for row in rows:
        by_id[row["candidate_id"]].append(row)
    parents, broken = {}, {}
    for key, versions in by_id.items():
        terminal = [row for row in versions if row.get("status") in ("success", "fail")]
        declared = [row for row in versions
                    if row.get("kind") == "m2_candidate" and "parent_id" in row]
        values = [row.get("parent_id") for row in terminal + declared or versions]
        if key in conflicts or any(value != values[0] for value in values):
            broken[key] = "conflicting_candidate_identity_or_parent"
        elif values[0] is not None and (not isinstance(values[0], str) or not values[0]):
            broken[key] = "invalid_parent_id"
        else:
            parents[key] = values[0]
    paths, issues = {}, []
    for key in sorted(by_id):
        path, current, reason = [], key, None
        while current is not None:
            if current in path:
                reason = "cyclic_parent_lineage"
                break
            path.append(current)
            if current in broken:
                reason = broken[current]
                break
            if current not in parents:
                reason = missing_reason
                break
            current = parents[current]
        if reason:
            issues.append({"candidate_id": key, "reason": reason, "path": path})
        else:
            paths[key] = list(reversed(path))
    return paths, issues


def _scientific_lineage(facts, scoped_rows):
    """Keep real ancestry across protocols, without admitting unrelated history."""
    rows = list(facts.get("candidates", []))
    for row in facts.get("runs", []):
        if (isinstance(row, dict) and row.get("scope") == "search"
                and row.get("candidate_id") and row.get("candidate_id") == row.get("parent_id")):
            # Facts retain legacy malformed cache reads for warnings, but omit
            # them from evaluated candidates. Raw evidence cannot reintroduce
            # that rejected association as scientific lineage authority. Keep
            # actual proposal/settlement conflicts and all other raw parents.
            continue
        rows.append(row)
    rows.extend({**row, "kind": "m2_candidate"} for row in facts.get("proposals", [])
                if isinstance(row, dict))
    rows.extend(row for event in facts.get("settlements", [])
                for row in event.get("candidates", []))
    by_id = defaultdict(list)
    for row in rows:
        if (isinstance(row, dict) and isinstance(row.get("candidate_id"), str)
                and row["candidate_id"] and row.get("scope") in (None, "search")):
            by_id[row["candidate_id"]].append(row)
    pending = [row["candidate_id"] for row in scoped_rows]
    relevant = set()
    while pending:
        key = pending.pop()
        if key in relevant:
            continue
        relevant.add(key)
        pending.extend(row["parent_id"] for row in by_id[key]
                       if isinstance(row.get("parent_id"), str) and row["parent_id"])
    return _lineage([row for key in sorted(relevant) for row in by_id[key]], set(),
                    missing_reason="missing_parent_in_scientific_history")


def _parents(active, rewards, lineage, *, seed, count):
    """UCT on a derived lineage decision tree, with explicit expand actions.

    At a node, choose its own expansion (only if active), or descend toward an
    active descendant. Direct-child explorations update the expansion action;
    their returns also backpropagate through every ancestor branch. The initial
    measurement that created a node is not a visit to that node's expand action.
    Statistics are cumulative, never fabricated for unexecuted batch reservations.
    """
    branch = {key: [0, 0.] for key in lineage}
    direct = {key: [0, 0.] for key in lineage}
    for row in rewards:
        parent, child = row["parent_id"], row["candidate_id"]
        if child not in lineage or parent not in lineage:
            continue
        direct[parent][0] += 1
        direct[parent][1] += row["reward"]
        for key in lineage[parent]:
            branch[key][0] += 1
            branch[key][1] += row["reward"]
    children = defaultdict(set)
    for key, path in lineage.items():
        children[path[-2] if len(path) > 1 else None].add(key)
    root_visits = sum(branch[key][0] for key in children[None])
    stats = {key: {
        "parent_id": path[-2] if len(path) > 1 else None,
        "visits": branch[key][0], "reward_sum": branch[key][1],
        "mean_reward": branch[key][1] / branch[key][0] if branch[key][0] else None,
        "direct_visits": direct[key][0], "direct_reward_sum": direct[key][1],
        "direct_mean_reward": direct[key][1] / direct[key][0] if direct[key][0] else None,
    } for key, path in sorted(lineage.items())}
    rng = random.Random(f"{seed}:{json.dumps(rewards, sort_keys=True)}")
    selected, selection_paths, remaining = [], [], set()
    for _ in range(count if active else 0):
        remaining = remaining or set(active)
        reachable = {key for endpoint in remaining for key in lineage[endpoint]}
        node, steps = None, []
        while True:
            total = root_visits if node is None else branch[node][0]
            options = [("descend", key) for key in sorted(children[node] & reachable)]
            if node in remaining:
                options.append(("expand", node))
            scored = []
            for action, key in options:
                visits, value = (direct if action == "expand" else branch)[key]
                mean = value / visits if visits else None
                bonus = math.sqrt(2 * math.log(max(1, total)) / visits) if visits else None
                score = mean + bonus if visits else math.inf
                scored.append((score, {"node_id": node, "action": action, "candidate_id": key,
                    "parent_visits": total, "visits": visits, "mean_reward": mean,
                    "exploration_bonus": bonus, "uct_score": score if visits else None,
                    "unvisited": not visits}))
            best = max(score for score, _ in scored)
            step = rng.choice([step for score, step in scored if score == best])
            steps.append(step)
            node = step["candidate_id"]
            if step["action"] == "expand":
                selected.append(node)
                selection_paths.append({"candidate_id": node, "steps": steps})
                remaining.remove(node)
                break
    return selected, stats, selection_paths, root_visits


def search_view(facts: dict, *, seed=0, count=1) -> dict:
    """Derive comparable Search groups, Pareto pools, and actual parent references.

    Keep all eligible identities; cap UCT expansion using Pareto layers and
    boundary-layer crowding. facts.parent_pool_size defaults to 8; None disables
    the cap. This changes neither lineage/rewards nor permission for new roots.
    Required evaluated-row fields: candidate_id, scope, status, valid, vector and
    comparison_key. revision is passed through, not reconstructed by this selector.
    Per-row objectives preserve historical schemas; facts.objectives is the default.
    Set parent_eligible=False on external references outside the mutable scope. They
    remain visible but cannot be selected or impose a strongest-external admission gate.
    Scoped facts carry selection_eligible, derived from the active research design;
    unrelated history stays readable in facts but cannot affect this pool or rewards.
    Unscoped in-memory inputs retain the pure selector's original behavior.
    Multiple selectable contexts have no combined top-level frontier or parent list.
    Scientific ancestry is retained across protocols, but selection paths need
    comparable measured ancestors. A scientific candidate has one first terminal
    settlement across contexts; rescoring neither creates a pull nor refreshes
    recency. Unvalidated feedback is disclosed, not retroactively manufactured.
    """
    if type(count) is not int or count < 0:
        raise ValueError("count must be a nonnegative integer")
    pool_size = facts.get("parent_pool_size", 8)
    if pool_size is not None and (type(pool_size) is not int or pool_size < 1):
        raise ValueError("parent_pool_size must be a positive integer or null")
    fallback = facts.get("objectives", {})
    groups, issues = {}, []

    def add(row):
        if (not isinstance(row, dict) or not isinstance(row.get("candidate_id"), str)
                or not row["candidate_id"]):
            issues.append({"reason": "missing_candidate_id"})
            return None
        if row.get("scope") != "search":
            return None
        if row.get("selection_eligible", not facts.get("active_attempt_id")) is not True:
            return None
        key, reason = _context(row, fallback)
        if reason:
            issues.append({"candidate_id": row["candidate_id"], "reason": reason,
                           "details": row.get("issues", []),
                           "objectives": row.get("objectives", fallback)})
            return None
        group = groups.setdefault(key, {"rows": [], "events": [], "event_ids": set()})
        group["rows"].append(row)
        return key

    for row in facts.get("candidates", []):
        add(row)
    seen_events = set()
    origins, recency, first_event = {}, {}, {}
    scoped_event_index = 0
    for event in facts.get("settlements", []):
        event_id = event.get("id")
        if not isinstance(event_id, str) or not event_id:
            issues.append({"reason": "missing_settlement_id"})
            continue
        if event_id in seen_events:
            continue
        seen_events.add(event_id)
        event_groups = defaultdict(list)
        for row in event.get("candidates", []):
            key = add(row)
            if key is not None and row.get("scope") == "search":
                event_groups[key].append(row)
        for key, rows in event_groups.items():
            groups[key]["events"].append((event_id, rows))
            groups[key]["event_ids"].update(row["candidate_id"] for row in rows)
            groups[key].setdefault("first_event_index", scoped_event_index)
            for row in rows:
                first_event.setdefault(row["candidate_id"], scoped_event_index)
                valid = _vector(row, key[1])[0] is not None
                if valid:
                    recency.setdefault(row["candidate_id"], scoped_event_index)
                if row.get("parent_eligible", True) and (valid or row.get("status") == "fail"):
                    origin = origins.setdefault(row["candidate_id"], (event_id, set()))
                    if origin[0] == event_id:
                        origin[1].add(key)
        if event_groups:
            scoped_event_index += 1

    scientific_lineage, scientific_issues = _scientific_lineage(
        facts, [row for group in groups.values() for row in group["rows"]])
    scientific_errors = {item["candidate_id"]: item for item in scientific_issues}
    initial_ids = {}
    for key, group in groups.items():
        # Preserve the existing implicit initial-seed convention, but a score
        # first seen under another protocol cannot be borrowed into the past.
        initial_ids[key] = {row["candidate_id"] for row in group["rows"]
            if not row.get("parent_id") and _vector(row, key[1])[0] is not None
            and row["candidate_id"] not in group["event_ids"]
            and first_event.get(row["candidate_id"], math.inf)
                > group.get("first_event_index", math.inf)}
        for candidate_id in initial_ids[key]:
            recency[candidate_id] = -1

    views = []
    for (comparison, schema), group in sorted(groups.items()):
        complete, conflicts, excluded, parents_seen = {}, set(), {}, defaultdict(set)
        for row in group["rows"]:
            candidate_id = row["candidate_id"]
            if row.get("status") in ("success", "fail"):
                parents_seen[candidate_id].add(json.dumps(row.get("parent_id"), sort_keys=True))
            vector, reason = _vector(row, schema)
            if reason:
                excluded.setdefault(candidate_id, reason)
                continue
            previous = complete.get(candidate_id)
            if previous and _signature(previous[0], previous[1]) != _signature(row, vector):
                conflicts.add(candidate_id)
            elif previous is None:
                # Current facts precede historical settlements. Equivalent
                # bookkeeping commits must not replace their executable parent.
                complete[candidate_id] = (row, vector)
        conflicts.update(key for key, parents in parents_seen.items() if len(parents) > 1)
        for candidate_id in conflicts:
            complete.pop(candidate_id, None)
            excluded[candidate_id] = "conflicting_candidate_identity_or_measurement"
        for candidate_id in complete:
            excluded.pop(candidate_id, None)
        vectors = {key: vector for key, (row, vector) in complete.items()
                   if row.get("parent_eligible", True)}
        references = sorted(set(complete) - set(vectors))
        frontier = nondominated(vectors)
        lineage, lineage_issues = _lineage(group["rows"], conflicts)
        for key in list(lineage):
            if key not in scientific_lineage:
                lineage.pop(key)
                lineage_issues.append(scientific_errors[key])
        selectable_lineage = set(lineage)
        for key in sorted(set(vectors) & set(lineage)):
            if any(ancestor not in vectors for ancestor in lineage[key][:-1]):
                selectable_lineage.discard(key)
                lineage_issues.append({"candidate_id": key,
                    "reason": "ancestor_not_comparable_in_context", "path": lineage[key]})
        eligible = sorted(set(vectors) & selectable_lineage)
        active = _active_pool({key: vectors[key] for key in eligible}, pool_size)
        # Unsettled children may have measurements but were not visible to past
        # analyses. Only unparented seed evidence can precede the event history.
        initial = {key: value for key, value in vectors.items()
                   if key in initial_ids[(comparison, schema)]}
        rewards, feedback_issues = _rewards(initial, group["events"], schema, conflicts,
            origins=origins, context=(comparison, schema), lineage=lineage)
        parents, stats, selection_paths, root_visits = _parents(
            active, rewards, lineage, seed=seed, count=count)
        context_id = hashlib.sha256(json.dumps([comparison, schema]).encode()).hexdigest()[:16]
        views.append({
            "context_id": context_id, "comparison_key": comparison, "objectives": dict(schema),
            "history_ids": sorted(complete), "external_reference_ids": references,
            "frontier_ids": frontier, "eligible_parent_ids": eligible,
            "active_ids": active, "parent_ids": parents,
            "parents": [{"candidate_id": key, "revision": complete[key][0].get("revision", {}),
                         "vector": complete[key][0]["vector"],
                         "evidence": complete[key][0].get("evidence", [])} for key in parents],
            "first_settlement_index": {key: recency.get(key, -1) for key in sorted(vectors)},
            "stats": stats, "rewards": rewards, "selection_paths": selection_paths,
            "root_visits": root_visits, "lineage_issues": lineage_issues,
            "feedback_issues": feedback_issues,
            "exclusions": [{"candidate_id": key, "reason": value,
                            "details": sorted({issue for row in group["rows"] if row["candidate_id"] == key
                                               for issue in row.get("issues", [])})}
                           for key, value in sorted(excluded.items())],
            "inactive_reasons": {key: ("outside_parent_pool" if key in eligible else "invalid_lineage")
                                 for key in vectors if key not in active},
        })
    result = {"groups": views, "issues": issues,
              "parent_policy": "all_measured" if pool_size is None else "pareto_layers_crowding",
              "parent_pool_size": pool_size, "selector": "measured_lineage_uct", "uct_c": math.sqrt(2),
              "seed": seed, "history_ids": [], "frontier_ids": [],
              "eligible_parent_ids": [], "active_ids": [], "parent_ids": [], "parents": [], "stats": {}, "rewards": [],
              "selection_paths": [], "root_visits": 0, "lineage_issues": [], "feedback_issues": [],
              "scientific_lineage": scientific_lineage, "scientific_lineage_issues": scientific_issues}
    selectable = [view for view in views if view["active_ids"]]
    if len(selectable) == 1 or len(views) == 1:
        result.update((selectable or views)[0])
    elif len(selectable) > 1:
        result["reason"] = "multiple_comparison_contexts; select within a group, never across groups"
    else:
        result["reason"] = ("no_selectable_search_evidence" if views else
                            "invalid_search_evidence" if issues else "no_search_evidence")
    return result
