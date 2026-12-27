"""Repeating the same text is read aloud again, reusing the audio already synthesized."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from discord_voice_bot.irodori.bridge import encode_wav
from discord_voice_bot.voice.audio_cache import AudioCache, AudioKey
from discord_voice_bot.voice.queue_manager import QueueManager
from discord_voice_bot.voice.workers.synthesizer import SynthesizerWorker


def message(group_id: str) -> dict[str, object]:
    return {"chunks": ["feel the rokuchan"], "original_content": "feel the rokuchan", "user_id": 1, "group_id": group_id}


async def test_same_text_in_another_message_is_queued():
    manager = QueueManager()
    assert await manager.add_to_queue(message("msg_1"))
    assert await manager.add_to_queue(message("msg_2"))
    assert manager.synthesis_queue.qsize() == 2


async def test_same_message_delivered_twice_is_queued_once():
    manager = QueueManager()
    assert await manager.add_to_queue(message("msg_1"))
    assert not await manager.add_to_queue(message("msg_1"))
    assert manager.synthesis_queue.qsize() == 1


async def run_worker(config, voices: list[int], results: list[bytes | None], expected_outputs: int) -> tuple[AsyncMock, list[bytes]]:
    """Synthesize the same text once per entry of ``voices``; return the engine mock and the audio produced."""
    synthesize = AsyncMock(side_effect=results)
    settings = MagicMock()
    settings.get_user_settings.side_effect = [{"speaker_id": voice, "engine": config.tts_engine} for voice in voices]
    handler = SimpleNamespace(synthesis_queue=asyncio.Queue(), audio_queue=asyncio.Queue(), stats_tracker=MagicMock())
    for i in range(len(voices)):
        handler.synthesis_queue.put_nowait({"text": "やあ", "user_id": 1, "group_id": f"g{i}", "chunk_index": 0, "total_chunks": 1})
    with patch("discord_voice_bot.voice.workers.synthesizer.get_user_settings", return_value=settings):
        worker = SynthesizerWorker(handler, config)
    worker._tts_engine = MagicMock(synthesize_audio=synthesize)
    task = asyncio.create_task(worker.run())
    produced: list[bytes] = []
    paths: set[str] = set()
    for _ in range(expected_outputs):
        path, *_rest = await asyncio.wait_for(handler.audio_queue.get(), 5)
        paths.add(path)
        produced.append(Path(path).read_bytes())
        Path(path).unlink()  # the player deletes each file after playing it
    task.cancel()
    await task
    assert len(paths) == expected_outputs
    return synthesize, produced


async def test_audio_is_reused_for_the_same_text_and_voice(config):
    wav = encode_wav(b"\0\0" * 100, 48000)
    synthesize, produced = await run_worker(config, [7, 7], [wav], 2)
    assert synthesize.await_count == 1
    assert produced == [wav, wav]


async def test_audio_is_not_reused_for_another_voice(config):
    first, second = encode_wav(b"\0\0" * 100, 48000), encode_wav(b"\1\0" * 100, 48000)
    synthesize, produced = await run_worker(config, [7, 8], [first, second], 2)
    assert synthesize.await_count == 2
    assert produced == [first, second]


@pytest.mark.parametrize("bad", [None, b"not a wav"])
async def test_failed_synthesis_is_retried(config, bad):
    wav = encode_wav(b"\0\0" * 100, 48000)
    synthesize, produced = await run_worker(config, [7, 7], [bad, wav], 1)
    assert synthesize.await_count == 2
    assert produced == [wav]


def test_cache_evicts_the_least_recently_used_audio():
    a, b, c = (AudioKey(text, 1, None) for text in "abc")
    cache = AudioCache(max_bytes=10)
    cache.put(a, b"aaaa")
    cache.put(b, b"bbbb")
    assert cache.get(a) == b"aaaa"
    cache.put(c, b"cccc")
    assert cache.get(b) is None
    assert cache.get(a) == b"aaaa"
    assert cache.get(c) == b"cccc"
    cache.put(a, b"x" * 11)
    assert cache.get(a) is None
    assert cache.get(c) == b"cccc"
