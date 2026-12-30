"""Regression tests for the 2026-12-28 / 2026-12-30 voice bot self-shutdowns.

Two defects killed the live bot:

- The health monitor recorded the same lost voice connection as a new
  disconnection on every poll, so a single drop reached the shutdown
  threshold (5 in 600s) by itself and the process exited.
- After a drop, reconnect failed with "Already connected to a voice channel"
  because discord.py still had the dead voice client registered for the
  guild and nothing cleared that stale registration before connecting.
"""

from typing import Any, cast
from unittest.mock import Mock

import discord

from discord_voice_bot.health_monitor import HealthMonitor
from discord_voice_bot.voice.connection_manager import VoiceConnectionManager


class _StubVoiceHandler:
    """Voice handler stub whose reported status the test controls."""

    def __init__(self, status: dict[str, Any]) -> None:
        self.status = status

    def get_status(self) -> dict[str, Any]:
        return self.status


class _StubBot:
    """Minimal bot stub for HealthMonitor voice checks."""

    def __init__(self, voice_handler: _StubVoiceHandler) -> None:
        self.voice_handler = voice_handler

    def is_ready(self) -> bool:
        return True


class _StubConfigManager:
    """Minimal config manager stub (only what HealthMonitor touches)."""

    def get_target_voice_channel_id(self) -> int:
        return 123456789


class _StubTTSClient:
    """Minimal TTS client stub; voice checks never call it."""

    async def check_api_availability(self) -> tuple[bool, str]:
        return True, ""


def _make_monitor(status: dict[str, Any]) -> tuple[HealthMonitor, _StubVoiceHandler]:
    """Build a HealthMonitor past its startup grace window."""
    handler = _StubVoiceHandler(status)
    monitor = HealthMonitor(cast(Any, _StubBot(handler)), cast(Any, _StubConfigManager()), cast(Any, _StubTTSClient()))
    # Skip the startup grace window so polls evaluate the connection state.
    monitor._start_ts = 0.0
    return monitor, handler


class TestHealthMonitorCountsEachLossOnce:
    """One connection loss must count once, however often it is observed."""

    async def test_single_drop_followed_by_many_polls_does_not_shut_down(self) -> None:
        monitor, handler = _make_monitor({"connected": True, "connection_generation": 3, "audio_playback_ready": True})
        healthy, _ = await monitor._check_voice_connection_health()
        assert healthy

        # The connection drops; every subsequent poll observes the same loss.
        handler.status = {"connected": False, "connection_generation": 3, "audio_playback_ready": True}
        for _ in range(10):
            healthy, _issues = await monitor._check_voice_connection_health()
            assert not healthy

        assert monitor.status.failure_count == 1
        assert monitor.get_health_status()["termination_conditions"]["voice_disconnections_10min"]["count"] == 1
        assert monitor._graceful_shutdown is False

        # A later, distinct connection drops: that is a second loss, counted once more.
        handler.status = {"connected": True, "connection_generation": 4, "audio_playback_ready": True}
        healthy, _ = await monitor._check_voice_connection_health()
        assert healthy
        handler.status = {"connected": False, "connection_generation": 4, "audio_playback_ready": True}
        for _ in range(10):
            await monitor._check_voice_connection_health()

        assert monitor.status.failure_count == 2
        assert monitor._graceful_shutdown is False

    async def test_disconnect_event_and_polls_of_the_same_loss_count_once(self) -> None:
        monitor, handler = _make_monitor({"connected": False, "connection_generation": 5, "audio_playback_ready": True})

        # The gateway event records the loss first (as the event handler does)...
        monitor.record_disconnection("Disconnected from Test Channel", connection_generation=5)
        # ...then polls keep observing the same dead connection.
        for _ in range(10):
            await monitor._check_voice_connection_health()

        assert monitor.status.failure_count == 1
        assert monitor._graceful_shutdown is False
        _ = handler

    async def test_polls_without_generation_count_once_per_disconnected_episode(self) -> None:
        monitor, handler = _make_monitor({"connected": True, "audio_playback_ready": True})
        healthy, _ = await monitor._check_voice_connection_health()
        assert healthy

        handler.status = {"connected": False, "audio_playback_ready": True}
        for _ in range(10):
            await monitor._check_voice_connection_health()
        assert monitor.status.failure_count == 1

        # Recovery closes the episode; the next drop is a new loss.
        handler.status = {"connected": True, "audio_playback_ready": True}
        await monitor._check_voice_connection_health()
        handler.status = {"connected": False, "audio_playback_ready": True}
        for _ in range(10):
            await monitor._check_voice_connection_health()

        assert monitor.status.failure_count == 2
        assert monitor._graceful_shutdown is False


