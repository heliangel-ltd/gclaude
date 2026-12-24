"""Tests for install.sh: it runs against a local file:// mirror of this checkout into a temp prefix (offline)."""
import hashlib
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
FILES = ["gclaude", "gaents.py", "gclaude.example.json"]
SHELLS = [s for s in ("sh", "dash", "bash") if shutil.which(s)]


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        self.mirror = self.d / "mirror" / "v9.9.9"
        self.mirror.mkdir(parents=True)
        for f in FILES:
            shutil.copy(HERE / f, self.mirror / f)
        self.write_sums()
        self.prefix = self.d / "prefix"
        self.fakebin = self.d / "fakebin"
        self.fakebin.mkdir()
        fc = self.fakebin / "claude"
        fc.write_text("#!/bin/sh\necho '0.0.0 (fake claude)'\n")
        fc.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def write_sums(self):
        lines = [f"{hashlib.sha256((self.mirror / f).read_bytes()).hexdigest()}  {f}\n" for f in FILES]
        (self.mirror / "SHA256SUMS").write_text("".join(lines))

    def install(self, shell="sh", path=None, extra=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GCLAUDE_")}
        env.update({"GCLAUDE_VERSION": "v9.9.9", "GCLAUDE_PREFIX": str(self.prefix),
                    "GCLAUDE_RAW_URL": self.mirror.as_uri(), "GCLAUDE_SUMS_URL": (self.mirror / "SHA256SUMS").as_uri(),
                    "PATH": path if path is not None else f"{self.prefix / 'bin'}:{self.fakebin}:{os.environ['PATH']}"})
        env.update(extra or {})
        # piped on stdin, the way `curl ... | sh` runs it
        return subprocess.run([shutil.which(shell) or shell], input=(HERE / "install.sh").read_text(), env=env,
                              capture_output=True, text=True, timeout=60)

    def test_installs_and_is_idempotent(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                for _ in range(2):           # second run = the update path, same command
                    r = self.install(shell)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertIn("checksums OK", r.stdout)
                    self.assertIn("installed: gclaude 0.2.3", r.stdout)
                    self.assertIn(f"which gclaude: {self.prefix / 'bin' / 'gclaude'}", r.stdout)
                for f in FILES:
                    self.assertEqual((self.prefix / "bin" / f).read_bytes(), (HERE / f).read_bytes())
                self.assertTrue(os.access(self.prefix / "bin" / "gclaude", os.X_OK))
                self.assertEqual(sorted(p.name for p in (self.prefix / "bin").iterdir() if p.name != "__pycache__"), sorted(FILES))
                v = subprocess.run([str(self.prefix / "bin" / "gclaude"), "--version"], capture_output=True, text=True)
                self.assertEqual(v.stdout.strip(), "gclaude 0.2.3")

    def test_keeps_existing_settings(self):
        (self.prefix / "bin").mkdir(parents=True)
        mine = self.prefix / "bin" / "gclaude.json"
        mine.write_text('{"default": {"route": "subscription"}, "mine": true}')
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("kept as is", r.stdout)
        self.assertEqual(mine.read_text(), '{"default": {"route": "subscription"}, "mine": true}')

    def test_no_settings_written_on_fresh_install(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.prefix / "bin" / "gclaude.json").exists())

    def test_checksum_mismatch_installs_nothing(self):
        (self.mirror / "gaents.py").write_text((HERE / "gaents.py").read_text() + "\n# tampered\n")
        r = self.install()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("checksum mismatch for gaents.py", r.stderr)
        self.assertFalse((self.prefix / "bin" / "gclaude").exists())

    def test_file_missing_from_sums(self):
        (self.mirror / "SHA256SUMS").write_text("0" * 64 + "  gclaude\n")
        r = self.install()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("checksum mismatch for gclaude", r.stderr)
        (self.mirror / "SHA256SUMS").write_text("")
        r = self.install()
        self.assertIn("not listed in SHA256SUMS", r.stderr)
        self.assertFalse((self.prefix / "bin").exists())

    def test_failed_copy_leaves_the_old_version_whole(self):
        self.assertEqual(self.install().returncode, 0)
        old = {f: (self.prefix / "bin" / f).read_bytes() for f in FILES}
        for f in FILES:                                                  # a new release with every file changed
            with open(self.mirror / f, "a") as h:
                h.write("\n")
        self.write_sums()
        cp = self.fakebin / "cp"                                         # the second copy fails, as on a full disk
        cp.write_text(f'#!/bin/sh\ncase "$1" in *gclaude.example.json) exit 1 ;; esac\nexec {shutil.which("cp")} "$@"\n')
        cp.chmod(0o755)
        r = self.install()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("nothing installed", r.stderr)
        self.assertEqual({f: (self.prefix / "bin" / f).read_bytes() for f in FILES}, old)
        self.assertEqual([p.name for p in (self.prefix / "bin").iterdir() if ".new." in p.name], [])

    def test_real_claude_must_be_a_file(self):
        r = self.install(extra={"GCLAUDE_REAL_CLAUDE": str(self.fakebin)})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not an executable file", r.stderr)

    def test_missing_claude(self):
        nobin = self.d / "nobin"
        nobin.mkdir()
        for tool in ("curl", "python3"):
            os.symlink(shutil.which(tool), nobin / tool)
        r = self.install(path=str(nobin))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("claude (Claude Code CLI) not found", r.stderr)

    def test_missing_python3(self):
        nobin = self.d / "nobin"
        nobin.mkdir()
        os.symlink(shutil.which("curl"), nobin / "curl")
        os.symlink(self.fakebin / "claude", nobin / "claude")
        r = self.install(path=str(nobin))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("python3 not found", r.stderr)

    def test_bad_version_string(self):
        r = self.install(extra={"GCLAUDE_VERSION": "v1;rm -rf x"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bad version", r.stderr)

    def test_not_on_path_is_reported(self):
        r = self.install(path=f"{self.fakebin}:{os.environ['PATH']}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("which gclaude: not on PATH", r.stdout)

    def test_repo_is_one_variable_at_the_top(self):
        text = (HERE / "install.sh").read_text()
        lines = [ln for ln in text.splitlines() if "heliangel-ltd/gclaude" in ln]
        self.assertEqual(lines, ['GCLAUDE_DEFAULT_REPO="heliangel-ltd/gclaude"'])
        self.assertLess(text.index("GCLAUDE_DEFAULT_REPO="), text.index("set -eu"))

    def test_default_urls_come_from_the_repo_variable(self):
        # a fake curl that fails every download: the error names the URL that install.sh built
        curl = self.fakebin / "curl"
        curl.write_text("#!/bin/sh\nexit 22\n")
        curl.chmod(0o755)
        path = f"{self.fakebin}:{os.environ['PATH']}"
        unset = {"GCLAUDE_RAW_URL": "", "GCLAUDE_SUMS_URL": ""}
        for extra, repo in (({}, "heliangel-ltd/gclaude"), ({"GCLAUDE_REPO": "someone/fork"}, "someone/fork")):
            with self.subTest(repo=repo):
                env = {k: v for k, v in os.environ.items() if not k.startswith("GCLAUDE_")}
                env.update({"GCLAUDE_VERSION": "v9.9.9", "GCLAUDE_PREFIX": str(self.prefix), "PATH": path, **extra})
                env = {k: v for k, v in env.items() if k not in unset}
                r = subprocess.run(["sh"], input=(HERE / "install.sh").read_text(), env=env, capture_output=True,
                                   text=True, timeout=60)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(f"https://github.com/{repo}/releases/download/v9.9.9/SHA256SUMS", r.stderr)
                self.assertFalse((self.prefix / "bin").exists())


class VersionFlagTest(unittest.TestCase):
    def test_version_flags(self):
        for flag in ("--version", "--gclaude-version"):
            r = subprocess.run([str(HERE / "gclaude"), flag], capture_output=True, text=True, timeout=30,
                               env={**os.environ, "GCLAUDE_SETTINGS": "/nonexistent/gclaude.json"})
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "gclaude 0.2.3"))

    def test_version_passes_through_when_installed_as_claude(self):
        d = pathlib.Path(tempfile.mkdtemp())
        try:
            for f in ("gclaude", "gaents.py"):
                shutil.copy(HERE / f, d / ("claude" if f == "gclaude" else f))
            real = d / "real-claude"
            real.write_text("#!/bin/sh\necho '9.9.9 (Claude Code)'\n")
            real.chmod(0o755)
            r = subprocess.run([str(d / "claude"), "--version"], capture_output=True, text=True, timeout=30,
                               env={**{k: v for k, v in os.environ.items() if not k.startswith("GCLAUDE_")},
                                    "GCLAUDE_REAL_CLAUDE": str(real), "GCLAUDE_CALL_SITE": "t", "HOME": str(d)})
            self.assertEqual(r.stdout.strip(), "9.9.9 (Claude Code)")
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
