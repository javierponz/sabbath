"""Sabbath I/O: the state file, settings, Hermes's cron jobs, and sending.

One ``Store`` per profile, built from the SDK ``Services`` of whoever is calling: the agent half
(``__init__.py``) or the Desktop backend (``dashboard/plugin_api.py``). They may run in different
processes, so every read-modify-write holds an exclusive file lock.
"""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    from . import sabbath_core as core
except ImportError:  # loaded as a top-level module (Desktop backend, tests)
    import sabbath_core as core

log = logging.getLogger("sabbath")
WAKE_TRIES = 10  # a job that won't wake is retried on this many ticks, then reported

SETTINGS = {  # key -> default; plugin.yaml config_schema
    "owner_name": "",
    "begins": "sat 18:00",
    "hours": 24,
    "timezone": "",
    "keep_running": "",
}


def apply_settings(state: dict, settings: dict) -> None:
    """Settings › Plugins › Sabbath into the state (invalid values are ignored, the last good one stays)."""
    if str(settings.get("owner_name") or "").strip():
        state["owner"]["name"] = str(settings["owner_name"]).strip()
    begins = str(settings.get("begins") or "").strip()
    if begins:
        try:
            core.parse_begins(begins)
            state["begins"] = begins
        except ValueError:
            pass
    try:
        state["hours"] = max(1, min(72, int(settings.get("hours") or 24)))
    except (TypeError, ValueError):
        pass
    state["tz"] = str(settings.get("timezone") or "").strip()
    state["keep_running"] = [k.strip() for k in str(settings.get("keep_running") or "").split(",") if k.strip()]


def doctor(state: dict) -> list:
    issues = []
    if not state["owner"]["channels"]:
        issues.append("Hermes has nowhere to say goodnight and good morning: send /sabbath here from your phone.")
    if not state["keeping"]:
        issues.append("The weekly rest is off: /sabbath keep (or the switch on the Sabbath page).")
    try:
        core.parse_begins(state["begins"])
    except ValueError as exc:
        issues.append(f"Your start time can't be read: {exc}")
    return issues


def _split_here(messages: list, here: str) -> tuple[list, str]:
    """A message meant for the chat the command came from becomes the command's reply (no duplicate)."""
    mine = [m for m in messages if here and m["target"] == here]
    return [m for m in messages if m not in mine], "\n".join(m["text"] for m in mine)


def _write_private(path: Path, text: str) -> None:
    """Replace ``path`` in one step, readable by its owner only."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _hermes(profile: list, args: list, text: str = "") -> subprocess.CompletedProcess:
    """Run Hermes' own CLI for this profile, as an argv list with no shell; ``text`` goes over stdin."""
    exe = shutil.which("hermes")
    if exe:
        cli = [exe]
    elif importlib.util.find_spec("hermes_cli"):  # inside Hermes but its launcher isn't on PATH: same entry point
        cli = [sys.executable, "-c", "import sys; from hermes_cli.main import main; sys.argv[0] = 'hermes'; sys.exit(main())"]
    else:
        raise RuntimeError("the hermes CLI is not on PATH")
    return subprocess.run([*cli, *profile, *args], input=text, capture_output=True, text=True, timeout=120)