class _FakeGuild:
    """Guild stub holding the voice client registration, like discord.py's state."""

    def __init__(self) -> None:  # type: ignore[reportMissingSuperCall]
        self.name = "Test Guild"
        self.id = 456
        self.me = None
        self.voice_client: Any = None


class _FakeVoiceClient:
    """Voice client stub mimicking discord.VoiceClient registration semantics."""

    def __init__(self, guild: _FakeGuild, channel: Any, connected: bool = True) -> None:  # type: ignore[reportMissingSuperCall]
        self.guild = guild
        self.channel = channel
        self._connected = connected
        self.disconnect_calls: list[bool] = []

    def is_connected(self) -> bool:
        return self._connected

    async def disconnect(self, force: bool = False) -> None:
        self.disconnect_calls.append(force)
        self._connected = False
        if self.guild.voice_client is self:
            self.guild.voice_client = None

    async def move_to(self, channel: Any) -> None:
        self.channel = channel


class _FakeVoiceChannel(discord.VoiceChannel):
    """Voice channel stub whose connect() enforces discord.py's one-client-per-guild rule."""

    def __init__(self, guild: _FakeGuild, channel_id: int = 123456789) -> None:  # type: ignore[reportMissingSuperCall]
        self.guild = cast(Any, guild)
        self.id = channel_id
        self.name = "Test Channel"

    async def connect(self, **kwargs: Any) -> _FakeVoiceClient:  # type: ignore[override]
        if self.guild.voice_client is not None:
            raise discord.ClientException("Already connected to a voice channel.")
        client = _FakeVoiceClient(cast(_FakeGuild, self.guild), self)
        self.guild.voice_client = client
        return client


def _make_manager(guild: _FakeGuild, channel: _FakeVoiceChannel) -> VoiceConnectionManager:
    """Build a VoiceConnectionManager wired to the fake channel."""
    bot = Mock()
    bot.get_channel = Mock(return_value=channel)
    return VoiceConnectionManager(cast(Any, bot), cast(Any, Mock()))


class TestReconnectClearsStaleState:
    """A drop followed by a reconnect must succeed despite stale registrations."""

    async def test_reconnect_clears_stale_guild_registration(self) -> None:
        guild = _FakeGuild()
        channel = _FakeVoiceChannel(guild)
        manager = _make_manager(guild, channel)

        # The dropped connection's dead client is still registered for the
        # guild, but the manager no longer references it.
        stale = _FakeVoiceClient(guild, channel, connected=False)
        guild.voice_client = stale

        assert await manager.connect_to_channel(channel.id) is True
        assert stale.disconnect_calls == [True]
        assert manager.voice_client is not None
        assert manager.voice_client is not stale
        assert guild.voice_client is manager.voice_client
        assert manager.get_connection_info()["connection_generation"] == 1

    async def test_reconnect_when_own_dead_client_is_still_registered(self) -> None:
        guild = _FakeGuild()
        channel = _FakeVoiceChannel(guild)
        manager = _make_manager(guild, channel)

        # The manager's own client died without a clean disconnect and is
        # still the guild's registered client.
        dead = _FakeVoiceClient(guild, channel, connected=False)
        guild.voice_client = dead
        manager.voice_client = cast(Any, dead)

        assert await manager.connect_to_channel(channel.id) is True
        assert dead.disconnect_calls == [True]
        assert manager.voice_client is not None
        assert manager.voice_client is not dead
        assert guild.voice_client is manager.voice_client

    async def test_cleanup_unregisters_dead_client(self) -> None:
        guild = _FakeGuild()
        channel = _FakeVoiceChannel(guild)
        manager = _make_manager(guild, channel)

        dead = _FakeVoiceClient(guild, channel, connected=False)
        guild.voice_client = dead
        manager.voice_client = cast(Any, dead)

        await manager.cleanup_voice_client()

        assert dead.disconnect_calls == [True]
        assert guild.voice_client is None
        assert manager.voice_client is None

    async def test_reconnect_adopts_live_registered_client(self) -> None:
        guild = _FakeGuild()
        channel = _FakeVoiceChannel(guild)
        manager = _make_manager(guild, channel)

        live = _FakeVoiceClient(guild, channel, connected=True)
        guild.voice_client = live

        assert await manager.connect_to_channel(channel.id) is True
        assert manager.voice_client is live
        assert live.disconnect_calls == []

    async def test_healthy_connection_is_reused_without_new_generation(self) -> None:
        guild = _FakeGuild()
        channel = _FakeVoiceChannel(guild)
        manager = _make_manager(guild, channel)

        assert await manager.connect_to_channel(channel.id) is True
        first_client = manager.voice_client
        assert manager.get_connection_info()["connection_generation"] == 1

        assert await manager.connect_to_channel(channel.id) is True
        assert manager.voice_client is first_client
        assert manager.get_connection_info()["connection_generation"] == 1
