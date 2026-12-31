"""send_to goes through the public `hermes send` CLI: text over stdin, this profile's bot, failures raised."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

from support import FakeCli

from sabbath_store import Store

FAKE = """#!/bin/sh
cat > "$(dirname "$0")/stdin.txt"
echo "$@" > "$(dirname "$0")/args.txt"
case "$*" in *telegram:fail*) echo '{"error": "Platform not configured"}'; exit 1;; esac
echo '{"success": true}'
"""


def services(prefix="hermes"):
    home = tempfile.mkdtemp()
    return SimpleNamespace(data_dir=Path(home, "data"), profile_home=home, cli_prefix=prefix)


class SendTo(unittest.TestCase):
    def setUp(self):
        self.cli = FakeCli(FAKE)
        self.addCleanup(self.cli.close)

    def test_text_goes_over_stdin_not_argv(self):
        Store(services()).send_to("telegram:111", "Private words stay out of ps")
        self.assertEqual((self.cli.dir / "stdin.txt").read_text(), "Private words stay out of ps")
        self.assertEqual((self.cli.dir / "args.txt").read_text().split(), ["send", "--to", "telegram:111", "--json"])

    def test_a_named_profile_sends_from_its_own_bot(self):
        Store(services("hermes -p work")).send_to("telegram:111", "x")
        self.assertEqual((self.cli.dir / "args.txt").read_text().split()[:3], ["-p", "work", "send"])

    def test_failure_raises_with_the_reason(self):
        with self.assertRaisesRegex(RuntimeError, "not configured"):
            Store(services()).send_to("telegram:fail", "x")

    def test_missing_cli_raises(self):
        os.environ["PATH"] = tempfile.mkdtemp()
        with mock.patch("importlib.util.find_spec", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "not on PATH"):
            Store(services()).send_to("telegram:111", "x")


if __name__ == "__main__":
    unittest.main()
