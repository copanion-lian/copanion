"""LLM-facing Talker DB tools — self-contained ACE Talk speaker database.

This module owns the TalkerStore lifecycle: initialization, auto-seed on first
run, persona generation, and the 5 agent-facing tools. Bootstrap only needs to
call ``create_talker_tools(settings, memory_manager)`` and register the result.

Callers:
* the ``ace-talker-seeking`` skill (query backlog, upsert new candidates), and
* ad-hoc user QA ("how many gave talks?", "how many from a US university?") —
  the LLM maps the question onto ``talker_db_stats`` / ``talker_db_query``.
"""

import json
from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.core.agent import Tool
from copanion.tools.talker_store import (
    TalkerCandidate,
    TalkerStatus,
    TalkerStore,
)

# Compact projection returned to the LLM (keeps context small).
_COMPACT_FIELDS = (
    "norm_id", "name", "affiliation", "university", "country", "region",
    "status", "career_stage", "research_areas", "ace_fit_score", "dimension_scores",
    "citations", "h_index", "i10_index",
    "scholar_url", "homepage", "series", "talk_title", "source", "relevance_note",
)


def _compact(c: TalkerCandidate) -> Dict[str, Any]:
    d = c.to_dict()
    return {k: d.get(k) for k in _COMPACT_FIELDS}


def _filters_from(kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """Build a TalkerStore filter dict from common tool arguments."""
    filters: Dict[str, Any] = {}
    for key in ("status", "country", "university", "region", "source", "career_stage", "series"):
        val = kwargs.get(key)
        if val:
            filters[key] = val
    min_score = kwargs.get("min_score")
    if min_score is not None:
        filters["ace_fit_score"] = {"$gte": float(min_score)}
    return filters


class TalkerDBQueryTool(Tool):
    """Read candidates from the Talker DB with metadata filters."""

    def __init__(self, store: TalkerStore):
        self._store = store

    @property
    def name(self) -> str:
        return "talker_db_query"

    @property
    def is_read_only(self) -> bool:
        return True

    @property
    def description(self) -> str:
        return (
            "Query the ACE Talk speaker database (Talker DB) for candidates "
            "matching metadata filters. Use this to fetch the backlog of "
            "not-yet-contacted candidates (status='new'), to check whether a "
            "person is already in the DB, or to list people by country, "
            "university, status, etc. Returns a compact JSON array."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": TalkerStatus.values(),
                           "description": "Filter by lifecycle status."},
                "country": {"type": "string", "description": "Exact country, e.g. 'USA'."},
                "university": {"type": "string", "description": "Exact university name."},
                "region": {"type": "string", "description": "e.g. 'North America', 'East Asia'."},
                "source": {"type": "string", "enum": ["historical_seed", "discovery"]},
                "career_stage": {"type": "string"},
                "series": {"type": "string", "description": "Exact ACE Talk series label, e.g. 'EP50' or 'Special Issue'."},
                "min_score": {"type": "number", "description": "Minimum ace_fit_score (0-100)."},
                "name": {"type": "string", "description": "Exact name lookup."},
                "limit": {"type": "integer", "default": 50},
            },
        }

    async def execute(self, **kwargs) -> str:
        try:
            filters = _filters_from(kwargs)
            if kwargs.get("name"):
                filters["name"] = kwargs["name"]
            limit = int(kwargs.get("limit", 50))
            results = await self._store.query(filters or None, limit=limit)
            return json.dumps(
                {"count": len(results), "candidates": [_compact(c) for c in results]},
                ensure_ascii=False,
            )
        except Exception as e:
            logger.error(f"talker_db_query failed: {e}")
            return json.dumps({"error": f"talker_db_query failed: {e}"})


class TalkerDBStatsTool(Tool):
    """Count / aggregate the Talker DB for QA."""

    def __init__(self, store: TalkerStore):
        self._store = store

    @property
    def name(self) -> str:
        return "talker_db_stats"

    @property
    def is_read_only(self) -> bool:
        return True

    @property
    def description(self) -> str:
        return (
            "Count or break down ACE Talk speaker candidates. Use this to answer "
            "questions like 'how many speakers have given a talk?' (status='gave_talk'), "
            "'how many are from the USA?' (country='USA'), or 'break down candidates by "
            "country' (group_by='country'). Returns a count and an optional breakdown."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "group_by": {
                    "type": "string",
                    "enum": ["status", "country", "region", "university", "career_stage", "source", "series"],
                    "description": "Optional: return a per-value count for this field.",
                },
                "status": {"type": "string", "enum": TalkerStatus.values()},
                "country": {"type": "string"},
                "university": {"type": "string"},
                "region": {"type": "string"},
                "source": {"type": "string", "enum": ["historical_seed", "discovery"]},
                "career_stage": {"type": "string"},
                "series": {"type": "string"},
                "min_score": {"type": "number"},
            },
        }

    async def execute(self, **kwargs) -> str:
        try:
            filters = _filters_from(kwargs)
            total = await self._store.count(filters or None)
            out: Dict[str, Any] = {"count": total, "filters": filters or None}
            group_by = kwargs.get("group_by")
            if group_by:
                out["breakdown"] = await self._store.group_count(group_by, filters or None)
            return json.dumps(out, ensure_ascii=False)
        except Exception as e:
            logger.error(f"talker_db_stats failed: {e}")
            return json.dumps({"error": f"talker_db_stats failed: {e}"})


