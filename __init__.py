"""Sabbath — your agent never rests. Now it rests with you.

Once a week (say, Saturday 18:00 for 24 hours) Hermes keeps a day of rest with you: it says
goodnight on your phone, pauses its own scheduled jobs, keeps you company in anything but work,
sets aside what can wait, and when the rest ends sends one gentle digest while the jobs catch up.
"""

from __future__ import annotations

import fcntl
import logging
import threading
import time
from typing import Annotated

from hermes_sdk import CommandContext, HookContext, Plugin, SessionService, SetupContext, ToolCall, ToolError, turn
from hermes_sdk.hooks import AddContext, TurnInput
from pydantic import Field

from . import sabbath_core as core
from .sabbath_store import Store, doctor

log = logging.getLogger("sabbath")
TICK_SECONDS = 20

plugin = Plugin()


# --- every turn: while you rest, Hermes is told so ----------------------------------

@plugin.on(turn.before_start)
def on_turn(ctx: HookContext, event: TurnInput) -> AddContext | None:
    try:
        # Jobs you exempted and work handed to another agent have a task to finish, not a person to keep company.
        if event.platform == "cron" or ctx.session.cron or ctx.session.in_delegated_child(include_subprocesses=True):
            return None
        with Store(ctx.services).locked_state() as s:
            text = core.context(s, time.time())
        return AddContext(text) if text else None
    except Exception as exc:  # noqa: BLE001 - never block a turn
        log.warning("sabbath context failed: %s", exc)
        return None


# --- background: begin and end on time (one process at a time) ----------------------

def _ticker(store: Store, stop: threading.Event) -> None:
    with open(store.dir / "ticker.lock", "w") as lock_file:
        held = False
        while not stop.wait(TICK_SECONDS if held else 0):
            try:
                if not held:
                    try:
                        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        held = True
                    except OSError:
                        stop.wait(TICK_SECONDS)
                        continue
                with store.locked_state() as s:
                    store.sync(s)
                    actions = core.tick(s, time.time(), store.runnable_jobs)
                store.perform(actions)
                store.settle_jobs()
            except Exception as exc:  # noqa: BLE001
                log.warning("sabbath tick failed: %s", exc)


@plugin.setup
def start(ctx: SetupContext) -> None:
    stop = threading.Event()
    ctx.on_cleanup(stop.set)
    threading.Thread(target=_ticker, args=(Store(ctx.services), stop), name="sabbath-ticker", daemon=True).start()


# --- /sabbath -----------------------------------------------------------------------

USAGE = "/sabbath [status | here | now [hours] | try | end | ox [why] | keep | stop | doctor]"


def _chat(session: SessionService) -> str:
    """platform:chat of the messaging conversation behind this call ('' in Desktop, a terminal, cron)."""
    origin = session.origin
    return f"{origin.platform.strip().lower()}:{origin.chat_id}" if origin else ""


def _status(s: dict) -> str:
    now = time.time()
    v = core.public_view(s, now)
    lines = ["🕯 Sabbath"]
    if v["rest"]:
        r = v["rest"]
        lines.append(f"Resting until {r['ends_label']} ({core.span(r['left'])} left)"
                     + (" · lifted for something urgent" if r["ox_active"] else ""))
        lines.append(f"Jobs resting: {len(r['held'])} · Set aside: {len(r['basket'])}")
    elif "error" in v["window"]:
        lines.append(v["window"]["error"])
    else:
        w = v["window"]
        lines.append((f"Weekly: {w['start_label']} → {w['end_label']}" if s["keeping"]
                      else f"Weekly rest is off (would be {w['start_label']} → {w['end_label']}): /sabbath keep"))
    lines.append(f"Says goodnight on: {', '.join(c.split(':')[0].capitalize() for c in s['owner']['channels']) or '— (/sabbath here)'}")
    kept = [h for h in s["history"] if h["kind"] != "try"]
    if kept:
        lines.append(f"Rests kept: {len(kept)} · {v['hours_rested']:g} hours in all")
    return "\n".join(lines)


@plugin.command("sabbath", "A weekly day of rest, kept with Hermes", args_hint="[status|here|now|try|end|ox|keep|stop]")
def run(ctx: CommandContext, raw: str) -> str:
    store = Store(ctx.services)
    parts = (raw or "").strip().split()
    verb = parts[0].lower() if parts else "status"
    rest = " ".join(parts[1:])
    with store.locked_state() as s:
        store.sync(s)
    if verb == "here":
        chat = _chat(ctx.session)
        if not chat:
            return "Send /sabbath here from the chat where you want Hermes to say goodnight (Telegram, Signal…)."
        with store.locked_state() as s:
            s["owner"]["channels"] = [chat]
            core._log(s, time.time(), f"Hermes will say goodnight on {chat.split(':')[0].capitalize()}.")
        store.notify_desktop()
        return f"Got it. When your Sabbath begins and ends, I'll write to you here on {chat.split(':')[0].capitalize()}."
    if verb == "now":
        try:
            hours = float(rest) if rest else None
        except ValueError:
            return "Usage: /sabbath now [hours]"
        with store.locked_state() as s:
            hours = hours or s["hours"]
        return store.begin_now(max(0.1, min(72.0, hours)) * 3600, here=_chat(ctx.session))
    if verb == "try":
        return store.begin_now(core.TRY_SECONDS, kind="try", here=_chat(ctx.session))
    if verb == "end":
        return store.end_now(here=_chat(ctx.session))
    if verb == "ox":
        with store.locked_state() as s:
            out = core.ox(s, time.time(), rest)
        store.notify_desktop()
        return out
    if verb in ("keep", "stop"):
        with store.locked_state() as s:
            s["keeping"] = verb == "keep"
            core._log(s, time.time(), "Weekly rest on." if s["keeping"] else "Weekly rest off.")
            out = _status(s)
        store.notify_desktop()
        return out
    if verb == "doctor":
        with store.locked_state() as s:
            issues = doctor(s)
        return "All set." if not issues else "\n".join("• " + i for i in issues)
    with store.locked_state() as s:
        return _status(s) if verb in ("status", "") else USAGE


# --- tools ----------------------------------------------------------------------------

@plugin.tool(emoji="🕯")
def sabbath_set_aside(
    ctx: ToolCall,
    item: Annotated[str, Field(description="The thing set aside, in a short line in the user's words.")],
) -> dict | ToolError:
    """During the user's Sabbath (day of rest), put a task or worry they agreed can wait into the basket for after
    the rest. It comes back to them in the digest when the rest ends."""
    store = Store(ctx.services)
    try:
        with store.locked_state() as s:
            kept = core.set_aside(s, item, time.time())
    except ValueError as exc:
        return ToolError(str(exc))
    store.notify_desktop()
    return {"set_aside": kept["text"], "note": "In the basket; it comes back in the digest."}


@plugin.tool(emoji="🕯")
def sabbath_status(ctx: ToolCall) -> dict:
    """Whether the user is resting now, until when, what is set aside, and their weekly rhythm."""
    with Store(ctx.services).locked_state() as s:
        v = core.public_view(s)
    return {k: v[k] for k in ("keeping", "rest", "window", "hours_rested")}
