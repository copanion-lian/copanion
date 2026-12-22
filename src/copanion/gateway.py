"""Multi-user Gateway for Copanion.

Dynamically spawns one Worker (copanion.main --api) per user, proxies
all HTTP and WebSocket traffic to the correct Worker.

User identity is resolved from:
  1. Azure Entra ID header ``X-MS-CLIENT-PRINCIPAL-NAME`` (production)
  2. Query parameter ``user_id`` (local development)
  3. Falls back to ``"default"``

Usage::

    python -m copanion.gateway              # start on :8000
    python -m copanion.gateway --port 9000  # custom port
"""

from __future__ import annotations

import asyncio
import html
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from loguru import logger

from copanion import __version__
from copanion.api.workspace_preview import RefuseSandboxedPages


# ─── Configuration ────────────────────────────────────────────────────
GATEWAY_PORT = int(os.environ.get("GATEWAY_PORT", os.environ.get("API_PORT", "8000")))
GATEWAY_HOST = os.environ.get("GATEWAY_HOST", os.environ.get("API_HOST", "0.0.0.0"))
WORKER_HOST = "127.0.0.1"
WORKER_PORT_START = int(os.environ.get("WORKER_PORT_START", "8001"))
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "10"))
DATA_ROOT = os.environ.get("FILE_BASE_PATH", "/data")
WORKER_HEALTH_TIMEOUT = int(os.environ.get("WORKER_HEALTH_TIMEOUT", "120"))  # seconds
WORKER_IDLE_TIMEOUT = int(os.environ.get("WORKER_IDLE_TIMEOUT", "1800"))  # seconds (default 30 min)
REAPER_INTERVAL = int(os.environ.get("REAPER_INTERVAL", "60"))  # seconds between reaper scans
WORKER_HEALTH_CHECK_INTERVAL = float(
    os.environ.get("WORKER_HEALTH_CHECK_INTERVAL", "30")
)
WORKER_HEALTH_FAILURE_THRESHOLD = int(
    os.environ.get("WORKER_HEALTH_FAILURE_THRESHOLD", "3")
)
WORKER_WS_OPEN_TIMEOUT = float(os.environ.get("WORKER_WS_OPEN_TIMEOUT", "60"))
WORKER_WS_PING_INTERVAL = float(os.environ.get("WORKER_WS_PING_INTERVAL", "20"))
WORKER_WS_PING_TIMEOUT = float(os.environ.get("WORKER_WS_PING_TIMEOUT", "60"))
WORKER_WS_FAILURE_THRESHOLD = int(
    os.environ.get("WORKER_WS_FAILURE_THRESHOLD", "3")
)
WORKER_WS_CIRCUIT_COOLDOWN = float(
    os.environ.get("WORKER_WS_CIRCUIT_COOLDOWN", "30")
)
WS_SEND_QUEUE_SIZE = max(1, int(os.environ.get("WS_SEND_QUEUE_SIZE", "256")))
WS_SEND_TIMEOUT = float(os.environ.get("WS_SEND_TIMEOUT", "20"))


# ─── Worker Info ──────────────────────────────────────────────────────
@dataclass
class WorkerInfo:
    user_id: str
    port: int
    process: Optional[subprocess.Popen] = None
    status: str = "starting"       # starting | ready | error
    started_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    error_message: str = ""
    stdout_path: Optional[str] = None  # path to the on-disk worker stdout log
    health_status: str = "starting"  # starting | healthy | unhealthy
    health_failures: int = 0
    last_health_check: Optional[float] = None
    last_health_ok: Optional[float] = None
    health_error: str = ""
    ws_connect_failures: int = 0
    ws_circuit_open_until: float = 0.0
    ws_connect_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def touch(self):
        """Update last activity timestamp."""
        self.last_activity = time.time()

    def ws_circuit_retry_after(self) -> float:
        """Seconds before another backend handshake may be attempted."""
        return max(0.0, self.ws_circuit_open_until - time.monotonic())

    def record_ws_connect_success(self) -> None:
        self.ws_connect_failures = 0
        self.ws_circuit_open_until = 0.0

    def record_ws_connect_failure(self) -> None:
        self.ws_connect_failures += 1
        if self.ws_connect_failures >= max(1, WORKER_WS_FAILURE_THRESHOLD):
            self.ws_circuit_open_until = (
                time.monotonic() + max(0.0, WORKER_WS_CIRCUIT_COOLDOWN)
            )


