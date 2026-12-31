"""The Hermes side, offline: the rest reaches your turns, tools and commands work, state is private."""

import json
import stat
import unittest
from unittest import mock

from support import load

try:
    from hermes_sdk.testing import FakeServices, FakeSession, TestHost
    from hermes_sdk.services import SessionOrigin
except ImportError:
    raise unittest.SkipTest("hermes_sdk is not installed here")


class PluginTest(unittest.TestCase):
    def host(self, session=None):
        module = load("sabbath_plugin")
        self.sent = []
        for patch in (mock.patch.object(module, "_ticker", lambda *_: None),
                      mock.patch.object(module.Store, "settle_jobs", lambda _s: None),
                      mock.patch.object(module.Store, "send_to", lambda _s, to, text: self.sent.append((to, text)))):
            patch.start()
            self.addCleanup(patch.stop)
        self.fakes = FakeServices(session=session, settings={"owner_name": "Ana", "hours": 12})
        host = TestHost(module.plugin, services=self.fakes, plugin_id="sabbath")
        self.addCleanup(host.dispose)
        return host

    def turn(self, host, platform="telegram"):
        return host.fire_hook("pre_llm_call", {"user_message": "hi", "conversation_history": [], "is_first_turn": True,
                                               "session_id": "s", "platform": platform})[0]

    def test_your_turns_know_you_are_resting_and_other_work_does_not(self):
        host = self.host()
        self.assertIsNone(self.turn(host))
        host.run_command("sabbath", "now 1")
        self.assertIn("day of rest", self.turn(host)["context"])
        self.assertIsNone(self.turn(host, "cron"))
        self.fakes.session.delegated_child = True
        self.assertIsNone(self.turn(host))

    def test_a_whole_rest_from_one_chat(self):
        host = self.host(FakeSession(origin=SessionOrigin("telegram", "777", "dm")))
        host.run_command("sabbath", "here")
        self.assertIn("Your Sabbath begins", host.run_command("sabbath", "now 1"))
        host.call_tool("sabbath_set_aside", {"item": "Reply to the landlord"})
        self.assertEqual(len(host.call_tool("sabbath_status")["rest"]["basket"]), 1)
        self.assertIn("Reply to the landlord", host.run_command("sabbath", "end"))
        self.assertEqual(self.sent, [])  # the reply is the message, never a duplicate
        self.assertEqual(host.run_command("sabbath", "end"), "You weren't resting.")

    def test_nothing_to_set_aside_is_an_error_for_the_model(self):
        self.assertEqual(self.host().call_tool("sabbath_set_aside", {"item": " "}).message, "Nothing to set aside.")

    def test_settings_reach_the_state_and_the_file_is_private(self):
        self.host().run_command("sabbath", "status")
        path = self.fakes.data_dir / "state.json"
        self.assertEqual(json.loads(path.read_text())["hours"], 12)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
