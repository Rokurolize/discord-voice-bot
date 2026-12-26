# Discord Voice Bot

A Discord bot that reads text messages aloud in a voice channel, using Irodori-TTS by default.

## Setup

### 1. Discord Bot Creation

1. Go to [Discord Developer Portal](https://discord.com/developers/applications)
2. Click "New Application" and give your bot a name
3. Go to the "Bot" section in the left sidebar
4. Click "Reset Token" to generate a new bot token
5. **IMPORTANT**: Enable the following under "Privileged Gateway Intents":
   - ✅ Message Content Intent (required to read message content)

### 2. Bot Permissions

In the "Bot" section, ensure the following permissions are enabled:
- ✅ Send Messages
- ✅ Use Slash Commands
- ✅ Connect
- ✅ Speak
- ✅ Use Voice Activity

### 3. Invite Bot to Server

1. In Discord Developer Portal, go to "OAuth2" → "URL Generator"
2. Select scopes: `bot`
3. Select permissions:
   - Send Messages
   - Use Slash Commands
   - Connect
   - Speak
   - Use Voice Activity
4. Use the generated URL to invite the bot to your server

### 4. Environment Configuration

1. Copy `.env.example` to `.env`:
   ```bash
   cp .env.example .env
   ```

2. Edit `.env` and set your configuration:
   ```env
   # Discord Bot Configuration
   DISCORD_BOT_TOKEN=your_bot_token_here
   TARGET_GUILD_ID=your_server_id
   TARGET_VOICE_CHANNEL_ID=your_voice_channel_id

   # TTS Configuration
   TTS_ENGINE=irodori
   TTS_SPEAKER=normal
   IRODORI_TTS_DIR=/mnt/i/irodori-tts-pdd

   # Optional: Test mode (skips Discord connection)
   TEST_MODE=false
   ```

### 5. TTS Engine Setup

The bot supports multiple TTS engines:

#### Irodori-TTS (Default)

Speech comes from a separate Irodori-TTS checkout (one that has `pdd_runtime.py` and its own `.venv`), which needs a CUDA GPU with about 3 GB of free memory. Set `IRODORI_TTS_DIR` to its path. It may be a Windows install seen from WSL, such as `/mnt/i/irodori-tts-pdd`.

On startup the bot runs `src/discord_voice_bot/irodori/bridge.py` with that checkout's Python. The bridge serves the VOICEVOX API subset the bot uses at `IRODORI_URL` (default `http://127.0.0.1:50121`) and stops when the bot does. Loading the model takes one to a few minutes, and the bot waits for it before connecting to Discord.

| Setting | Meaning |
|---|---|
| `TTS_SPEAKER` | `normal` (bright anime heroine), `actress`, `genki`, `moe`, `calm`, `male` or `boy`. Users can pick their own with `/voice`. |
| `IRODORI_REF_WAV` | Audio file of a voice to clone. Adds the voice `reference`. |
| `IRODORI_STARTUP_TIMEOUT` | Seconds to wait for the model (default 600). |

To keep the model loaded across bot restarts, run the bridge yourself; the bot uses whatever already answers at `IRODORI_URL`. From the checkout, in PowerShell:

```powershell
.venv\Scripts\python.exe <path to this repository>\src\discord_voice_bot\irodori\bridge.py --install-dir .
```

A Windows-side bridge is reachable at `127.0.0.1` from WSL only with `networkingMode=mirrored` in `.wslconfig`. With NAT networking, run it yourself with `--host` set to an address WSL can reach, and set `IRODORI_URL` to match. The bridge has no authentication.

#### VoiceVOX
- Set `TTS_ENGINE=voicevox`
- Download from: https://voicevox.hiroshiba.jp/
- Run on default port (50021)

#### AivisSpeech
- Set `TTS_ENGINE=aivis`
- Download from: https://aivspeech.com/
- Run on port 10101 (or configure AIVIS_URL)

## Usage

### Production Mode
```bash
uv run discord-voice-bot
```

### Test Mode (No Discord Connection)
```bash
TEST_MODE=true uv run discord-voice-bot
```

### Startup Health & Logs

- Startup health checks validate TTS API availability and a small synthesis test.
- Set `STARTUP_SKIP_TTS_CHECK=true` to bypass network TTS checks locally (an info log notes the skip).
- A short grace window suppresses early voice/permission warnings until the bot is ready.
- Health logs include engine name and API URL for easier diagnosis. Repeated identical warnings are debounced for ~10 seconds.

## Development

```bash
# Run tests
uv run pytest

# Run linting
uv run poe lint

# Format code
uv run poe format

# Type checking
uv run poe type-check

# Full check pipeline
uv run poe check
```

## Configuration System

The bot uses a dependency injection pattern for configuration:

- `ConfigManagerImpl()` - Main configuration manager
- `ConfigManagerImpl(test_mode=True)` - Forces test mode
- Environment variables override `.env` file settings
- Configuration is validated on startup

## Requirements

- Python 3.12
- Discord.py
- Various other dependencies (see pyproject.toml)
- Irodori-TTS, VoiceVOX or AivisSpeech TTS engine
