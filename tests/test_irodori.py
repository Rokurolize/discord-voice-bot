"""Tests for the Irodori-TTS engine: bridge protocol, launcher and voice preferences."""

import asyncio
import dataclasses
import io
import os
import sys
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from discord_voice_bot.config import Config
from discord_voice_bot.config_manager import ConfigManagerImpl
from discord_voice_bot.irodori import bridge, launcher
from discord_voice_bot.tts_engine import TTSEngine
from discord_voice_bot.user_settings import UserSettings
from discord_voice_bot.voice.workers.synthesizer import SynthesizerWorker

NORMAL = bridge.VOICES["normal"].speaker_id


class FakeSynthesizer:
    """Stands in for the GPU model and records what it was asked to say."""

    def __init__(self) -> None:
        self.ready = True
        self.voices = {name: v.speaker_id for name, v in bridge.VOICES.items()}
        self.calls: list[tuple] = []

    def synthesize(self, text: str, speaker_id: int, *, speed: float, volume: float) -> bytes:
        if text == "boom":
            raise RuntimeError("CUDA out of memory")
        self.calls.append((text, speaker_id, speed, volume))
        return bridge.encode_wav(b"\x10\x00" * 4800, 48000)


@pytest.fixture
def served():
    synthesizer = FakeSynthesizer()
    server = bridge.BridgeServer(("127.0.0.1", 0), synthesizer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield synthesizer, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def irodori_config(monkeypatch, tmp_path) -> Config:
    for key in ("TTS_ENGINE", "TTS_SPEAKER", "IRODORI_URL", "IRODORI_TTS_DIR", "IRODORI_REF_WAV"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SECRETS_FILE", str(tmp_path / "none"))
    monkeypatch.chdir(tmp_path)
    return Config.from_env()


def with_url(config: Config, url: str, **changes) -> Config:
    engines = {**config.engines, "irodori": {**config.engines["irodori"], "url": url}}
    return dataclasses.replace(config, engines=engines, **changes)


async def test_engine_speaks_through_bridge(irodori_config, served):
    synthesizer, url = served
    config = with_url(irodori_config, url)
    async with TTSEngine(config) as engine:
        assert engine.engine_name == "IRODORI"
        assert engine._tts_client.session.timeout.total == 30
        assert await engine.check_api_availability() == (True, "")
        audio = await engine.synthesize_audio("こんにちは、世界。")
        assert await engine.synthesize_audio("やあ", speaker_id=3) is None  # a VOICEVOX ID
        assert await engine.synthesize_audio("boom") is None
    assert audio is not None
    with wave.open(io.BytesIO(audio)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getnframes()) == (48000, 1, 4800)
    assert synthesizer.calls == [("こんにちは、世界。", NORMAL, 1.0, 0.8)]


async def test_bridge_is_unavailable_while_loading(irodori_config, served):
    synthesizer, url = served
    synthesizer.ready = False
    config = with_url(irodori_config, url)
    async with TTSEngine(config) as engine:
        assert await engine.check_api_availability() == (False, "HTTP 503")
        assert await engine.synthesize_audio("まだ") is None


def test_split_text_keeps_everything_within_the_limit():
    text = "今日は晴れです。" * 20 + "あ" * 250 + "、" + "い、" * 80
    segments = bridge.split_text(text)
    assert "".join(segments) == text
    assert all(0 < len(s) <= bridge.MAX_SEGMENT_CHARS for s in segments)
    assert bridge.split_text("短い文。") == ["短い文。"]
    assert bridge.split_text(" \n ") == []


def test_configuration(irodori_config, monkeypatch):
    assert irodori_config.tts_engine == "irodori"
    assert irodori_config.engines["irodori"]["default_speaker"] == NORMAL
    manager = ConfigManagerImpl(irodori_config)
    assert manager.get_api_url() == "http://127.0.0.1:50121"
    assert manager.get_speaker_id() == NORMAL

    monkeypatch.setenv("IRODORI_REF_WAV", "/voices/me.wav")
    monkeypatch.setenv("TTS_SPEAKER", "reference")
    assert Config.from_env().engines["irodori"]["default_speaker"] == bridge.REFERENCE_VOICE_ID

    monkeypatch.setenv("TTS_ENGINE", "voicevox")
    assert ConfigManagerImpl(Config.from_env()).get_api_url() == "http://localhost:50021"


def test_command_translates_paths_for_a_windows_install(tmp_path):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    with patch.object(launcher, "_windows_path", lambda p: f"W:{p}"):
        command = launcher.build_command(tmp_path, 50121, "/voices/me.wav")
    assert command[0] == str(python)
    assert f"W:{launcher._BRIDGE_SCRIPT}" in command
    assert command[command.index("--install-dir") + 1] == f"W:{tmp_path}"
    assert command[command.index("--ref-wav") + 1] == "W:/voices/me.wav"


@pytest.fixture
def fake_install(tmp_path) -> Path:
    """An install whose Python is ours and whose runtime modules fail or stall on demand."""
    bin_dir = tmp_path / "install" / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    os.symlink(sys.executable, bin_dir / "python")
    (tmp_path / "install" / "pdd_runtime.py").touch()
    yield tmp_path / "install"
    for owned in launcher._bridges.values():
        owned.process.kill()
        owned.process.wait()
    launcher._bridges.clear()


async def test_launcher_reports_why_the_bridge_died(irodori_config, fake_install, unused_tcp_port):
    (fake_install / "torch.py").write_text("raise RuntimeError('no CUDA here')")
    config = with_url(irodori_config, f"http://127.0.0.1:{unused_tcp_port}", irodori_tts_dir=str(fake_install))
    with pytest.raises(launcher.IrodoriBridgeError, match="no CUDA here"):
        await launcher.ensure_bridge(config)


async def test_bridge_stops_when_the_bot_goes_away(irodori_config, fake_install, unused_tcp_port):
    (fake_install / "torch.py").write_text("import time; time.sleep(60)")
    url = f"http://127.0.0.1:{unused_tcp_port}"
    config = with_url(irodori_config, url, irodori_tts_dir=str(fake_install), irodori_startup_timeout=2)
    with pytest.raises(launcher.IrodoriBridgeError, match="not ready within 2s"):
        await launcher.ensure_bridge(config)
    process = launcher._bridges[url].process
    assert process.poll() is None
    process.stdin.close()
    assert await asyncio.to_thread(process.wait, 10) == 0


async def test_launcher_uses_a_bridge_that_is_already_running(irodori_config, served):
    config = with_url(irodori_config, served[1], irodori_tts_dir="/does/not/exist")
    await launcher.ensure_bridge(config)
    assert not launcher._bridges


@pytest.mark.parametrize(
    ("saved_engine", "saved_id", "expected_id"),
    [("irodori", 90003, 90003), ("voicevox", 5, None)],
)
async def test_saved_voice_of_another_engine_falls_back_to_the_default(irodori_config, tmp_path, saved_engine, saved_id, expected_id):
    settings = UserSettings(tmp_path / "user_settings.json")
    assert settings.set_user_speaker("1", saved_id, "x", saved_engine)
    handler = SimpleNamespace(synthesis_queue=asyncio.Queue(), audio_queue=asyncio.Queue(), stats_tracker=MagicMock())
    await handler.synthesis_queue.put({"text": "やあ", "user_id": 1, "group_id": "g", "chunk_index": 0, "total_chunks": 1})
    with patch("discord_voice_bot.voice.workers.synthesizer.get_user_settings", return_value=settings):
        worker = SynthesizerWorker(handler, irodori_config)
    worker._tts_engine = MagicMock(synthesize_audio=AsyncMock(return_value=bridge.encode_wav(b"\0\0" * 100, 48000)))
    task = asyncio.create_task(worker.run())
    path, *_ = await asyncio.wait_for(handler.audio_queue.get(), 5)
    Path(path).unlink()
    task.cancel()
    await task
    call = worker._tts_engine.synthesize_audio.await_args
    assert call.kwargs["speaker_id"] == expected_id
    assert call.kwargs["engine_name"] in (None, "irodori")
