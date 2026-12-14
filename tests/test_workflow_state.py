"""The workflow's "Get the saved state" and "Save the state" steps (.github/workflows/job-monitor.yml), run
against a local git repository: state.json is kept gzipped on the state branch, and loads back the same."""
import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_DIR / ".github" / "workflows" / "job-monitor.yml"


def step_script(name: str) -> str:
    """The `run: |` block of the workflow step with this name."""
    lines = WORKFLOW.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {name}")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run + 1]) - len(lines[run + 1].lstrip())
    body = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:])
    return "\n".join(body) + "\n"


@unittest.skipUnless(shutil.which("git") and shutil.which("gzip"), "needs git and gzip")
class StateBranchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.origin = self.tmp / "origin.git"
        self.work = self.tmp / "work"
        self.git("init", "-q", "--bare", str(self.origin), cwd=self.tmp)
        self.git("init", "-q", "-b", "main", str(self.work), cwd=self.tmp)
        self.git("remote", "add", "origin", str(self.origin))
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "code")
        self.git("push", "-q", "origin", "main")
        self.env = {**os.environ, "STATE_BRANCH": "monitor-state-test", "GITHUB_REF": "refs/heads/main"}

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, check=True, capture_output=True, text=True).stdout

    def step(self, name):
        return subprocess.run(["bash", "-e", "-c", step_script(name)], cwd=self.work, env=self.env,
                              capture_output=True, text=True, check=True).stdout

    def branch_files(self):
        return set(self.git("ls-tree", "--name-only", "monitor-state-test", cwd=self.origin).split())

    def test_the_state_is_kept_gzipped_and_loads_back_the_same(self):
        state = {"https://example.com/jobs": [{"url": "https://example.com/jobs/1", "title": "Software Engineer"}],
                 "_boards": {"known": {}}}
        (self.work / "state.json").write_text(json.dumps(state))
        self.assertIn("Saved to the monitor-state-test branch.", self.step("Save the state"))
        self.assertEqual(self.branch_files(), {"state.json.gz", "README.md"})
        stored = subprocess.run(["git", "show", "monitor-state-test:state.json.gz"], cwd=self.origin, capture_output=True,
                                check=True).stdout
        self.assertEqual(json.loads(gzip.decompress(stored)), state)
        # The next run loads it back, byte for byte.
        saved = (self.work / "state.json").read_bytes()
        (self.work / "state.json").unlink()
        self.assertIn("Loaded state.json", self.step("Get the saved state"))
        self.assertEqual((self.work / "state.json").read_bytes(), saved)
        # Unchanged: the same gzip file (no name or time in it), so nothing new is pushed.
        self.assertIn("Nothing new to save.", self.step("Save the state"))

    def test_a_snapshot_from_before_with_a_plain_state_json_still_loads(self):
        old = self.tmp / "old"
        self.git("init", "-q", "-b", "monitor-state-test", str(old), cwd=self.tmp)
        (old / "state.json").write_text('{"https://example.com/jobs": []}')
        (old / "left_out.md").write_text("# Left out\n")
        self.git("add", ".", cwd=old)
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "state", cwd=old)
        self.git("push", "-q", str(self.origin), "monitor-state-test", cwd=old)
        self.step("Get the saved state")
        self.assertEqual(json.loads((self.work / "state.json").read_text()), {"https://example.com/jobs": []})
        self.assertEqual((self.work / "left_out.md").read_text(), "# Left out\n")
        # Its next save replaces it with the gzipped one.
        self.step("Save the state")
        self.assertEqual(self.branch_files(), {"state.json.gz", "left_out.md", "README.md"})

    def test_a_broken_gzip_file_stops_the_run_rather_than_starting_over(self):
        (self.work / "state.json").write_text('{"a": 1}')
        self.step("Save the state")
        broken = self.tmp / "broken"
        self.git("clone", "-q", "-b", "monitor-state-test", str(self.origin), str(broken), cwd=self.tmp)
        (broken / "state.json.gz").write_bytes(b"\x1f\x8b not really gzip")
        self.git("add", ".", cwd=broken)
        self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x", cwd=broken)
        self.git("push", "-q", "origin", "monitor-state-test", cwd=broken)
        (self.work / "state.json").unlink()
        with self.assertRaises(subprocess.CalledProcessError):
            self.step("Get the saved state")
        self.assertFalse((self.work / "state.json").exists())  # (so the save step, which needs the load to succeed, saves nothing)


if __name__ == "__main__":
    unittest.main()