# ─── Worker Manager ──────────────────────────────────────────────────
class WorkerManager:
    """Manages per-user Worker processes."""

    def __init__(self):
        self.workers: dict[str, WorkerInfo] = {}
        self._next_port = WORKER_PORT_START
        self._free_ports: list[int] = []
        self._lock = asyncio.Lock()

    def _allocate_port(self) -> int:
        if self._free_ports:
            return self._free_ports.pop()
        port = self._next_port
        self._next_port += 1
        return port

    def _release_port(self, port: int):
        if port not in self._free_ports:
            self._free_ports.append(port)

    @staticmethod
    def sanitize_user_id(raw: str) -> str:
        """Convert email / arbitrary string to a filesystem-safe identifier."""
        safe = raw.lower().strip()
        safe = safe.replace("@", "_at_")
        safe = re.sub(r"[^a-z0-9._\-]", "_", safe)
        return safe

    @staticmethod
    def display_name(raw_user_id: str) -> str:
        """Extract a human-friendly name from an email address."""
        name = raw_user_id.split("@")[0]
        # Convert "alice.bob" or "alice_bob" to "Alice Bob"
        parts = re.split(r"[._]", name)
        return " ".join(p.capitalize() for p in parts if p)

    async def get_or_create(self, raw_user_id: str) -> WorkerInfo:
        safe_id = self.sanitize_user_id(raw_user_id)
        async with self._lock:
            if safe_id in self.workers:
                w = self.workers[safe_id]
                # If the process died, re-spawn
                if w.process and w.process.poll() is not None:
                    logger.warning(f"Worker for {safe_id} died (exit={w.process.returncode}), re-spawning")
                    self._release_port(w.port)
                    del self.workers[safe_id]
                else:
                    w.touch()
                    return w

            if len(self.workers) >= MAX_WORKERS:
                raise RuntimeError(f"Maximum number of workers ({MAX_WORKERS}) reached")

            port = self._allocate_port()
            info = WorkerInfo(user_id=safe_id, port=port)
            self.workers[safe_id] = info

        # Spawn outside the lock (so other users aren't blocked)
        await self._spawn_worker(info, safe_id)
        return info

    async def _spawn_worker(self, info: WorkerInfo, safe_id: str):
        user_data_dir = os.path.join(DATA_ROOT, "users", safe_id)
        os.makedirs(user_data_dir, exist_ok=True)

        cmd = [
            sys.executable, "-m", "copanion.main", "--api",
            "--host", WORKER_HOST,
            "--port", str(info.port),
            "--file-base-path", user_data_dir,
        ]

        logger.info(f"Spawning worker for user={safe_id} on port={info.port}, data={user_data_dir}")

        # Redirect worker stdout/stderr to a per-user log file rather
        # than subprocess.PIPE. Reason: the gateway never drains the
        # pipe, so once the OS pipe buffer (~64 KB on Linux) fills,
        # the worker blocks on its next write() — including in the
        # middle of WebSocket .accept(), which causes the gateway's
        # websockets.connect(open_timeout=10) to fail with
        # "timed out during opening handshake". This is the failure
        # observed on Azure App Service where loguru console + uvicorn
        # INFO lines easily exceed 64 KB during worker bootstrap.
        # Loguru still writes its own structured rotated log
        # (copanion.{date}.log) into the same logs/ directory; this
        # file just captures any raw stdout/stderr (tracebacks before
        # logging is configured, uvicorn startup banners, etc.) so we
        # can read tail-of-file on death instead of .read()-ing a
        # blocked pipe.
        worker_log_dir = os.path.join(user_data_dir, "logs")
        os.makedirs(worker_log_dir, exist_ok=True)
        worker_stdout_path = os.path.join(worker_log_dir, "worker.stdout.log")
        info.stdout_path = worker_stdout_path

        try:
            stdout_fh = open(worker_stdout_path, "ab", buffering=0)
            proc = subprocess.Popen(
                cmd,
                stdout=stdout_fh,
                stderr=subprocess.STDOUT,
                text=False,
            )
            info.process = proc
            # We can close our copy of the fd; the child has its own.
            stdout_fh.close()
        except Exception as e:
            info.status = "error"
            info.error_message = str(e)
            logger.error(f"Failed to spawn worker for {safe_id}: {e}")
            return

        # Wait for health check in background
        asyncio.create_task(self._wait_for_ready(info))

    @staticmethod
    def _tail_file(path: str, max_bytes: int = 4000) -> str:
        """Return the last ``max_bytes`` of a file (utf-8, errors='replace')."""
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - max_bytes))
                data = f.read()
            return data.decode("utf-8", errors="replace")
        except Exception as e:
            return f"<failed to read worker log {path}: {e}>"

    async def _wait_for_ready(self, info: WorkerInfo):
        url = f"http://{WORKER_HOST}:{info.port}/health"
        deadline = time.time() + WORKER_HEALTH_TIMEOUT

        async with httpx.AsyncClient() as client:
            while time.time() < deadline:
                # Check if process died
                if info.process and info.process.poll() is not None:
                    # Read tail of the worker stdout log (subprocess
                    # stdout/stderr are now redirected to a file, see
                    # _spawn_worker). NEVER .read() a PIPE here — if a
                    # past version of this code still has PIPE wired
                    # up it will block forever on a full buffer.
                    tail = ""
                    if getattr(info, "stdout_path", None):
                        tail = self._tail_file(info.stdout_path, max_bytes=2000)
                    info.status = "error"
                    info.error_message = (
                        f"Worker process exited with code {info.process.returncode}. "
                        f"Last log: {tail[-500:]}"
                    )
                    logger.error(f"Worker {info.user_id} died during startup: {info.error_message}")
                    return

                try:
                    resp = await client.get(url, timeout=5)
                    if resp.status_code == 200:
                        info.status = "ready"
                        info.health_status = "healthy"
                        info.health_failures = 0
                        info.last_health_check = time.time()
                        info.last_health_ok = info.last_health_check
                        elapsed = time.time() - info.started_at
                        logger.info(f"Worker {info.user_id}:{info.port} ready in {elapsed:.1f}s")
                        return
                except (httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout):
                    pass

                await asyncio.sleep(2)

        info.status = "error"
        info.error_message = f"Worker did not become healthy within {WORKER_HEALTH_TIMEOUT}s"
        logger.error(f"Worker {info.user_id} health check timeout")

    async def check_worker_health(self, info: WorkerInfo) -> None:
        """Probe one ready worker independently of gateway request traffic."""
        if info.status != "ready":
            return
        if info.process and info.process.poll() is not None:
            info.status = "error"
            info.health_status = "unhealthy"
            info.health_error = f"worker exited with code {info.process.returncode}"
            logger.error(f"Worker {info.user_id} health check: {info.health_error}")
            return

        url = f"http://{WORKER_HOST}:{info.port}/health"
        info.last_health_check = time.time()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
                response = await client.get(url)
            response.raise_for_status()
        except Exception as exc:
            info.health_failures += 1
            info.health_error = f"{type(exc).__name__}: {exc}"
            if info.health_failures >= max(1, WORKER_HEALTH_FAILURE_THRESHOLD):
                if info.health_status != "unhealthy":
                    logger.error(
                        f"Worker {info.user_id}:{info.port} is unresponsive after "
                        f"{info.health_failures} health checks: {info.health_error}"
                    )
                info.health_status = "unhealthy"
            return

        recovered = info.health_status == "unhealthy"
        info.health_status = "healthy"
        info.health_failures = 0
        info.health_error = ""
        info.last_health_ok = info.last_health_check
        if recovered:
            logger.info(f"Worker {info.user_id}:{info.port} health check recovered")

    def get_all(self) -> list[dict]:
        now = time.time()
        result = []
        for uid, w in self.workers.items():
            result.append({
                "user_id": uid,
                "port": w.port,
                "status": w.status,
                "started_at": w.started_at,
                "last_activity": w.last_activity,
                "idle_seconds": int(now - w.last_activity),
                "pid": w.process.pid if w.process else None,
                "health_status": w.health_status,
                "health_failures": w.health_failures,
                "last_health_check": w.last_health_check,
                "last_health_ok": w.last_health_ok,
                "health_error": w.health_error,
                "ws_connect_failures": w.ws_connect_failures,
                "ws_circuit_retry_after": round(w.ws_circuit_retry_after(), 1),
            })
        return result

    async def reap_idle_workers(self):
        """Kill workers that have been idle longer than WORKER_IDLE_TIMEOUT.
        Also cleans up workers stuck in error state."""
        now = time.time()
        to_reap = []
        async with self._lock:
            for uid, w in list(self.workers.items()):
                # Clean up error workers (stuck entries)
                if w.status == "error":
                    to_reap.append((uid, w))
                    continue
                if w.status != "ready":
                    continue
                idle = now - w.last_activity
                if idle > WORKER_IDLE_TIMEOUT:
                    to_reap.append((uid, w))

            for uid, w in to_reap:
                del self.workers[uid]
                self._release_port(w.port)

        # Kill processes outside the lock
        for uid, w in to_reap:
            logger.info(f"Reaping idle worker {uid} (idle {int(now - w.last_activity)}s, pid={w.process.pid if w.process else None})")
            if w.process and w.process.poll() is None:
                w.process.send_signal(signal.SIGTERM)
                try:
                    w.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    w.process.kill()

    def shutdown_all(self):
        for uid, w in self.workers.items():
            if w.process and w.process.poll() is None:
                logger.info(f"Stopping worker {uid} (pid={w.process.pid})")
                w.process.send_signal(signal.SIGTERM)
                try:
                    w.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    w.process.kill()


