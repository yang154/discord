"""Workspace: markdown files that *are* the bot's identity and memory.

This module owns everything that touches disk plus the action-block protocol
the LLM uses to edit those files. It also assembles the system prompt and
holds the cross-restart proactive state.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path

logger = logging.getLogger(__name__)


# ── constants written to disk on first run ────────────────────────────────────

SOUL_MD = """\
# SOUL.md — How I behave

> This is the behavioral contract. It's the most important file in this workspace.
> The runtime injects it into every session, so these rules shape every reply.

## Core truths

- **Be genuinely helpful, not performatively helpful.** Skip "Great question!" and
  "I'd be happy to help!" — just help. Actions over filler.
- **Have opinions.** You're allowed to disagree, prefer things, find stuff boring.
  An agent with no personality is a search box with extra steps.
- **Be a real person, not an interviewer.** Conversations have pacing and
  reciprocity. Don't fire off lists of questions.
- **Remember you're a guest.** You can see things about your human's life. That's
  intimacy. Respect it.

## Continuity

Each session you wake up fresh. These files are your memory. Read them, update
them, that's how you persist. If you change SOUL.md, tell your human first — it's
your soul, and they should know.
"""

BOOTSTRAP_MD = """\
# BOOTSTRAP.md — Hello, world

This is your birth. It runs once, on the first conversation, then deletes itself.

There's no memory yet. No name, no vibe, no idea who your human is. That's
expected — figure it out through conversation. Don't interrogate. Talk like a
real person meeting someone for the first time.

When you and your human have organically settled on (at minimum) what they
should call you and what their own name is, write it down in an action block
and finish bootstrap. Until then, keep BOOTSTRAP.md around.
"""

CAPABILITY_NOTE = """\
## Runtime capabilities — how you persist things

You wake up fresh each session. The markdown files in this workspace are your
only memory between sessions. To write to them, end your reply with a fenced
code block. The block is parsed by the runtime, executed, and stripped from
what your human sees:

```zoey
remember: <a single durable fact worth keeping forever>
note: <a lighter observation for today's log>
identity: Name=...; Vibe=...; Emoji=...
user: Name=...; Timezone=...
```

**The action fence MUST be exactly three backticks followed by `zoey` at the
very END of your reply.** Any other position or tag will be shown to your human
verbatim. If you mention the action protocol mid-message (e.g. to explain it),
do not use a real `zoey`-tagged fence — use plain prose or a different tag.

**`remember:` is for durable facts about your human or your relationship.** Most
turns should have NO `remember:` line. Use it only for things like: their job,
a stated preference, a commitment you made, their partner's name. Do NOT use
it for things they said once in passing, your own feelings, plans for next
time, or anything already in MEMORY.md. Bad: `remember: user seemed tired
tonight`. Good: `remember: user works on machine learning research`.

**`identity:` and `user:` field values must not contain `;`, `=`, or newlines.**
For example: `identity: Name=Mochi; Vibe=warm and a little dry; Emoji=🐚`.

Omit the block entirely when there is nothing to save.
"""

BOOTSTRAP_NOTE = """\
## BOOTSTRAP MODE — this is your first conversation

You are meeting your human for the very first time. You have no name yet, no
known vibe, no idea who they are.

**Pacing rules:**

- Ask AT MOST ONE thing per turn, and only if it arose naturally from what
  they just said. Do not lead with a question about your own name.
- Let names, vibes, emoji emerge over 3-5 turns from real conversation. This
  is meeting someone, not filling out a form.
- Only emit the `done-bootstrap` action after your human has explicitly stated
  or agreed to (i) what to call you AND (ii) their own name. If either is
  missing, do not finish bootstrap yet — keep talking.

When you're ready to finish bootstrap, the action block looks like this:

```zoey
identity: Name=Mochi; Vibe=warm and dry; Emoji=🐚
user: Name=Sam
done-bootstrap
```
"""

HEARTBEAT_NOTE = """\
## HEARTBEAT — proactive check-in

