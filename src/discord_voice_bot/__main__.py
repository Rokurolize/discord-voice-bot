"""Main entry point for the discord-voice-bot package."""

import asyncio
import os
import signal
import sys
from pathlib import Path
from types import FrameType

# Set up logging before importing our modules
from loguru import logger

from .bot import run_bot
from .config import Config
from .errors import HealthCheckError
from .health_monitor import HealthMonitor


class BotManager:
    """Manages bot lifecycle and graceful shutdown."""

    def __init__(self, config: Config | None = None) -> None:
        """
        Create a BotManager and initialize its runtime state.

        Initializes internal control attributes used to run and shut down the bot:
        - bot_task: asyncio.Task for the running bot (or None)
        - shutdown_event: asyncio.Event used to signal shutdown
        - is_shutting_down: boolean flag indicating shutdown in progress
        - health_monitor: optional HealthMonitor instance (initially None)
        - config: configuration for the bot; if `config` is None, it is loaded from the environment via `Config.from_env()`.

        Args:
            config: Optional Config instance. When omitted, configuration is
                loaded from environment variables via `Config.from_env()`.


        """
        super().__init__()
        self.bot_task: asyncio.Task[None] | None = None
        self.shutdown_event = asyncio.Event()
        self.is_shutting_down = False
        self.health_monitor: HealthMonitor | None = None
        self.config = config or Config.from_env()

    def setup_logging(self) -> None:
        """
        Configure structured logging for the application.

        Sets up a console logger (colorized when the terminal supports it and NO_COLOR is not set) and, if LOG_FILE is explicitly provided in the environment, a rotating file logger. Reads LOG_LEVEL, LOG_FILE and NO_COLOR directly from environment variables to avoid creating a Config early. Removes any pre-existing logger handlers, then installs:
        - a console handler writing to stderr with timestamped, leveled, and source-formatted messages;
        - an optional file handler that creates parent directories as needed and uses rotation, 1-week retention, and gzip compression.

        Side effects:
        - calls logger.remove() to clear existing handlers,
        - adds one or two handlers to the global logger,
        - may create directories for the configured log file.

        Environment variables used:
        - LOG_LEVEL (default "INFO")
        - LOG_FILE (if set and different from the default "discord_bot_error.log", enables file logging)
        - NO_COLOR (when set, disables colorized console output)
        """
        # Remove default logger
        logger.remove()

        # Check if terminal supports colors
        import os

        colorize = os.environ.get("NO_COLOR") is None and sys.stderr.isatty()

        logger.debug(f"Terminal color support: {colorize}")
        logger.debug(f"NO_COLOR env var: {os.environ.get('NO_COLOR', 'not set')}")

        # Get log level from environment variable directly to avoid early Config creation
        log_level = os.environ.get("LOG_LEVEL", "INFO").upper()

        # Console logging with colors and formatting
        _ = logger.add(
            sys.stderr,
            level=log_level,
            format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> | <level>{message}</level>"
            if colorize
            else "{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} | {message}",
            colorize=colorize,
            backtrace=True,
            diagnose=False,  # True prints variable values, which can include the token
        )

        # File logging if configured - get log file from environment variable directly
        log_file = os.environ.get("LOG_FILE", "discord_bot_error.log")
        if log_file and log_file != "discord_bot_error.log":  # Only if explicitly set
            log_path = Path(log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)

            _ = logger.add(
                log_path,
                level=log_level,
                format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} | {message}",
                rotation="10 MB",
                retention="1 week",
                compression="gz",
                backtrace=True,
                diagnose=False,
            )

            logger.info(f"File logging enabled: {log_path}")

    def setup_signal_handlers(self) -> None:
        """Set up signal handlers for graceful shutdown."""

        def signal_handler(signum: int, frame: FrameType | None) -> None:
            """Handle shutdown signals."""
            if self.is_shutting_down:
                logger.warning("Force shutdown requested")
                sys.exit(1)

            signal_names: dict[int, str] = {
                signal.SIGINT: "SIGINT (Ctrl+C)",
                signal.SIGTERM: "SIGTERM",
            }

            signal_name = signal_names.get(signum, f"Signal {signum}")
            logger.info(f"Received {signal_name}, starting graceful shutdown...")

            self.is_shutting_down = True
            self.shutdown_event.set()

        # Set up signal handlers
        _ = signal.signal(signal.SIGINT, signal_handler)
        _ = signal.signal(signal.SIGTERM, signal_handler)

        logger.info("Signal handlers set up for graceful shutdown")

    async def run(self) -> None:
        """Run the bot with proper lifecycle management."""
        logger.info("Starting Discord Voice TTS Bot...")

        try:
            # Log configuration summary
            logger.info(f"Target voice channel ID: {self.config.target_voice_channel_id}")
            logger.info(f"TTS Engine: {self.config.tts_engine.upper()}")
            engine_config = self.config.engines[self.config.tts_engine]
            logger.info(f"TTS API URL: {engine_config['url']}")
            logger.info(f"Speaker: {self.config.tts_speaker} (ID: {engine_config['speakers'].get(self.config.tts_speaker, engine_config['default_speaker'])})")
            logger.info(f"Command prefix: {self.config.command_prefix}")

            # Start bot
            self.bot_task = asyncio.create_task(run_bot(config=self.config))

            # Wait for bot to be ready, then initialize health monitor
            await asyncio.sleep(5)  # Give bot time to initialize and connect

            # Get the bot instance and initialize health monitor
            # The health monitor is already initialized in the bot's _on_ready method
            logger.info("🩺 Health monitoring system is active")

            # Wait for shutdown signal or bot completion
            done, pending = await asyncio.wait(
                [self.bot_task, asyncio.create_task(self.shutdown_event.wait())],
                return_when=asyncio.FIRST_COMPLETED,
            )

            # Cancel remaining tasks
            for task in pending:
                _ = task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            # If bot task completed, check for exceptions
            if self.bot_task in done:
                try:
                    _ = await self.bot_task
                except Exception as e:
                    logger.error(f"Bot task failed: {type(e).__name__} - {e!s}")
                    raise

        except KeyboardInterrupt:
            logger.info("Keyboard interrupt received")

        except Exception as e:
            logger.error(f"Fatal error: {type(e).__name__} - {e!s}")
            raise

        finally:
            logger.info("Bot shutdown complete")

    async def health_check(self) -> bool:
        """Perform startup health checks."""
        logger.info("Performing startup health checks...")

        try:
            # Optional fast-path: allow developers to skip network TTS checks locally
            # Recognized truthy values: true, 1, yes, on (case-insensitive)
            skip_flag = os.environ.get("STARTUP_SKIP_TTS_CHECK", "").strip().lower()
            if skip_flag in {"true", "1", "yes", "on"}:
                logger.info("STARTUP_SKIP_TTS_CHECK enabled; skipping TTS availability/synthesis checks")
                return True

            # Import TTS engine for health check
            from .tts_engine import get_tts_engine

            # Initialize TTS engine with config and ensure it's always closed
            tts_engine = await get_tts_engine(self.config)
            await tts_engine.start()
            ok = True
            try:
                # Check TTS API availability
                logger.info("Checking TTS API availability...")

                result = await tts_engine.check_api_availability()
                # Pyright asserts this is tuple[bool, str]; add a runtime len check only for safety
                # Avoid strict isinstance check to satisfy pyright; only verify length
                if not (hasattr(result, "__len__") and len(result) == 2):
                    raise HealthCheckError(
                        message="Health check returned unexpected result",
                        result_type=type(result).__name__,
                        result_repr=repr(result),
                        engine_name=getattr(tts_engine, "engine_name", "<unknown>").upper(),
                        api_url=getattr(tts_engine, "api_url", "<unknown>"),
                    )

                is_available, error_detail = result
                if not is_available:
                    logger.error(f"TTS API health check failed: {error_detail}")
                    engine_name = getattr(tts_engine, "engine_name", self.config.tts_engine).upper()
                    api_url = getattr(tts_engine, "api_url", "<unknown>")
                    logger.error(f"Please ensure {engine_name} server is running at {api_url}")
                    ok = False
                else:
                    logger.info("TTS API health check passed")

                # Test TTS synthesis only if API is available
                if ok:
                    logger.info("Testing TTS synthesis...")
                    test_audio = await tts_engine.synthesize_audio("Startup test")
                    if not test_audio:
                        logger.error("TTS synthesis test failed")
                        ok = False
                    else:
                        logger.info("TTS synthesis test passed")
            finally:
                try:
                    await tts_engine.close()
                except Exception:
                    pass

            if not ok:
                return False

        except HealthCheckError:
            # Let HealthCheckError bubble up to be handled by the top-level main()
            raise

        except ImportError as e:
            logger.error(f"Module import failed: {e!s}")
            return False

        except Exception as e:
            logger.error(f"Health check failed: {type(e).__name__} - {e!s}")
            # Provide full traceback to aid diagnosis of startup failures
            import traceback

            logger.error("Health check traceback:")
            for line in traceback.format_exc().splitlines():
                logger.error(line)
            return False

        logger.info("All health checks passed ✅")
        return True


