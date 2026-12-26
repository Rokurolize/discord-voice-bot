"""Starts the Irodori bridge with the install's own Python and waits until it can speak."""

import asyncio
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from loguru import logger

from ..config import DEFAULT_IRODORI_URL, Config

_BRIDGE_SCRIPT = Path(__file__).with_name("bridge.py")
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
_POLL_INTERVAL_SECONDS = 1.0


class IrodoriBridgeError(Exception):
    """Raised when the bridge cannot be started or does not become ready."""


class _BridgeProcess:
    """A bridge started by this bot, with its recent output kept for error messages."""

    def __init__(self, command: list[str]) -> None:
        """Start ``command`` and forward its output to the log.

        The stdin pipe is the bridge's lifeline: the OS closes it when the bot exits, even if
        the bot is killed, and the bridge then stops.
        """
        super().__init__()
        self.tail: deque[str] = deque(maxlen=15)
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        threading.Thread(target=self._forward_output, name="irodori-bridge-log", daemon=True).start()

    def _forward_output(self) -> None:
        assert self.process.stdout is not None
        for raw in self.process.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                self.tail.append(line)
                logger.debug("[irodori-bridge] {}", line)


# One bridge per URL for the life of the bot process. It deliberately outlives TTSEngine.close():
# the startup health check closes its engine, and reloading the model takes minutes.
_bridges: dict[str, _BridgeProcess] = {}


def find_python(install_dir: Path) -> Path:
    """Return the interpreter of the install's virtual environment (Windows or POSIX layout)."""
    candidates = (install_dir / ".venv" / "Scripts" / "python.exe", install_dir / ".venv" / "bin" / "python")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise IrodoriBridgeError(f"no .venv Python found in IRODORI_TTS_DIR={install_dir}")


def _windows_path(path: Path) -> str:
    """Translate a WSL path into the form a Windows process understands."""
    try:
        return subprocess.run(["wslpath", "-w", str(path)], check=True, capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as e:
        raise IrodoriBridgeError(f"cannot translate {path} to a Windows path: {e}") from e


def build_command(install_dir: Path, port: int, ref_wav: str | None) -> list[str]:
    """Build the command line that runs the bridge inside the given install."""
    python = find_python(install_dir)
    to_arg = _windows_path if python.suffix == ".exe" else str
    command = [str(python), "-X", "utf8", "-u", to_arg(_BRIDGE_SCRIPT)]
    command += ["--install-dir", to_arg(install_dir), "--port", str(port), "--exit-on-stdin-close"]
    if ref_wav:
        command += ["--ref-wav", to_arg(Path(ref_wav).expanduser())]
    return command


async def _probe(session: aiohttp.ClientSession, url: str) -> int | None:
    """Return the HTTP status of the bridge's /version, or None if nothing answers."""
    try:
        async with session.get(f"{url.rstrip('/')}/version") as response:
            return response.status
    except (aiohttp.ClientError, TimeoutError):
        return None


async def ensure_bridge(config: Config) -> None:
    """Make sure a ready bridge answers at the configured URL, starting one if necessary.

    A bridge that already answers there is used as is. Returns once it can synthesize.

    Raises:
        IrodoriBridgeError: If the bridge cannot be started, exits, or is not ready in time.

    """
    if not config.irodori_tts_dir:
        return
    engine = config.engines.get("irodori")
    url = engine["url"] if engine else DEFAULT_IRODORI_URL
    parts = urlsplit(url)
    if parts.hostname not in _LOOPBACK_HOSTS:
        logger.info(f"IRODORI_URL points to {parts.hostname}; not starting a local Irodori bridge")
        return

    deadline = time.monotonic() + config.irodori_startup_timeout
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        status = await _probe(session, url)
        if status == 200:
            return
        bridge = _bridges.get(url)
        if status is None and (bridge is None or bridge.process.poll() is not None):
            command = build_command(Path(config.irodori_tts_dir).expanduser(), parts.port or 80, config.irodori_ref_wav)
            logger.info(f"Starting Irodori-TTS bridge at {url} (loading the model can take a few minutes)")
            try:
                bridge = _BridgeProcess(command)
            except OSError as e:
                raise IrodoriBridgeError(f"cannot run {command[0]}: {e}") from e
            _bridges[url] = bridge

        while time.monotonic() < deadline:
            status = await _probe(session, url)
            if status == 200:
                logger.info("Irodori-TTS bridge is ready")
                return
            if bridge is not None and bridge.process.poll() is not None:
                raise IrodoriBridgeError(f"bridge exited with code {bridge.process.returncode}:\n" + "\n".join(bridge.tail))
            if status is not None and status != 503:
                raise IrodoriBridgeError(f"{url} answered HTTP {status}; is another program using that port?")
            await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    raise IrodoriBridgeError(f"bridge at {url} was not ready within {config.irodori_startup_timeout}s")
