"""Discord adapter + proactive loop.

Only owner DMs are processed. The proactive loop is started in setup_hook
(fires once before the gateway connects) and wrapped to survive transient
exceptions — a single 5xx must not silently kill it.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from datetime import datetime, timezone

import discord
from dotenv import load_dotenv

from . import workspace as ws_mod
from .agent import Agent, Config, LLMError

logger = logging.getLogger("bot")


# ── tunables ──────────────────────────────────────────────────────────────────

LLM_TIMEOUT_SECONDS = 60
PROACTIVE_INITIAL_DELAY = 60
COOLDOWN_BASE_MIN = 60
COOLDOWN_BACKOFF_MIN = 120
QUIET_HOURS_START_UTC = 23  # inclusive
QUIET_HOURS_END_UTC = 8     # exclusive
BRAIN_HICCUP = "(brain hiccup — give me a sec and try again?)"


# ── client ────────────────────────────────────────────────────────────────────


class PersonaBot(discord.Client):
    def __init__(self, cfg: Config):
        intents = discord.Intents.none()
        intents.guilds = True             # required so the owner enters the user cache
        intents.dm_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.cfg = cfg
        ws_mod.init(cfg.workspace_dir)
        self.state = ws_mod.State.load(cfg.workspace_dir)
        self.agent = Agent(cfg, self.state)
        self._proactive_task: asyncio.Task | None = None

    # setup_hook fires exactly once, before gateway connect. on_ready can fire
    # multiple times (RESUME / IDENTIFY cycles) so the background task lives here.
    async def setup_hook(self) -> None:
        self._proactive_task = self.loop.create_task(
            self._proactive_loop(), name="proactive_loop"
        )
        self._proactive_task.add_done_callback(self._proactive_done)

    def _proactive_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.exception("proactive_loop crashed: %s", exc, exc_info=exc)

    async def on_ready(self) -> None:
        try:
            owner = await self.fetch_user(self.cfg.owner_discord_id)
        except discord.NotFound:
            logger.error(
                "OWNER_DISCORD_ID=%s does not resolve to any Discord user; exiting",
                self.cfg.owner_discord_id,
            )
            await self.close()
            return
        logger.info("online as %s; owner=%s (%s)", self.user, owner, owner.id)
        await self._sync_username()

    async def _sync_username(self) -> None:
        """Once identity is known, set the bot's display name to '<Name> <Emoji>'.
        Only call edit when the desired string actually differs — Discord caps
        username edits at ~2/hour."""
        name = ws_mod.read_field(self.cfg.workspace_dir, ws_mod.IDENTITY, "Name")
        emoji = ws_mod.read_field(self.cfg.workspace_dir, ws_mod.IDENTITY, "Emoji")
        if not name:
            return
        desired = f"{name} {emoji}".strip() if emoji else name
        if self.user and self.user.name == desired:
            return
        try:
            await self.user.edit(username=desired)
            logger.info("username updated to %r", desired)
        except discord.HTTPException as e:
            logger.warning("username edit failed (rate limit or invalid): %s", e)

    # ── reactive ─────────────────────────────────────────────────────────────

    async def on_message(self, msg: discord.Message) -> None:
        if msg.author.bot or msg.author == self.user:
            return
        if msg.author.id != self.cfg.owner_discord_id:
            return
        if not isinstance(msg.channel, discord.DMChannel):
            return
        if not msg.content:
            return

        self.state.last_user_message_ts = time.time()
        self.state.unread_streak = 0
        self.state.save(self.cfg.workspace_dir)

        was_bootstrapping = self.agent.bootstrapping
        try:
            async with msg.channel.typing():
                clean, notes = await asyncio.wait_for(
                    self.agent.respond(msg.content), timeout=LLM_TIMEOUT_SECONDS
                )
        except (LLMError, asyncio.TimeoutError) as e:
            logger.warning("respond failed: %s", e)
            try:
                await msg.channel.send(BRAIN_HICCUP)
            except discord.HTTPException:
                pass
            return

        if notes:
            logger.info("memory writes: %s", notes)

        if clean:
            try:
                await msg.channel.send(clean)
            except (discord.Forbidden, discord.HTTPException) as e:
                logger.warning("send failed: %s", e)

        if was_bootstrapping and not self.agent.bootstrapping:
            await self._sync_username()

    # ── proactive ────────────────────────────────────────────────────────────

    def _in_quiet_hours(self) -> bool:
        if self.cfg.quiet_hours_disabled:
            return False
        h = datetime.now(timezone.utc).hour
        if QUIET_HOURS_START_UTC <= QUIET_HOURS_END_UTC:
            return QUIET_HOURS_START_UTC <= h < QUIET_HOURS_END_UTC
        return h >= QUIET_HOURS_START_UTC or h < QUIET_HOURS_END_UTC

    def _cooldown_ok(self) -> bool:
        n_min = COOLDOWN_BACKOFF_MIN if self.state.unread_streak >= 2 else COOLDOWN_BASE_MIN
        threshold = n_min * 60
        now = time.time()
        last = max(self.state.last_user_message_ts, self.state.last_heartbeat_ts)
        return (now - last) >= threshold

    async def _proactive_loop(self) -> None:
        await asyncio.sleep(PROACTIVE_INITIAL_DELAY)
        while not self.is_closed():
            try:
                await self._proactive_tick()
            except Exception:
                logger.exception("proactive tick raised; continuing")
            await asyncio.sleep(self.cfg.tick_interval_seconds)

    async def _proactive_tick(self) -> None:
        if self.agent.bootstrapping:
            return  # don't initiate while we don't know who they are or their timezone
        if self._in_quiet_hours():
            return
        if not self._cooldown_ok():
            return

        try:
            clean, _notes = await asyncio.wait_for(
                self.agent.heartbeat(), timeout=LLM_TIMEOUT_SECONDS
            )
        except (LLMError, asyncio.TimeoutError) as e:
            logger.warning("heartbeat failed: %s", e)
            return

        self.state.last_heartbeat_ts = time.time()
        if clean:
            try:
                owner = await self.fetch_user(self.cfg.owner_discord_id)
                await owner.send(clean)
                self.state.unread_streak += 1
                logger.info("proactive sent; unread_streak=%d", self.state.unread_streak)
            except (discord.Forbidden, discord.HTTPException) as e:
                logger.warning(
                    "proactive send failed (%s); is the owner in a shared guild with the bot?",
                    e,
                )
        self.state.save(self.cfg.workspace_dir)


# ── entrypoint ────────────────────────────────────────────────────────────────


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("anthropic").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main() -> None:
    load_dotenv()
    _setup_logging()
    try:
        cfg = Config.from_env()
    except SystemExit as e:
        print(e, file=sys.stderr)
        raise
    bot = PersonaBot(cfg)
    bot.run(cfg.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
