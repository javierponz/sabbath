"""Sabbath pauses and wakes jobs through `hermes cron`, wakes only what it paused, and loses none."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from support import FakeCli

import sabbath_core as core
from sabbath_store import WAKE_TRIES, Store

FAKE = f"""#!{sys.executable}
import json, os, sys, pathlib
here = pathlib.Path(__file__).parent
action, job_id = sys.argv[-2:]
with open(here / "calls.txt", "a") as f: f.write(f"{{action}} {{job_id}}\\n")
if (here / "broken").exists(): print("Failed: store is locked"); sys.exit(1)
path = pathlib.Path((here / "jobs_path").read_text())
data = json.loads(path.read_text())
for j in data["jobs"]:
    if j["id"] == job_id:
        on = action == "resume"
        j.update(enabled=on, state="scheduled" if on else "paused", paused_at=None if on else f"at-{{os.getpid()}}")
path.write_text(json.dumps(data))
"""


def job(i, paused_at=None, reason=None, kind="cron"):
    return {"id": i, "name": i, "enabled": not paused_at, "state": "paused" if paused_at else "scheduled",
            "paused_at": paused_at, "paused_reason": reason, "schedule": {"kind": kind}, "schedule_display": "daily"}


class Cron(unittest.TestCase):
    def setUp(self):
        self.cli = FakeCli(FAKE)
        self.addCleanup(self.cli.close)
        home = Path(tempfile.mkdtemp())
        self.file = home / "cron" / "jobs.json"
        self.file.parent.mkdir()
        (self.cli.dir / "jobs_path").write_text(str(self.file))
        self.store = Store(SimpleNamespace(data_dir=home / "data", profile_home=home, cli_prefix="hermes"))

    def jobs(self, *jobs):
        self.file.write_text(json.dumps({"jobs": list(jobs)}))

    def edit(self, i, **fields):
        data = json.loads(self.file.read_text())
        next(j for j in data["jobs"] if j["id"] == i).update(fields)
        self.file.write_text(json.dumps(data))

    def paused(self):
        return [j["id"] for j in json.loads(self.file.read_text())["jobs"] if j["state"] == "paused"]

    def calls(self):
        path = self.cli.dir / "calls.txt"
        return path.read_text().split("\n")[:-1] if path.exists() else []

    def begin(self):
        with self.store.locked_state() as s:
            core.begin(s, time.time(), time.time() + 3600, self.store.runnable_jobs())
        self.store.settle_jobs()

    def end(self):
        with self.store.locked_state() as s:
            core.end(s, time.time())
        self.store.settle_jobs()

    def test_wakes_only_what_it_paused(self):
        self.jobs(job("a"), job("b"), job("mine", paused_at="before"))
        self.begin()
        self.assertEqual(self.paused(), ["a", "b", "mine"])
        self.end()
        self.assertEqual(self.paused(), ["mine"])

    def test_a_job_you_pause_during_the_rest_stays_paused(self):
        self.jobs(job("a"), job("b"))
        self.begin()
        self.edit("b", paused_at="by you, later")
        self.end()
        self.assertEqual(self.paused(), ["b"])

    def test_a_job_you_wake_during_the_rest_is_not_paused_again(self):
        self.jobs(job("a"))
        self.begin()
        self.edit("a", state="scheduled", enabled=True, paused_at=None)
        self.store.settle_jobs()
        self.assertEqual(self.paused(), [])

    def test_one_time_reminders_keep_running(self):
        self.jobs(job("a"), job("pill", kind="once"))
        self.begin()
        self.assertEqual(self.paused(), ["a"])

    def test_a_failed_wake_is_retried_then_reported(self):
        self.jobs(job("a"))
        self.begin()
        broken = self.cli.dir / "broken"
        broken.touch()
        self.end()
        self.assertEqual(self.paused(), ["a"])
        broken.unlink()
        self.store.settle_jobs()
        self.assertEqual(self.paused(), [])

        self.begin()
        broken.touch()
        self.end()
        for _ in range(WAKE_TRIES + 3):
            self.store.settle_jobs()
        self.assertEqual(self.calls().count("resume a"), 1 + 1 + WAKE_TRIES)
        self.assertIn("hermes cron resume a", self.store.read_state()["log"][-1]["text"])

    def test_a_job_that_would_not_pause_is_not_in_the_digest(self):
        self.jobs(job("a"))
        (self.cli.dir / "broken").touch()
        self.begin()
        self.assertEqual(self.store.read_state()["rest"]["held"], [])

    def test_a_rest_begun_by_0_2_still_wakes_its_jobs(self):
        self.jobs(job("a", paused_at="then", reason="Sabbath: resting until Sun 18:00"), job("mine", "then", "me"))
        with self.store.locked_state() as s:
            s["rest"] = {"started_at": 0, "ends_at": time.time() + 60, "kind": "weekly", "basket": [], "ox": [],
                         "ox_until": 0.0, "held": [{"id": "a", "name": "a"}, {"id": "mine", "name": "mine"}]}
        self.store.settle_jobs()
        self.end()
        self.assertEqual(self.paused(), ["mine"])

    def test_an_unreadable_job_list_holds_nothing(self):
        self.file.write_text("{")
        self.assertEqual(self.store.runnable_jobs(), [])


if __name__ == "__main__":
    unittest.main()
