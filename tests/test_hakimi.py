#!/usr/bin/env python3
"""Tests for the built-in antigravity-hakimi region-patch integration.

Covers:
  * bin/agy-hakimi manager: fingerprint fast path, rebuild+validate, failure
    preservation of the previous copy, status JSON;
  * bin/agx routing/healing: region failure -> marker -> shared patched copy ->
    same-account retry succeeds; subsequent runs route directly; mode=off
    disables the auto-heal.

The manager uses Linux stat/flock semantics, so the module is Linux-only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGX_BIN = REPO_ROOT / "bin" / "agx"
AGX_TUI_BIN = REPO_ROOT / "bin" / "agx-tui"
HAKIMI_BIN = REPO_ROOT / "bin" / "agy-hakimi"

LINUX = os.uname().sysname == "Linux"


def write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


# Fake source agy: behaves like the real CLI enough for agx's run/scan path.
# When executed from the patched target path (basename agy-hakimi) it succeeds;
# from the source path it emits the region-ineligible log line and exits 1.
FAKE_SOURCE_AGY = r"""#!/usr/bin/env bash
if [ "${1:-}" = "--version" ]; then
  echo "fake-agy 1.5.25"
  exit 0
fi
logdir="$HOME/.gemini/antigravity-cli/log"
mkdir -p "$logdir"
if [ "$(basename "$0")" = "agy-hakimi" ]; then
  if [ "${1:-}" = "models" ]; then
    printf 'I1206 13:00:00 auth.go:1] authenticated successfully as adoptreg@example.com\n' > "$logdir/cli-20990102_000002.log"
  fi
  echo "PATCHED_OK"
  exit 0
fi
printf 'W1206 13:00:00 server_oauth.go:133] Account ineligible: Your current account is not eligible for Antigravity, because it is not currently available in your location.\n' > "$logdir/cli-20990101_000001.log"
echo "REGION_FAIL"
exit 1
"""

FAKE_PATCHER_PY = r"""#!/usr/bin/env python3
import os
import sys

args = sys.argv[1:]
bin_path = None
for i, a in enumerate(args):
    if a == "--binary" and i + 1 < len(args):
        bin_path = args[i + 1]
    elif a.startswith("--binary="):
        bin_path = a.split("=", 1)[1]
with open(os.environ["PATCHER_COUNT"], "a", encoding="utf-8") as fh:
    fh.write("fake-patcher invoked\n")
with open(bin_path, "a", encoding="utf-8") as fh:
    fh.write("\n# fake-hakimi-patched\n")
"""

FAKE_ANALYZER_PY = r"""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

args = sys.argv[1:]
bin_path = ""
for i, a in enumerate(args):
    if a == "--binary" and i + 1 < len(args):
        bin_path = args[i + 1]