async def main() -> None:
    """Main entry point."""
    config = Config.from_env()
    bot_manager = BotManager(config)

    # Set up logging
    bot_manager.setup_logging()

    # Set up signal handlers
    bot_manager.setup_signal_handlers()

    logger.info("Discord Voice TTS Bot starting up...")
    logger.info(f"Python version: {sys.version}")
    logger.info(f"Working directory: {Path.cwd()}")

    try:
        # Perform health checks
        if not await bot_manager.health_check():
            logger.error("Startup health checks failed")
            sys.exit(1)

        # Run the bot
        await bot_manager.run()

    except KeyboardInterrupt:
        logger.info("Shutdown requested by user")

    except HealthCheckError as e:
        # Structured log for health check contract violations
        logger.error(
            "HealthCheckError: {msg}",
            msg=(f"{e.message} | result_type={e.result_type} result_repr={e.result_repr} engine={e.engine_name} url={e.api_url}"),
        )
        sys.exit(1)

    except RuntimeError as e:
        if "Voice connection failed during startup" in str(e):
            logger.error(f"Bot startup aborted due to voice connection failure: {e}")
            sys.exit(1)
        else:
            logger.error(f"Unexpected runtime error: {type(e).__name__} - {e!s}")
            sys.exit(1)
    except Exception as e:
        logger.error(f"Unexpected error: {type(e).__name__} - {e!s}")
        # Print full traceback to stderr for debugging
        import traceback

        logger.error("Full traceback:")
        for line in traceback.format_exc().splitlines():
            logger.error(line)
        sys.exit(1)

    logger.info("Goodbye! 👋")


