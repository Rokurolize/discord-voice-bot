"""Behavior that only shows once the bot runs against real servers."""

import dataclasses
import inspect
from importlib.metadata import version
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands
from discord.voice_state import has_dave

from discord_voice_bot.config_manager import ConfigManagerImpl
from discord_voice_bot.event_message_handler import MessageHandler
from discord_voice_bot.event_startup_manager import StartupManager
from discord_voice_bot.slash.registry import SlashCommandRegistry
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


@pytest.mark.parametrize(("enabled", "guild_id", "synced"), [(True, 7, True), (False, 7, False), (True, 0, False)])
async def test_global_slash_commands_are_never_replaced(config, enabled, guild_id, synced):
    bot = MagicMock()
    bot.tree.sync = AsyncMock(return_value=[])
    manager = ConfigManagerImpl(dataclasses.replace(config, target_guild_id=guild_id, sync_slash_commands=enabled))
    await StartupManager(bot, manager)._sync_slash_commands()
    assert [call.kwargs["guild"].id for call in bot.tree.sync.await_args_list] == ([7] if synced else [])
    bot.tree.clear_commands.assert_called_once_with(guild=None)


async def test_registering_commands_does_not_publish_them():
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    with patch.object(bot.tree, "sync", AsyncMock()) as sync:
        await SlashCommandRegistry(bot).register_slash_commands()
    sync.assert_not_awaited()
    assert {c.name for c in bot.tree.get_commands()} >= {"voice", "voices", "test"}


def test_dave_library_matches_what_discord_py_drives():
    """With davey 0.2, discord.py 2.7.1 sends audio unencrypted and listeners hear nothing."""
    davey_calls_prepare = "prepare_transition(" in inspect.getsource(discord.gateway)
    assert has_dave
    assert davey_calls_prepare or version("davey").startswith("0.1.")
