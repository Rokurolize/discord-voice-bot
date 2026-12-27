#!/usr/bin/env bash
# Install this checkout as the live bot and restart it. Works from any worktree:
# nothing the running bot needs stays in the checkout.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
app="$HOME/.local/share/discord-voice-bot"
secrets="$HOME/.config/discord-voice-bot/secrets.env"
unit=discord-voice-bot

if ! grep -Eq '^DISCORD_BOT_TOKEN=.+' "$secrets" 2>/dev/null; then
    echo "DISCORD_BOT_TOKEN is not set in $secrets (see DEPLOYMENT.md)" >&2
    exit 1
fi

bridge_hash() { sha256sum "$app"/venv/lib/python*/site-packages/discord_voice_bot/irodori/bridge.py 2>/dev/null || true; }

mkdir -p "$app" "$HOME/.config/systemd/user"
old_bridge="$(bridge_hash)"
# uv does not notice source changes under an unchanged version, so force the rebuild.
UV_PROJECT_ENVIRONMENT="$app/venv" uv sync --project "$repo" --frozen --no-editable --no-dev --reinstall-package discord-voice-bot
install -m 644 "$repo/scripts/$unit.service" "$HOME/.config/systemd/user/$unit.service"

systemctl --user stop "$unit" 2>/dev/null || true
if [ "$old_bridge" != "$(bridge_hash)" ]; then
    # A separately running bridge still has the old code; the bot starts a new one.
    systemctl --user stop irodori-bridge 2>/dev/null || true
fi
systemctl --user daemon-reload
systemctl --user start "$unit"

invocation="$(systemctl --user show "$unit" -p InvocationID --value)"
echo "Waiting for the bot (loading the speech model can take a few minutes)..."
for _ in $(seq 660); do
    log="$(journalctl --user "_SYSTEMD_INVOCATION_ID=$invocation" -o cat)"
    if grep -q "STARTUP CONNECTION SUCCESSFUL" <<<"$log" && grep -q "ready for TTS" <<<"$log"; then
        echo "The bot is in the voice channel."
        exit 0
    fi
    systemctl --user is-active --quiet "$unit" || break
    sleep 1
done
echo "The bot did not come up:" >&2
tail -n 30 <<<"$log" >&2
exit 1