def sync_main() -> None:
    """Synchronous wrapper for main."""
    try:
        if sys.platform == "win32":
            # Use ProactorEventLoop on Windows for better subprocess support
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

        # Handle --help argument before running the bot
        if len(sys.argv) > 1 and sys.argv[1] in ["--help", "-h"]:
            print("Discord Voice TTS Bot")
            print("")
            print("A Discord bot that reads voice channel text messages aloud (Irodori-TTS by default).")
            print("")
            print("Usage:")
            print("  discord-voice-bot")
            print("  python -m discord_voice_bot")
            print("")
            print("Environment Variables:")
            print("  DISCORD_BOT_TOKEN     Discord bot token (required)")
            print("  TARGET_VOICE_CHANNEL_ID  Voice channel ID (default: 1350964414286921749)")
            print("  TTS_ENGINE            TTS engine: irodori, voicevox or aivis (default: irodori)")
            print("  IRODORI_TTS_DIR       Irodori-TTS checkout the bot runs its speech bridge from")
            print("  TTS_SPEAKER           Voice speaker (default: normal)")
            print("  LOG_LEVEL             Logging level (default: INFO)")
            print("")
            print("For more information, see the README.md file.")
            sys.exit(0)

        asyncio.run(main())

    except KeyboardInterrupt:
        pass  # Handled in async main

    except Exception as e:
        print(f"Fatal error: {type(e).__name__} - {e!s}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    sync_main()
