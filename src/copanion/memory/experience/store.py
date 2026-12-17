"""ExperienceStore — dual-layer storage for experience .md files + ChromaDB index."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from loguru import logger

from copanion.memory.experience.types import (
    ExperienceEntry,
    ExperienceMatch,
    ExperienceMetadata,
    SyncReport,
)

try:
    import chromadb
    from chromadb.config import Settings as ChromaSettings
except ImportError:
    chromadb = None
    ChromaSettings = None

# Valid experience name pattern
_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
EXPERIENCE_COLLECTION = "experience_metadata"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(s: str) -> datetime:
    """Parse an ISO-8601 string to a timezone-aware datetime (UTC if naive)."""
    if not s:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _slugify(name: str) -> str:
    """Normalize a name to a valid slug."""
    s = name.lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    return s[:80]  # reasonable max length


def _parse_frontmatter(content: str) -> tuple[Dict[str, Any], str]:
    """Parse YAML frontmatter from markdown content.

    Returns (frontmatter_dict, body_without_frontmatter).
    """
    if not content.startswith("---"):
        return {}, content

    end = content.find("\n---", 3)
    if end == -1:
        return {}, content

    yaml_block = content[3:end].strip()
    body = content[end + 4:].lstrip("\n")
    try:
        fm = yaml.safe_load(yaml_block)
        if not isinstance(fm, dict):
            fm = {}
    except Exception:
        fm = {}
    return fm, body


def _build_frontmatter(
    name: str,
    description: str,
    tags: List[str],
    created_at: str,
    updated_at: str,
    version: int,
) -> str:
    """Build YAML frontmatter string."""
    fm: Dict[str, Any] = {
        "name": name,
        "description": description,
        "tags": tags,
    }
    fm["created_at"] = created_at
    fm["updated_at"] = updated_at
    fm["version"] = version
    return "---\n" + yaml.dump(fm, default_flow_style=False, allow_unicode=True).rstrip() + "\n---\n"


def _atomic_write(path: Path, content: str) -> None:
    """Write content atomically via tmp-file + rename."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class ExperienceStore:
    """Manages experience .md files and their ChromaDB metadata index."""

    def __init__(
        self,
        experience_dir: str | Path,
        chroma_persist_dir: str | Path,
        embedder: Any,  # OpenAIEmbedder
    ):
        self.experience_dir = Path(experience_dir)
        self.experience_dir.mkdir(parents=True, exist_ok=True)
        self._embedder = embedder

        if chromadb is None:
            raise ImportError("chromadb is required")

        # Reuse the same PersistentClient directory as the main memory store
        self._chroma = chromadb.PersistentClient(
            path=str(chroma_persist_dir),
            settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
        )
        self._collection = self._chroma.get_or_create_collection(
            name=EXPERIENCE_COLLECTION,
            metadata={"hnsw:space": "cosine"},
        )
        logger.info(
            f"ExperienceStore initialized (dir={self.experience_dir}, "
            f"indexed={self._collection.count()})"
        )

    # ── CRUD ────────────────────────────────────────────────────────

    async def add(
        self,
        name: str,
        content: str,
        description: str,
        tags: List[str],
    ) -> str:
        """Write .md file + add to ChromaDB index. Returns file path."""
        slug = _slugify(name)
        if not slug:
            raise ValueError(f"Invalid experience name: {name!r}")

        # Collision check
        file_path = self.experience_dir / f"{slug}.md"
        if await asyncio.to_thread(file_path.exists):
            suffix = _sha256(name + _now_iso())[:4]
            slug = f"{slug}-{suffix}"
            file_path = self.experience_dir / f"{slug}.md"

        now = _now_iso()

        # Build full markdown
        frontmatter = _build_frontmatter(
            name=slug,
            description=description,
            tags=tags,
            created_at=now,
            updated_at=now,
            version=1,
        )
        full_content = frontmatter + "\n" + content
        content_hash = _sha256(full_content)

        # Write file atomically
        await asyncio.to_thread(_atomic_write, file_path, full_content)

        # Embed description
        embedding = await self._embedder.embed(description)

        # Index in ChromaDB
        doc_id = f"exp_{slug}"
        await asyncio.to_thread(
            self._collection.add,
            ids=[doc_id],
            documents=[description],
            embeddings=[embedding],
            metadatas=[{
                "name": slug,
                "file_path": str(file_path),
                "description": description[:500],
                "tags": ",".join(tags),
                "text_length": len(full_content),
                "created_at": now,
                "updated_at": now,
                "last_used_at": "",
                "use_count": 0,
                "version": 1,
                "content_hash": content_hash,
                "reinforcement_count": 0,
            }],
        )
        logger.info(f"Experience added: {slug} ({file_path})")
        return str(file_path)

    async def get(self, name: str) -> Optional[ExperienceEntry]:
        """Load experience by name: read .md file + DB metadata."""
        slug = _slugify(name)
        doc_id = f"exp_{slug}"

        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=[doc_id],
                include=["metadatas"],
            )
        except Exception:
            return None

        if not result["ids"]:
            return None

        meta = result["metadatas"][0]
        file_path = Path(meta["file_path"])

        if not await asyncio.to_thread(file_path.exists):
            return None

        content = await asyncio.to_thread(file_path.read_text, encoding="utf-8")
        tags = [t.strip() for t in meta.get("tags", "").split(",") if t.strip()]

        return ExperienceEntry(
            name=meta["name"],
            description=meta["description"],
            tags=tags,
            content=content,
            file_path=str(file_path),
            created_at=_parse_iso(meta.get("created_at", "")),
            updated_at=_parse_iso(meta.get("updated_at", "")),
            last_used_at=_parse_iso(meta["last_used_at"]) if meta.get("last_used_at") else None,
            use_count=int(meta.get("use_count", 0)),
            version=int(meta.get("version", 1)),
            content_hash=meta.get("content_hash", ""),
            reinforcement_count=int(meta.get("reinforcement_count", 0)),
        )

    async def update_content(self, name: str, new_content: str) -> bool:
        """Overwrite .md content, bump version, re-embed, update DB."""
        slug = _slugify(name)
        doc_id = f"exp_{slug}"

        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=[doc_id],
                include=["metadatas"],
            )
        except Exception:
            return False

        if not result["ids"]:
            return False

        meta = result["metadatas"][0]
        file_path = Path(meta["file_path"])

        # Parse new content for frontmatter
        fm, body = _parse_frontmatter(new_content)
        now = _now_iso()
        new_version = int(meta.get("version", 1)) + 1
        description = fm.get("description", meta["description"])
        tags = fm.get("tags", [t.strip() for t in meta.get("tags", "").split(",") if t.strip()])
        if isinstance(tags, str):
            tags = [tags]

        # Rebuild frontmatter with bumped version
        frontmatter = _build_frontmatter(
            name=slug,
            description=description,
            tags=tags,
            created_at=meta.get("created_at", now),
            updated_at=now,
            version=new_version,
        )
        full_content = frontmatter + "\n" + body
        content_hash = _sha256(full_content)

        await asyncio.to_thread(_atomic_write, file_path, full_content)

        # Re-embed
        embedding = await self._embedder.embed(description)

        await asyncio.to_thread(
            self._collection.update,
            ids=[doc_id],
            documents=[description],
            embeddings=[embedding],
            metadatas=[{
                "name": slug,
                "file_path": str(file_path),
                "description": description[:500],
                "tags": ",".join(tags),
                "text_length": len(full_content),
                "created_at": meta.get("created_at", now),
                "updated_at": now,
                "last_used_at": meta.get("last_used_at", ""),
                "use_count": int(meta.get("use_count", 0)),
                "version": new_version,
                "content_hash": content_hash,
                "reinforcement_count": int(meta.get("reinforcement_count", 0)),
            }],
        )
        logger.info(f"Experience updated: {slug} (v{new_version})")
        return True

    async def increment_reinforcement(self, name: str, by: int = 1) -> int:
        """Bump an experience's ``reinforcement_count`` and return the new value.

        Called when a later, similar lesson is merged into this one — i.e. the
        lesson was learned again. Read-modify-write of the ChromaDB metadata so
        all other fields are preserved. Returns ``-1`` if the experience is
        unknown.
        """
        slug = _slugify(name)
        doc_id = f"exp_{slug}"
        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=[doc_id],
                include=["metadatas"],
            )
        except Exception:
            return -1
        if not result["ids"]:
            return -1
        meta = dict(result["metadatas"][0])
        new_count = int(meta.get("reinforcement_count", 0)) + int(by)
        meta["reinforcement_count"] = new_count
        try:
            await asyncio.to_thread(
                self._collection.update,
                ids=[doc_id],
                metadatas=[meta],
            )
        except Exception as e:
            logger.warning(f"Failed to increment reinforcement for {slug}: {e}")
            return -1
        return new_count

    async def mark_promoted(self, name: str, skill_slug: str) -> bool:
        """Record that an experience was promoted to a candidate skill.

        Stores ``promoted_skill`` in the experience's metadata so the promoter
        does not re-promote the same lesson on every pass. Returns False if the
        experience is unknown.
        """
        slug = _slugify(name)
        doc_id = f"exp_{slug}"
        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=[doc_id],
                include=["metadatas"],
            )
        except Exception:
            return False
        if not result["ids"]:
            return False
        meta = dict(result["metadatas"][0])
        meta["promoted_skill"] = str(skill_slug)
        try:
            await asyncio.to_thread(
                self._collection.update,
                ids=[doc_id],
                metadatas=[meta],
            )
        except Exception as e:
            logger.warning(f"Failed to mark {slug} promoted: {e}")
            return False
        return True

    async def get_promoted_skill(self, name: str) -> Optional[str]:
        """Return the candidate-skill slug an experience was promoted to, if any."""
        slug = _slugify(name)
        doc_id = f"exp_{slug}"
        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=[doc_id],
                include=["metadatas"],
            )
        except Exception:
            return None
        if not result["ids"]:
            return None
        val = result["metadatas"][0].get("promoted_skill", "")
        return str(val) or None

    async def delete(self, name: str) -> bool:
        """Remove .md file + ChromaDB entry."""
        slug = _slugify(name)
        doc_id = f"exp_{slug}"

        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=[doc_id],
                include=["metadatas"],
            )
        except Exception:
            return False

        if not result["ids"]:
            return False

        meta = result["metadatas"][0]
        file_path = Path(meta["file_path"])
        if await asyncio.to_thread(file_path.exists):
            await asyncio.to_thread(file_path.unlink)

        await asyncio.to_thread(self._collection.delete, ids=[doc_id])
        logger.info(f"Experience deleted: {slug}")
        return True

    # ── Retrieval ───────────────────────────────────────────────────

    async def search(
        self,
        query: str,
        k: int = 3,
        min_similarity: float = 0.3,
    ) -> List[ExperienceMatch]:
        """Vector search over experience descriptions."""
        collection_count = await asyncio.to_thread(self._collection.count)
        if collection_count == 0:
            return []

        embedding = await self._embedder.embed(query)
        results = await asyncio.to_thread(
            self._collection.query,
            query_embeddings=[embedding],
            n_results=min(k, collection_count),
            include=["metadatas", "distances"],
        )

        matches = []
        for i, doc_id in enumerate(results["ids"][0]):
            if doc_id == "_batch_update_sentinel":
                continue
            # ChromaDB returns cosine distance; similarity = 1 - distance
            distance = results["distances"][0][i]
            similarity = 1.0 - distance
            if similarity < min_similarity:
                continue

            meta = results["metadatas"][0][i]
            tags = [t.strip() for t in meta.get("tags", "").split(",") if t.strip()]
            last_used = _parse_iso(meta["last_used_at"]) if meta.get("last_used_at") else None

            matches.append(ExperienceMatch(
                name=meta["name"],
                description=meta.get("description", ""),
                tags=tags,
                file_path=meta.get("file_path", ""),
                similarity=round(similarity, 4),
                use_count=int(meta.get("use_count", 0)),
                last_used_at=last_used,
            ))

        return matches

    async def load_content(self, name: str) -> Optional[str]:
        """Read full .md content. Updates use_count and last_used_at."""
        slug = _slugify(name)
        doc_id = f"exp_{slug}"

        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=[doc_id],
                include=["metadatas"],
            )
        except Exception:
            return None

        if not result["ids"]:
            return None

        meta = result["metadatas"][0]
        file_path = Path(meta["file_path"])

        if not await asyncio.to_thread(file_path.exists):
            return None

        content = await asyncio.to_thread(file_path.read_text, encoding="utf-8")

        # Update usage stats
        now = _now_iso()
        new_count = int(meta.get("use_count", 0)) + 1
        meta_update = dict(meta)
        meta_update["last_used_at"] = now
        meta_update["use_count"] = new_count
        await asyncio.to_thread(
            self._collection.update,
            ids=[doc_id],
            metadatas=[meta_update],
        )

        return content

    # ── Sync ────────────────────────────────────────────────────────

    async def sync_from_disk(self) -> SyncReport:
        """Reconcile ChromaDB index with disk state."""
        report = SyncReport()

        # Get all indexed entries
        indexed: Dict[str, Dict[str, Any]] = {}
        all_data = await asyncio.to_thread(
            self._collection.get,
            include=["metadatas"],
        )
        for i, doc_id in enumerate(all_data["ids"]):
            if doc_id == "_batch_update_sentinel":
                continue
            meta = all_data["metadatas"][i]
            indexed[meta["name"]] = meta

        # Scan disk
        disk_files: Dict[str, Path] = {}
        md_files = await asyncio.to_thread(
            lambda: sorted(self.experience_dir.glob("*.md"))
        )
        for md_file in md_files:
            stem = md_file.stem
            disk_files[stem] = md_file

        # Detect removed: indexed but not on disk
        for name in list(indexed.keys()):
            if name not in disk_files:
                doc_id = f"exp_{name}"
                await asyncio.to_thread(self._collection.delete, ids=[doc_id])
                report.removed.append(name)
                logger.info(f"Experience removed from index (file deleted): {name}")

        # Detect added or modified
        for stem, md_file in disk_files.items():
            try:
                content = await asyncio.to_thread(md_file.read_text, encoding="utf-8")
            except Exception as e:
                report.errors.append(f"{stem}: {e}")
                continue

            content_hash = _sha256(content)

            if stem in indexed:
                # Check if modified
                if indexed[stem].get("content_hash") != content_hash:
                    await self._reindex_file(stem, md_file, content, content_hash, indexed[stem])
                    report.updated.append(stem)
            else:
                # New file
                await self._index_new_file(stem, md_file, content, content_hash)
                report.added.append(stem)

        if report.added or report.updated or report.removed:
            logger.info(
                f"Experience sync: added={len(report.added)}, "
                f"updated={len(report.updated)}, removed={len(report.removed)}"
            )
        return report

    async def _reindex_file(
        self,
        name: str,
        file_path: Path,
        content: str,
        content_hash: str,
        old_meta: Dict[str, Any],
    ) -> None:
        """Re-index a modified file."""
        fm, _ = _parse_frontmatter(content)
        description = fm.get("description", old_meta.get("description", name))
        tags = fm.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]

        embedding = await self._embedder.embed(str(description))
        now = _now_iso()

        doc_id = f"exp_{name}"
        await asyncio.to_thread(
            self._collection.update,
            ids=[doc_id],
            documents=[str(description)],
            embeddings=[embedding],
            metadatas=[{
                "name": name,
                "file_path": str(file_path),
                "description": str(description)[:500],
                "tags": ",".join(str(t) for t in tags),
                "text_length": len(content),
                "created_at": old_meta.get("created_at", now),
                "updated_at": now,
                "last_used_at": old_meta.get("last_used_at", ""),
                "use_count": int(old_meta.get("use_count", 0)),
                "version": int(old_meta.get("version", 1)) + 1,
                "content_hash": content_hash,
                "reinforcement_count": int(old_meta.get("reinforcement_count", 0)),
            }],
        )
        logger.info(f"Experience re-indexed: {name}")

    async def _index_new_file(
        self,
        name: str,
        file_path: Path,
        content: str,
        content_hash: str,
    ) -> None:
        """Index a user-added file."""
        fm, body = _parse_frontmatter(content)

        # Graceful defaults for user files without frontmatter
        description = fm.get("description", "")
        if not description:
            # Use first non-header line
            for line in body.strip().split("\n"):
                line = line.strip()
                if line and not line.startswith("#"):
                    description = line[:200]
                    break
            if not description:
                description = name.replace("-", " ").title()

        tags = fm.get("tags", ["user-contributed"])
        if isinstance(tags, str):
            tags = [tags]

        now = fm.get("created_at", _now_iso())
        embedding = await self._embedder.embed(str(description))

        doc_id = f"exp_{name}"
        await asyncio.to_thread(
            self._collection.add,
            ids=[doc_id],
            documents=[str(description)],
            embeddings=[embedding],
            metadatas=[{
                "name": name,
                "file_path": str(file_path),
                "description": str(description)[:500],
                "tags": ",".join(str(t) for t in tags),
                "text_length": len(content),
                "created_at": str(now),
                "updated_at": _now_iso(),
                "last_used_at": "",
                "use_count": 0,
                "version": 1,
                "content_hash": content_hash,
            }],
        )
        logger.info(f"Experience indexed (new file): {name}")

    # ── Listing / metadata queries ──────────────────────────────────

    async def list_all(self) -> List[ExperienceMetadata]:
        """List all indexed experiences (metadata only)."""
        all_data = await asyncio.to_thread(
            self._collection.get,
            include=["metadatas"],
        )
        items = []
        for i, doc_id in enumerate(all_data["ids"]):
            if doc_id == "_batch_update_sentinel":
                continue
            meta = all_data["metadatas"][i]
            tags = [t.strip() for t in meta.get("tags", "").split(",") if t.strip()]
            items.append(ExperienceMetadata(
                name=meta["name"],
                description=meta.get("description", ""),
                tags=tags,
                file_path=meta.get("file_path", ""),
                created_at=_parse_iso(meta.get("created_at", "")),
                updated_at=_parse_iso(meta.get("updated_at", "")),
                last_used_at=_parse_iso(meta["last_used_at"]) if meta.get("last_used_at") else None,
                use_count=int(meta.get("use_count", 0)),
                version=int(meta.get("version", 1)),
                reinforcement_count=int(meta.get("reinforcement_count", 0)),
            ))
        return items

    async def get_last_update_time(self) -> Optional[datetime]:
        """Return the most recent updated_at across all experiences."""
        all_data = await asyncio.to_thread(
            self._collection.get,
            include=["metadatas"],
        )
        if not all_data["ids"]:
            return None

        latest = None
        for i, doc_id in enumerate(all_data["ids"]):
            if doc_id == "_batch_update_sentinel":
                continue
            meta = all_data["metadatas"][i]
            ts = meta.get("updated_at", "")
            if ts:
                dt = _parse_iso(ts)
                if latest is None or dt > latest:
                    latest = dt
        return latest

    async def get_last_batch_update_time(self) -> Optional[datetime]:
        """Return the last batch update timestamp.

        Stored in a special sentinel document in the collection.
        """
        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=["_batch_update_sentinel"],
                include=["metadatas"],
            )
            if result["ids"]:
                ts = result["metadatas"][0].get("timestamp", "")
                return _parse_iso(ts) if ts else None
        except Exception:
            pass
        return None

    async def set_last_batch_update_time(self, dt: datetime) -> None:
        """Record the last batch update timestamp."""
        ts = dt.isoformat()
        meta = {"timestamp": ts, "name": "_sentinel", "description": "batch update sentinel"}
        try:
            result = await asyncio.to_thread(
                self._collection.get,
                ids=["_batch_update_sentinel"],
            )
            if result["ids"]:
                await asyncio.to_thread(
                    self._collection.update,
                    ids=["_batch_update_sentinel"],
                    metadatas=[meta],
                )
            else:
                # Must provide an embedding that matches the collection dimension.
                # Embed a fixed string so the sentinel has a valid vector.
                sentinel_embedding = await self._embedder.embed("batch update sentinel")
                await asyncio.to_thread(
                    self._collection.add,
                    ids=["_batch_update_sentinel"],
                    documents=["batch update sentinel"],
                    embeddings=[sentinel_embedding],
                    metadatas=[meta],
                )
        except Exception as e:
            logger.warning(f"Failed to set batch update time: {e}")

    def count(self) -> int:
        """Return the number of indexed experiences (excludes sentinel)."""
        total = self._collection.count()
        # Subtract sentinel if present
        try:
            result = self._collection.get(ids=["_batch_update_sentinel"])
            if result["ids"]:
                total -= 1
        except Exception:
            pass
        return max(total, 0)