async def _idle_reaper_loop():
    """Background task that periodically reaps idle workers."""
    logger.info(f"Idle reaper started (timeout={WORKER_IDLE_TIMEOUT}s, interval={REAPER_INTERVAL}s)")
    while True:
        await asyncio.sleep(REAPER_INTERVAL)
        try:
            await manager.reap_idle_workers()
        except Exception as e:
            logger.error(f"Idle reaper error: {e}")


async def _worker_health_loop():
    """Continuously probe workers even when no user request is in flight."""
    interval = max(1.0, WORKER_HEALTH_CHECK_INTERVAL)
    logger.info(f"Worker health monitor started (interval={interval:g}s)")
    while True:
        await asyncio.sleep(interval)
        workers = list(manager.workers.values())
        if not workers:
            continue
        results = await asyncio.gather(
            *(manager.check_worker_health(worker) for worker in workers),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.error(f"Worker health monitor error: {result}")


class _SendQueueFull(RuntimeError):
    pass


async def _send_queue_worker(queue: asyncio.Queue, send, peer: str) -> None:
    """Serialize sends to one peer and bound how long each send may take."""
    while True:
        message = await queue.get()
        try:
            await asyncio.wait_for(send(message), timeout=WS_SEND_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(
                f"timed out sending to {peer} after {WS_SEND_TIMEOUT:g}s"
            ) from exc
        finally:
            queue.task_done()


def _queue_message(queue: asyncio.Queue, message, peer: str) -> None:
    try:
        queue.put_nowait(message)
    except asyncio.QueueFull as exc:
        raise _SendQueueFull(
            f"send queue for {peer} reached {queue.maxsize} messages"
        ) from exc


# ─── User ID Resolution ──────────────────────────────────────────────
def get_user_id(request: Request | WebSocket) -> str:
    """Extract user identity from request."""
    # 1. Azure Entra ID (production)
    user = request.headers.get("x-ms-client-principal-name")
    if user:
        return user

    # 2. Query parameter (local dev)
    user = request.query_params.get("user_id")
    if user:
        return user

    # 3. Default
    return "default"


# ─── HTTP proxy helpers ───────────────────────────────────────────────
# Headers that describe the gateway-worker connection rather than the payload.
# The gateway's own server sets the right ones for the client connection.
_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
})


