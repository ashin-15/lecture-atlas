"""The local and hosted gate, tools/check.sh and its helpers.

Intent: the bug where the check failed with "Directory not empty" because processes a desktop step had
started (WebKit, desktop services) were still writing when the temporary folder was removed."""

import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def gui(command: str, *args: str) -> subprocess.CompletedProcess:
    """Run a shell command through the gate's own `gui` helper, as check.sh does."""
    script = '. "$(dirname "$0")/env.sh"; gui sh -c "$@"'
    return subprocess.run(["sh", "-c", script, str(ROOT / "tools/check.sh"), command, "sh", *args],
                          capture_output=True, text=True, timeout=60)


class GuiStepTests(unittest.TestCase):
    def test_returns_only_after_processes_it_left_behind_have_ended(self):
        with TemporaryDirectory() as tmp:
            marker = Path(tmp) / "written-late"
            # A detached child that outlives its parent, like a desktop service shutting down.
            result = gui('setsid sh -c \'sleep 1; touch "$1"\' sh "$1" >/dev/null 2>&1 &', str(marker))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(marker.exists(), "the step returned while its child was still running")

    def test_a_failing_command_still_fails_the_step(self):
        self.assertEqual(gui("exit 3").returncode, 3)


if __name__ == "__main__":
    unittest.main()
