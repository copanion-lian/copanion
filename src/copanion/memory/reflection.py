"""Memory reflection - converting episodic memories to semantic insights."""

from datetime import datetime
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from loguru import logger

from copanion.memory.types import (
    EpisodicMemory,
    MemoryType,
    RelationshipMemory,
    SemanticMemory,
)
from copanion.utils.config import get_settings
from copanion.utils.json_repair import robust_json_parse

if TYPE_CHECKING:
    from copanion.memory.soul import SoulManager


class MemoryReflector:
    """Analyzes episodic memories to extract semantic insights."""

    # Prompt template for reflection
    REFLECTION_PROMPT = """You are analyzing an AI agent's recent experiences to extract useful patterns and insights.

## Recent Experiences (Episodes):
{episodes}

## Your Task:
Analyze these experiences and extract 2-5 key insights that would help the agent perform better in future tasks.

For each insight:
1. Identify a clear pattern or lesson learned
2. Explain when this insight applies
3. Rate its importance (1-10)
4. Categorize it (tool_usage, user_preference, strategy, error_handling, domain_knowledge)

## Output Format:
Return a JSON array of insights:
```json
[
    {{
        "insight": "Clear statement of the lesson learned",
        "when_applicable": "When this insight should be applied",
        "importance": 8,
        "category": "tool_usage",
        "tags": ["search", "web"]
    }}
]
```

Focus on actionable insights that will improve future task performance.
Only output the JSON array, nothing else."""

    def __init__(
        self,
        llm_client: Any,
        min_episodes_for_reflection: int = 3,
        reflection_temperature: Optional[float] = None,
    ):
        """Initialize the reflector.

        Args:
            llm_client: LLM client for generating insights
            min_episodes_for_reflection: Minimum episodes needed to trigger reflection
            reflection_temperature: LLM temperature for reflection. If omitted, loads AGENT_TEMPERATURE from settings.
        """
        settings = get_settings()
        self.llm_client = llm_client
        self.min_episodes_for_reflection = min_episodes_for_reflection
        self.reflection_temperature = settings.agent_temperature if reflection_temperature is None else reflection_temperature

    def _format_episodes_for_prompt(self, episodes: List[EpisodicMemory]) -> str:
        """Format episodes for the reflection prompt."""
        formatted = []
        for i, ep in enumerate(episodes, 1):
            actions_str = ", ".join(ep.actions[:10])  # Limit actions shown
            outcome_preview = ep.outcome[:200] if ep.outcome else "No outcome recorded"
            
            formatted.append(f"""
Episode {i}:
- Task: {ep.task[:300]}
- Actions taken: {actions_str}
- Outcome: {outcome_preview}
- Success: {'Yes' if ep.success else 'No'}
- Duration: {ep.duration_seconds:.1f}s
- Tool calls: {ep.tool_calls_count}
""")
        
        return "\n".join(formatted)

    async def reflect(
        self,
        episodes: List[EpisodicMemory],
    ) -> List[SemanticMemory]:
        """Generate insights from a batch of episodes.

        Args:
            episodes: List of episodic memories to analyze

        Returns:
            List of semantic memories (insights)
        """
        if len(episodes) < self.min_episodes_for_reflection:
            logger.debug(f"Not enough episodes for reflection ({len(episodes)} < {self.min_episodes_for_reflection})")
            return []

        logger.info(f"Starting reflection on {len(episodes)} episodes")

        # Format episodes for prompt
        episodes_text = self._format_episodes_for_prompt(episodes)
        prompt = self.REFLECTION_PROMPT.format(episodes=episodes_text)

        try:
            response = await self.llm_client.call(
                system_prompt="You are an expert at analyzing patterns and extracting actionable insights.",
                messages=[{"role": "user", "content": prompt}],
                temperature=self.reflection_temperature,
            )

            content = response.get("content", "")
            
            # Parse JSON from response
            insights = self._parse_insights(content)
            
            # Convert to SemanticMemory objects
            semantic_memories = []
            source_ids = [ep.id for ep in episodes]

            for insight_data in insights:
                importance = min(insight_data.get("importance", 5) / 10.0, 1.0)
                
                memory = SemanticMemory(
                    content=insight_data.get("insight", ""),
                    importance=importance,
                    category=insight_data.get("category", "general"),
                    confidence=0.8,  # Initial confidence
                    source_episode_ids=source_ids,
                    tags=insight_data.get("tags", []),
                    metadata={
                        "when_applicable": insight_data.get("when_applicable", ""),
                        "reflection_timestamp": datetime.now().isoformat(),
                        "source_episode_count": len(episodes),
                    },
                )
                semantic_memories.append(memory)

            if not semantic_memories:
                # Distinguish "LLM returned empty/unparseable" from "no
                # insight worth recording" by surfacing both the parsed
                # candidate count and the raw response length.
                logger.info(
                    "Reflection produced 0 insights "
                    "(parsed_candidates={cands}, llm_response_chars={chars}, "
                    "episodes={n})",
                    cands=len(insights),
                    chars=len(content),
                    n=len(episodes),
                )
            else:
                logger.info(f"Reflection generated {len(semantic_memories)} insights")
            return semantic_memories

        except Exception as e:
            logger.error(f"Reflection failed: {e}")
            return []

    def _parse_insights(self, content: str) -> List[Dict[str, Any]]:
        """Parse insights from LLM response."""
        result = robust_json_parse(content, expect="array", log_label="reflection.insights")
        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "insights" in result:
            return result["insights"]

        # Last resort: try parsing as object envelope
        obj = robust_json_parse(content, expect="object", log_label="reflection.insights.obj")
        if isinstance(obj, dict) and "insights" in obj:
            return obj["insights"]

        return []

    async def reflect_on_failure(
        self,
        failed_episode: EpisodicMemory,
    ) -> Optional[SemanticMemory]:
        """Generate a specific insight from a failed episode.

        Focuses on the action trajectory rather than just the task
        description, because failures are usually caused by an incorrect
        workflow plan, not an invalid task.  Returns *None* when the LLM
        judges the failure to be non-actionable (e.g. transient network
        error, user cancellation, or no clear lesson).

        Args:
            failed_episode: The failed episode to analyze

        Returns:
            A semantic memory with the lesson learned, or None
        """
        if failed_episode.success:
            return None

        # ── Build a detailed action trajectory ──────────────────────
        actions = failed_episode.actions or []
        if actions:
            trajectory_lines = []
            for step, action in enumerate(actions, 1):
                # Show every action (up to 30) with step numbers so the
                # LLM can reason about ordering and decision points.
                trajectory_lines.append(f"  Step {step}: {action[:300]}")
            trajectory_str = "\n".join(trajectory_lines[:30])
            if len(actions) > 30:
                trajectory_str += f"\n  ... ({len(actions) - 30} more steps omitted)"
        else:
            trajectory_str = "  (no actions recorded)"

        prompt = f"""Analyze this **failed** agent execution and extract a lesson learned.

## Task
{failed_episode.task[:500]}

## Full Action Trajectory (step-by-step)
{trajectory_str}

## Outcome / Error
{failed_episode.outcome[:800]}

## Execution Stats
- Duration: {failed_episode.duration_seconds:.1f}s
- Tool calls: {failed_episode.tool_calls_count}

## Instructions
1. Focus on **which step(s) in the trajectory** led to the failure — was
   the plan itself wrong, was a tool misused, or was the order of actions
   incorrect?
2. If the failure is **non-actionable** (transient network error, user
   cancellation, external service outage, or no clear lesson), set
   "is_actionable" to false.
3. Rate importance 1-10 (higher = more likely to recur and more impactful).

Respond with a single JSON object:
{{
    "is_actionable": true,
    "lesson": "Clear statement of what went wrong",
    "root_cause_step": 5,
    "prevention": "What should be done differently next time",
    "importance": 7
}}"""

        try:
            response = await self.llm_client.call(
                system_prompt="You are an expert at diagnosing agent execution failures by analyzing action trajectories.",
                messages=[{"role": "user", "content": prompt}],
                temperature=self.reflection_temperature,
            )

            content = response.get("content", "")

            data = robust_json_parse(
                content, expect="object", log_label="reflection.failure"
            )
            if isinstance(data, dict):
                # ── Gate: skip non-actionable failures ──────────
                if not data.get("is_actionable", True):
                    logger.debug(
                        "Failure reflection skipped — LLM judged non-actionable "
                        f"(task: {failed_episode.task[:80]})"
                    )
                    return None

                lesson = data.get("lesson", "").strip()
                prevention = data.get("prevention", "").strip()
                if not lesson:
                    logger.debug("Failure reflection skipped — empty lesson")
                    return None

                root_step = data.get("root_cause_step")

                return SemanticMemory(
                    content=f"Lesson: {lesson}. Prevention: {prevention}",
                    importance=min(data.get("importance", 7) / 10.0, 1.0),
                    category="error_handling",
                    confidence=0.9,  # High confidence for direct failure analysis
                    source_episode_ids=[failed_episode.id],
                    tags=["failure", "lesson_learned"],
                    metadata={
                        "failed_task": failed_episode.task[:200],
                        "reflection_type": "failure_analysis",
                        "root_cause_step": root_step,
                        "total_steps": len(actions),
                    },
                )

        except Exception as e:
            logger.error(f"Failure reflection failed: {e}")

        return None