def _worker_url(port: int, path: str, query: str = "") -> str:
    """URL of ``path`` on a worker, with the path percent-encoded again.

    ``path`` is the already-decoded route parameter. Sent as is, a ``#`` or
    ``?`` in a file name would start a fragment or a query on the way to the
    worker, and a name containing ``%41`` would be decoded a second time.
    """
    url = f"http://{WORKER_HOST}:{port}/{quote(path, safe='/')}"
    return f"{url}?{query}" if query else url


def _worker_response_headers(upstream: httpx.Response) -> list[tuple[bytes, bytes]]:
    """Every header the worker sent, repeats included, minus connection-level ones."""
    return [
        (name.lower(), value)
        for name, value in upstream.headers.raw
        if name.lower().decode("latin-1") not in _HOP_BY_HOP_HEADERS
    ]


async def _close_worker_exchange(upstream: httpx.Response, client: httpx.AsyncClient) -> None:
    try:
        await upstream.aclose()
    finally:
        await client.aclose()


async def _relay_worker_body(upstream: httpx.Response, client: httpx.AsyncClient):
    """Yield the worker's body as it arrives, then release the connection.

    Bytes are passed on exactly as received (no decompression), so the worker's
    Content-Length and Content-Encoding stay true for what the client gets.
    """
    try:
        async for chunk in upstream.aiter_raw():
            yield chunk
    except httpx.HTTPError as exc:
        # Headers are already out, so this cannot become a 502 any more. Let
        # the request fail rather than end as if the body were complete.
        logger.warning(f"Worker response ended early: {exc!r}")
        raise
    finally:
        # Also reached when the client goes away mid-download. Shielded so the
        # cancellation that stops the relay cannot interrupt the close.
        await asyncio.shield(_close_worker_exchange(upstream, client))