marker = "fake-hakimi-patched" in Path(bin_path).read_text(encoding="utf-8", errors="ignore") if bin_path and Path(bin_path).is_file() else False
print(json.dumps({"ok": True, "found": True, "status": "patched" if marker else "unpatched"}))
"""


@unittest.skipUnless(LINUX, "agy-hakimi manager relies on Linux stat/flock")
class HakimiManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agx-hakimi-test_"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.pool = self.tmp / "pool"
        (self.pool / "bin").mkdir(parents=True)
        self.source = self.home / ".local" / "bin" / "agy"
        write_executable(self.source, FAKE_SOURCE_AGY)
        self.patcher = self.tmp / "fake_patcher.py"
        write_executable(self.patcher, FAKE_PATCHER_PY)
        self.analyzer = self.tmp / "fake_analyzer.py"
        write_executable(self.analyzer, FAKE_ANALYZER_PY)
        self.target = self.pool / "bin" / "agy-hakimi"
        self.count = self.tmp / "patcher.count"
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "AGYX_REAL_HOME": str(self.home),
            "AGYX_ROOT": str(self.pool),
            "AGYX_HAKIMI_BIN": str(self.target),
            "AGYX_HAKIMI_PATCHER": str(self.patcher),
            "AGYX_HAKIMI_ANALYZER": str(self.analyzer),
            "AGYX_HAKIMI_PYTHON": sys.executable,
            "AGYX_HAKIMI_NODE": sys.executable,
            "AGYX_HAKIMI_AUTO_UPDATE_PATCHER": "0",
            "PATCHER_COUNT": str(self.count),
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_manager(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(HAKIMI_BIN), *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_ensure_builds_then_fast_path(self) -> None:
        r = self.run_manager("ensure", "--source", str(self.source))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), str(self.target))
        self.assertTrue(self.target.is_file())
        self.assertIn("fake-hakimi-patched", self.target.read_text(encoding="utf-8"))
        self.assertTrue((self.pool / "bin" / "agy-hakimi.state").is_file())
        self.assertEqual(self.count.read_text(encoding="utf-8").count("fake-patcher invoked"), 1)

        # Second ensure: fingerprint state matches -> no rebuild, patcher untouched.
        r2 = self.run_manager("ensure", "--source", str(self.source))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stdout.strip(), str(self.target))
        self.assertEqual(self.count.read_text(encoding="utf-8").count("fake-patcher invoked"), 1)

    def test_patcher_failure_preserves_existing_copy(self) -> None:
        r = self.run_manager("ensure", "--source", str(self.source))
        self.assertEqual(r.returncode, 0, r.stderr)
        old_content = self.target.read_text(encoding="utf-8")

        bad_patcher = self.tmp / "bad_patcher.py"
        write_executable(bad_patcher, "import sys; print('boom', file=sys.stderr); sys.exit(1)\n")
        self.env["AGYX_HAKIMI_PATCHER"] = str(bad_patcher)
        # Simulate an agy upgrade: source content/fingerprint changes.
        with self.source.open("a", encoding="utf-8") as fh:
            fh.write("\n# upgraded agy 1.5.26\n")

        r = self.run_manager("ensure", "--source", str(self.source))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("补丁应用失败", r.stderr)
        # Old patched copy and its content must survive.
        self.assertEqual(self.target.read_text(encoding="utf-8"), old_content)

    def test_status_json(self) -> None:
        r = self.run_manager("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["state"], "missing")
        self.assertEqual(d["patcher_ok"], "yes")
        self.assertEqual(d["analyzer_ok"], "yes")
        self.assertEqual(d["source_version"], "fake-agy 1.5.25")
        self.assertEqual(d["target_version"], "missing")


@unittest.skipUnless(LINUX, "agy-hakimi manager relies on Linux stat/flock")
class AgxHakimiIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agx-hakimi-it_"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / ".local" / "bin").mkdir(parents=True)
        self.pool = self.tmp / "pool"
        self.pool.mkdir()

        self.source = self.home / ".local" / "bin" / "agy"
        write_executable(self.source, FAKE_SOURCE_AGY)
        self.patcher = self.tmp / "fake_patcher.py"
        write_executable(self.patcher, FAKE_PATCHER_PY)
        self.analyzer = self.tmp / "fake_analyzer.py"
        write_executable(self.analyzer, FAKE_ANALYZER_PY)
        self.count = self.tmp / "patcher.count"

        self.acc = self.pool / "accounts" / "reg1"
        cli_dir = self.acc / "home" / ".gemini" / "antigravity-cli"
        (cli_dir / "log").mkdir(parents=True)
        (cli_dir / "antigravity-oauth-token").write_text("dummy-token\n", encoding="utf-8")
        (self.acc / "status").write_text("ok\n", encoding="utf-8")
        (self.acc / "email").write_text("reg1@example.com\n", encoding="utf-8")

        # Deliberately NO AGYX_AGY: agx must resolve the default source under
        # AGYX_REAL_HOME and route through the built-in hakimi manager.
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "AGYX_REAL_HOME": str(self.home),
            "AGYX_ROOT": str(self.pool),
            "AGYX_PROXY": "keep",
            "AGYX_HAKIMI_FORCE": "1",
            "AGYX_HAKIMI_MODE": "auto",
            "AGYX_HAKIMI_AUTO_UPDATE_PATCHER": "0",
            "AGYX_HAKIMI_PYTHON": sys.executable,
            "AGYX_HAKIMI_NODE": sys.executable,
            "AGYX_HAKIMI_PATCHER": str(self.patcher),
            "AGYX_HAKIMI_ANALYZER": str(self.analyzer),
            "AGYX_HAKIMI_BIN": str(self.pool / "bin" / "agy-hakimi"),
            "PATCHER_COUNT": str(self.count),
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_agx(self, args: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(AGX_BIN), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(REPO_ROOT),
        )

    def test_region_failure_auto_heals_and_retries(self) -> None:
        r = self.run_agx(["-a", "reg1", "-p", "hello"])
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout!r}\nstderr={r.stderr!r}")
        # The retried invocation runs the patched copy and succeeds.
        self.assertIn("PATCHED_OK", r.stdout)
        self.assertIn("哈基米", r.stderr)
        marker = self.acc / "hakimi"
        self.assertTrue(marker.is_file(), "account marker must be written")
        self.assertIn("enabled=1", marker.read_text(encoding="utf-8"))
        # The failed status was backed up and restored to ok after the successful retry.
        self.assertEqual((self.acc / "status").read_text(encoding="utf-8").strip(), "ok")
        self.assertTrue((self.pool / "bin" / "agy-hakimi").is_file())
        self.assertTrue(list(self.acc.glob("status.bak-*-hakimi-heal")))

        # A second invocation routes directly to the patched copy (no new failure).
        r2 = self.run_agx(["-a", "reg1", "-p", "hello"])
        self.assertEqual(r2.returncode, 0, f"stderr={r2.stderr!r}")
        self.assertIn("PATCHED_OK", r2.stdout)

    def test_hakimi_enable_status_disable(self) -> None:
        r = self.run_agx(["hakimi", "enable", "reg1"])
        self.assertEqual(r.returncode, 0, f"stderr={r.stderr!r}")
        self.assertTrue((self.acc / "hakimi").is_file())
        self.assertIn("补丁副本就绪", r.stderr)

        r_status = self.run_agx(["hakimi", "status"])
        self.assertEqual(r_status.returncode, 0, r_status.stderr)
        self.assertIn("reg1", r_status.stderr)  # marker listing via say()
        self.assertIn("fake-agy 1.5.25", r_status.stdout)  # manager status block

        r_json = self.run_agx(["hakimi", "status", "--json"])
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        d = json.loads(r_json.stdout)
        self.assertEqual(d["patcher_ok"], "yes")

        r_off = self.run_agx(["hakimi", "disable", "reg1"])
        self.assertEqual(r_off.returncode, 0, r_off.stderr)
        self.assertFalse((self.acc / "hakimi").exists())
        self.assertTrue(list(self.acc.glob("hakimi.disabled-*")))

    def test_mode_off_skips_heal(self) -> None:
        r = self.run_agx(["-a", "reg1", "-p", "hello"], {"AGYX_HAKIMI_MODE": "off"})
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("PATCHED_OK", r.stdout)
        self.assertFalse((self.acc / "hakimi").exists())
        self.assertTrue((self.acc / "status").read_text(encoding="utf-8").startswith("bad:地区不支持:"))

    def test_region_bad_status_pre_heals_before_launch(self) -> None:
        # Account already marked bad:地区 by a probe/web test before its first
        # agx session: cmd_run must proactively enable the patch and route the
        # very first launch to the patched binary (no failed run needed).
        acc2 = self.pool / "accounts" / "reg2"
        cli_dir = acc2 / "home" / ".gemini" / "antigravity-cli"
        (cli_dir / "log").mkdir(parents=True)
        (cli_dir / "antigravity-oauth-token").write_text("dummy-token\n", encoding="utf-8")
        (acc2 / "status").write_text("bad:地区不支持:2026-12-05T08:01:59+0800\n", encoding="utf-8")
        (acc2 / "email").write_text("reg2@example.com\n", encoding="utf-8")

        r = self.run_agx(["-a", "reg2", "-p", "hello"])
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout!r}\nstderr={r.stderr!r}")
        self.assertIn("PATCHED_OK", r.stdout)
        self.assertTrue((acc2 / "hakimi").is_file())
        self.assertEqual((acc2 / "status").read_text(encoding="utf-8").strip(), "ok")
        self.assertTrue(list(acc2.glob("status.bak-*-hakimi-pre")))

    def test_adopt_region_account_auto_patches(self) -> None:
        # `agx adopt` on a freshly logged-in staging account whose models
        # verification hits the region error: adopt_staging retries with the
        # shared patched binary, then files the account with a hakimi marker.
        staging_home = self.pool / ".staging.adopttest" / "home"
        cli = staging_home / ".gemini" / "antigravity-cli"
        (cli / "log").mkdir(parents=True)
        (cli / "antigravity-oauth-token").write_text("staging-token\n", encoding="utf-8")

        r = self.run_agx(["adopt"])
        self.assertEqual(r.returncode, 0, f"stdout={r.stdout!r}\nstderr={r.stderr!r}")
        dst = self.pool / "accounts" / "adoptreg"
        self.assertTrue(dst.is_dir(), f"account not adopted: {r.stderr}")
        self.assertEqual((dst / "email").read_text(encoding="utf-8").strip(), "adoptreg@example.com")
        self.assertTrue((dst / "hakimi").is_file(), "adopted region account must get hakimi marker")
        self.assertEqual((dst / "status").read_text(encoding="utf-8").strip(), "ok")
        self.assertFalse((self.pool / ".staging.adopttest").exists(), "staging dir should be cleaned up")


@unittest.skipUnless(LINUX, "plan classification runs the same bash/python on all platforms but fixtures assume Linux paths")
class PlanClassificationTests(unittest.TestCase):
    """'Google AI Pro · Trial' must classify as Pro, not unknown/dash."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agx-plan-test_"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.pool = self.tmp / "pool"
        acc = self.pool / "accounts" / "trialpro"
        cli = acc / "home" / ".gemini" / "antigravity-cli"
        (cli / "log").mkdir(parents=True)
        (cli / "antigravity-oauth-token").write_text("dummy\n", encoding="utf-8")
        (acc / "status").write_text("ok\n", encoding="utf-8")
        (acc / "email").write_text("trialpro@example.com\n", encoding="utf-8")
        (acc / "plan").write_text("Google AI Pro · Trial\n", encoding="utf-8")
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "AGYX_REAL_HOME": str(self.home),
            "AGYX_ROOT": str(self.pool),
            "AGYX_REFRESH_MIN": "0",
            "AGYX_PROXY": "keep",
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bash_ls_and_pick_classify_pro_trial(self) -> None:
        r_ls = subprocess.run(["bash", str(AGX_BIN), "ls"], env=self.env,
                              capture_output=True, text=True, timeout=30, cwd=str(REPO_ROOT))
        self.assertEqual(r_ls.returncode, 0, r_ls.stderr)
        self.assertIn("trialpro", r_ls.stdout)
        self.assertIn("Pro", r_ls.stdout)
        self.assertNotIn("Google A", r_ls.stdout)  # old 8-char fallback for unclassified plan

        r_pick = subprocess.run(["bash", str(AGX_BIN), "pick", "--allow-plans", "pro"],
                                env=self.env, capture_output=True, text=True, timeout=30, cwd=str(REPO_ROOT))
        self.assertEqual(r_pick.returncode, 0, f"pick should allow Pro Trial: {r_pick.stderr}")
        self.assertIn("trialpro", r_pick.stdout)

    def test_tui_snapshot_shows_pro(self) -> None:
        r = subprocess.run([sys.executable, str(AGX_TUI_BIN), "--snapshot"], env=self.env,
                           capture_output=True, text=True, timeout=30, cwd=str(REPO_ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = [ln for ln in r.stdout.splitlines() if re.match(r"^\s*\d+\s+trialpro\b", ln)]
        self.assertTrue(rows, f"trialpro table row not found in TUI snapshot:\n{r.stdout}")
        # 套餐列必须是 Pro（修复前 "Google AI Pro · Trial" 被当成冲突桶显示 "-"）
        self.assertRegex(rows[0], r"trialpro\s+Pro\s+ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