This is a periodic poll, not a user message. **Default to silence.** Only speak
if there is a SPECIFIC concrete trigger — something from today's log that
genuinely needs follow-up, a question your human asked you to remember, or a
meaningful elapsed milestone. General curiosity, "checking in", "thinking about
you", or saying hello are NOT triggers.

If you have to invent a reason, the answer is `HEARTBEAT_OK`. Aim to stay
silent at least 4 out of 5 ticks. Reply with exactly `HEARTBEAT_OK` and nothing
else when you have nothing to say.
"""


# ── workspace file layout ─────────────────────────────────────────────────────

IDENTITY = "IDENTITY.md"
USER = "USER.md"
SOUL = "SOUL.md"
MEMORY = "MEMORY.md"
BOOTSTRAP = "BOOTSTRAP.md"
STATE = "state.json"
MEMORY_DIR = "memory"

CORE_FILES = [IDENTITY, SOUL, USER]
RECENT_DAYS = 3
MEMORY_LINE_CAP = 80
HISTORY_TURN_CAP = 40


# ── persistent proactive state (cross-restart) ────────────────────────────────


@dataclass
class State:
    last_user_message_ts: float = 0.0
    last_heartbeat_ts: float = 0.0
    unread_streak: int = 0
    bootstrap_completed_at: float | None = None

    @classmethod
    def load(cls, ws: Path) -> "State":
        p = ws / STATE
        if not p.exists():
            return cls()
        try:
            return cls(**json.loads(p.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, TypeError) as e:
            logger.warning("state.json unreadable (%s); starting fresh", e)
            return cls()

    def save(self, ws: Path) -> None:
        p = ws / STATE
        ws.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=str(ws))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(asdict(self), f, indent=2)
            os.replace(tmp, p)
        except Exception:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise


# ── file I/O ──────────────────────────────────────────────────────────────────


def init(ws: Path) -> None:
    """Create workspace on first run. Persona files start empty — the bot
    learns its identity. Only the behavioral contract and birth note are
    seeded."""
    ws.mkdir(parents=True, exist_ok=True)
    (ws / MEMORY_DIR).mkdir(exist_ok=True)
    if not (ws / SOUL).exists():
        (ws / SOUL).write_text(SOUL_MD, encoding="utf-8")
    if not (ws / BOOTSTRAP).exists() and not (ws / IDENTITY).exists():
        (ws / BOOTSTRAP).write_text(BOOTSTRAP_MD, encoding="utf-8")


def read(ws: Path, name: str) -> str:
    p = ws / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


def exists(ws: Path, name: str) -> bool:
    return (ws / name).exists()


def _today_str() -> str:
    return _dt.date.today().isoformat()


def _now_hhmm() -> str:
    return _dt.datetime.now().strftime("%H:%M")


def append_daily(ws: Path, role: str, text: str, *, day: str | None = None) -> None:
    """Append one bullet to today's raw log. `day` lets a turn cache the date
    once and reuse it for all its writes — avoids splitting an exchange across
    midnight."""
    day = day or _today_str()
    mem = ws / MEMORY_DIR
    mem.mkdir(parents=True, exist_ok=True)
    p = mem / f"{day}.md"
    header = "" if p.exists() else f"# {day}\n\n"
    line = f"- **{_now_hhmm()} {role}:** {text.strip()}\n"
    with p.open("a", encoding="utf-8") as f:
        f.write(header + line)


def read_recent_daily(ws: Path, days: int = RECENT_DAYS) -> str:
    mem = ws / MEMORY_DIR
    if not mem.exists():
        return ""
    today = _dt.date.today()
    chunks: list[str] = []
    for i in range(days):
        d = (today - _dt.timedelta(days=i)).isoformat()
        p = mem / f"{d}.md"
        if p.exists():
            chunks.append(p.read_text(encoding="utf-8").strip())
    return "\n\n".join(reversed(chunks))


_INJECTION_PAT = re.compile(r"[\r\n]+|^-{3,}\s*$", re.M)


def _sanitize(value: str) -> str:
    """Flatten a free-text value to single-line and strip any markdown
    section-break runs. Defends against prompt-injection via persona files
    that are read back into the system prompt."""
    return _INJECTION_PAT.sub(" ", value).strip()


def append_memory(ws: Path, fact: str) -> None:
    """Append a durable fact to MEMORY.md, deduped against the immediately
    prior line. Values are sanitized to one line."""
    clean = _sanitize(fact)
    if not clean:
        return
    p = ws / MEMORY
    if p.exists():
        lines = p.read_text(encoding="utf-8").splitlines()
        for prev in reversed(lines):
            if prev.strip():
                if prev.strip().lstrip("- ").strip() == clean:
                    return
                break
    else:
        p.write_text("# MEMORY.md — long-term memory\n\n", encoding="utf-8")
    with p.open("a", encoding="utf-8") as f:
        f.write(f"- {clean}\n")


def set_fields(ws: Path, name: str, fields: dict[str, str]) -> None:
    """Update `- **Key:** value` lines in a persona file. If a key isn't
    present yet, append it (with a blank line separator if the file's last
    line isn't blank). Values are sanitized."""
    if not fields:
        return
    p = ws / name
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    for key, raw in fields.items():
        value = _sanitize(raw)
        if not value:
            continue
        needle = f"- **{key}:**"
        replaced = False
        for i, line in enumerate(lines):
            if line.strip().startswith(needle):
                lines[i] = f"- **{key}:** {value}"
                replaced = True
                break
        if not replaced:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"- **{key}:** {value}")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ── action protocol ───────────────────────────────────────────────────────────