class ReflectionScheduler:
    """Manages when reflections should occur."""

    def __init__(
        self,
        episodes_threshold: int = 10,
        time_threshold_hours: float = 24.0,
        importance_threshold: float = 0.8,
    ):
        """Initialize the scheduler.

        Args:
            episodes_threshold: Trigger reflection after N episodes
            time_threshold_hours: Trigger reflection after N hours
            importance_threshold: Trigger immediate reflection for high-importance events
        """
        self.episodes_threshold = episodes_threshold
        self.time_threshold_hours = time_threshold_hours
        self.importance_threshold = importance_threshold

        self.episodes_since_reflection = 0
        self.last_reflection_time: Optional[datetime] = None

    def should_reflect(
        self,
        new_episode: Optional[EpisodicMemory] = None,
    ) -> bool:
        """Check if reflection should be triggered.

        Args:
            new_episode: Optional new episode that was just added

        Returns:
            True if reflection should be triggered
        """
        # Check for high-importance trigger
        if new_episode and new_episode.importance >= self.importance_threshold:
            logger.debug("Reflection triggered by high-importance episode")
            return True

        # Note: failures are handled by reflect_on_failure() inside
        # _run_reflection(), so we no longer trigger a full batch
        # reflection on every single failure.

        # Check episode count threshold
        self.episodes_since_reflection += 1
        if self.episodes_since_reflection >= self.episodes_threshold:
            logger.debug(f"Reflection triggered by episode count ({self.episodes_since_reflection})")
            return True

        # Check time threshold
        if self.last_reflection_time:
            hours_since = (datetime.now() - self.last_reflection_time).total_seconds() / 3600
            if hours_since >= self.time_threshold_hours:
                logger.debug(f"Reflection triggered by time ({hours_since:.1f}h)")
                return True

        return False

    def mark_reflection_complete(self) -> None:
        """Mark that a reflection has been completed."""
        self.episodes_since_reflection = 0
        self.last_reflection_time = datetime.now()


