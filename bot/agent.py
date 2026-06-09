"""Agent: Anthropic-backed reactive + proactive turns, serialized through a lock.

The lock is essential: an incoming DM and a heartbeat tick both touch the same
workspace files (set_fields is read-modify-write on IDENTITY/USER), and they
both run on the same asyncio event loop. Without serialization a heartbeat
firing during an await inside on_message will interleave reads and writes and
silently clobber state.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import anthropic

from . import workspace as ws_mod
from .workspace import State

logger = logging.getLogger(__name__)


class LLMError(Exception):
    """Raised when the Anthropic call fails after one retry."""


# ── config ────────────────────────────────────────────────────────────────────


@dataclass
class Config:
    discord_token: str
    anthropic_api_key: str
    owner_discord_id: int
    model: str
    workspace_dir: Path
    tick_interval_seconds: int
    quiet_hours_disabled: bool

    @classmethod
    def from_env(cls) -> "Config":
        def _req(name: str) -> str:
            v = os.environ.get(name)
            if not v:
                raise SystemExit(
                    f"missing required env var {name} — see .env.example"
                )
            return v

        try:
            owner_id = int(_req("OWNER_DISCORD_ID"))
        except ValueError:
            raise SystemExit("OWNER_DISCORD_ID must be a numeric Discord user ID")

        return cls(
            discord_token=_req("DISCORD_TOKEN"),
            anthropic_api_key=_req("ANTHROPIC_API_KEY"),
            owner_discord_id=owner_id,
            model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
            workspace_dir=Path(os.environ.get("WORKSPACE_DIR", "./workspace")).resolve(),
            tick_interval_seconds=int(os.environ.get("TICK_INTERVAL_SECONDS", "1800")),
            quiet_hours_disabled=bool(os.environ.get("QUIET_HOURS_DISABLED")),
        )


# ── LLM ───────────────────────────────────────────────────────────────────────


async def _complete(
    client: anthropic.AsyncAnthropic,
    *,
    model: str,
    system: str,
    messages: list[dict],
) -> str:
    """One Anthropic call with bounded retry. Returns the assistant's text."""
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            resp = await client.messages.create(
                model=model,
                max_tokens=2048,
                system=system,
                messages=messages,
            )
            return "".join(
                getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text"
            )
        except (anthropic.APIStatusError, anthropic.APIConnectionError, anthropic.APITimeoutError) as e:
            last_err = e
            status = getattr(e, "status_code", None)
            if attempt == 0 and (status is None or status == 429 or status >= 500):
                logger.warning("LLM call failed (%s); retrying once in 2s", e)
                await asyncio.sleep(2)
                continue
            break
    assert last_err is not None
    raise LLMError(str(last_err)) from last_err


# ── Agent ─────────────────────────────────────────────────────────────────────


class Agent:
    def __init__(self, cfg: Config, state: State):
        self.cfg = cfg
        self.ws = cfg.workspace_dir
        self.state = state
        self.history: list[dict] = []
        self._lock = asyncio.Lock()
        self._client = anthropic.AsyncAnthropic(api_key=cfg.anthropic_api_key)

    @property
    def bootstrapping(self) -> bool:
        return ws_mod.exists(self.ws, ws_mod.BOOTSTRAP)

    def _trim_history(self) -> None:
        if len(self.history) > ws_mod.HISTORY_TURN_CAP:
            self.history = self.history[-ws_mod.HISTORY_TURN_CAP:]

    async def respond(self, user_text: str) -> tuple[str, list[str]]:
        """Reactive turn. Returns (clean_reply_text, action_notes).

        Important ordering: we do NOT write the user line to the daily log
        until the LLM call succeeds, so a failed turn doesn't leave behind a
        ghost user turn that the model later reads as "I previously ignored
        them."
        """
        async with self._lock:
            was_bootstrapping = self.bootstrapping
            self.history.append({"role": "user", "content": user_text})
            try:
                raw = await _complete(
                    self._client,
                    model=self.cfg.model,
                    system=ws_mod.build_system(
                        self.ws,
                        bootstrap=was_bootstrapping,
                        heartbeat=False,
                        state=self.state,
                    ),
                    messages=self.history,
                )
            except LLMError:
                self.history.pop()  # drop the unanswered user turn
                raise
            if not raw.strip():
                self.history.pop()
                raise LLMError("model returned empty content")

            day = date.today().isoformat()
            ws_mod.append_daily(self.ws, "user", user_text, day=day)
            clean, acts = ws_mod.parse(raw)
            notes = ws_mod.execute(self.ws, acts)
            if was_bootstrapping and not self.bootstrapping:
                self.state.bootstrap_completed_at = datetime.now(timezone.utc).timestamp()
                self.state.save(self.ws)
            self.history.append({"role": "assistant", "content": raw})
            self._trim_history()
            if clean:
                ws_mod.append_daily(self.ws, "bot", clean, day=day)
            return clean, notes

    async def heartbeat(self) -> tuple[str | None, list[str]]:
        """Proactive tick. Returns (message_or_None_if_silent, action_notes)."""
        async with self._lock:
            day = date.today().isoformat()
            heartbeat_msg = {"role": "user", "content": "[heartbeat]"}
            raw = await _complete(
                self._client,
                model=self.cfg.model,
                system=ws_mod.build_system(
                    self.ws,
                    bootstrap=False,
                    heartbeat=True,
                    state=self.state,
                ),
                messages=self.history + [heartbeat_msg],
            )
            clean, acts = ws_mod.parse(raw)
            notes = ws_mod.execute(self.ws, acts)
            if not clean or clean.strip().upper().startswith("HEARTBEAT_OK"):
                ws_mod.append_daily(self.ws, "heartbeat-decision", "silent", day=day)
                return None, notes
            self.history.append(heartbeat_msg)
            self.history.append({"role": "assistant", "content": raw})
            self._trim_history()
            ws_mod.append_daily(self.ws, "bot (heartbeat)", clean, day=day)
            return clean, notes
