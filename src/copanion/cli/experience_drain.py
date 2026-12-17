"""Standalone CLI entry point that runs ONLY the experience batch
updater and exits.

Spawned by the main agent process (see ``Agent._post_finalize_task``)
in **one-shot CLI mode** when ``BACKGROUND_DETACH_AT_EXIT=true`` /
``--detach-background`` is set, so the user-blocking CLI run can exit
immediately while experience extraction — a 20-75 second LLM job on
heavy auto-research tasks — keeps running in a detached child process.

Not used by ``--api``, ``--chat``, or ``--scheduler``: those modes are
long-lived and already return the answer to the client before the
in-process updater runs, so there is nothing to detach. Copanion's
CLI parser actively clears ``BACKGROUND_DETACH_AT_EXIT`` for those
modes so this entry point is never spawned per-request from a server.

Reads its config from the standard ``.env``-loaded settings; takes no
positional arguments. Exits 0 on success, non-zero only when
bootstrap fails entirely (e.g. LLM credentials missing).

Usage
-----

::

    python -m copanion.cli.experience_drain

The spawning agent passes the child the same ``FILE_BASE_PATH`` and
LLM credentials it had via the inherited process environment, so
``get_settings()`` resolves to the same values as the parent.
"""

from __future__ import annotations

import asyncio
import os
import sys

from loguru import logger

from copanion.utils.config import get_settings
from copanion.utils.logger import setup_logging


async def _drain() -> int:
    settings = get_settings()
    setup_logging(
        level=settings.log_level,
        format_type=settings.log_format,
        log_file=settings.log_file,
        sink=sys.stderr,
    )
    if not settings.experience_enabled or not settings.experience_auto_extract:
        logger.info("experience_drain: extraction disabled — exiting")
        return 0

    # Lazy imports: keep this entry point as lean as possible so the
    # detached subprocess's cold-start is fast (the whole point of
    # detaching is to remove perceived latency).
    from copanion.core.bootstrap import initialize_llm_client
    from copanion.memory.embedder import OpenAIEmbedder
    from copanion.memory.experience.store import ExperienceStore
    from copanion.memory.experience.updater import ExperienceUpdateSubagent

    llm_client = await initialize_llm_client(settings)
    if llm_client is None:
        logger.error("experience_drain: LLM client init failed — extraction skipped")
        return 1

    try:
        embedder = OpenAIEmbedder(
            api_key=settings.openai_api_key,
            model=settings.memory_embedding_model,
            base_url=settings.memory_embedding_base_url or settings.openai_base_url,
            api_type=settings.api_type,
            azure_api_version=settings.azure_api_version,
        )
        experience_store = ExperienceStore(
            experience_dir=settings.experience_dir,
            chroma_persist_dir=settings.memory_persist_directory,
            embedder=embedder,
        )
    except Exception as e:
        logger.error(f"experience_drain: experience store init failed: {e}")
        return 1

    log_dir = os.path.join(settings.file_base_path or "/tmp", "agent-logs")
    updater = ExperienceUpdateSubagent(
        experience_store=experience_store,
        llm_client=llm_client,
        log_dir=log_dir,
        max_per_extraction=settings.experience_max_per_extraction,
        min_tool_calls=settings.experience_min_tool_calls,
        min_duration=settings.experience_min_duration,
        dedup_threshold=settings.experience_dedup_threshold,
        update_interval_days=settings.experience_update_interval_days,
    )

    try:
        report = await updater.run()
        logger.info(
            "experience_drain: complete "
            f"(extracted={len(getattr(report, 'extracted', []))}, "
            f"merged={len(getattr(report, 'merged', []))}, "
            f"logs={getattr(report, 'logs_processed', 0)}, "
            f"skipped={getattr(report, 'logs_skipped', 0)})"
        )
        return 0
    except Exception as e:
        logger.warning(f"experience_drain: updater run failed: {e}")
        return 1


def main() -> None:
    try:
        rc = asyncio.run(_drain())
    except KeyboardInterrupt:
        rc = 130
    except Exception as e:  # pragma: no cover — defensive top-level
        logger.error(f"experience_drain: fatal: {e}")
        rc = 1
    sys.exit(rc)


if __name__ == "__main__":
    main()