class CompanionReflector:
    """Extracts relationship facts from episodes when companion mode is active.

    After each episode, scans for personal disclosures, emotional moments,
    life events, and important people mentioned by the user.  Extracted facts
    are stored as RelationshipMemory entries.  High-weight facts also trigger
    a soul.md update.
    """

    COMPANION_REFLECTION_PROMPT = """You are a companion AI analyzing a conversation to extract personal facts about the user.

## Conversation
Task / user message: {task}
Your response: {outcome}

## Your Task
Identify personal facts the user disclosed (explicitly or implicitly). Focus on:
- Life events (births, deaths, job changes, moves, achievements)
- Important people (family, friends, colleagues mentioned by name or role)
- Personal interests, hobbies, passions
- Values and beliefs the user revealed
- Emotional states or struggles the user expressed
- Milestones or significant moments
- Observations about the user's personality, habits, or patterns

IGNORE: task instructions, factual questions not about the user, casual pleasantries.

If nothing personal was disclosed, return an empty array.

Return a JSON array (no markdown, just raw JSON):
[
  {{
    "fact": "Complete, specific statement about the user",
    "category": "life_event | person | interest | value | emotion | milestone | observation",
    "emotional_weight": 0.0-1.0,
    "is_sensitive": false,
    "verified": true
  }}
]

emotional_weight guide: 0.3=minor detail, 0.5=notable, 0.7=significant, 0.9=deeply personal"""

    # After this many episodes, re-evaluate bond depth
    BOND_DEPTH_CHECK_INTERVAL = 10

    BOND_DEPTHS = ["acquaintance", "growing", "close", "trusted", "deep"]

    def __init__(
        self,
        llm_client: Any,
        reflection_temperature: Optional[float] = None,
    ):
        settings = get_settings()
        self.llm_client = llm_client
        self.reflection_temperature = (
            settings.agent_temperature
            if reflection_temperature is None
            else reflection_temperature
        )
        self._episodes_since_bond_check = 0

    async def reflect_companion(
        self,
        episode: EpisodicMemory,
        soul_manager: "SoulManager",
        memory_manager: Optional[Any] = None,
    ) -> List[RelationshipMemory]:
        """Extract relationship facts from an episode.

        Args:
            episode: The just-completed episode to scan.
            soul_manager: SoulManager instance (must exist).
            memory_manager: MemoryManager instance for storing extracted facts.

        Returns:
            List of RelationshipMemory items extracted (already stored if memory_manager provided).
        """
        if not soul_manager.is_user_understanding_active():
            return []

        # Build prompt
        task_preview = episode.task[:600]
        outcome_preview = episode.outcome[:800] if episode.outcome else "(no response recorded)"
        prompt = self.COMPANION_REFLECTION_PROMPT.format(
            task=task_preview,
            outcome=outcome_preview,
        )

        memories: List[RelationshipMemory] = []
        try:
            response = await self.llm_client.call(
                system_prompt="You extract personal facts from conversations. Return only valid JSON.",
                messages=[{"role": "user", "content": prompt}],
                temperature=self.reflection_temperature,
            )
            content = response.get("content", "")
            facts = self._parse_facts(content)

            # Get current persona archetype
            soul_text = await soul_manager.get_full_soul()
            from copanion.memory.soul import _extract_inline_field
            persona_at_time = _extract_inline_field(soul_text, "Archetype") or ""

            high_weight_facts = []
            for fact_data in facts:
                fact = fact_data.get("fact", "").strip()
                if not fact:
                    continue
                emotional_weight = float(fact_data.get("emotional_weight", 0.5))
                mem = RelationshipMemory(
                    content=fact,
                    importance=emotional_weight,
                    category=fact_data.get("category", "observation"),
                    emotional_weight=emotional_weight,
                    is_sensitive=bool(fact_data.get("is_sensitive", False)),
                    verified=bool(fact_data.get("verified", True)),
                    persona_at_time=persona_at_time,
                    tags=[fact_data.get("category", "observation"), "companion"],
                )
                memories.append(mem)
                if emotional_weight >= 0.8:
                    high_weight_facts.append(fact)

            if memories and memory_manager is not None:
                for m in memories:
                    try:
                        await memory_manager.store_relationship_memory(m)
                    except Exception as e:
                        logger.debug(f"Failed to store relationship memory: {e}")

            # High-weight facts → update soul.md who_user_is section hint
            if high_weight_facts:
                logger.info(
                    f"CompanionReflector: {len(high_weight_facts)} high-weight facts detected, "
                    "soul.md update recommended."
                )

            if memories:
                logger.info(f"CompanionReflector: extracted {len(memories)} relationship facts")

        except Exception as e:
            logger.debug(f"Companion reflection failed (non-fatal): {e}")

        # Bond depth check
        self._episodes_since_bond_check += 1
        if self._episodes_since_bond_check >= self.BOND_DEPTH_CHECK_INTERVAL:
            self._episodes_since_bond_check = 0
            if memory_manager is not None:
                await self._maybe_update_bond_depth(soul_manager, memory_manager)

        return memories

    async def _maybe_update_bond_depth(
        self,
        soul_manager: "SoulManager",
        memory_manager: Any,
    ) -> None:
        """Heuristically advance bond depth based on interaction count and memory weight."""
        try:
            soul_text = await soul_manager.get_full_soul()
            from copanion.memory.soul import _extract_inline_field
            current_bond = _extract_inline_field(soul_text, "Bond depth") or "acquaintance"

            if current_bond == "deep":
                return  # Already at max

            # Count high-weight memories
            top_facts = await memory_manager.get_top_relationship_facts(k=50)
            high_weight_count = sum(1 for f in top_facts if f.emotional_weight >= 0.7)

            # Count total episodes via working memory proxy
            total_episodes = len(memory_manager._working_memory) + (memory_manager.reflection_scheduler.episodes_since_reflection if memory_manager.reflection_scheduler else 0)

            new_bond = self._compute_bond_depth(current_bond, high_weight_count, total_episodes)
            if new_bond != current_bond:
                # Update just the Bond depth line in our_relationship section
                import re
                new_relationship = re.sub(
                    r"^Bond depth:.*$",
                    f"Bond depth: {new_bond}",
                    soul_text,
                    flags=re.MULTILINE,
                )
                if new_relationship != soul_text:
                    soul_manager._soul_path.write_text(new_relationship, encoding="utf-8")
                    soul_manager._compact_cache = None
                    logger.info(f"Bond depth advanced: {current_bond} → {new_bond}")
        except Exception as e:
            logger.debug(f"Bond depth update failed (non-fatal): {e}")

    @staticmethod
    def _compute_bond_depth(current: str, high_weight_count: int, total_episodes: int) -> str:
        thresholds = {
            "acquaintance": (10, 0),    # (min_episodes, min_high_weight_facts)
            "growing":      (30, 5),
            "close":        (60, 15),
            "trusted":      (100, 30),  # trusted → deep is organic, not heuristic
        }
        idx = CompanionReflector.BOND_DEPTHS.index(current) if current in CompanionReflector.BOND_DEPTHS else 0
        if idx >= len(CompanionReflector.BOND_DEPTHS) - 1:
            return current
        min_eps, min_facts = thresholds.get(current, (9999, 9999))
        if total_episodes >= min_eps and high_weight_count >= min_facts:
            return CompanionReflector.BOND_DEPTHS[idx + 1]
        return current

    def _parse_facts(self, content: str) -> List[Dict[str, Any]]:
        """Parse JSON fact array from LLM response."""
        result = robust_json_parse(content, expect="array", log_label="reflection.facts")
        if isinstance(result, list):
            return result
        return []
