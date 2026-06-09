# Discord Persona Bot

A Discord bot that wakes up knowing nothing about itself or its owner — and through conversation becomes someone.

Inspired by [zoey](https://github.com/FERBIN12/zoey) (the "markdown files = agent brain" pattern), adapted into a Discord DM bot.

## How it works

- **First run**: the bot has empty `IDENTITY.md` / `USER.md` and a present `BOOTSTRAP.md`. Through natural DM conversation it picks a name, vibe, emoji, learns who its owner is, then deletes `BOOTSTRAP.md` and remembers everything.
- **Memory**: a few markdown files on disk. The bot reads them on every reply and writes to them via a fenced action block in its responses. Restart preserves identity.
- **Proactive**: a slow heartbeat loop where the bot itself decides whether anything is worth saying. Cooldown grows when the owner ignores it; goes silent in the user's quiet hours.

## Prerequisites

1. **Create a Discord application** at https://discord.com/developers/applications, create a bot user, copy the token.
2. **Enable "MESSAGE CONTENT INTENT"** on the bot's Bot page.
3. **Invite the bot to at least one server you share** — Discord refuses bot-initiated DMs without a mutual guild. Use the OAuth2 URL generator with `bot` scope and `Send Messages` permission. The bot does not need any special server permissions; the guild is just to make DMs work.
4. **Find your Discord user ID** — enable Developer Mode in Discord (Settings → Advanced), then right-click your name → Copy User ID.

## Setup

```bash
cp .env.example .env
# Fill in DISCORD_TOKEN, ANTHROPIC_API_KEY, OWNER_DISCORD_ID

pip install -e .
python -m bot
```

Then **send the bot a DM yourself** (it will not message you first). Talk to it; over a few turns it will figure out who it is.

## Files

- `bot/workspace.py` — files + action protocol + prompt assembly + state
- `bot/agent.py` — Anthropic client + reactive/proactive turn logic
- `bot/__main__.py` — discord.py event loop
- `workspace/` — runtime-created; holds `IDENTITY.md`, `USER.md`, `MEMORY.md`, etc.

## Environment variables

| Name | Required | Default | Notes |
|---|---|---|---|
| `DISCORD_TOKEN` | yes | — | from the bot user's "Reset Token" |
| `ANTHROPIC_API_KEY` | yes | — | |
| `OWNER_DISCORD_ID` | yes | — | numeric snowflake |
| `ANTHROPIC_MODEL` | no | `claude-sonnet-4-6` | |
| `TICK_INTERVAL_SECONDS` | no | `1800` | proactive loop cadence |
| `QUIET_HOURS_DISABLED` | no | unset | set to any value to disable the 23–08 UTC silence |
| `WORKSPACE_DIR` | no | `./workspace` | where persistent state lives |