# ─── Waiting Page HTML ────────────────────────────────────────────────
def make_waiting_page(display_name: str, status: str = "starting", error_msg: str = "") -> str:
    """The page a user sees while their worker starts.

    It is drawn like the app's own start screen (same mark, type and colours,
    light or dark as the app last was), so the app appears in place when the
    worker is ready instead of replacing a differently styled page.
    """
    name = html.escape(display_name)
    greeting = f"Hi, {name}" if name else ""
    error_block = ""
    if status == "error":
        error_block = (
            '<p class="problem">Startup ran into a problem. Trying again.</p>'
            f'<p class="detail">{html.escape(str(error_msg or "")[:200])}</p>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Starting Copanion</title>
<link rel="icon" type="image/png" href="/chat-static/assets/logo-black.png">
<script>
  // Same choice as the app: the saved theme, else the system's.
  (function () {{
    var saved = null;
    try {{ saved = localStorage.getItem('theme'); }} catch (_) {{}}
    var dark = saved === 'dark' || (saved !== 'light' && window.matchMedia
        && window.matchMedia('(prefers-color-scheme: dark)').matches);
    document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  }})();
</script>
<style>
  @font-face {{
    font-family: 'Instrument Sans'; font-style: normal; font-weight: 400 700; font-display: swap;
    src: url('/chat-static/vendor/fonts/InstrumentSans-latin-wght-normal.woff2') format('woff2');
  }}
  @font-face {{
    font-family: 'Newsreader'; font-style: normal; font-weight: 300 600; font-display: swap;
    src: url('/chat-static/vendor/fonts/Newsreader-latin-wght-normal.woff2') format('woff2');
  }}
  :root {{ --bg: #ffffff; --text-0: #1a1c1a; --text-1: #565b56; --text-2: #6d736d; --accent: #1f7a4d; --error: #c2362b; }}
  [data-theme="dark"] {{ --bg: #131513; --text-0: #eceee9; --text-1: #a8aea6; --text-2: #7e857d; --accent: #63cb90; --error: #ef8f85; }}
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  html, body {{ height: 100%; overflow: hidden; }}
  body {{
    display: flex; flex-direction: column; justify-content: center; align-items: center;
    padding: 0 24px 9vh;
    background: var(--bg); color: var(--text-0);
    font-family: 'Instrument Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', system-ui, sans-serif;
    font-size: 14px; line-height: 1.5; text-align: center;
    -webkit-font-smoothing: antialiased;
  }}
  .mark {{ width: 36px; height: 36px; margin-bottom: 18px; }}
  .mark img {{ width: 100%; height: 100%; object-fit: contain; display: block; }}
  .mark .on-dark, [data-theme="dark"] .mark .on-light {{ display: none; }}
  [data-theme="dark"] .mark .on-dark {{ display: block; }}
  .greeting {{ min-height: 21px; margin-bottom: 6px; color: var(--text-2); }}
  h1 {{
    font-family: 'Newsreader', 'Iowan Old Style', 'Palatino Linotype', Georgia, 'Songti SC', serif;
    font-size: clamp(30px, 3.4vw, 40px); font-weight: 400; line-height: 1.12; letter-spacing: -.015em;
    text-wrap: balance;
  }}
  .progress {{ display: inline-flex; align-items: center; gap: 9px; margin-top: 22px; color: var(--text-1); }}
  .petals {{ position: relative; width: 14px; height: 14px; flex: none; }}
  .petals span {{
    position: absolute; width: 6px; height: 6px; border-radius: 50%;
    background: var(--accent); animation: petal 1.6s ease-in-out infinite;
  }}
  .petals span:nth-child(1) {{ top: 0; left: 0; border-bottom-right-radius: 1.5px; }}
  .petals span:nth-child(2) {{ top: 0; right: 0; border-bottom-left-radius: 1.5px; animation-delay: .2s; }}
  .petals span:nth-child(3) {{ bottom: 0; right: 0; border-top-left-radius: 1.5px; animation-delay: .4s; }}
  .petals span:nth-child(4) {{ bottom: 0; left: 0; border-top-right-radius: 1.5px; animation-delay: .6s; }}
  @keyframes petal {{ 0%, 100% {{ opacity: .28; transform: scale(.82); }} 35% {{ opacity: 1; transform: scale(1); }} 70% {{ opacity: .28; transform: scale(.82); }} }}
  .problem {{ margin-top: 18px; color: var(--error); }}
  .detail {{
    max-width: 560px; margin-top: 6px; color: var(--text-2); font-size: 12.5px;
    font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace; overflow-wrap: anywhere;
  }}
  @media (prefers-reduced-motion: reduce) {{ .petals span {{ animation: none; opacity: 1; transform: none; }} }}
</style>
</head>
<body>
  <div class="mark" aria-hidden="true">
    <img class="on-light" src="/chat-static/assets/logo-black.png" alt="">
    <img class="on-dark" src="/chat-static/assets/logo-white.png" alt="">
  </div>
  <p class="greeting">{greeting}</p>
  <h1>Getting your workspace ready</h1>
  <p class="progress" role="status">
    <span class="petals" aria-hidden="true"><span></span><span></span><span></span><span></span></span>
    Starting Copanion…
  </p>
  {error_block}
<script>
  // Ask every 2 seconds whether the worker is up; show the app when it is.
  setInterval(async () => {{
    try {{
      const resp = await fetch('/api/userinfo');
      const data = await resp.json();
      if (data.status === 'ready') {{
        window.location.reload();
      }}
    }} catch (e) {{}}
  }}, 2000);
</script>
</body>
</html>"""


# ─── FastAPI Gateway App ──────────────────────────────────────────────
manager = WorkerManager()


def create_gateway_app() -> FastAPI:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        reaper_task = asyncio.create_task(_idle_reaper_loop())
        health_task = asyncio.create_task(_worker_health_loop())
        try:
            yield
        finally:
            reaper_task.cancel()
            health_task.cancel()
            await asyncio.gather(reaper_task, health_task, return_exceptions=True)
            manager.shutdown_all()

    app = FastAPI(title="Copanion Gateway", version=__version__, lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RefuseSandboxedPages)

    @app.middleware("http")
    async def disable_frontend_cache(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/chat-static/vendor/fonts/") and response.status_code in (200, 304):
            # The bundled fonts do not change under their names; see the same
            # rule in api/server.py.
            response.headers["Cache-Control"] = "public, max-age=86400"
        elif path.startswith("/chat-static") or path in {"/", "/chat"}:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # Serve frontend static files
    frontend_dir = Path(__file__).parent.parent.parent / "frontend"

    # ── User info endpoint ────────────────────────────────────────
    @app.get("/api/userinfo")
    async def userinfo(request: Request):
        raw_user_id = get_user_id(request)
        safe_id = WorkerManager.sanitize_user_id(raw_user_id)
        display = WorkerManager.display_name(raw_user_id)

        worker = manager.workers.get(safe_id)
        status = worker.status if worker else "unknown"

        return JSONResponse({
            "user_id": safe_id,
            "display_name": display,
            "status": status,
            "raw_user_id": raw_user_id,
        })

    # ── Admin endpoint ────────────────────────────────────────────
    @app.get("/admin/workers")
    async def admin_workers():
        return JSONResponse({"workers": manager.get_all()})

    # ── Health check (Gateway-level, always returns 200) ──────────
    @app.get("/health")
    async def health(request: Request):
        # Try to get tools_count from the user's worker if available
        tools_count = 0
        worker_status = "not_started"
        worker_health = "unknown"
        try:
            raw_user_id = get_user_id(request)
            safe_id = WorkerManager.sanitize_user_id(raw_user_id)
            worker = manager.workers.get(safe_id)
            if worker:
                worker_status = worker.status
                worker_health = worker.health_status
            if worker and worker.status == "ready":
                async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
                    resp = await client.get(f"http://{WORKER_HOST}:{worker.port}/health")
                    if resp.status_code == 200:
                        tools_count = resp.json().get("tools_count", 0)
        except Exception:
            pass

        return JSONResponse({
            "status": "healthy",
            "version": __version__,
            "mode": "gateway",
            "active_workers": len(manager.workers),
            "tools_count": tools_count,
            "worker_status": worker_status,
            "worker_health": worker_health,
        })

    # ── Root: serve waiting page or real frontend ─────────────────
    @app.get("/")
    async def root(request: Request):
        raw_user_id = get_user_id(request)
        display = WorkerManager.display_name(raw_user_id)

        try:
            worker = await manager.get_or_create(raw_user_id)
        except RuntimeError as e:
            return HTMLResponse(
                make_waiting_page(display, status="error", error_msg=str(e)),
                status_code=503,
            )

        if worker.status != "ready":
            return HTMLResponse(
                make_waiting_page(display, status=worker.status, error_msg=worker.error_message)
            )

        # Worker ready → serve frontend
        chat_file = frontend_dir / "index.html" if frontend_dir.exists() else None
        if chat_file and chat_file.exists():
            return FileResponse(str(chat_file))
        return JSONResponse({"message": "Copanion Gateway", "status": "ready"})

    # ── Chat UI (alias) ──────────────────────────────────────────
    @app.get("/chat")
    async def chat_ui(request: Request):
        return await root(request)

    # ── WebSocket proxy ───────────────────────────────────────────
    @app.websocket("/ws")
    async def websocket_proxy(ws: WebSocket):
        await ws.accept()

        raw_user_id = get_user_id(ws)
        safe_id = WorkerManager.sanitize_user_id(raw_user_id)
        connection_id = uuid.uuid4().hex[:12]
        logger.info(
            f"WebSocket proxy accepted connection_id={connection_id} user={safe_id}"
        )

        try:
            worker = await manager.get_or_create(raw_user_id)
        except RuntimeError as e:
            await ws.send_json({"type": "error", "message": str(e)})
            await ws.close()
            return

        # Wait for worker to be ready
        if worker.status == "starting":
            await ws.send_json({"type": "status", "message": "Setting up your dedicated environment, please wait..."})
            deadline = time.time() + WORKER_HEALTH_TIMEOUT
            while worker.status == "starting" and time.time() < deadline:
                await asyncio.sleep(2)
            if worker.status != "ready":
                await ws.send_json({"type": "error", "message": f"Worker failed to start: {worker.error_message}"})
                await ws.close()
                return

        if worker.status != "ready":
            await ws.send_json({"type": "error", "message": f"Worker is not ready: {worker.error_message}"})
            await ws.close()
            return

        # Proxy WebSocket to Worker
        import websockets
        worker_ws_url = (
            f"ws://{WORKER_HOST}:{worker.port}/ws"
            f"?proxy_connection_id={connection_id}"
        )

        backend_ws = None
        try:
            # Serialize backend handshakes per worker. Every browser still gets
            # its own backend socket, but reconnect storms cannot queue a
            # backlog of expensive opening handshakes behind the active one.
            if worker.ws_connect_lock.locked():
                raise RuntimeError("worker connection handshake already in progress")
            async with worker.ws_connect_lock:
                retry_after = worker.ws_circuit_retry_after()
                if retry_after > 0:
                    raise RuntimeError(
                        f"worker connection circuit is open; retry in {retry_after:.1f}s"
                    )
                try:
                    backend_ws = await websockets.connect(
                        worker_ws_url,
                        open_timeout=WORKER_WS_OPEN_TIMEOUT,
                        ping_interval=WORKER_WS_PING_INTERVAL,
                        ping_timeout=WORKER_WS_PING_TIMEOUT,
                    )
                except Exception:
                    worker.record_ws_connect_failure()
                    raise
                worker.record_ws_connect_success()
            logger.info(
                f"WebSocket proxy backend connected connection_id={connection_id} "
                f"user={safe_id} worker_port={worker.port}"
            )

            # The frontend must not regard the outer Azure/gateway handshake as
            # success. Signal readiness only after the worker handshake above.
            await asyncio.wait_for(
                ws.send_json({"type": "backend_ready"}),
                timeout=WS_SEND_TIMEOUT,
            )

            client_queue: asyncio.Queue = asyncio.Queue(maxsize=WS_SEND_QUEUE_SIZE)
            backend_queue: asyncio.Queue = asyncio.Queue(maxsize=WS_SEND_QUEUE_SIZE)

            async def receive_client():
                while True:
                    data = await ws.receive_text()
                    worker.touch()
                    _queue_message(backend_queue, data, "worker")
                    await asyncio.sleep(0)

            async def receive_backend():
                async for message in backend_ws:
                    worker.touch()
                    _queue_message(client_queue, message, "client")
                    await asyncio.sleep(0)
                # A normal backend close may follow its final message. Keep
                # this receiver alive until the per-client sender has written
                # everything accepted into the queue; otherwise
                # FIRST_COMPLETED below would cancel that sender immediately.
                await client_queue.join()

            tasks = [
                asyncio.create_task(receive_client(), name="receive_client"),
                asyncio.create_task(receive_backend(), name="receive_backend"),
                asyncio.create_task(
                    _send_queue_worker(backend_queue, backend_ws.send, "worker"),
                    name="send_backend",
                ),
                asyncio.create_task(
                    _send_queue_worker(client_queue, ws.send_text, "client"),
                    name="send_client",
                ),
            ]
            done, pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exception = task.exception()
                if isinstance(exception, WebSocketDisconnect):
                    logger.info(
                        f"WebSocket proxy browser disconnected "
                        f"connection_id={connection_id} user={safe_id} "
                        f"code={exception.code} reason={exception.reason!r}"
                    )
                elif exception is not None:
                    raise exception
                else:
                    logger.info(
                        f"WebSocket proxy pump completed connection_id={connection_id} "
                        f"user={safe_id} pump={task.get_name()}"
                    )

        except Exception as e:
            logger.error(
                f"WebSocket proxy error connection_id={connection_id} "
                f"user={safe_id}: {type(e).__name__}: {e}"
            )
            try:
                await ws.send_json({"type": "error", "message": f"Connection to worker failed: {e}"})
            except Exception:
                pass
        finally:
            if backend_ws is not None:
                try:
                    await backend_ws.close()
                except Exception:
                    pass
            try:
                await ws.close()
            except Exception:
                pass
            logger.info(
                f"WebSocket proxy closed connection_id={connection_id} user={safe_id}"
            )

    # ── HTTP proxy (catch-all) ────────────────────────────────────
    # Must be registered last so /api/userinfo and /admin/* take priority.

    # Serve static files that the frontend needs (JS, CSS, etc.)
    from starlette.staticfiles import StaticFiles

    if frontend_dir.exists():
        app.mount("/chat-static", StaticFiles(directory=str(frontend_dir)), name="chat-static")

    @app.api_route(
        "/{path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
    )
    async def proxy_to_worker(request: Request, path: str):
        raw_user_id = get_user_id(request)
        safe_id = WorkerManager.sanitize_user_id(raw_user_id)

        worker = manager.workers.get(safe_id)
        if not worker or worker.status != "ready":
            return JSONResponse(
                {"error": "Worker not ready", "status": worker.status if worker else "not_started"},
                status_code=503,
            )

        worker.touch()

        target_url = _worker_url(worker.port, path, request.url.query)

        # Proxy the request. The worker's response is relayed as it arrives
        # rather than read into memory first, so a large file or a long
        # stream costs the gateway one chunk at a time.
        client = httpx.AsyncClient(timeout=httpx.Timeout(300.0))
        upstream: Optional[httpx.Response] = None
        try:
            body = await request.body()
            headers = dict(request.headers)
            # Remove host header (will be wrong for backend)
            headers.pop("host", None)

            upstream = await client.send(
                client.build_request(
                    method=request.method,
                    url=target_url,
                    headers=headers,
                    content=body,
                ),
                stream=True,
            )
        except httpx.ConnectError:
            return JSONResponse(
                {"error": "Worker is not reachable"},
                status_code=502,
            )
        except Exception as e:
            return JSONResponse(
                {"error": f"Proxy error: {str(e)}"},
                status_code=502,
            )
        finally:
            if upstream is None:
                await client.aclose()

        # Forward response
        response = StreamingResponse(
            _relay_worker_body(upstream, client),
            status_code=upstream.status_code,
        )
        response.raw_headers = _worker_response_headers(upstream)
        return response

    return app


# ─── Entry Point ──────────────────────────────────────────────────────
def main():
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="Copanion Gateway")
    parser.add_argument("--host", default=GATEWAY_HOST, help=f"Gateway host (default: {GATEWAY_HOST})")
    parser.add_argument("--port", type=int, default=GATEWAY_PORT, help=f"Gateway port (default: {GATEWAY_PORT})")
    args = parser.parse_args()

    # Gateway failures happen before worker logging is reachable, so keep a
    # separate rotated log on the mounted persistent data volume.
    from copanion.utils.logger import setup_logging

    gateway_log = os.environ.get(
        "GATEWAY_LOG_FILE",
        os.path.join(DATA_ROOT, "gateway-logs", "gateway.log"),
    )
    log_level = os.environ.get("LOG_LEVEL", "INFO")
    log_format = os.environ.get("LOG_FORMAT", "json")
    try:
        Path(gateway_log).parent.mkdir(parents=True, exist_ok=True)
        setup_logging(
            level=log_level,
            format_type=log_format,
            log_file=gateway_log,
        )
    except Exception as exc:
        # A temporarily unavailable mount should not prevent the gateway from
        # serving traffic. Keep console logging and make the persistence loss
        # visible there so operators can repair the mount.
        setup_logging(level=log_level, format_type=log_format)
        logger.warning(f"Persistent gateway logging unavailable: {exc}")

    logger.info(f"Starting Copanion Gateway on {args.host}:{args.port}")
    logger.info(f"Workers will spawn on ports {WORKER_PORT_START}+, data root: {DATA_ROOT}")

    app = create_gateway_app()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