class TalkerDBUpsertTool(Tool):
    """Insert or update a candidate (or a batch) in the Talker DB."""

    def __init__(self, store: TalkerStore):
        self._store = store

    @property
    def name(self) -> str:
        return "talker_db_upsert"

    @property
    def description(self) -> str:
        return (
            "Insert or update one or more ACE Talk speaker candidates in the Talker DB. "
            "Deduplicated automatically on Google Scholar id (or name+affiliation), so "
            "re-saving an existing person updates their row. Pass a single candidate via "
            "top-level fields, or many via the 'candidates' array. Newly discovered people "
            "should use status='new'."
        )

    def _candidate_schema(self) -> Dict[str, Any]:
        return {
            "name": {"type": "string"},
            "affiliation": {"type": "string"},
            "university": {"type": "string"},
            "country": {"type": "string"},
            "region": {"type": "string"},
            "research_areas": {"type": "array", "items": {"type": "string"}},
            "status": {"type": "string", "enum": TalkerStatus.values(), "default": "new"},
            "talk_title": {"type": "string"},
            "series": {"type": "string"},
            "scholar_url": {"type": "string"},
            "homepage": {"type": "string"},
            "dblp": {"type": "string"},
            "email": {"type": "string"},
            "citations": {"type": "integer"},
            "h_index": {"type": "integer"},
            "i10_index": {"type": "integer"},
            "career_stage": {"type": "string"},
            "ace_fit_score": {"type": "number"},
            "dimension_scores": {
                "type": "object",
                "description": (
                    "Per-dimension evaluation scores, each 0-100. Strongly recommended for "
                    "discovered candidates so the multi-dimensional assessment is auditable."
                ),
                "properties": {
                    "research_relevance": {"type": "number"},
                    "academic_impact": {"type": "number"},
                    "lab": {"type": "number"},
                    "career": {"type": "number"},
                    "motivation": {"type": "number"},
                    "ms_msr_relevance": {"type": "number"},
                },
            },
            "relevance_note": {"type": "string"},
            "source": {"type": "string", "enum": ["historical_seed", "discovery"], "default": "discovery"},
        }

    @property
    def input_schema(self) -> Dict[str, Any]:
        props = self._candidate_schema()
        props["candidates"] = {
            "type": "array",
            "description": "Optional batch: a list of candidate objects (same fields as top-level).",
            "items": {"type": "object", "properties": self._candidate_schema()},
        }
        return {"type": "object", "properties": props}

    @staticmethod
    def _coerce(raw: Dict[str, Any]) -> TalkerCandidate:
        data = dict(raw)
        areas = data.get("research_areas")
        if isinstance(areas, str):
            data["research_areas"] = [a.strip() for a in areas.split(",") if a.strip()]
        if not data.get("status"):
            data["status"] = TalkerStatus.NEW.value
        if not data.get("source"):
            data["source"] = "discovery"
        return TalkerCandidate.from_dict(data)

    async def execute(self, **kwargs) -> str:
        try:
            batch: List[Dict[str, Any]] = kwargs.get("candidates") or []
            if not batch:
                if not kwargs.get("name"):
                    return json.dumps({"error": "Provide 'name' (or a 'candidates' array)."})
                batch = [kwargs]
            ids: List[str] = []
            for idx, raw in enumerate(batch):
                if not raw.get("name"):
                    return json.dumps(
                        {"error": f"Candidate at index {idx} missing required field 'name'."},
                        ensure_ascii=False,
                    )
                # Retry on transient SQLite lock/readonly errors (common on WSL)
                for attempt in range(3):
                    try:
                        cid = await self._store.upsert(self._coerce(raw))
                        ids.append(cid)
                        break
                    except Exception as retry_err:
                        if attempt < 2 and ("readonly" in str(retry_err).lower() or "locked" in str(retry_err).lower()):
                            import asyncio
                            await asyncio.sleep(1.0 * (attempt + 1))
                        else:
                            raise
            return json.dumps({"status": "ok", "upserted": len(ids), "norm_ids": ids}, ensure_ascii=False)
        except Exception as e:
            logger.error(f"talker_db_upsert failed: {e}")
            return json.dumps({"error": f"talker_db_upsert failed: {e}"})


