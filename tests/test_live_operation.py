"""Behavior that only shows once the bot runs against real servers."""

import dataclasses
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import discord
import pytest

from discord_voice_bot.config_manager import ConfigManagerImpl
from discord_voice_bot.event_message_handler import MessageHandler
from discord_voice_bot.voice.handler import VoiceHandler


async def test_repeated_start_keeps_a_single_pair_of_workers(config):
    with patch("discord_voice_bot.voice.workers.synthesizer.get_user_settings"):
        handler = VoiceHandler(MagicMock(), config)
        await handler.start()
        await handler.start()
        assert len(handler.tasks) == 2
        await handler.task_manager.cleanup()


@pytest.mark.parametrize(("target", "origin", "expected"), [(1, 1, True), (1, 2, False), (1, None, False), (0, 2, True)])
async def test_only_the_target_server_is_read(config, target, origin, expected):
    handler = MessageHandler(MagicMock(), ConfigManagerImpl(dataclasses.replace(config, target_guild_id=target)))
    message = MagicMock(content="こんにちは", type=discord.MessageType.default, guild=origin and SimpleNamespace(id=origin))
    message.author.bot = False
    assert await handler._should_process_message(message) is expected
