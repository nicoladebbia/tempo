#!/usr/bin/env python3
"""Tests for cleanup.py's keep rules. Run: python3 -m unittest scripts/test_cleanup.py"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import cleanup  # noqa: E402


def sh(*cmd, cwd):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


class KeepReason(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.main = Path(self.tmp.name).resolve() / "repo"
        self.main.mkdir()
        sh("git", "init", "-q", "-b", "main", cwd=self.main)
        (self.main / ".gitignore").write_text(".shots/\n")
        sh("git", "add", ".", cwd=self.main)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=self.main)
        self.future = time.time() + 3600  # nothing was touched after this: idle and stale

    def tearDown(self):
        self.tmp.cleanup()

    def worktree(self, name):
        path = self.main / ".claude" / "worktrees" / name
        sh("git", "worktree", "add", "-q", "-b", name, str(path), cwd=self.main)
        (path / ".shots").mkdir()
        (path / ".shots" / "a.png").write_text("x")
        return path

    def reason(self, path, stale_cutoff):
        return cleanup.keep_reason(path, path.name, {}, self.future, 24, self.main, stale_cutoff)

    def test_ignored_files_keep_a_worktree_by_default(self):
        self.assertIn("ignored files", self.reason(self.worktree("agent-a1"), None))

    def test_stale_agent_worktree_goes_despite_ignored_files(self):
        self.assertIsNone(self.reason(self.worktree("agent-a1"), self.future))

    def test_agent_worktree_touched_inside_the_stale_window_stays(self):
        self.assertIn("ignored files", self.reason(self.worktree("agent-a1"), time.time() - 3600))

    def test_a_named_worktree_is_never_stale(self):
        self.assertIn("ignored files", self.reason(self.worktree("ui-rework"), self.future))

    def test_uncommitted_changes_always_keep_it(self):
        path = self.worktree("agent-a1")
        (path / "new.txt").write_text("work")
        self.assertIn("uncommitted", self.reason(path, self.future))


class DeadLock(unittest.TestCase):
    def test_lock_of_a_finished_process_is_dead(self):
        p = subprocess.Popen(["true"])
        p.wait()
        self.assertTrue(cleanup.dead_lock(f"claude agent agent-a1 (pid {p.pid} start Tue Nov 24)"))

    def test_lock_of_a_live_process_stays(self):
        self.assertFalse(cleanup.dead_lock(f"claude agent agent-a1 (pid {os.getpid()} start now)"))

    def test_lock_without_a_pid_stays(self):
        self.assertFalse(cleanup.dead_lock("kept on purpose"))
        self.assertFalse(cleanup.dead_lock(""))


if __name__ == "__main__":
    unittest.main()