class TalkerDBUpdateStatusTool(Tool):
    """Manually change a candidate's status (e.g., mark 'gave_talk')."""

    def __init__(self, store: TalkerStore):
        self._store = store

    @property
    def name(self) -> str:
        return "talker_db_update_status"

    @property
    def description(self) -> str:
        return (
            "Update the lifecycle status of one ACE Talk candidate, e.g. when the user "
            "says 'mark Prof. X as gave_talk' or 'X declined'. Identify the person by "
            "norm_id (preferred) or exact name."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "id_or_name": {"type": "string", "description": "norm_id (preferred) or exact name."},
                "status": {"type": "string", "enum": TalkerStatus.values()},
            },
            "required": ["id_or_name", "status"],
        }

    async def execute(self, **kwargs) -> str:
        try:
            ok = await self._store.update_status(kwargs["id_or_name"], kwargs["status"])
            if not ok:
                return json.dumps({"status": "not_found", "id_or_name": kwargs.get("id_or_name")})
            return json.dumps({"status": "updated", "id_or_name": kwargs["id_or_name"], "new_status": kwargs["status"]})
        except ValueError as e:
            return json.dumps({"error": str(e)})
        except Exception as e:
            logger.error(f"talker_db_update_status failed: {e}")
            return json.dumps({"error": f"talker_db_update_status failed: {e}"})


class TalkerPersonaGetTool(Tool):
    """Return the learned ACE Talk speaker persona (scoring standard)."""

    def __init__(self, store: TalkerStore):
        self._store = store

    @property
    def name(self) -> str:
        return "talker_persona_get"

    @property
    def is_read_only(self) -> bool:
        return True

    @property
    def description(self) -> str:
        return (
            "Return the learned ACE Talk speaker persona (distributions over school tier, "
            "research area, career stage, geography + scoring weights) built from historical "
            "speakers. Use it to calibrate candidate scoring and to seed search themes when "
            "the user gives no specific direction."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> str:
        persona = self._store.load_persona()
        if persona is None:
            return json.dumps(
                {
                    "error": "No persona found. Run scripts/build_persona.py to generate it.",
                    "persona_path": self._store.persona_path,
                },
                ensure_ascii=False,
            )
        return json.dumps(persona, ensure_ascii=False)


# ── Self-contained initialization ───────────────────────────────────────

async def _auto_seed_talker_db(talker_store) -> None:
    """Import historical speakers + build persona on first run."""
    import importlib.util
    from pathlib import Path

    skill_scripts = Path(__file__).resolve().parent.parent.parent / "skills" / "ace-talker-seeking" / "scripts"
    if not skill_scripts.exists():
        skill_scripts = Path("skills/ace-talker-seeking/scripts")

    seed_file = skill_scripts / "speakers_seed.json"
    if not seed_file.exists():
        logger.debug("No speakers_seed.json found, skipping auto-seed")
        return

    try:
        import_script = skill_scripts / "import_speakers.py"
        if not import_script.exists():
            return

        spec = importlib.util.spec_from_file_location("import_speakers", import_script)
        if spec is None or spec.loader is None:
            logger.warning(f"Talker DB auto-seed: failed to load import script at {import_script}")
            return
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        count = await mod.import_to_store(talker_store, str(seed_file))

        persona_script = skill_scripts / "build_persona.py"
        if persona_script.exists():
            persona_spec = importlib.util.spec_from_file_location("build_persona", persona_script)
            if persona_spec is not None and persona_spec.loader is not None:
                persona_mod = importlib.util.module_from_spec(persona_spec)
                persona_spec.loader.exec_module(persona_mod)
                await persona_mod.build_from_store(talker_store)
                logger.info("Talker DB persona built from historical speakers")

        logger.info(f"Talker DB auto-seeded: {count} historical speakers imported")
    except Exception as e:
        logger.warning(f"Talker DB auto-seed failed: {e}")


async def create_talker_tools(settings, memory_manager=None) -> List[Tool]:
    """Initialize the Talker DB and return the tool set.

    This is fully self-contained: it creates the TalkerStore, auto-seeds
    historical speakers on first run, builds the persona, and returns the
    5 agent tools. No other base-code changes are needed.
    """
    # Reuse memory system's Chroma client when available to avoid a second
    # SQLite handle on the same directory.
    talker_client = (
        memory_manager.store.client
        if (memory_manager is not None and getattr(memory_manager, "store", None) is not None)
        else None
    )
    store = TalkerStore(
        persist_directory=settings.memory_persist_directory,
        client=talker_client,
    )

    # Auto-seed on first run (no gave_talk records yet)
    try:
        _hist = await store.query({"status": "gave_talk"}, limit=1)
        if not _hist:
            await _auto_seed_talker_db(store)
    except Exception as e:
        logger.warning(f"Talker DB auto-seed check failed: {e}")

    return [
        TalkerDBQueryTool(store),
        TalkerDBStatsTool(store),
        TalkerDBUpsertTool(store),
        TalkerDBUpdateStatusTool(store),
        TalkerPersonaGetTool(store),
    ]