class Store:
    def __init__(self, services) -> None:
        self.dir = Path(services.data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dir.chmod(0o700)
        self._profile = services.cli_prefix.split()[1:]  # "hermes -p work" -> ["-p", "work"]
        self._jobs_file = Path(services.profile_home) / "cron" / "jobs.json"
        self._services = services

    # --- state ------------------------------------------------------------------

    @contextlib.contextmanager
    def _lock(self):
        with open(self.dir / "state.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _load(self) -> dict:
        path = self.dir / "state.json"
        try:
            state = {**core.new_state(), **(json.loads(path.read_text(encoding="utf-8")) if path.exists() else {})}
        except ValueError:
            log.error("sabbath: state.json unreadable; keeping a copy and starting fresh")
            path.rename(self.dir / f"state.broken.{int(time.time())}.json")
            state = core.new_state()
        try:
            settings = {k: self._services.settings.get(k, default) for k, default in SETTINGS.items()}
        except Exception as exc:  # noqa: BLE001 - the plugin was reloaded under us: keep the last settings
            log.debug("sabbath: settings unavailable: %s", exc)
        else:
            apply_settings(state, settings)
        return state

    def read(self) -> dict:
        with self._lock():
            return self._load()

    @contextlib.contextmanager
    def change(self):
        """Yield the state under an exclusive lock. If it changed, save it and refresh the Desktop page."""
        with self._lock():
            state = self._load()
            before = json.dumps(state, indent=1)
            yield state
            after = json.dumps(state, indent=1)
            if after == before:
                return
            _write_private(self.dir / "state.json", after)
        try:
            self._services.events.emit("state.changed")
        except Exception as exc:  # noqa: BLE001 - the page also polls
            log.debug("sabbath: page not refreshed: %s", exc)

    # --- Hermes's own scheduled jobs ------------------------------------------------
    # The SDK's cron service only reaches jobs this plugin created, and its tools service only works inside a
    # running tool. So Sabbath reads the profile's job list (never writes it) and pauses or resumes through
    # `hermes cron`. ponytail: swap for an SDK service over the user's jobs when Hermes ships one.

    def _jobs(self) -> dict:
        """Every cron job of the profile by id. Raises when the list can't be read."""
        if not self._jobs_file.exists():
            return {}
        jobs = json.loads(self._jobs_file.read_text(encoding="utf-8-sig"))["jobs"]
        return {j["id"]: j for j in jobs if isinstance(j, dict) and j.get("id")}

    def runnable_jobs(self) -> list:
        """The jobs that would run ({id, name, schedule, once})."""
        try:
            jobs = self._jobs()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("sabbath: cron jobs unavailable (%s)", exc)
            return []
        return [{"id": i, "name": j.get("name") or i, "schedule": j.get("schedule_display") or "",
                 "once": (j.get("schedule") or {}).get("kind") == "once"}
                for i, j in jobs.items() if j.get("enabled", True) and j.get("state") != "paused"]

    def _cron(self, action: str, job_id: str) -> None:
        run = _hermes(self._profile, ["cron", action, job_id])
        if run.returncode != 0:
            lines = (run.stdout.strip() or run.stderr.strip() or f"{action} failed").splitlines()
            raise RuntimeError(lines[-1][:200])

    def settle_jobs(self) -> None:
        """Make the cron jobs match the state: during a rest pause what it holds, after it wake what Sabbath paused.
        Safe to repeat, so a crash or a failed command is made good on the next tick."""
        with open(self.dir / "cron.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.read()
            mine, rest = state["resting_jobs"], state["rest"]
            if rest:
                for j in rest["held"]:
                    if j["id"] not in mine:
                        self._pause(j["id"])
            else:
                for i in mine:
                    self._wake(i, mine[i])

    def _pause(self, job_id: str) -> None:
        paused_at = None
        try:
            job = self._jobs().get(job_id) or {}
            if job.get("state") != "paused":
                self._cron("pause", job_id)
                paused_at = self._jobs()[job_id].get("paused_at")
            elif str(job.get("paused_reason") or "").startswith("Sabbath"):  # paused by Sabbath 0.2 before an update
                paused_at = job.get("paused_at")
        except Exception as exc:  # noqa: BLE001
            log.warning("sabbath: could not pause %s: %s", job_id, exc)
        with self.change() as s:
            if paused_at:
                s["resting_jobs"][job_id] = {"paused_at": paused_at, "tries": 0}
            elif s["rest"]:  # the digest lists only what really rested
                s["rest"]["held"] = [j for j in s["rest"]["held"] if j["id"] != job_id]

    def _wake(self, job_id: str, mark: dict) -> None:
        """Resume a job unless someone touched it since: one you paused yourself stays paused."""
        problem = ""
        try:
            job = self._jobs().get(job_id) or {}
            if job.get("state") == "paused" and job.get("paused_at") == mark["paused_at"]:
                self._cron("resume", job_id)
        except Exception as exc:  # noqa: BLE001
            problem = str(exc)
            log.warning("sabbath: could not wake %s: %s", job_id, problem)
        with self.change() as s:
            if problem and mark["tries"] + 1 < WAKE_TRIES:
                s["resting_jobs"][job_id]["tries"] = mark["tries"] + 1
                return
            s["resting_jobs"].pop(job_id, None)
            if problem:
                core._log(s, time.time(), f"Could not wake the job {job_id}: {problem}. Run: hermes cron resume {job_id}")
            channels = s["owner"]["channels"] if problem else []
        self.perform(core._send(channels, f"I could not wake your scheduled job {job_id} after your rest ({problem}). "
                                          f"It stays paused until you run: hermes cron resume {job_id}"))

    # --- sending ----------------------------------------------------------------------

    def send_to(self, target: str, text: str) -> None:
        """One message to ``platform:ref`` through Hermes' own delivery, from this profile's own bot."""
        # ponytail: one process per message; swap for an SDK send service when Hermes ships one.
        run = _hermes(self._profile, ["send", "--to", target, "--json"], text)
        try:
            result = json.loads(run.stdout or "{}")
        except json.JSONDecodeError:
            result = {"error": (run.stderr or run.stdout or "send failed").strip()[:200]}
        if run.returncode != 0 or result.get("error") or result.get("success") is False:
            raise RuntimeError(result.get("error") or "send failed")

    def perform(self, messages: list) -> None:
        for m in messages:
            try:
                self.send_to(m["target"], m["text"])
            except Exception as exc:  # noqa: BLE001 - a dead channel must not stop the rest
                log.warning("sabbath: send failed: %s", exc)
                with self.change() as s:
                    core._log(s, time.time(), f"Could not send: {exc}")

    def _perform_now(self, messages: list) -> None:
        """For a command or a click: jobs settle in the background, since each takes seconds."""
        threading.Thread(target=self.settle_jobs, name="sabbath-jobs", daemon=True).start()
        self.perform(messages)

    # --- the verbs, shared by the chat command and the Desktop page -----------------------

    def begin_now(self, seconds: float, kind: str = "now", here: str = "") -> str:
        now = time.time()
        with self.change() as s:
            if s["rest"]:
                return f"You're already resting, until {core.when(s, s['rest']['ends_at'], now)}."
            actions = core.begin(s, now, now + seconds, self.runnable_jobs(), kind=kind)
            ends = core.when(s, s["rest"]["ends_at"], now)
            n = len(s["rest"]["held"])
        actions, reply = _split_here(actions, here)
        self._perform_now(actions)
        hint = "/sabbath ox if something truly can't wait; /sabbath end to stop early."
        if reply:
            return f"{reply}\n\n{hint}"
        return (f"🕯 Resting until {ends}. {core.plural(n, 'scheduled job')} {'is' if n == 1 else 'are'} resting too. "
                f"Talk to me about anything but work; {hint}")

    def end_now(self, here: str = "") -> str:
        with self.change() as s:
            if not s["rest"]:
                return "You weren't resting."
            actions = core.end(s, time.time(), early=True)
        actions, reply = _split_here(actions, here)
        self._perform_now(actions)
        return reply or "☀ Your rest is over. Welcome back."
