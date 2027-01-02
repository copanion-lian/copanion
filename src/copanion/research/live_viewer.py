"""Publish read-only research links at task boundaries, without research hooks."""
from __future__ import annotations

from contextvars import ContextVar
from functools import lru_cache
import hashlib
import importlib.util
import os
from pathlib import Path
import threading
import time
from urllib.parse import quote

from loguru import logger

from copanion.assets import ASSETS

# Set by the native HTTP/WebSocket entry point, so forwarded ports and URL
# prefixes come from the user's connection rather than the server's bind address.
public_base: ContextVar[str | None] = ContextVar("research_viewer_public_base", default=None)


@lru_cache(maxsize=1)
def viewer_module():
    path = ASSETS / "scripts/demo/live_view.py"
    spec = importlib.util.spec_from_file_location("copanion_live_view", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sources(workspace):
    """Inspect only metadata locations, never recurse through data or run trees."""
    root = Path(workspace).resolve()
    candidates = {root, root / "study", root / "mltrainer"}
    for pattern in ("experiments/*", "*/experiments/*", "problems/*/experiments/*"):
        candidates.update(root.glob(pattern))
    found = set()
    for path in candidates:
        path = path.resolve()
        if not path.is_relative_to(root):
            continue
        if (path / "mltrainer/study.json").is_file():
            path = (path / "mltrainer").resolve()
        if path.is_relative_to(root) and (
            (path / "study.json").is_file() or (path / "experiment_contract.json").is_file()
        ):
            found.add(path)
    return sorted(found)


class ResearchViews:
    """One cached viewer per source; CLI listeners live only with this process."""

    def __init__(self):
        self.views = {}
        self.servers = {}
        self.lock = threading.RLock()
        self.begin_turn()

    def begin_turn(self):
        self.announced = set()
        self.links = []
        self.last_check = 0
        self.workspace = None
        self.failed = False

    def _link(self, source):
        key = hashlib.sha256(str(source).encode()).hexdigest()[:20]
        with self.lock:
            if key not in self.views:
                view = viewer_module().Viewer(source)
                self.views[key] = view
            base = public_base.get()
            if base:
                url = base.rstrip("/") + f"/research-view/{key}/"
            else:
                if key not in self.servers:
                    server = viewer_module().serve(self.views[key], 0, 3)
                    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .25}, daemon=True)
                    worker.start()
                    self.servers[key] = (server, worker)
                url = f"http://127.0.0.1:{self.servers[key][0].server_port}/"
        # A shell on a remote server cannot discover the user's SSH forwarding.
        remote = not base and bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_CLIENT"))
        label = "Research progress" if not remote else "Research progress (server-local; forward this port first)"
        return {"source": str(source), "url": quote(url, safe=":/[]%?=&"), "label": label}

    def update(self, agent, event):
        """Return at most one announcement; failures never block the agent loop."""
        if event.get("type") not in {"step_start", "tool_result", "final_result"} or self.failed:
            return None
        if getattr(getattr(agent, "_exec_ctx", None), "subagent_depth", 0):
            return None
        try:
            workspace = agent.context.get_environment_state("active_workspace")
            if workspace != self.workspace:
                self.workspace, self.links, self.last_check = workspace, [], 0
            if workspace and (event["type"] == "final_result" or time.monotonic() - self.last_check >= 3):
                self.last_check = time.monotonic()
                self.links = [self._link(source) for source in sources(workspace)]
            fresh = [link for link in self.links if link["url"] not in self.announced]
            if event["type"] == "final_result":
                content = str(event.get("content") or "")
                missing = [link for link in self.links if link["url"] not in content]
                if missing:
                    event["content"] = content + "\n\n" + self.markdown(missing)
                    # Preserve the same final text in the saved conversation.
                    history = agent.context.conversation_history
                    if history and history[-1].role == "assistant" and history[-1].content == content:
                        history[-1].content = event["content"]
                event["research_views"] = self.links
            if not fresh:
                return None
            self.announced.update(link["url"] for link in fresh)
            text = self.markdown(fresh)
            from copanion.core.context import MessageRole
            agent.context.add_message(MessageRole.SYSTEM,
                "[[AGENT_HINT: ResearchViewer]] The runtime has made these read-only views available. "
                "Share the exact links with the user in the initial update and final report. "
                "The viewer does not prove execution liveness or research success. " + text + " [[/AGENT_HINT]]",
                metadata={"source": "research_viewer"})
            return {"type": "human_response", "content": text, "source": "research_viewer", "research_views": fresh}
        except Exception as exc:
            self.failed = True
            logger.warning(f"Research viewer unavailable; task continues: {type(exc).__name__}")
            return None

    @staticmethod
    def markdown(links):
        return "\n".join(f"[{link['label']}]({link['url']})" for link in links)

    def resource(self, key, path, etag=None):
        with self.lock:
            view = self.views.get(key)
            if view is None:
                return 404, b"Unknown research view", {"Content-Type": "text/plain"}
            view.poll()
            return viewer_module().response(view, path, etag)

    def close(self):
        for server, worker in self.servers.values():
            server.shutdown()
            server.server_close()
            worker.join(timeout=1)
        self.servers.clear()