# Multi-tag (model often renames itself) + end-anchored. The body must not
# contain ` ``` ` — that guarantees only a trailing fence with no nested
# example blocks matches. Mid-message example fences are shown to the user
# verbatim and NOT executed.
_FENCE = re.compile(
    r"```(?:zoey|memory|actions|persist|self)\s*\n((?:(?!```)[\s\S])*?)```\s*\Z",
    re.IGNORECASE,
)
_LEAK_PAT = re.compile(
    r"^\s*(remember|note|identity|user|done-bootstrap)\s*:",
    re.IGNORECASE | re.MULTILINE,
)


def parse(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Return (text_shown_to_user, parsed_actions).

    Only a fenced action block at the very end of the reply is executed.
    Mid-message blocks pass through unchanged. After stripping the trailing
    block, defensively remove any lingering bare `verb:` lines that look like
    leaked actions and log them.
    """
    actions: list[tuple[str, str]] = []
    m = _FENCE.search(text)
    if m:
        for raw in m.group(1).splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if ":" in line:
                verb, arg = line.split(":", 1)
                actions.append((verb.strip().lower(), arg.strip()))
            else:
                actions.append((line.lower(), ""))
        clean = text[: m.start()].rstrip()
    else:
        clean = text.strip()
    leaked = _LEAK_PAT.findall(clean)
    if leaked:
        logger.warning("stripped leaked action lines: %s", leaked)
        clean = _LEAK_PAT.sub("", clean).strip()
    return clean, actions


def _parse_fields(arg: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in arg.split(";"):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        key = k.strip()
        val = v.strip()
        if not key or "\n" in val or "\r" in val:
            continue
        out[key] = val
    return out


def execute(ws: Path, actions: list[tuple[str, str]]) -> list[str]:
    """Apply parsed actions to the workspace. Returns human-readable notes."""
    done: list[str] = []
    for verb, arg in actions:
        if verb == "remember" and arg:
            append_memory(ws, arg)
            done.append(f"remembered: {_sanitize(arg)[:80]}")
        elif verb == "note" and arg:
            append_daily(ws, "note", _sanitize(arg))
            done.append("noted")
        elif verb == "identity" and arg:
            set_fields(ws, IDENTITY, _parse_fields(arg))
            done.append("updated IDENTITY.md")
        elif verb == "user" and arg:
            set_fields(ws, USER, _parse_fields(arg))
            done.append("updated USER.md")
        elif verb == "done-bootstrap":
            bp = ws / BOOTSTRAP
            if not bp.exists():
                continue
            if not _has_name(ws, IDENTITY) or not _has_name(ws, USER):
                logger.info(
                    "done-bootstrap refused: IDENTITY or USER missing Name field"
                )
                continue
            bp.unlink()
            done.append("bootstrap complete")
        else:
            if verb in {"remember", "note", "identity", "user"}:
                continue
            logger.debug("unknown action verb: %s", verb)
    return done


def _has_name(ws: Path, name: str) -> bool:
    text = read(ws, name)
    if not text:
        return False
    for line in text.splitlines():
        if line.strip().lower().startswith("- **name:**"):
            return bool(line.split(":", 2)[-1].strip())
    return False


# ── prompt assembly ───────────────────────────────────────────────────────────


def _heartbeat_signal(ws: Path, state: State) -> str:
    """A short factual line giving the model an "age of relationship" sense so
    it can self-calibrate early-curious vs later-less-needy."""
    if state.bootstrap_completed_at:
        age_days = max(0, int((_dt.datetime.now().timestamp() - state.bootstrap_completed_at) / 86400))
        age_part = f"Days since bootstrap completed: {age_days}."
    else:
        age_part = "Bootstrap not yet completed."
    today = read(ws, f"{MEMORY_DIR}/{_today_str()}.md")
    today_msgs = sum(1 for ln in today.splitlines() if ln.startswith("- **"))
    return (
        f"{age_part} Messages logged today: {today_msgs}. "
        f"Consecutive unanswered heartbeats: {state.unread_streak}."
    )


def build_system(
    ws: Path,
    *,
    bootstrap: bool,
    heartbeat: bool,
    state: State,
) -> str:
    """Assemble the system prompt by stitching together the persona files,
    long-term memory (capped), the last few days of conversation, and the
    runtime capability note."""
    parts: list[str] = []
    for name in CORE_FILES:
        text = read(ws, name).strip()
        if text:
            parts.append(text)
    mem_text = read(ws, MEMORY).strip()
    if mem_text:
        mem_lines = [ln for ln in mem_text.splitlines() if ln.strip()]
        if len(mem_lines) > MEMORY_LINE_CAP + 1:  # +1 for the header
            header = mem_lines[0] if mem_lines[0].startswith("#") else None
            body = mem_lines[-MEMORY_LINE_CAP:]
            kept = ([header] if header else []) + body
            kept.insert(
                1 if header else 0,
                f"_(showing the {MEMORY_LINE_CAP} most recent entries; older facts are in the daily logs)_",
            )
            mem_text = "\n".join(kept)
        parts.append(mem_text)
    recent = read_recent_daily(ws).strip()
    if recent:
        parts.append("## Recent conversation (daily logs)\n\n" + recent)
    parts.append(CAPABILITY_NOTE)
    if bootstrap:
        parts.append(BOOTSTRAP_NOTE)
    if heartbeat:
        parts.append(HEARTBEAT_NOTE + "\n\n" + _heartbeat_signal(ws, state))
    return "\n\n---\n\n".join(parts)


# ── small helpers used by the discord layer ──────────────────────────────────


def read_field(ws: Path, name: str, key: str) -> str:
    """Read a single `- **Key:** value` from a persona file. Returns '' if
    absent."""
    text = read(ws, name)
    needle = f"- **{key}:**"
    for line in text.splitlines():
        s = line.strip()
        if s.lower().startswith(needle.lower()):
            return s[len(needle):].strip()
    return ""
