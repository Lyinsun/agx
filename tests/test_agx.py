#!/usr/bin/env python3
"""Isolated automated test suite for the standalone agx toolset."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import socket
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGX_BIN = REPO_ROOT / "bin" / "agx"
AGX_TUI_BIN = REPO_ROOT / "bin" / "agx-tui"
AGX_WEB_BIN = REPO_ROOT / "bin" / "agx-web"
KABOO_SYNC_BIN = REPO_ROOT / "bin" / "agx-kaboo-sync"
APPEAL_WATCH_BIN = REPO_ROOT / "bin" / "agx-appeal-watch"
STATUSLINE_SH = REPO_ROOT / "config" / "statusline.sh"
REHYDRATE_HOOK = REPO_ROOT / "config" / "hooks" / "rehydrate_after_compact.py"
SILENT_NUDGE_HOOK = REPO_ROOT / "config" / "hooks" / "silent_turn_nudge.py"
INSTALL_SH = REPO_ROOT / "install.sh"


def write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def make_account(
    pool_root: Path,
    name: str,
    *,
    status: str = "ok",
    plan: str = "",
    email: str = "",
    usage_rows: list[tuple[str, str, str, str]] | None = None,
    last_used: int | None = None,
    models_txt: str | None = None,
    token_text: str | None = None,
) -> Path:
    acc = pool_root / "accounts" / name
    tok_dir = acc / "home" / ".gemini" / "antigravity-cli"
    (tok_dir / "log").mkdir(parents=True, exist_ok=True)
    (tok_dir / "conversations").mkdir(parents=True, exist_ok=True)
    (tok_dir / "antigravity-oauth-token").write_text(
        token_text if token_text is not None else "dummy-token\n", encoding="utf-8"
    )
    (acc / "status").write_text(status + "\n", encoding="utf-8")
    (acc / "email").write_text((email or f"{name}@example.com") + "\n", encoding="utf-8")
    if plan:
        (acc / "plan").write_text(plan + "\n", encoding="utf-8")
    if usage_rows is not None:
        lines = ["\t".join(r) for r in usage_rows]
        (acc / "usage.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if last_used is not None:
        (acc / "last_used").write_text(f"{last_used}\n", encoding="utf-8")
    if models_txt is not None:
        (acc / "models.txt").write_text(models_txt, encoding="utf-8")
    return acc


class AgxCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agx_test_"))
        self.real_home = self.tmp / "home"
        self.real_home.mkdir()
        self.pool = self.tmp / "pool"
        self.pool.mkdir()
        self.fake_agy = self.tmp / "fake_agy"
        write_executable(
            self.fake_agy,
            """#!/usr/bin/env bash
set -e
if [ "${1:-}" = "models" ]; then
    if [ -n "${FAKE_MODELS_FILE:-}" ] && [ -f "$FAKE_MODELS_FILE" ]; then
        cat "$FAKE_MODELS_FILE"
    else
        printf 'gemini-4-neon-high\\ngemini-4-neon-medium\\nclaude-sonnet-5-5-high\\n'
    fi
    exit 0
fi
if [ -n "${FAKE_LOG_LINE:-}" ]; then
    logdir="$HOME/.gemini/antigravity-cli/log"
    mkdir -p "$logdir"
    printf '%s\\n' "$FAKE_LOG_LINE" > "$logdir/cli-20990101_000001.log"
fi
echo "FAKE_AGY_ARGS: $*"
""",
        )

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.real_home),
            "AGYX_REAL_HOME": str(self.real_home),
            "AGYX_ROOT": str(self.pool),
            "AGYX_AGY": str(self.fake_agy),
            "AGYX_REFRESH_MIN": "0",
            "AGYX_PROXY": "keep",
        }
        if extra:
            env.update(extra)
        return env

    def run_agx(self, args: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(AGX_BIN), *args],
            env=self.base_env(extra_env),
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_weighted_rotation_and_lru(self) -> None:
        future = "2099-01-01T00:00:00Z"
        make_account(
            self.pool,
            "pro1",
            plan="Google AI Pro",
            usage_rows=[
                ("Gemini Models", "Five Hour", "100%", future),
                ("Gemini Models", "Weekly", "100%", future),
            ],
            last_used=100,
        )
        make_account(
            self.pool,
            "ultra_low",
            plan="Google AI Ultra",
            usage_rows=[
                ("Gemini Models", "Five Hour", "80%", future),
                ("Gemini Models", "Weekly", "80%", future),
            ],
            last_used=50,
        )
        make_account(
            self.pool,
            "ultra_high",
            plan="Google AI Ultra",
            usage_rows=[
                ("Gemini Models", "Five Hour", "98%", future),
                ("Gemini Models", "Weekly", "100%", future),
            ],
            last_used=200,
        )
        (self.pool / "order").write_text("pro1\nultra_low\nultra_high\n", encoding="utf-8")

        # Default spread: ultra_high (20.0 * 0.98 = 19.6) beats ultra_low (16.0) and pro1 (1.00)
        r = self.run_agx(["pick", "gemini-4-neon-high"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "ultra_high")

        # --explain prints table header and winner with 20.0 Ultra weight
        r_exp = self.run_agx(["pick", "--explain", "gemini-4-neon-high"])
        self.assertEqual(r_exp.returncode, 0, r_exp.stderr)
        self.assertIn("ACCOUNT", r_exp.stderr)
        self.assertIn("20.0", r_exp.stderr)
        self.assertEqual(r_exp.stdout.strip(), "ultra_high")

        # Tie-breaking via LRU when within relative 5% AVAIL bucket (98% vs 97% Ultra)
        make_account(
            self.pool,
            "ultra_tie",
            plan="Google AI Ultra",
            usage_rows=[
                ("Gemini Models", "Five Hour", "97%", future),
                ("Gemini Models", "Weekly", "100%", future),
            ],
            last_used=10,
        )
        r_lru = self.run_agx(["pick", "gemini-4-neon-high"])
        self.assertEqual(r_lru.stdout.strip(), "ultra_tie")

        # Ultra at 10% remaining (20.0 * 0.10 = 2.0) still beats idle Pro at 100% (1.0),
        # while Ultra at 4% remaining (0.8) yields to idle Pro (1.0)
        make_account(
            self.pool,
            "starter_acct",
            plan="Antigravity Starter Quota",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        r_low_u = self.run_agx(
            ["pick", "gemini-4-neon-high"],
            {"AGYX_EXCLUDE_ACCOUNTS": "ultra_high,ultra_tie,ultra_low"},
        )
        self.assertEqual(r_low_u.stdout.strip(), "pro1")

        # --prefer-plan pro overrides Ultra
        r_pro = self.run_agx(["pick", "--prefer-plan", "pro", "gemini-4-neon-high"])
        self.assertEqual(r_pro.stdout.strip(), "pro1")

        # AGYX_PICK_STRATEGY=order falls back to order file
        r_ord = self.run_agx(["pick", "gemini-4-neon-high"], {"AGYX_PICK_STRATEGY": "order"})
        self.assertEqual(r_ord.stdout.strip(), "pro1")

    def test_models_sync_and_model_filter(self) -> None:
        future = "2099-01-01T00:00:00Z"
        make_account(
            self.pool,
            "acct_ok",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "acct_bad",
            status="bad:TOS_VIOLATION:2026-11-26T00:00:00+0800",
            plan="Google AI Ultra",
        )
        r = self.run_agx(["models-sync", "all"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.pool / "accounts" / "acct_ok" / "models.txt").is_file())
        self.assertFalse((self.pool / "accounts" / "acct_bad" / "models.txt").exists())

        # Create a Pro account with opus and confirm ultra without opus is skipped
        make_account(
            self.pool,
            "acct_pro_opus",
            plan="Google AI Pro",
            usage_rows=[("Claude and GPT models", "Five Hour", "100%", future)],
            models_txt="gemini-4-neon-high\nclaude-opus-5-5-high\n",
        )
        (self.pool / "accounts" / "acct_ok" / "usage.tsv").write_text(
            f"Claude and GPT models\tFive Hour\t100%\t{future}\n", encoding="utf-8"
        )
        r_pick = self.run_agx(["pick", "claude-opus-5-5-high"])
        self.assertEqual(r_pick.returncode, 0, r_pick.stderr)
        self.assertEqual(r_pick.stdout.strip(), "acct_pro_opus")

    def test_scan_logs_new_only_and_per_group_cooldown(self) -> None:
        future = "2099-01-01T00:00:00Z"
        acc = make_account(
            self.pool,
            "acct1",
            plan="Google AI Pro",
            usage_rows=[
                ("Gemini Models", "Five Hour", "100%", future),
                ("Claude and GPT models", "Five Hour", "100%", future),
            ],
        )
        log_dir = acc / "home" / ".gemini" / "antigravity-cli" / "log"
        # Old concurrent log containing background ACL 429 and RESOURCE_EXHAUSTED must be ignored
        (log_dir / "cli-20260101_000001.log").write_text(
            "I0101 00:00:01 v1internal:writeTrajectoryAcls RESOURCE_EXHAUSTED (code 429)\n",
            encoding="utf-8",
        )
        r_clean = self.run_agx(["-a", "acct1", "-p", "hi"])
        self.assertEqual(r_clean.returncode, 0, r_clean.stderr)
        self.assertEqual((acc / "status").read_text(encoding="utf-8").strip(), "ok")
        self.assertFalse((acc / "last_429.claude").exists())

        # New E-level Third-party quota reached sets exhausted:claude + last_429.claude, Gemini still pickable
        r_429 = self.run_agx(
            ["-a", "acct1", "--model", "claude-opus-5-5-high", "-p", "hi"],
            {"FAKE_LOG_LINE": "E1126 10:00:00 session.go:100 Third-party quota reached. Please switch to Gemini models"},
        )
        self.assertEqual(r_429.returncode, 0, r_429.stderr)
        st = (acc / "status").read_text(encoding="utf-8").strip()
        self.assertTrue(st.startswith("exhausted:claude:"), st)
        self.assertTrue((acc / "last_429.claude").is_file())
        self.assertFalse((acc / "last_429.gemini").exists())

        # Gemini pick still selects acct1; Claude pick rejects acct1
        self.assertEqual(self.run_agx(["pick", "gemini-4-neon-high"]).stdout.strip(), "acct1")
        self.assertNotEqual(self.run_agx(["pick", "claude-opus-5-5-high"]).returncode, 0)

        # Text-only ToS violation triggers bad: and PAUSED
        (log_dir / "cli-20990101_000001.log").unlink()
        (acc / "status").write_text("ok\n", encoding="utf-8")
        self.run_agx(
            ["-a", "acct1", "-p", "hi"],
            {"FAKE_LOG_LINE": "E1126 10:01:00 Account disabled due to violation of Terms of Service"},
        )
        self.assertTrue((self.pool / "PAUSED").is_file())
        self.assertTrue((acc / "status").read_text(encoding="utf-8").startswith("bad:"))

    def test_handoff_wal_backup_and_validation(self) -> None:
        future = "2099-01-01T00:00:00Z"
        src = make_account(
            self.pool,
            "src_acct",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "1%", future)],
        )
        dst = make_account(
            self.pool,
            "dst_acct",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        cid = "11111111-2222-3333-4444-555555555555"
        src_root = src / "home" / ".gemini" / "antigravity-cli"
        db_path = src_root / "conversations" / f"{cid}.db"

        # Keep an active WAL writer open to verify SQLite backup() captures WAL rows safely
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT);")
        conn.execute("INSERT INTO kv VALUES ('secret', '73941');")
        conn.commit()
        try:
            (src_root / "brain" / cid).mkdir(parents=True)
            (src_root / "brain" / cid / "note.md").write_text("handoff ok\n", encoding="utf-8")
            (src_root / "annotations").mkdir(parents=True)
            (src_root / "annotations" / f"{cid}.pbtxt").write_text("tag: 1\n", encoding="utf-8")
            (src_root / "settings.json").write_text(
                json.dumps({"trustedWorkspaces": [os.getcwd()]}), encoding="utf-8"
            )

            # Passthrough -p "hello world" must NOT be swallowed as dst account
            r = self.run_agx(["handoff", cid, "--no-run", "-p", "hello world"])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("agx -a dst_acct --conversation", r.stdout)
            self.assertIn("hello\\ world", r.stdout)

            dst_root = dst / "home" / ".gemini" / "antigravity-cli"
            dst_db = dst_root / "conversations" / f"{cid}.db"
            self.assertTrue(dst_db.is_file())
            dconn = sqlite3.connect(str(dst_db))
            try:
                val = dconn.execute("SELECT v FROM kv WHERE k='secret'").fetchone()[0]
            finally:
                dconn.close()
            self.assertEqual(val, "73941")
            self.assertEqual((dst_root / "brain" / cid / "note.md").read_text(encoding="utf-8"), "handoff ok\n")
            self.assertEqual((dst_root / "annotations" / f"{cid}.pbtxt").read_text(encoding="utf-8"), "tag: 1\n")
            dst_cfg = json.loads((dst_root / "settings.json").read_text(encoding="utf-8"))
            self.assertIn(os.getcwd(), dst_cfg.get("trustedWorkspaces", []))
        finally:
            conn.close()

        # Path traversal & invalid account names must be rejected
        for bad_args in (
            ["handoff", "../escape", "dst_acct", "--no-run"],
            ["handoff", cid, "dst_acct/", "--no-run"],
            ["handoff", cid, "--from", "../src_acct", "--no-run"],
        ):
            rb = self.run_agx(bad_args)
            self.assertNotEqual(rb.returncode, 0, f"should reject {bad_args}")

    def test_config_env_loading(self) -> None:
        make_account(self.pool, "acct1")
        cfg_dir = self.real_home / ".config" / "agx"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.env").write_text(
            'AGYX_PROXY="http://127.0.0.1:9999"\nAGYX_NO_PROXY="localhost,127.0.0.1"\n',
            encoding="utf-8",
        )
        # Without explicit AGYX_PROXY, config.env takes effect
        env_no_proxy = self.base_env()
        env_no_proxy.pop("AGYX_PROXY", None)
        r1 = subprocess.run(
            ["bash", str(AGX_BIN), "env", "acct1"],
            env=env_no_proxy,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("http_proxy=http://127.0.0.1:9999", r1.stdout)
        self.assertIn("no_proxy=localhost,127.0.0.1", r1.stdout)

        # Explicit env var overrides config.env
        r2 = self.run_agx(["env", "acct1"], {"AGYX_PROXY": "keep"})
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertNotIn("http_proxy=", r2.stdout)

    def test_invalid_grant_validation_required_and_verify(self) -> None:
        future = "2099-01-01T00:00:00Z"
        acc_ig = make_account(self.pool, "acct_ig", plan="Google AI Pro")
        r_ig = self.run_agx(
            ["-a", "acct_ig", "-p", "hi"],
            {"FAKE_LOG_LINE": 'W1129 01:00:00 browser.go:258] token refresh failed: oauth2: "invalid_grant" "Bad Request"'},
        )
        self.assertNotEqual(r_ig.returncode, 0)
        self.assertTrue((acc_ig / "status").read_text(encoding="utf-8").startswith("bad:token失效:"))
        self.assertFalse((self.pool / "PAUSED").exists())

        acc_vr = make_account(self.pool, "acct_vr", plan="Google AI Ultra")
        r_vr = self.run_agx(
            ["-a", "acct_vr", "-p", "hi"],
            {
                "FAKE_LOG_LINE": (
                    '{"reason": "VALIDATION_REQUIRED", "validation_url": '
                    '"https://accounts.google.com/v3/signin/continue?plt=TESTTOKEN123&authuser"}'
                )
            },
        )
        self.assertNotEqual(r_vr.returncode, 0)
        self.assertTrue((acc_vr / "status").read_text(encoding="utf-8").startswith("bad:需账号验证:"))
        self.assertFalse((self.pool / "PAUSED").exists())

        # agx verify extracts the cached validation_url without hitting network
        r_ver = self.run_agx(["verify", "acct_vr"])
        self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
        self.assertIn("https://accounts.google.com/v3/signin/continue?plt=TESTTOKEN123&authuser", r_ver.stdout)

        # Once verified and /usage returns TSV rows, agx usage auto-recovers status to ok
        usage_fake = self.tmp / "fake_agy_usage"
        write_executable(
            usage_fake,
            f"""#!/usr/bin/env bash
printf 'Gemini Models\\tWeekly Limit Remaining\\t100%%\\t{future}\\n'
printf 'Gemini Models\\tFive Hour Limit Remaining\\t100%%\\t{future}\\n'
""",
        )
        r_u = self.run_agx(["usage", "acct_vr"], {"AGYX_AGY": str(usage_fake)})
        self.assertEqual(r_u.returncode, 0, r_u.stderr)
        self.assertEqual((acc_vr / "status").read_text(encoding="utf-8").strip(), "ok")

    def test_agx_tui_snapshot_and_pty_pick(self) -> None:
        import fcntl
        import pty
        import select
        import struct
        import termios

        future = "2099-01-01T00:00:00Z"
        make_account(
            self.pool,
            "alpha_ultra",
            plan="Google AI Ultra",
            usage_rows=[
                ("Gemini Models", "Five Hour", "90%", future),
                ("Gemini Models", "Weekly", "80%", future),
            ],
        )
        make_account(
            self.pool,
            "beta_bad",
            status="bad:需账号验证:2026-11-29T00:00:00+0800",
        )
        env = self.base_env({"TERM": "xterm-256color"})
        r_snap = subprocess.run(
            ["python3", str(AGX_TUI_BIN), "--snapshot"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r_snap.returncode, 0, r_snap.stderr)
        self.assertIn("alpha_ultra", r_snap.stdout)
        self.assertIn("beta_bad", r_snap.stdout)
        self.assertIn("bad:需验证", r_snap.stdout)

        # PTY pick test: switch to all (5), search beta_bad, confirm Enter -> clean stdout
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 20, 72, 0, 0))
        r_pipe, w_pipe = os.pipe()
        p = subprocess.Popen(
            ["python3", str(AGX_TUI_BIN), "--pick"],
            stdin=slave,
            stdout=w_pipe,
            stderr=slave,
            env=env,
            close_fds=True,
            start_new_session=True,
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
        )
        os.close(slave)
        os.close(w_pipe)

        def drain(dur: float = 0.25) -> None:
            end = time.time() + dur
            while time.time() < end:
                rd, _, _ = select.select([master], [], [], 0.05)
                if rd:
                    try:
                        if not os.read(master, 8192):
                            break
                    except OSError:
                        break

        drain(0.4)
        for k in (b"5", b"/", b"beta_bad", b"\n", b"\n"):
            os.write(master, k)
            drain(0.18)
        p.wait(timeout=10)
        os.close(master)
        picked = os.read(r_pipe, 4096).decode("utf-8", errors="ignore")
        os.close(r_pipe)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(picked.strip(), "beta_bad")

    def test_auto_onboarding_theme_and_trust_cwd(self) -> None:
        acc = make_account(self.pool, "acct_init", plan="Google AI Pro")
        work_dir = self.tmp / "my_project"
        work_dir.mkdir()
        r = subprocess.run(
            ["bash", str(AGX_BIN), "-a", "acct_init", "-p", "hi"],
            cwd=str(work_dir),
            env=self.base_env(),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        ob_path = acc / "home" / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json"
        sf_path = acc / "home" / ".gemini" / "antigravity-cli" / "settings.json"
        self.assertTrue(ob_path.is_file())
        ob = json.loads(ob_path.read_text(encoding="utf-8"))
        self.assertTrue(ob.get("onboardingComplete"))
        self.assertTrue(ob.get("consumerOnboardingComplete"))
        cfg = json.loads(sf_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg.get("colorScheme"), "terminal")
        self.assertIn(str(work_dir.resolve()), cfg.get("trustedWorkspaces", []))

        # Respect existing user-chosen colorScheme and opt-out flags
        cfg["colorScheme"] = "tokyo night"
        sf_path.write_text(json.dumps(cfg) + "\n", encoding="utf-8")
        other_dir = self.tmp / "untrusted_dir"
        other_dir.mkdir()
        r2 = subprocess.run(
            ["bash", str(AGX_BIN), "-a", "acct_init", "-p", "hi"],
            cwd=str(other_dir),
            env=self.base_env({"AGYX_AUTO_TRUST": "0"}),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        cfg2 = json.loads(sf_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg2.get("colorScheme"), "tokyo night")
        self.assertNotIn(str(other_dir.resolve()), cfg2.get("trustedWorkspaces", []))


    def test_botmux_compat_version_quiet_share_state_and_resume(self) -> None:
        future = "2099-01-01T00:00:00Z"
        make_account(
            self.pool,
            "acct_a",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "acct_b",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )

        # 1. --version fast-path: zero stderr, does not touch last_used
        r_ver = self.run_agx(["--version"])
        self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
        self.assertEqual(r_ver.stderr.strip(), "")
        self.assertFalse((self.pool / "accounts" / "acct_a" / "last_used").exists())
        self.assertFalse((self.pool / "accounts" / "acct_b" / "last_used").exists())

        # 2. AGYX_QUIET=1 + dedup --dangerously-skip-permissions + shared state dir symlinks
        r_run = self.run_agx(
            ["-a", "acct_a", "--dangerously-skip-permissions", "-p", "hi"],
            extra_env={"AGYX_QUIET": "1", "AGYX_SHARE_STATE": "1"},
        )
        self.assertEqual(r_run.returncode, 0, r_run.stderr)
        self.assertNotIn("使用账号", r_run.stderr)
        # Ensure --dangerously-skip-permissions not duplicated
        self.assertEqual(r_run.stdout.count("--dangerously-skip-permissions"), 1, r_run.stdout)

        acct_cli = self.pool / "accounts" / "acct_a" / "home" / ".gemini" / "antigravity-cli"
        real_cli = self.real_home / ".gemini" / "antigravity-cli"
        for sub in ("conversations", "presence", "brain", "annotations"):
            self.assertTrue((acct_cli / sub).is_symlink(), f"{sub} should be symlink")
            self.assertEqual(Path(os.readlink(acct_cli / sub)), real_cli / sub)
        self.assertFalse((acct_cli / "antigravity-oauth-token").is_symlink())

        # 3. Isolated mode --conversation auto-routes to owner account
        cid = "conv-route-001"
        conv_dir = self.pool / "accounts" / "acct_b" / "home" / ".gemini" / "antigravity-cli" / "conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        (conv_dir / f"{cid}.db").write_bytes(b"sqlite-dummy")
        # Make acct_a look fresher so naive LRU would pick acct_a, but --conversation must route to acct_b
        (self.pool / "accounts" / "acct_b" / "last_used").write_text("9999999999\n", encoding="utf-8")
        r_res = self.run_agx(["--conversation", cid, "-p", "continue"])
        self.assertEqual(r_res.returncode, 0, r_res.stderr)
        self.assertIn("使用账号 acct_b", r_res.stderr)

    def test_3501_subscription_required_acct_bad_no_pool_pause(self) -> None:
        cases = [
            (
                "acct_3501",
                "403 PERMISSION_DENIED: You do not have a valid license of this product (#3501)",
                "bad:无有效许可:",
            ),
            (
                "acct_sub",
                '{"error": {"status": "PERMISSION_DENIED", "reason": "SUBSCRIPTION_REQUIRED"}}',
                "bad:无有效许可:",
            ),
            (
                "acct_loc",
                "E1203 14:59:01 Account ineligible: UNSUPPORTED_LOCATION",
                "bad:地区不支持:",
            ),
        ]
        for name, log_line, expected_prefix in cases:
            acc = make_account(self.pool, name, plan="Google AI Pro")
            r = self.run_agx(["-a", name, "-p", "hi"], {"FAKE_LOG_LINE": log_line})
            self.assertNotEqual(r.returncode, 0, f"{name} should return non-zero on acct_bad")
            st = (acc / "status").read_text(encoding="utf-8").strip()
            self.assertTrue(st.startswith(expected_prefix), f"{name} got status {st}")
            self.assertFalse((self.pool / "PAUSED").exists(), f"{name} must not create PAUSED")

        # TOS_VIOLATION must still trigger pool-wide PAUSED
        acc_tos = make_account(self.pool, "acct_tos", plan="Google AI Ultra")
        r_tos = self.run_agx(
            ["-a", "acct_tos", "-p", "hi"],
            {"FAKE_LOG_LINE": "E1203 15:00:00 Account suspended: TOS_VIOLATION"},
        )
        self.assertNotEqual(r_tos.returncode, 0)
        self.assertTrue((acc_tos / "status").read_text(encoding="utf-8").startswith("bad:"))
        self.assertTrue((self.pool / "PAUSED").is_file(), "TOS_VIOLATION must trigger PAUSED")

    def test_auto_switch_on_acct_bad_and_explicit_account_no_switch(self) -> None:
        future = "2099-01-01T00:00:00Z"
        # Smart fake agy: looks at $HOME to decide whether this account fails or succeeds
        smart_agy = self.tmp / "smart_agy"
        inv_log = self.tmp / "invocations.log"
        write_executable(
            smart_agy,
            f"""#!/usr/bin/env bash
set -e
acct=$(basename "$(dirname "$HOME")")
printf '%s\\t%s\\n' "$acct" "$*" >> {str(inv_log)!r}
logdir="$HOME/.gemini/antigravity-cli/log"
mkdir -p "$logdir"
logfile="$logdir/cli-20990101_$$.log"
if [ "${{1:-}}" = "-p" ] && [ "${{2:-}}" = "/usage" ]; then
    if [ "$acct" = "u_preflight_3501" ]; then
        printf 'E1203 14:59:01 403 You do not have a valid license of this product (#3501)\\n' > "$logfile"
        exit 1
    fi
    printf 'Gemini Models\\tFive Hour\\t100%%\\t{future}\\n'
    exit 0
fi
case "$acct" in
    u1_3501)
        printf 'E1203 14:59:01 403 PERMISSION_DENIED: valid license of this product (#3501) SUBSCRIPTION_REQUIRED\\n' > "$logfile"
        exit 1
        ;;
    u2_loc)
        printf 'E1203 14:59:02 UNSUPPORTED_LOCATION\\n' > "$logfile"
        exit 1
        ;;
    u3_ig)
        printf 'W1203 14:59:03 oauth2: "invalid_grant"\\n' > "$logfile"
        exit 1
        ;;
    u4_elig)
        printf 'E1203 14:59:04 Eligibility check failed\\n' > "$logfile"
        exit 1
        ;;
    u_ok)
        echo "OK_FROM:$acct"
        exit 0
        ;;
esac
""",
        )

        # 1. -a auto isolates u1_3501 and u2_loc in sequence and switches to u_ok
        make_account(self.pool, "u1_3501", plan="Google AI Ultra", usage_rows=[("Gemini Models", "Five Hour", "100%", future)], last_used=10)
        make_account(self.pool, "u2_loc", plan="Google AI Ultra", usage_rows=[("Gemini Models", "Five Hour", "99%", future)], last_used=20)
        make_account(self.pool, "u_ok", plan="Google AI Pro", usage_rows=[("Gemini Models", "Five Hour", "100%", future)], last_used=30)

        r = self.run_agx(["-a", "auto", "-p", "hello"], {"AGYX_AGY": str(smart_agy)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("OK_FROM:u_ok", r.stdout)
        self.assertTrue((self.pool / "accounts" / "u1_3501" / "status").read_text(encoding="utf-8").startswith("bad:无有效许可:"))
        self.assertTrue((self.pool / "accounts" / "u2_loc" / "status").read_text(encoding="utf-8").startswith("bad:地区不支持:"))
        self.assertEqual((self.pool / "accounts" / "u_ok" / "status").read_text(encoding="utf-8").strip(), "ok")
        self.assertFalse((self.pool / "PAUSED").exists())
        self.assertIn("自动切换到", r.stderr)

        # 2. Explicit -a <fixed> must NOT silently switch to u_ok
        (self.pool / "accounts" / "u1_3501" / "status").write_text("ok\n", encoding="utf-8")
        inv_log.write_text("", encoding="utf-8")
        r_exp = self.run_agx(["-a", "u1_3501", "-p", "hello"], {"AGYX_AGY": str(smart_agy)})
        self.assertNotEqual(r_exp.returncode, 0)
        self.assertNotIn("OK_FROM:u_ok", r_exp.stdout)
        self.assertTrue((self.pool / "accounts" / "u1_3501" / "status").read_text(encoding="utf-8").startswith("bad:无有效许可:"))
        self.assertFalse((self.pool / "PAUSED").exists())
        self.assertIn("未自动切号", r_exp.stderr)
        self.assertNotIn("u_ok\t", inv_log.read_text(encoding="utf-8"))

        # 3. Interactive mode past startup window (AGYX_STARTUP_RETRY_SEC=0) must NOT silently rerun
        (self.pool / "accounts" / "u1_3501" / "status").write_text("ok\n", encoding="utf-8")
        inv_log.write_text("", encoding="utf-8")
        r_int = self.run_agx(
            ["-a", "auto"],
            {"AGYX_AGY": str(smart_agy), "AGYX_STARTUP_RETRY_SEC": "0"},
        )
        self.assertNotEqual(r_int.returncode, 0)
        self.assertNotIn("OK_FROM:u_ok", r_int.stdout)
        self.assertNotIn("u_ok\t", inv_log.read_text(encoding="utf-8"))

        # 4. Retry cap stops gracefully without infinite loop
        make_account(self.pool, "u3_ig", plan="Google AI Ultra", usage_rows=[("Gemini Models", "Five Hour", "98%", future)], last_used=15)
        make_account(self.pool, "u4_elig", plan="Google AI Ultra", usage_rows=[("Gemini Models", "Five Hour", "97%", future)], last_used=16)
        (self.pool / "accounts" / "u1_3501" / "status").write_text("ok\n", encoding="utf-8")
        (self.pool / "accounts" / "u2_loc" / "status").write_text("ok\n", encoding="utf-8")
        inv_log.write_text("", encoding="utf-8")
        r_cap = self.run_agx(
            ["-p", "hello"],
            {"AGYX_AGY": str(smart_agy), "AGYX_AUTO_RETRY_MAX": "1"},
        )
        self.assertNotEqual(r_cap.returncode, 0)
        self.assertIn("重试上限", r_cap.stderr)
        self.assertNotIn("OK_FROM:u_ok", r_cap.stdout)
        self.assertFalse((self.pool / "PAUSED").exists())

        # 5. Preflight AGYX_REFRESH_MIN=30 isolates #3501 during cmd_usage and picks u_ok without PAUSED
        for bad_n in ("u1_3501", "u2_loc", "u3_ig", "u4_elig"):
            (self.pool / "accounts" / bad_n / "status").write_text("bad:test:2026-12-03\n", encoding="utf-8")
        make_account(self.pool, "u_preflight_3501", plan="Google AI Ultra")
        r_pre = self.run_agx(
            ["-a", "auto", "-p", "hello"],
            {"AGYX_AGY": str(smart_agy), "AGYX_REFRESH_MIN": "30"},
        )
        self.assertEqual(r_pre.returncode, 0, r_pre.stderr)
        self.assertIn("OK_FROM:u_ok", r_pre.stdout)
        self.assertTrue((self.pool / "accounts" / "u_preflight_3501" / "status").read_text(encoding="utf-8").startswith("bad:无有效许可:"))
        self.assertFalse((self.pool / "PAUSED").exists())

    def test_tail_scan_offset_already_bad_and_resumed_at(self) -> None:
        # 1. Historical long log containing old TOS_VIOLATION and #3501 before initial offset
        acc = make_account(self.pool, "acct_hist", plan="Google AI Ultra")
        log_dir = acc / "home" / ".gemini" / "antigravity-cli" / "log"
        hist_log = log_dir / "cli-20261124_175526.log"
        old_lines = [
            "E1124 10:00:00 Account disabled due to TOS_VIOLATION",
            "E1124 10:00:01 You do not have a valid license of this product (#3501)",
        ] + [f"I1124 10:01:{i:02d} padding history line {i}" for i in range(40)]
        hist_log.write_text("\n".join(old_lines) + "\n", encoding="utf-8")

        append_agy = self.tmp / "append_agy"
        write_executable(
            append_agy,
            """#!/usr/bin/env bash
set -e
logdir="$HOME/.gemini/antigravity-cli/log"
mkdir -p "$logdir"
if [ -n "${APPEND_FILE:-}" ] && [ -n "${APPEND_TEXT:-}" ]; then
    printf '%s\\n' "$APPEND_TEXT" >> "$logdir/$APPEND_FILE"
fi
if [ -n "${TRUNCATE_FILE:-}" ] && [ -n "${TRUNCATE_TEXT:-}" ]; then
    printf '%s\\n' "$TRUNCATE_TEXT" > "$logdir/$TRUNCATE_FILE"
fi
echo "APPEND_DONE"
""",
        )

        # Appending harmless line after initial offset must ignore old TOS_VIOLATION/#3501
        r_ok = self.run_agx(
            ["-a", "acct_hist", "-p", "hi"],
            {
                "AGYX_AGY": str(append_agy),
                "APPEND_FILE": "cli-20261124_175526.log",
                "APPEND_TEXT": "I1203 15:00:00 session completed ok",
            },
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual((acc / "status").read_text(encoding="utf-8").strip(), "ok")
        self.assertFalse((self.pool / "PAUSED").exists())

        # Appending a NEW #3501 after initial offset catches it as acct_bad (no PAUSED)
        r_new_3501 = self.run_agx(
            ["-a", "acct_hist", "-p", "hi"],
            {
                "AGYX_AGY": str(append_agy),
                "APPEND_FILE": "cli-20261124_175526.log",
                "APPEND_TEXT": "E1203 15:05:00 You do not have a valid license of this product (#3501)",
            },
        )
        self.assertNotEqual(r_new_3501.returncode, 0)
        self.assertTrue((acc / "status").read_text(encoding="utf-8").startswith("bad:无有效许可:"))
        self.assertFalse((self.pool / "PAUSED").exists())

        # 2. Already-bad account exiting with TOS_VIOLATION must NOT trigger PAUSED or clobber status
        old_bad_st = "bad:无有效许可:2026-12-03T14:00:00+0800"
        (acc / "status").write_text(old_bad_st + "\n", encoding="utf-8")
        r_bad_exit = self.run_agx(
            ["-a", "acct_hist", "-p", "hi"],
            {"FAKE_LOG_LINE": "E1203 15:10:00 Account suspended: TOS_VIOLATION"},
        )
        self.assertEqual(r_bad_exit.returncode, 0, r_bad_exit.stderr)
        self.assertFalse((self.pool / "PAUSED").exists())
        self.assertEqual((acc / "status").read_text(encoding="utf-8").strip(), old_bad_st)

        # 3. Truncated/rotated log file (shorter than initial offset) is scanned from offset 0
        acc_rot = make_account(self.pool, "acct_rot", plan="Google AI Pro")
        rot_log = acc_rot / "home" / ".gemini" / "antigravity-cli" / "log" / "cli-rot.log"
        rot_log.write_text("I1203 " + ("x" * 400) + "\n", encoding="utf-8")
        r_rot = self.run_agx(
            ["-a", "acct_rot", "-p", "hi"],
            {
                "AGYX_AGY": str(append_agy),
                "TRUNCATE_FILE": "cli-rot.log",
                "TRUNCATE_TEXT": "E1203 15:15:00 TOS_VIOLATION",
            },
        )
        self.assertNotEqual(r_rot.returncode, 0)
        self.assertTrue((self.pool / "PAUSED").is_file())
        self.assertEqual(self.run_agx(["resume"]).returncode, 0)
        self.assertFalse((self.pool / "PAUSED").exists())

        # 4. Stale process started BEFORE `agx resume` exiting afterward must NOT re-write PAUSED
        acc_hang = make_account(self.pool, "acct_hang", plan="Google AI Pro")
        ready_flag = self.tmp / "hang_ready"
        go_flag = self.tmp / "hang_go"
        hang_agy = self.tmp / "hang_agy"
        write_executable(
            hang_agy,
            f"""#!/usr/bin/env bash
set -e
logdir="$HOME/.gemini/antigravity-cli/log"
mkdir -p "$logdir"
printf 'E1203 14:50:00 TOS_VIOLATION\\n' > "$logdir/cli-hang.log"
touch {str(ready_flag)!r}
for _ in $(seq 1 100); do
    [ -f {str(go_flag)!r} ] && break
    sleep 0.05
done
exit 1
""",
        )
        proc = subprocess.Popen(
            ["bash", str(AGX_BIN), "-a", "acct_hang", "-p", "hi"],
            env=self.base_env({"AGYX_AGY": str(hang_agy)}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            for _ in range(100):
                if ready_flag.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(ready_flag.exists(), "hang_agy did not signal ready")
            # Ensure RESUMED_AT is strictly after hang process start_ts
            time.sleep(0.05)
            (self.pool / "PAUSED").write_text("2026-12-03T14:55:00 manual pause\n", encoding="utf-8")
            r_res = self.run_agx(["resume"])
            self.assertEqual(r_res.returncode, 0, r_res.stderr)
            self.assertTrue((self.pool / "RESUMED_AT").is_file())
            go_flag.write_text("go\n", encoding="utf-8")
            out, err = proc.communicate(timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse((self.pool / "PAUSED").exists(), f"stale pre-resume exit re-created PAUSED: {err}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        # Fresh run AFTER agx resume encountering TOS_VIOLATION must still trigger PAUSED
        acc_fresh = make_account(self.pool, "acct_fresh", plan="Google AI Pro")
        r_fresh = self.run_agx(
            ["-a", "acct_fresh", "-p", "hi"],
            {"FAKE_LOG_LINE": "E1203 15:30:00 TOS_VIOLATION"},
        )
        self.assertNotEqual(r_fresh.returncode, 0)
        self.assertTrue((self.pool / "PAUSED").is_file())

    def test_prefer_plan_single_value_and_empty_compat(self) -> None:
        future = "2099-01-01T00:00:00Z"
        make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            last_used=100,
        )
        make_account(
            self.pool,
            "p1",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "80%", future)],
            last_used=200,
        )
        make_account(
            self.pool,
            "f1",
            plan="Antigravity Starter Quota",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            last_used=50,
        )

        # Single value via env and CLI: Pro (tier 0) beats Ultra & Free (tier 1)
        r_env = self.run_agx(["pick", "gemini-4-neon-high"], {"AGYX_PREFER_PLAN": "pro"})
        self.assertEqual(r_env.returncode, 0, r_env.stderr)
        self.assertEqual(r_env.stdout.strip(), "p1")

        r_cli = self.run_agx(["pick", "--prefer-plan", "pro", "gemini-4-neon-high"])
        self.assertEqual(r_cli.returncode, 0, r_cli.stderr)
        self.assertEqual(r_cli.stdout.strip(), "p1")

        # Empty / none / auto / --prefer-plan "" -> no preference (weighted spread picks Ultra)
        for args, extra in (
            (["pick", "gemini-4-neon-high"], {"AGYX_PREFER_PLAN": ""}),
            (["pick", "--prefer-plan", "", "gemini-4-neon-high"], {"AGYX_PREFER_PLAN": "pro"}),
            (["pick", "--prefer-plan", "none", "gemini-4-neon-high"], {"AGYX_PREFER_PLAN": "pro"}),
            (["pick", "--prefer-plan", "auto", "gemini-4-neon-high"], {"AGYX_PREFER_PLAN": "pro"}),
        ):
            r = self.run_agx(args, extra)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "u1", f"failed for args={args} extra={extra}")

        # Default behavior (no exclude-plan, AGYX_ALLOW_FREE unset or 1) still allows Free fallback
        r_free = self.run_agx(
            ["pick", "gemini-4-neon-high"],
            {"AGYX_EXCLUDE_ACCOUNTS": "u1,p1"},
        )
        self.assertEqual(r_free.returncode, 0, r_free.stderr)
        self.assertEqual(r_free.stdout.strip(), "f1")

        r_free_1 = self.run_agx(
            ["pick", "gemini-4-neon-high"],
            {"AGYX_EXCLUDE_ACCOUNTS": "u1,p1", "AGYX_ALLOW_FREE": "1"},
        )
        self.assertEqual(r_free_1.returncode, 0, r_free_1.stderr)
        self.assertEqual(r_free_1.stdout.strip(), "f1")

    def test_tiered_prefer_plan_strict_order_and_explain(self) -> None:
        future = "2099-01-01T00:00:00Z"
        # Ultra at 4% remaining (avail = 20 * 0.04 = 0.8 < Pro 100% avail = 1.0), still > min_pct 2%
        make_account(
            self.pool,
            "u_low",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "4%", future)],
            last_used=500,
        )
        make_account(
            self.pool,
            "p_full",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            last_used=10,
        )
        make_account(
            self.pool,
            "f_full",
            plan="Google AI Free",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            last_used=1,
        )
        (self.pool / "order").write_text("f_full\np_full\nu_low\n", encoding="utf-8")

        # Without prefer-plan, p_full (avail 1.0) beats u_low (avail 0.8)
        r_nopref = self.run_agx(["pick", "gemini-4-neon-high"])
        self.assertEqual(r_nopref.returncode, 0, r_nopref.stderr)
        self.assertEqual(r_nopref.stdout.strip(), "p_full")

        # With --prefer-plan ultra,pro, u_low (tier 0) strictly beats p_full (tier 1) even at 4% vs 100%
        r_tier = self.run_agx(["pick", "--prefer-plan", "ultra,pro", "--explain", "gemini-4-neon-high"])
        self.assertEqual(r_tier.returncode, 0, r_tier.stderr)
        self.assertEqual(r_tier.stdout.strip(), "u_low")
        self.assertIn("prefer=[T0:ultra > T1:pro]", r_tier.stderr)
        self.assertIn("TIER", r_tier.stderr)
        self.assertIn("tier=0(ultra)", r_tier.stderr)
        self.assertIn("tier=1(pro)", r_tier.stderr)
        self.assertIn("tier=2(other)", r_tier.stderr)

        # Whitespace, uppercase, and duplicate entries in CSV are normalized while preserving order
        r_norm = self.run_agx(
            ["pick", "--explain", "gemini-4-neon-high"],
            {"AGYX_PREFER_PLAN": " ULTRA , Pro , ultra , "},
        )
        self.assertEqual(r_norm.returncode, 0, r_norm.stderr)
        self.assertEqual(r_norm.stdout.strip(), "u_low")
        self.assertIn("prefer=[T0:ultra > T1:pro]", r_norm.stderr)

        # strategy=order also respects strict multi-tier preference over order file
        r_ord = self.run_agx(
            ["pick", "--prefer-plan", "ultra,pro", "gemini-4-neon-high"],
            {"AGYX_PICK_STRATEGY": "order"},
        )
        self.assertEqual(r_ord.returncode, 0, r_ord.stderr)
        self.assertEqual(r_ord.stdout.strip(), "u_low")

        # --help and pick --help document multi-tier prefer-plan and exclude-plan
        r_help = self.run_agx(["--help"])
        self.assertEqual(r_help.returncode, 0)
        self.assertIn("--exclude-plan", r_help.stdout)
        self.assertIn("AGYX_ALLOW_FREE", r_help.stdout)

        r_phelp = self.run_agx(["pick", "--help"])
        self.assertEqual(r_phelp.returncode, 0)
        self.assertIn("--prefer-plan", r_phelp.stdout)
        self.assertIn("--exclude-plan", r_phelp.stdout)
        self.assertIn("--allow-free", r_phelp.stdout)

    def test_tiered_prefer_plan_intra_tier_spread_and_lru(self) -> None:
        future = "2099-01-01T00:00:00Z"
        u1 = make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "40%", future)],
            last_used=100,
        )
        u2 = make_account(
            self.pool,
            "u2",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "80%", future)],
            last_used=200,
        )
        make_account(
            self.pool,
            "p1",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            last_used=1,
        )

        # Higher remaining quota within Ultra tier wins (u2 80% > u1 40%), never leaks to p1 (100%)
        r1 = self.run_agx(["pick", "--prefer-plan", "ultra,pro", "gemini-4-neon-high"])
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r1.stdout.strip(), "u2")

        # When u2 is in 429 cooldown, stays in Ultra tier and picks u1 (40%), still never leaks to p1 (100%)
        (u2 / "last_429.gemini").write_text(f"{int(time.time())}\n", encoding="utf-8")
        r2 = self.run_agx(["pick", "--prefer-plan", "ultra,pro", "gemini-4-neon-high"])
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stdout.strip(), "u1")
        (u2 / "last_429.gemini").unlink()

        # Within relative 5% quota bucket (40% vs 41%), LRU rotates strictly between u1 and u2
        (u2 / "usage.tsv").write_text(f"Gemini Models\tFive Hour\t41%\t{future}\n", encoding="utf-8")
        r3 = self.run_agx(["pick", "--prefer-plan", "ultra,pro", "gemini-4-neon-high"])
        self.assertEqual(r3.stdout.strip(), "u1")
        (u1 / "last_used").write_text("300\n", encoding="utf-8")
        r4 = self.run_agx(["pick", "--prefer-plan", "ultra,pro", "gemini-4-neon-high"])
        self.assertEqual(r4.stdout.strip(), "u2")

    def test_tiered_prefer_plan_fallback_to_pro_when_all_ultra_unavailable(self) -> None:
        future = "2099-01-01T00:00:00Z"
        u_cd = make_account(
            self.pool,
            "u_cd",
            plan="Google AI Ultra",
            usage_rows=[
                ("Gemini Models", "Five Hour", "100%", future),
                ("Claude and GPT models", "Five Hour", "100%", future),
            ],
        )
        (u_cd / "last_429.gemini").write_text(f"{int(time.time())}\n", encoding="utf-8")
        make_account(
            self.pool,
            "u_exh",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "1%", future)],
        )
        make_account(
            self.pool,
            "u_bad",
            plan="Google AI Ultra",
            status="bad:无有效许可:2026-12-03T12:00:00+0800",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "u_excl",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "p_low",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "40%", future)],
            last_used=10,
        )
        make_account(
            self.pool,
            "p_high",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "90%", future)],
            last_used=20,
        )
        make_account(
            self.pool,
            "f_free",
            plan="Google AI Free",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            last_used=1,
        )

        # All Ultra unavailable for Gemini -> falls back to best Pro (p_high)
        r = self.run_agx(
            ["pick", "--prefer-plan", "ultra,pro", "--exclude-plan", "free", "gemini-4-neon-high"],
            {"AGYX_EXCLUDE_ACCOUNTS": "u_excl"},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "p_high")

        # Claude group on u_cd is NOT in cooldown -> Claude pick still selects Ultra u_cd
        r_c = self.run_agx(
            ["pick", "--prefer-plan", "ultra,pro", "--exclude-plan", "free", "claude-opus-5-5-high"],
            {"AGYX_EXCLUDE_ACCOUNTS": "u_excl"},
        )
        self.assertEqual(r_c.returncode, 0, r_c.stderr)
        self.assertEqual(r_c.stdout.strip(), "u_cd")

    def test_exclude_plan_and_allow_free_never_fall_to_free(self) -> None:
        future = "2099-01-01T00:00:00Z"
        make_account(
            self.pool,
            "u_bad",
            plan="Google AI Ultra",
            status="bad:无有效许可:2026-12-03T12:00:00+0800",
        )
        p_exh = make_account(
            self.pool,
            "p_exh",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "1%", future)],
        )
        make_account(
            self.pool,
            "f_free",
            plan="Antigravity Starter Quota",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "u_unk",
            plan="",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )

        # 1. --exclude-plan free,unknown refuses to pick Free or Unknown and explains clearly
        r1 = self.run_agx(
            ["pick", "--prefer-plan", "ultra,pro", "--exclude-plan", "free,unknown", "--explain", "gemini-4-neon-high"]
        )
        self.assertNotEqual(r1.returncode, 0)
        self.assertEqual(r1.stdout.strip(), "")
        self.assertIn("excl-plan(free)", r1.stderr)
        self.assertIn("excl-plan(unknown)", r1.stderr)
        self.assertIn("无可用非 Free 账号", r1.stderr)

        # 2. AGYX_ALLOW_FREE=0 (with unknown excluded) refuses to pick Free
        r2 = self.run_agx(
            ["pick", "--prefer-plan", "ultra,pro", "--exclude-plan", "unknown", "gemini-4-neon-high"],
            {"AGYX_ALLOW_FREE": "0"},
        )
        self.assertNotEqual(r2.returncode, 0)
        self.assertEqual(r2.stdout.strip(), "")
        self.assertIn("无可用非 Free 账号", r2.stderr)

        # 3. Only Free left + AGYX_ALLOW_FREE=0 -> fails cleanly without falling to Free
        r3 = self.run_agx(
            ["pick", "--prefer-plan", "ultra,pro", "gemini-4-neon-high"],
            {"AGYX_ALLOW_FREE": "0", "AGYX_EXCLUDE_ACCOUNTS": "u_unk"},
        )
        self.assertNotEqual(r3.returncode, 0)
        self.assertEqual(r3.stdout.strip(), "")
        self.assertIn("free", r3.stderr)

        # 4. --allow-free overrides AGYX_ALLOW_FREE=0 and env AGYX_EXCLUDE_PLANS=free,unknown (keeps unknown excluded)
        r4 = self.run_agx(
            ["pick", "--prefer-plan", "ultra,pro", "--allow-free", "gemini-4-neon-high"],
            {"AGYX_ALLOW_FREE": "0", "AGYX_EXCLUDE_PLANS": "free,unknown"},
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        self.assertEqual(r4.stdout.strip(), "f_free")

        # 5. CLI --exclude-plan overrides env AGYX_EXCLUDE_PLANS
        r5 = self.run_agx(
            ["pick", "--exclude-plan", "unknown", "gemini-4-neon-high"],
            {"AGYX_EXCLUDE_PLANS": "free"},
        )
        self.assertEqual(r5.returncode, 0, r5.stderr)
        self.assertEqual(r5.stdout.strip(), "f_free")

        # 6. cmd_run (-a auto) and cmd_handoff also enforce --exclude-plan free / AGYX_ALLOW_FREE=0
        r_run = self.run_agx(
            ["-a", "auto", "--prefer-plan", "ultra,pro", "--exclude-plan", "free,unknown", "-p", "hi"]
        )
        self.assertNotEqual(r_run.returncode, 0)
        self.assertIn("无可用非 Free 账号", r_run.stderr)

        cid = "aaaaaaaa-1111-2222-3333-444444444444"
        conv_db = p_exh / "home" / ".gemini" / "antigravity-cli" / "conversations" / f"{cid}.db"
        conn = sqlite3.connect(str(conv_db))
        conn.execute("CREATE TABLE t (x INT);")
        conn.commit()
        conn.close()
        r_ho = self.run_agx(
            ["handoff", cid, "--from", "p_exh", "--prefer-plan", "ultra,pro", "--exclude-plan", "free,unknown", "--no-run"]
        )
        self.assertNotEqual(r_ho.returncode, 0)
        self.assertIn("无可用非 Free 账号", r_ho.stderr)

    def test_cli_prefer_plan_overrides_config_env_without_mutating_file(self) -> None:
        future = "2099-01-01T00:00:00Z"
        make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "60%", future)],
        )
        make_account(
            self.pool,
            "p1",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        cfg_dir = self.real_home / ".config" / "agx"
        cfg_dir.mkdir(parents=True)
        cfg_file = cfg_dir / "config.env"
        cfg_body = 'AGYX_PREFER_PLAN="pro"\n'
        cfg_file.write_text(cfg_body, encoding="utf-8")
        mtime_before = cfg_file.stat().st_mtime_ns

        # Default reads AGYX_PREFER_PLAN="pro" from config.env -> picks Pro
        r_def = self.run_agx(["pick", "gemini-4-neon-high"])
        self.assertEqual(r_def.returncode, 0, r_def.stderr)
        self.assertEqual(r_def.stdout.strip(), "p1")

        # CLI --prefer-plan ultra,pro overrides config.env -> picks Ultra
        r_cli = self.run_agx(["pick", "--prefer-plan", "ultra,pro", "gemini-4-neon-high"])
        self.assertEqual(r_cli.returncode, 0, r_cli.stderr)
        self.assertEqual(r_cli.stdout.strip(), "u1")

        # CLI --prefer-plan "" overrides config.env to no preference -> picks Ultra
        r_clr = self.run_agx(["pick", "--prefer-plan", "", "gemini-4-neon-high"])
        self.assertEqual(r_clr.returncode, 0, r_clr.stderr)
        self.assertEqual(r_clr.stdout.strip(), "u1")

        # config.env remains completely untouched
        self.assertEqual(cfg_file.read_text(encoding="utf-8"), cfg_body)
        self.assertEqual(cfg_file.stat().st_mtime_ns, mtime_before)

    def test_resolve_agy_and_mark_atomic_subcommands(self) -> None:
        future = "2099-01-01T00:00:00Z"
        acc = make_account(
            self.pool,
            "acct_atomic",
            plan="Google AI Ultra",
            usage_rows=[
                ("Gemini Models", "Five Hour", "100%", future),
                ("Claude and GPT models", "Five Hour", "100%", future),
            ],
        )

        # 1. resolve-agy returns configured AGYX_AGY or custom AGYX_AGY_RESOLVER
        r_res1 = self.run_agx(["resolve-agy", "acct_atomic"])
        self.assertEqual(r_res1.returncode, 0, r_res1.stderr)
        self.assertEqual(r_res1.stdout.strip(), str(self.fake_agy))

        custom_resolver = self.tmp / "custom_resolver"
        write_executable(
            custom_resolver,
            """#!/usr/bin/env bash
printf '/opt/custom-agy/%s/agy\\n' "$1"
""",
        )
        env_res = self.base_env({"AGYX_AGY_RESOLVER": str(custom_resolver)})
        env_res.pop("AGYX_AGY", None)
        r_res2 = subprocess.run(
            ["bash", str(AGX_BIN), "resolve-agy", "acct_atomic"],
            env=env_res,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r_res2.returncode, 0, r_res2.stderr)
        self.assertEqual(r_res2.stdout.strip(), "/opt/custom-agy/acct_atomic/agy")

        # 2. mark 429 for claude model blocks claude group only; gemini still pickable
        r_m429 = self.run_agx(["mark", "acct_atomic", "429", "claude-opus-5-5-high"])
        self.assertEqual(r_m429.returncode, 0, r_m429.stderr)
        self.assertTrue((acc / "status").read_text(encoding="utf-8").startswith("exhausted:claude:"))
        self.assertTrue((acc / "last_429.claude").is_file())
        self.assertEqual(self.run_agx(["pick", "gemini-4-neon-high"]).stdout.strip(), "acct_atomic")
        self.assertNotEqual(self.run_agx(["pick", "claude-opus-5-5-high"]).returncode, 0)

        # 3. mark bad sets bad:<reason> without pausing pool; mark ok restores ok
        r_mbad = self.run_agx(["mark", "acct_atomic", "bad", "license_missing"])
        self.assertEqual(r_mbad.returncode, 0, r_mbad.stderr)
        self.assertTrue((acc / "status").read_text(encoding="utf-8").startswith("bad:license_missing:"))
        self.assertFalse((self.pool / "PAUSED").exists())

        r_mok = self.run_agx(["mark", "acct_atomic", "ok"])
        self.assertEqual(r_mok.returncode, 0, r_mok.stderr)
        self.assertEqual((acc / "status").read_text(encoding="utf-8").strip(), "ok")

        # 4. Invalid account names rejected
        self.assertNotEqual(self.run_agx(["resolve-agy", "../escape"]).returncode, 0)
        self.assertNotEqual(self.run_agx(["mark", "../escape", "bad"]).returncode, 0)
        self.assertNotEqual(self.run_agx(["mark", "no_such_acct", "429"]).returncode, 0)

    def test_fail_closed_unknown_plan_and_allow_plans(self) -> None:
        future = "2099-01-01T00:00:00Z"
        u_unk = make_account(
            self.pool,
            "u_unk",
            plan="",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "u_weird",
            plan="Mystery Tier",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "f_free",
            plan="Antigravity Starter Quota",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "p_exh",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "1%", future)],
        )

        # 1. AGYX_ALLOW_FREE=0 without --exclude-plan unknown MUST fail-closed on empty/unrecognized plans
        r_fc1 = self.run_agx(["pick", "--explain", "gemini-4-neon-high"], {"AGYX_ALLOW_FREE": "0"})
        self.assertNotEqual(r_fc1.returncode, 0)
        self.assertEqual(r_fc1.stdout.strip(), "")
        self.assertIn("excl-plan(unknown:fail-closed)", r_fc1.stderr)

        # 2. --exclude-plan free alone also fail-closes unknown plans when AGYX_REFRESH_MIN=0
        r_fc2 = self.run_agx(["pick", "--exclude-plan", "free", "gemini-4-neon-high"])
        self.assertNotEqual(r_fc2.returncode, 0)
        self.assertEqual(r_fc2.stdout.strip(), "")

        # 3. With AGYX_REFRESH_MIN=30 and fresh usage.tsv, if probe_plan fails -> still fail-closed!
        fail_probe_agy = self.tmp / "fail_probe_agy"
        write_executable(fail_probe_agy, "#!/usr/bin/env bash\nexit 1\n")
        r_fc3 = self.run_agx(
            ["pick", "gemini-4-neon-high"],
            {"AGYX_ALLOW_FREE": "0", "AGYX_REFRESH_MIN": "30", "AGYX_AGY": str(fail_probe_agy)},
        )
        self.assertNotEqual(r_fc3.returncode, 0)
        self.assertEqual(r_fc3.stdout.strip(), "")

        # 4. With AGYX_REFRESH_MIN=30, if probe_plan reveals Free -> rejected; if Pro -> accepted!
        probe_agy = self.tmp / "probe_agy"
        write_executable(
            probe_agy,
            """#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
settings = None
for i, a in enumerate(args):
    if a == "--settings" and i + 1 < len(args):
        settings = json.loads(args[i + 1])
if settings and "statusLine" in settings:
    cmd = settings["statusLine"]["command"]
    tier = os.environ.get("FAKE_PROBE_TIER", "")
    payload = json.dumps({"email": "u@example.com", "plan_tier": tier, "agent_state": "idle"})
    subprocess.run(["bash", "-c", cmd], input=payload, text=True, check=False)
""",
        )
        r_probe_free = self.run_agx(
            ["pick", "gemini-4-neon-high"],
            {
                "AGYX_ALLOW_FREE": "0",
                "AGYX_REFRESH_MIN": "30",
                "AGYX_AGY": str(probe_agy),
                "AGYX_EXCLUDE_ACCOUNTS": "u_weird",
                "FAKE_PROBE_TIER": "Google AI Free",
            },
        )
        self.assertNotEqual(r_probe_free.returncode, 0)
        self.assertEqual(r_probe_free.stdout.strip(), "")
        self.assertEqual((u_unk / "plan").read_text(encoding="utf-8").strip(), "Google AI Free")

        # Reset u_unk plan to empty, now probe reveals Google AI Pro -> accepted
        (u_unk / "plan").unlink()
        r_probe_pro = self.run_agx(
            ["pick", "gemini-4-neon-high"],
            {
                "AGYX_ALLOW_FREE": "0",
                "AGYX_REFRESH_MIN": "30",
                "AGYX_AGY": str(probe_agy),
                "AGYX_EXCLUDE_ACCOUNTS": "u_weird",
                "FAKE_PROBE_TIER": "Google AI Pro",
            },
        )
        self.assertEqual(r_probe_pro.returncode, 0, r_probe_pro.stderr)
        self.assertEqual(r_probe_pro.stdout.strip(), "u_unk")

        # Reset u_unk plan back to unknown for --allow-plans checks
        (u_unk / "plan").unlink()

        # 5. --allow-plans ultra,pro automatically excludes Free and unknown
        r_al1 = self.run_agx(["pick", "--allow-plans", "ultra,pro", "--explain", "gemini-4-neon-high"])
        self.assertNotEqual(r_al1.returncode, 0)
        self.assertEqual(r_al1.stdout.strip(), "")
        self.assertIn("allow_plan=[ultra,pro]", r_al1.stderr)
        self.assertIn("not-in-allow(unknown)", r_al1.stderr)
        self.assertIn("not-in-allow(free)", r_al1.stderr)

        # Add known Pro and Ultra accounts -> allowlist + prefer-plan + env override work cleanly
        make_account(
            self.pool,
            "p_ok",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "80%", future)],
        )
        make_account(
            self.pool,
            "u_ok",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "20%", future)],
        )
        r_al2 = self.run_agx(
            ["pick", "--prefer-plan", "ultra,pro", "--allow-plans", "ultra,pro", "gemini-4-neon-high"]
        )
        self.assertEqual(r_al2.returncode, 0, r_al2.stderr)
        self.assertEqual(r_al2.stdout.strip(), "u_ok")

        r_al3 = self.run_agx(
            ["pick", "gemini-4-neon-high"],
            {"AGYX_ALLOW_PLANS": "pro"},
        )
        self.assertEqual(r_al3.returncode, 0, r_al3.stderr)
        self.assertEqual(r_al3.stdout.strip(), "p_ok")

        # CLI --allow-plans overrides env AGYX_ALLOW_PLANS; --allow-plans none clears allowlist
        r_al4 = self.run_agx(
            ["pick", "--allow-plans", "pro", "gemini-4-neon-high"],
            {"AGYX_ALLOW_PLANS": "ultra"},
        )
        self.assertEqual(r_al4.returncode, 0, r_al4.stderr)
        self.assertEqual(r_al4.stdout.strip(), "p_ok")

        r_al5 = self.run_agx(
            ["pick", "--allow-plans", "none", "gemini-4-neon-high"],
            {"AGYX_ALLOW_PLANS": "ultra", "AGYX_EXCLUDE_ACCOUNTS": "u_ok,p_ok,u_unk,u_weird"},
        )
        self.assertEqual(r_al5.returncode, 0, r_al5.stderr)
        self.assertEqual(r_al5.stdout.strip(), "f_free")

    def test_auto_resume_respects_exclude_and_allow_plans(self) -> None:
        future = "2099-01-01T00:00:00Z"
        f_owner = make_account(
            self.pool,
            "f_owner",
            plan="Google AI Free",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        u_unk_owner = make_account(
            self.pool,
            "u_unk_owner",
            plan="",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        p_dst = make_account(
            self.pool,
            "p_dst",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )

        # Fake agy that prints HOME so we verify exactly which account ran
        home_agy = self.tmp / "home_agy"
        write_executable(
            home_agy,
            """#!/usr/bin/env bash
echo "RAN_HOME=$HOME"
echo "RAN_ARGS=$*"
""",
        )

        def create_conv(acc: Path, cid: str) -> None:
            db = acc / "home" / ".gemini" / "antigravity-cli" / "conversations" / f"{cid}.db"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE msgs (id INT);")
            conn.execute("INSERT INTO msgs VALUES (42);")
            conn.commit()
            conn.close()

        cid_free = "11111111-aaaa-bbbb-cccc-000000000001"
        cid_unk = "11111111-aaaa-bbbb-cccc-000000000002"
        create_conv(f_owner, cid_free)
        create_conv(u_unk_owner, cid_unk)

        # 1. Auto-resume on Free owner with AGYX_ALLOW_FREE=0 MUST NOT reuse f_owner; auto-handoffs to p_dst
        r1 = self.run_agx(
            ["-a", "auto", "--resume", cid_free, "-p", "hi"],
            {"AGYX_ALLOW_FREE": "0", "AGYX_AGY": str(home_agy)},
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn(f"RAN_HOME={p_dst / 'home'}", r1.stdout)
        self.assertTrue((p_dst / "home" / ".gemini" / "antigravity-cli" / "conversations" / f"{cid_free}.db").is_file())

        # Remove handed-off copy from p_dst to test strict rejection when no eligible replacement exists
        (p_dst / "home" / ".gemini" / "antigravity-cli" / "conversations" / f"{cid_free}.db").unlink()

        # 2. Auto-resume on Free owner with --allow-plans ultra (no Ultra in pool) -> fails cleanly, never runs f_owner
        r2 = self.run_agx(
            ["-a", "auto", "--allow-plans", "ultra", "--resume", cid_free, "-p", "hi"],
            {"AGYX_AGY": str(home_agy)},
        )
        self.assertNotEqual(r2.returncode, 0)
        self.assertNotIn("RAN_HOME=", r2.stdout)

        # 3. Auto-resume on Unknown owner with AGYX_ALLOW_FREE=0 & no other account -> fail-closed, never runs u_unk_owner
        r3 = self.run_agx(
            ["-a", "auto", "--resume", cid_unk, "-p", "hi"],
            {"AGYX_ALLOW_FREE": "0", "AGYX_EXCLUDE_ACCOUNTS": "p_dst", "AGYX_AGY": str(home_agy)},
        )
        self.assertNotEqual(r3.returncode, 0)
        self.assertNotIn("RAN_HOME=", r3.stdout)

        # 4. Auto-resume on owner listed in AGYX_EXCLUDE_ACCOUNTS -> migrates to p_dst instead of reusing f_owner
        r4 = self.run_agx(
            ["-a", "auto", "--resume", cid_free, "-p", "hi"],
            {"AGYX_EXCLUDE_ACCOUNTS": "f_owner,u_unk_owner", "AGYX_AGY": str(home_agy)},
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        self.assertIn(f"RAN_HOME={p_dst / 'home'}", r4.stdout)

        # 5. Explicit -a f_owner keeps explicit fixed-account semantics
        r5 = self.run_agx(
            ["-a", "f_owner", "--resume", cid_free, "-p", "hi"],
            {"AGYX_ALLOW_FREE": "0", "AGYX_AGY": str(home_agy)},
        )
        self.assertEqual(r5.returncode, 0, r5.stderr)
        self.assertIn(f"RAN_HOME={f_owner / 'home'}", r5.stdout)

    def test_missing_option_values_and_allow_free_precedence(self) -> None:
        future = "2099-01-01T00:00:00Z"
        p1 = make_account(
            self.pool,
            "p1",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        make_account(
            self.pool,
            "f1",
            plan="Google AI Free",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        cid = "22222222-aaaa-bbbb-cccc-000000000001"
        db = p1 / "home" / ".gemini" / "antigravity-cli" / "conversations" / f"{cid}.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE t (x INT);")
        conn.commit()
        conn.close()

        # 1. Missing or flag-like values MUST error out (never swallow next option like -p / --allow-free / --model)
        bad_invocations = [
            ["--exclude-plan", "-p", "hi"],
            ["--allow-plans", "-p", "hi"],
            ["--prefer-plan", "-p", "hi"],
            ["pick", "--exclude-plan"],
            ["pick", "--exclude-plan", "--allow-free"],
            ["pick", "--exclude-plan", ""],
            ["pick", "--exclude-plan="],
            ["pick", "--exclude-plan=-p"],
            ["pick", "--allow-plans"],
            ["pick", "--allow-plans", "--model", "gemini-4-neon-high"],
            ["pick", "--allow-plans", ""],
            ["pick", "--allow-plans="],
            ["pick", "--prefer-plan"],
            ["pick", "--prefer-plan", "--exclude-plan", "free"],
            ["pick", "--prefer-plan=-p"],
            ["handoff", cid, "--exclude-plan", "--no-run"],
            ["handoff", cid, "--allow-plans", "--no-run"],
            ["handoff", cid, "--prefer-plan", "--no-run"],
        ]
        for argv in bad_invocations:
            r = self.run_agx(argv)
            self.assertNotEqual(r.returncode, 0, f"expected non-zero for {argv}, got stdout={r.stdout!r}")
            self.assertNotIn("FAKE_AGY_ARGS:", r.stdout, f"agy should not run for invalid {argv}")

        # 2. Explicit empty string --prefer-plan "" and --prefer-plan= remain valid
        for argv in (
            ["pick", "--prefer-plan", "", "gemini-4-neon-high"],
            ["pick", "--prefer-plan=", "gemini-4-neon-high"],
        ):
            r = self.run_agx(argv, {"AGYX_PREFER_PLAN": "free"})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "p1")

        # 3. --allow-free vs --exclude-plan free ordering: later CLI flag wins
        # Only Free left when p1 is excluded by account name
        r_excl_then_allow = self.run_agx(
            ["pick", "--exclude-plan", "free", "--allow-free", "gemini-4-neon-high"],
            {"AGYX_EXCLUDE_ACCOUNTS": "p1", "AGYX_ALLOW_FREE": "0"},
        )
        self.assertEqual(r_excl_then_allow.returncode, 0, r_excl_then_allow.stderr)
        self.assertEqual(r_excl_then_allow.stdout.strip(), "f1")

        r_allow_then_excl = self.run_agx(
            ["pick", "--allow-free", "--exclude-plan", "free", "gemini-4-neon-high"],
            {"AGYX_EXCLUDE_ACCOUNTS": "p1", "AGYX_ALLOW_FREE": "1"},
        )
        self.assertNotEqual(r_allow_then_excl.returncode, 0)
        self.assertEqual(r_allow_then_excl.stdout.strip(), "")

        r_excl_allow_excl = self.run_agx(
            ["pick", "--exclude-plan", "free", "--allow-free", "--exclude-plan", "free", "gemini-4-neon-high"],
            {"AGYX_EXCLUDE_ACCOUNTS": "p1"},
        )
        self.assertNotEqual(r_excl_allow_excl.returncode, 0)

        # --exclude-plan free,pro --allow-free removes free while keeping pro excluded
        r_keep_pro_excl = self.run_agx(
            ["pick", "--exclude-plan", "free,pro", "--allow-free", "gemini-4-neon-high"]
        )
        self.assertEqual(r_keep_pro_excl.returncode, 0, r_keep_pro_excl.stderr)
        self.assertEqual(r_keep_pro_excl.stdout.strip(), "f1")

        # Same ordering in cmd_run
        r_run_allow_then_excl = self.run_agx(
            ["-a", "auto", "--allow-free", "--exclude-plan", "free", "-p", "hi"],
            {"AGYX_EXCLUDE_ACCOUNTS": "p1"},
        )
        self.assertNotEqual(r_run_allow_then_excl.returncode, 0)

    def test_resolve_agy_strictly_readonly_zero_writes(self) -> None:
        ro_parent = self.tmp / "ro_parent"
        ro_parent.mkdir()
        nonexistent_pool = ro_parent / "never_created_pool"
        ro_parent.chmod(0o555)
        try:
            r1 = self.run_agx(["resolve-agy"], {"AGYX_ROOT": str(nonexistent_pool)})
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(r1.stdout.strip(), str(self.fake_agy))
            self.assertFalse(nonexistent_pool.exists())

            r2 = self.run_agx(["resolve-agy", "acct_ro"], {"AGYX_ROOT": str(nonexistent_pool)})
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(r2.stdout.strip(), str(self.fake_agy))
            self.assertFalse(nonexistent_pool.exists())

            r3 = self.run_agx(["resolve-agy", "--help"], {"AGYX_ROOT": str(nonexistent_pool)})
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("AGYX_AGY_RESOLVER", r3.stdout)
            self.assertFalse(nonexistent_pool.exists())
        finally:
            ro_parent.chmod(0o755)

    def test_proc_live_count_includes_patched_agy_dash_binaries(self) -> None:
        future = "2099-01-01T00:00:00Z"
        u_busy = make_account(
            self.pool,
            "u_busy",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            last_used=10,
        )
        make_account(
            self.pool,
            "u_idle",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            last_used=20,
        )
        # Without active processes, older last_used (u_busy) wins LRU
        r_before = self.run_agx(["pick", "--prefer-plan", "ultra", "gemini-4-neon-high"])
        self.assertEqual(r_before.returncode, 0, r_before.stderr)
        self.assertEqual(r_before.stdout.strip(), "u_busy")

        # Launch a real background process whose argv[0] basename starts with "agy-" and HOME=u_busy/home
        sleep_bin = "/bin/sleep" if os.path.exists("/bin/sleep") else "/usr/bin/sleep"
        proc_env = dict(os.environ)
        proc_env["HOME"] = str(u_busy / "home")
        patched_proc = subprocess.Popen(
            [str(self.tmp / "agy-patched-custom"), "30"],
            executable=sleep_bin,
            env=proc_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Also launch an unrelated process with same HOME to prove non-agy processes are not counted
        unrelated_proc = subprocess.Popen(
            [str(self.tmp / "other-worker"), "30"],
            executable=sleep_bin,
            env=proc_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            # Wait briefly until /proc/<pid>/cmdline is visible
            for _ in range(20):
                if Path(f"/proc/{patched_proc.pid}/cmdline").is_file():
                    break
                time.sleep(0.05)

            r_during = self.run_agx(["pick", "--prefer-plan", "ultra", "--explain", "gemini-4-neon-high"])
            self.assertEqual(r_during.returncode, 0, r_during.stderr)
            self.assertEqual(r_during.stdout.strip(), "u_idle")
            # u_busy should show LIVE=1 (patched agy-* counted, unrelated process ignored)
            busy_lines = [ln for ln in r_during.stderr.splitlines() if ln.startswith("u_busy")]
            self.assertEqual(len(busy_lines), 1, r_during.stderr)
            cols = busy_lines[0].split()
            self.assertEqual(cols[5], "1", f"expected LIVE=1 for u_busy, got line: {busy_lines[0]}")
        finally:
            for p in (patched_proc, unrelated_proc):
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=5)

    def test_mark_atomic_write_error_check_and_pool_pause(self) -> None:
        future = "2099-01-01T00:00:00Z"
        acc = make_account(
            self.pool,
            "acct_mark",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )

        # 1. Atomic writes leave zero leftover temp files
        r429 = self.run_agx(["mark", "acct_mark", "429", "gemini-4-neon-high"])
        self.assertEqual(r429.returncode, 0, r429.stderr)
        self.assertTrue((acc / "last_429.gemini").is_file())
        self.assertTrue((acc / "status").read_text(encoding="utf-8").startswith("exhausted:gemini:"))
        self.assertEqual(list(acc.glob(".*.tmp.*")), [])

        # 2. Write failure (read-only account dir) returns non-zero cleanly
        if os.geteuid() != 0:
            acc.chmod(0o555)
            try:
                self.assertNotEqual(self.run_agx(["mark", "acct_mark", "429", "claude"]).returncode, 0)
                self.assertNotEqual(self.run_agx(["mark", "acct_mark", "bad", "err"]).returncode, 0)
                self.assertNotEqual(self.run_agx(["mark", "acct_mark", "ok"]).returncode, 0)
            finally:
                acc.chmod(0o700)

        # 3. Normal mark bad NEVER writes PAUSED
        r_bad = self.run_agx(["mark", "acct_mark", "bad", "license_missing"])
        self.assertEqual(r_bad.returncode, 0, r_bad.stderr)
        self.assertFalse((self.pool / "PAUSED").exists())

        # 4. mark --pool-pause writes PAUSED atomically and blocks subsequent runs
        r_pp1 = self.run_agx(["mark", "--pool-pause", "TOS_VIOLATION on acct_mark"])
        self.assertEqual(r_pp1.returncode, 0, r_pp1.stderr)
        paused_file = self.pool / "PAUSED"
        self.assertTrue(paused_file.is_file())
        self.assertIn("TOS_VIOLATION on acct_mark", paused_file.read_text(encoding="utf-8"))
        self.assertEqual(list(self.pool.glob(".PAUSED.tmp.*")), [])

        r_blocked = self.run_agx(["-a", "auto", "-p", "hi"])
        self.assertNotEqual(r_blocked.returncode, 0)
        self.assertIn("已暂停", r_blocked.stderr)

        # 5. mark _pool paused also writes PAUSED atomically
        paused_file.unlink()
        r_pp2 = self.run_agx(["mark", "_pool", "paused", "TOS_VIOLATION via _pool"])
        self.assertEqual(r_pp2.returncode, 0, r_pp2.stderr)
        self.assertTrue(paused_file.is_file())
        self.assertIn("TOS_VIOLATION via _pool", paused_file.read_text(encoding="utf-8"))
        self.assertEqual(list(self.pool.glob(".PAUSED.tmp.*")), [])

    def test_word_boundary_plan_normalization_and_conflict_fail_closed(self) -> None:
        future = "2099-01-01T00:00:00Z"
        s_promo = make_account(
            self.pool,
            "s_promo",
            plan="Starter Promotion",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        s_conflict = make_account(
            self.pool,
            "s_conflict",
            plan="Starter Pro",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )
        t_trial = make_account(
            self.pool,
            "t_trial",
            plan="Google AI Trial",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )

        # 1. "Starter Promotion" -> Free (NEVER Pro); "Starter Pro" -> unknown (fail-closed)
        r_no_free = self.run_agx(
            ["pick", "--explain", "gemini-4-neon-high"],
            {"AGYX_ALLOW_FREE": "0"},
        )
        self.assertNotEqual(r_no_free.returncode, 0)
        self.assertEqual(r_no_free.stdout.strip(), "")
        promo_lines = [ln for ln in r_no_free.stderr.splitlines() if ln.startswith("s_promo")]
        conflict_lines = [ln for ln in r_no_free.stderr.splitlines() if ln.startswith("s_conflict")]
        trial_lines = [ln for ln in r_no_free.stderr.splitlines() if ln.startswith("t_trial")]
        self.assertEqual(len(promo_lines), 1, r_no_free.stderr)
        self.assertIn("Free", promo_lines[0])
        self.assertIn("excl-plan(free)", promo_lines[0])
        self.assertEqual(len(conflict_lines), 1, r_no_free.stderr)
        self.assertIn("excl-plan(unknown:fail-closed)", conflict_lines[0])
        self.assertEqual(len(trial_lines), 1, r_no_free.stderr)
        self.assertIn("Free", trial_lines[0])
        self.assertIn("excl-plan(free)", trial_lines[0])

        # 2. --allow-plans ultra,pro rejects "Starter Promotion" (free), "Starter Pro" (unknown), and Trial (free)
        r_allow = self.run_agx(["pick", "--allow-plans", "ultra,pro", "--explain", "gemini-4-neon-high"])
        self.assertNotEqual(r_allow.returncode, 0)
        self.assertEqual(r_allow.stdout.strip(), "")
        self.assertIn("not-in-allow(free)", r_allow.stderr)
        self.assertIn("not-in-allow(unknown)", r_allow.stderr)

        # 3. With a real Pro account added, --prefer-plan ultra,pro ranks real Pro ahead of Starter Promotion & Starter Pro
        p_real = make_account(
            self.pool,
            "p_real",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "50%", future)],
        )
        r_tier = self.run_agx(["pick", "--prefer-plan", "ultra,pro", "gemini-4-neon-high"])
        self.assertEqual(r_tier.returncode, 0, r_tier.stderr)
        self.assertEqual(r_tier.stdout.strip(), "p_real")

        # 4. Auto-resume (shell plan_matches/plan_is_unknown parity): refuses "Starter Promotion" and "Starter Pro" owners
        home_agy = self.tmp / "home_agy_wb"
        write_executable(home_agy, '#!/usr/bin/env bash\necho "RAN_HOME=$HOME"\n')

        def mk_conv(acc: Path, cid: str) -> None:
            db = acc / "home" / ".gemini" / "antigravity-cli" / "conversations" / f"{cid}.db"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE t (x INT);")
            conn.commit()
            conn.close()

        cid_promo = "33333333-aaaa-bbbb-cccc-000000000001"
        cid_conflict = "33333333-aaaa-bbbb-cccc-000000000002"
        mk_conv(s_promo, cid_promo)
        mk_conv(s_conflict, cid_conflict)

        # AGYX_ALLOW_FREE=0 rejects s_promo owner and auto-handoffs to p_real
        r_res_promo = self.run_agx(
            ["-a", "auto", "--resume", cid_promo, "-p", "hi"],
            {"AGYX_ALLOW_FREE": "0", "AGYX_AGY": str(home_agy)},
        )
        self.assertEqual(r_res_promo.returncode, 0, r_res_promo.stderr)
        self.assertIn(f"RAN_HOME={p_real / 'home'}", r_res_promo.stdout)
        (p_real / "home" / ".gemini" / "antigravity-cli" / "conversations" / f"{cid_promo}.db").unlink()

        # --allow-plans ultra,pro rejects s_conflict owner and auto-handoffs to p_real
        r_res_conflict = self.run_agx(
            ["-a", "auto", "--allow-plans", "ultra,pro", "--resume", cid_conflict, "-p", "hi"],
            {"AGYX_AGY": str(home_agy)},
        )
        self.assertEqual(r_res_conflict.returncode, 0, r_res_conflict.stderr)
        self.assertIn(f"RAN_HOME={p_real / 'home'}", r_res_conflict.stdout)
        (p_real / "home" / ".gemini" / "antigravity-cli" / "conversations" / f"{cid_conflict}.db").unlink()

        # Without any eligible fallback, both fail-closed and never run original owner
        r_fail_promo = self.run_agx(
            ["-a", "auto", "--allow-plans", "ultra,pro", "--resume", cid_promo, "-p", "hi"],
            {"AGYX_EXCLUDE_ACCOUNTS": "p_real", "AGYX_AGY": str(home_agy)},
        )
        self.assertNotEqual(r_fail_promo.returncode, 0)
        self.assertNotIn("RAN_HOME=", r_fail_promo.stdout)

        r_fail_conflict = self.run_agx(
            ["-a", "auto", "--resume", cid_conflict, "-p", "hi"],
            {"AGYX_ALLOW_FREE": "0", "AGYX_EXCLUDE_ACCOUNTS": "p_real", "AGYX_AGY": str(home_agy)},
        )
        self.assertNotEqual(r_fail_conflict.returncode, 0)
        self.assertNotIn("RAN_HOME=", r_fail_conflict.stdout)

    def test_atomic_write_rejects_directory_targets(self) -> None:
        future = "2099-01-01T00:00:00Z"
        acc = make_account(
            self.pool,
            "acct_dir_target",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )

        # 1. PAUSED is a directory -> mark --pool-pause and mark _pool paused MUST fail cleanly
        paused_dir = self.pool / "PAUSED"
        paused_dir.mkdir()
        r_pp1 = self.run_agx(["mark", "--pool-pause", "TOS_VIOLATION"])
        self.assertNotEqual(r_pp1.returncode, 0)
        self.assertTrue(paused_dir.is_dir())
        self.assertEqual(list(paused_dir.iterdir()), [])
        self.assertEqual(list(self.pool.glob(".PAUSED.tmp.*")), [])

        r_pp2 = self.run_agx(["mark", "_pool", "paused", "TOS_VIOLATION"])
        self.assertNotEqual(r_pp2.returncode, 0)
        self.assertTrue(paused_dir.is_dir())
        self.assertEqual(list(paused_dir.iterdir()), [])
        self.assertEqual(list(self.pool.glob(".PAUSED.tmp.*")), [])
        paused_dir.rmdir()

        # 2. status is a directory -> mark bad / 429 / ok MUST fail cleanly without false success
        status_path = acc / "status"
        status_path.unlink()
        status_path.mkdir()

        r_bad = self.run_agx(["mark", "acct_dir_target", "bad", "license_missing"])
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertTrue(status_path.is_dir())
        self.assertEqual(list(status_path.iterdir()), [])
        self.assertEqual(list(acc.glob(".status.tmp.*")), [])

        r_429 = self.run_agx(["mark", "acct_dir_target", "429", "gemini"])
        self.assertNotEqual(r_429.returncode, 0)
        self.assertTrue(status_path.is_dir())
        self.assertEqual(list(status_path.iterdir()), [])

        r_ok = self.run_agx(["mark", "acct_dir_target", "ok"])
        self.assertNotEqual(r_ok.returncode, 0)
        self.assertTrue(status_path.is_dir())
        self.assertEqual(list(status_path.iterdir()), [])

    def test_resolve_agy_on_existing_0555_readonly_root_zero_writes(self) -> None:
        ro_root = self.tmp / "existing_ro_root"
        ro_root.mkdir()
        ro_root.chmod(0o555)
        try:
            r1 = self.run_agx(["resolve-agy"], {"AGYX_ROOT": str(ro_root)})
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(r1.stdout.strip(), str(self.fake_agy))
            self.assertEqual(list(ro_root.iterdir()), [])

            r2 = self.run_agx(["resolve-agy", "acct_any"], {"AGYX_ROOT": str(ro_root)})
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(r2.stdout.strip(), str(self.fake_agy))
            self.assertEqual(list(ro_root.iterdir()), [])
        finally:
            ro_root.chmod(0o755)

    def test_mark_429_preserves_higher_priority_bad_status(self) -> None:
        future = "2099-01-01T00:00:00Z"
        acc = make_account(
            self.pool,
            "acct_bad_prio",
            plan="Google AI Ultra",
            status="bad:无有效许可",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
        )

        # Marking 429 on an already bad:* account writes last_429.gemini but keeps bad:无有效许可 intact
        r_429 = self.run_agx(["mark", "acct_bad_prio", "429", "gemini"])
        self.assertEqual(r_429.returncode, 0, r_429.stderr)
        self.assertTrue((acc / "last_429.gemini").is_file())
        self.assertEqual((acc / "status").read_text(encoding="utf-8").strip(), "bad:无有效许可")

        # Same for exhausted alias
        r_exh = self.run_agx(["mark", "acct_bad_prio", "exhausted", "claude"])
        self.assertEqual(r_exh.returncode, 0, r_exh.stderr)
        self.assertTrue((acc / "last_429.claude").is_file())
        self.assertEqual((acc / "status").read_text(encoding="utf-8").strip(), "bad:无有效许可")

    def test_sync_default_sticky_keep_noop(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_u1 = "fake-token-ultra1-sticky"
        tok_u2 = "fake-token-ultra2-sticky"
        tok_p1 = "fake-token-pro1-sticky"
        tok_p2 = "fake-token-pro2-sticky"
        u1 = make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "60%", future)],
            last_used=200,
            token_text=tok_u1,
        )
        make_account(
            self.pool,
            "u2",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "95%", future)],
            last_used=100,
            token_text=tok_u2,
        )
        make_account(
            self.pool,
            "p1",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "50%", future)],
            last_used=200,
            token_text=tok_p1,
        )
        make_account(
            self.pool,
            "p2",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "95%", future)],
            last_used=100,
            token_text=tok_p2,
        )

        target_dir = self.tmp / "default_cli_sticky"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"
        tok_file.write_text(tok_u1, encoding="utf-8")
        tok_file.chmod(0o600)
        st_before = tok_file.stat()

        # 1. u1 (Ultra 60%) is already in highest available tier -> strict no-op even though u2 has 95%
        r_keep = self.run_agx(["sync-default"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_keep.returncode, 0, r_keep.stderr)
        self.assertIn("keep u1", r_keep.stdout)
        st_after = tok_file.stat()
        self.assertEqual(st_after.st_ino, st_before.st_ino)
        self.assertEqual(st_after.st_mtime_ns, st_before.st_mtime_ns)
        self.assertFalse((target_dir / "antigravity-oauth-token.bak").exists())
        self.assertFalse((target_dir / ".agx-default-account").exists())
        self.assertNotIn(tok_u1, r_keep.stdout + r_keep.stderr)
        self.assertNotIn(tok_u2, r_keep.stdout + r_keep.stderr)

        # 2. Boundary check: remaining == min_pct (10% with --min-pct 10) is still healthy -> keep
        (u1 / "usage.tsv").write_text(f"Gemini Models\tFive Hour\t10%\t{future}\n", encoding="utf-8")
        r_bound = self.run_agx(["sync-default", "--min-pct", "10"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_bound.returncode, 0, r_bound.stderr)
        self.assertIn("keep u1", r_bound.stdout)
        self.assertEqual(tok_file.stat().st_ino, st_before.st_ino)

        # 3. --force bypasses sticky debouncing and switches u1 -> u2
        r_force = self.run_agx(["sync-default", "--force"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_force.returncode, 0, r_force.stderr)
        self.assertIn("switch u1 -> u2", r_force.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_u2)
        self.assertEqual((target_dir / "antigravity-oauth-token.bak").read_text(encoding="utf-8"), tok_u1)

        # 4. When all Ultra unavailable, p1 (Pro 50%) stays sticky no-op against p2 (Pro 95%)
        tok_file.write_text(tok_p1, encoding="utf-8")
        (target_dir / "antigravity-oauth-token.bak").unlink()
        st_p1 = tok_file.stat()
        r_pro_keep = self.run_agx(
            ["sync-default"],
            {"AGYX_DEFAULT_CLI_DIR": str(target_dir), "AGYX_EXCLUDE_ACCOUNTS": "u1,u2"},
        )
        self.assertEqual(r_pro_keep.returncode, 0, r_pro_keep.stderr)
        self.assertIn("keep p1", r_pro_keep.stdout)
        self.assertEqual(tok_file.stat().st_ino, st_p1.st_ino)
        self.assertEqual(tok_file.stat().st_mtime_ns, st_p1.st_mtime_ns)

    def test_sync_default_switch_on_unhealthy_and_tier_recovery(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_u1 = "fake-token-ultra-main"
        tok_p1 = "fake-token-pro-fallback"
        u1 = make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "9%", future)],
            token_text=tok_u1,
        )
        make_account(
            self.pool,
            "p1",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "80%", future)],
            token_text=tok_p1,
        )
        target_dir = self.tmp / "default_cli_switch"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"

        # 1. Low quota (< 10%) triggers Ultra -> Pro
        tok_file.write_text(tok_u1, encoding="utf-8")
        r_low = self.run_agx(["sync-default", "--min-pct", "10"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_low.returncode, 0, r_low.stderr)
        self.assertIn("switch u1 -> p1", r_low.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_p1)

        # 2. While parked on Pro, Ultra still at 9% (< 10%) -> keep p1 (no bounce)
        r_stay = self.run_agx(["sync-default", "--min-pct", "10"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_stay.returncode, 0, r_stay.stderr)
        self.assertIn("keep p1", r_stay.stdout)

        # 3. Ultra recovers to 80% -> automatic tier recovery Pro -> Ultra
        (u1 / "usage.tsv").write_text(f"Gemini Models\tFive Hour\t80%\t{future}\n", encoding="utf-8")
        r_up = self.run_agx(["sync-default", "--min-pct", "10"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_up.returncode, 0, r_up.stderr)
        self.assertIn("switch p1 -> u1", r_up.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_u1)

        # 4. 429 cooldown on u1 -> switches u1 -> p1
        (u1 / "last_429.gemini").write_text(f"{int(time.time())}\n", encoding="utf-8")
        r_cd = self.run_agx(["sync-default"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_cd.returncode, 0, r_cd.stderr)
        self.assertIn("switch u1 -> p1", r_cd.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_p1)
        (u1 / "last_429.gemini").unlink()

        # 5. bad:* status on u1 -> switches u1 -> p1
        tok_file.write_text(tok_u1, encoding="utf-8")
        (u1 / "status").write_text("bad:无有效许可:2026-12-04T00:00:00+0800\n", encoding="utf-8")
        r_bad = self.run_agx(["sync-default"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_bad.returncode, 0, r_bad.stderr)
        self.assertIn("switch u1 -> p1", r_bad.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_p1)

        # 6. Manual token drift (hash mismatch despite stale .agx-default-account marker) -> switches to p1
        (target_dir / ".agx-default-account").write_text("account=p1\nupdated_at=2026-01-01\n", encoding="utf-8")
        tok_file.write_text("fake-token-manual-drift", encoding="utf-8")
        r_drift = self.run_agx(["sync-default"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_drift.returncode, 0, r_drift.stderr)
        self.assertIn("switch unknown -> p1", r_drift.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_p1)

    def test_sync_default_never_fall_to_free_preserves_existing(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_orig = "fake-token-existing-preserve"
        tok_free = "fake-token-free-only"
        make_account(
            self.pool,
            "u_bad",
            plan="Google AI Ultra",
            status="bad:无有效许可:2026-12-04T00:00:00+0800",
            token_text="fake-token-ubad",
        )
        make_account(
            self.pool,
            "p_low",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "5%", future)],
            token_text="fake-token-plow",
        )
        make_account(
            self.pool,
            "f_free",
            plan="Google AI Free",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            token_text=tok_free,
        )
        make_account(
            self.pool,
            "u_unk",
            plan="",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            token_text="fake-token-unk",
        )

        target_dir = self.tmp / "default_cli_nofree"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"
        tok_file.write_text(tok_orig, encoding="utf-8")
        tok_file.chmod(0o600)
        st_before = tok_file.stat()

        # 1. Default policy refuses Free and Unknown, exits non-zero, preserves original token untouched
        r_no = self.run_agx(["sync-default"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertNotEqual(r_no.returncode, 0)
        self.assertIn("无可用合规兼容账号", r_no.stderr)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_orig)
        self.assertEqual(tok_file.stat().st_ino, st_before.st_ino)
        self.assertFalse((target_dir / "antigravity-oauth-token.bak").exists())
        self.assertNotIn(tok_orig, r_no.stdout + r_no.stderr)
        self.assertNotIn(tok_free, r_no.stdout + r_no.stderr)

        # 2. --json returns structured no-candidate with non-zero exit
        r_json = self.run_agx(["sync-default", "--json"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertNotEqual(r_json.returncode, 0)
        data = json.loads(r_json.stdout)
        self.assertEqual(data["action"], "no-candidate")
        self.assertFalse(data["changed"])
        self.assertIsNone(data["target"])
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_orig)

        # 3. Pool PAUSED refuses to modify existing token
        (self.pool / "PAUSED").write_text("manual pause\n", encoding="utf-8")
        r_paused = self.run_agx(["sync-default", "--allow-free"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertNotEqual(r_paused.returncode, 0)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_orig)
        (self.pool / "PAUSED").unlink()

        # 4. Explicit --allow-free switches to f_free (still never picks unknown)
        r_af = self.run_agx(["sync-default", "--allow-free"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r_af.returncode, 0, r_af.stderr)
        self.assertIn("switch unknown -> f_free", r_af.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_free)

    def test_sync_default_resolver_guard_excludes_patched_accounts(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_patched = "fake-token-ultra-patched"
        tok_pro = "fake-token-pro-standard"
        make_account(
            self.pool,
            "u_patched",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            token_text=tok_patched,
        )
        make_account(
            self.pool,
            "p_std",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "80%", future)],
            token_text=tok_pro,
        )

        patched_bin = self.tmp / "agy-patched-only"
        write_executable(patched_bin, "#!/usr/bin/env bash\necho patched\n")
        # Create a symlink pointing to fake_agy to verify realpath normalization treats equivalent paths as compatible
        std_symlink = self.tmp / "agy-std-link"
        std_symlink.symlink_to(self.fake_agy)

        resolver = self.tmp / "sync_resolver"
        write_executable(
            resolver,
            f"""#!/usr/bin/env bash
if [ "$1" = "u_patched" ]; then
    printf '%s\\n' {str(patched_bin)!r}
else
    printf '%s\\n' {str(std_symlink)!r}
fi
""",
        )

        target_dir = self.tmp / "default_cli_resolver"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"
        # Start with u_patched currently installed as default token -> must switch away to p_std!
        tok_file.write_text(tok_patched, encoding="utf-8")

        env_res = {
            "AGYX_DEFAULT_CLI_DIR": str(target_dir),
            "AGYX_AGY_BIN": str(self.fake_agy),
            "AGYX_AGY_RESOLVER": str(resolver),
        }
        r1 = self.run_agx(["sync-default"], env_res)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("switch u_patched -> p_std", r1.stdout)
        self.assertIn("u_patched", r1.stderr)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_pro)

        # JSON output reports excluded_resolver cleanly
        r_keep_json = self.run_agx(["sync-default", "--json"], env_res)
        self.assertEqual(r_keep_json.returncode, 0, r_keep_json.stderr)
        j = json.loads(r_keep_json.stdout)
        self.assertEqual(j["action"], "keep")
        self.assertEqual(j["current"], "p_std")
        self.assertEqual(j["excluded_resolver"], ["u_patched"])

        # Explicit --allow-custom-resolver overrides guard and upgrades to u_patched
        r_allow = self.run_agx(["sync-default", "--allow-custom-resolver"], env_res)
        self.assertEqual(r_allow.returncode, 0, r_allow.stderr)
        self.assertIn("switch p_std -> u_patched", r_allow.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_patched)

    def test_sync_default_dry_run_strict_zero_writes(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_u1 = "fake-token-dry-u1"
        tok_p1 = "fake-token-dry-p1"
        make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            token_text=tok_u1,
        )
        make_account(
            self.pool,
            "p1",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "80%", future)],
            token_text=tok_p1,
        )

        # 1. Nonexistent target dir under 0555 read-only parent -> dry-run succeeds with zero writes
        ro_parent = self.tmp / "ro_sync_parent"
        ro_parent.mkdir()
        ro_target_missing = ro_parent / "never_created_cli"
        ro_parent.chmod(0o555)
        try:
            r_miss = self.run_agx(
                ["sync-default", "--dry-run"],
                {"AGYX_DEFAULT_CLI_DIR": str(ro_target_missing), "AGYX_REFRESH_MIN": "30"},
            )
            self.assertEqual(r_miss.returncode, 0, r_miss.stderr)
            self.assertIn("[dry-run] switch unknown -> u1", r_miss.stdout)
            self.assertFalse(ro_target_missing.exists())
        finally:
            ro_parent.chmod(0o755)

        # 2. Existing 0555 read-only target dir with p1 token -> dry-run plans Pro -> Ultra with zero writes
        ro_dir = self.tmp / "ro_sync_dir"
        ro_dir.mkdir()
        ro_tok = ro_dir / "antigravity-oauth-token"
        ro_tok.write_text(tok_p1, encoding="utf-8")
        ro_tok.chmod(0o444)
        st_before = ro_tok.stat()
        ro_dir.chmod(0o555)
        try:
            r_ro = self.run_agx(
                ["sync-default", "--dry-run", "--json"],
                {"AGYX_DEFAULT_CLI_DIR": str(ro_dir), "AGYX_REFRESH_MIN": "30"},
            )
            self.assertEqual(r_ro.returncode, 0, r_ro.stderr)
            data = json.loads(r_ro.stdout)
            self.assertEqual(data["action"], "switch")
            self.assertTrue(data["dry_run"])
            self.assertFalse(data["changed"])
            self.assertEqual(data["current"], "p1")
            self.assertEqual(data["target"], "u1")
            self.assertEqual([p.name for p in ro_dir.iterdir()], ["antigravity-oauth-token"])
            self.assertEqual(ro_tok.stat().st_mtime_ns, st_before.st_mtime_ns)
            self.assertEqual(ro_tok.read_text(encoding="utf-8"), tok_p1)
            self.assertNotIn(tok_u1, r_ro.stdout + r_ro.stderr)
            self.assertNotIn(tok_p1, r_ro.stdout + r_ro.stderr)
        finally:
            ro_dir.chmod(0o755)
            ro_tok.chmod(0o600)

    def test_sync_default_atomic_0600_backup_and_no_token_leak(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_old = "FAKE-SECRET-TOKEN-OLD-7773-NO-NEWLINE"
        tok_u1 = "FAKE-SECRET-TOKEN-ULTRA-9991-EXACT-BYTES"
        make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "90%", future)],
            token_text=tok_u1,
        )

        target_dir = self.tmp / "default_cli_atomic"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"
        tok_file.write_text(tok_old, encoding="utf-8")
        tok_file.chmod(0o644)

        r = self.run_agx(["sync-default", "--json"], {"AGYX_DEFAULT_CLI_DIR": str(target_dir)})
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["action"], "switch")
        self.assertTrue(data["changed"])
        self.assertEqual(data["target"], "u1")

        # Exact raw bytes & strict 0600 permissions on token, backup, and metadata
        self.assertEqual(tok_file.read_bytes(), tok_u1.encode("utf-8"))
        self.assertEqual(stat.S_IMODE(tok_file.stat().st_mode), 0o600)

        bak_file = target_dir / "antigravity-oauth-token.bak"
        self.assertTrue(bak_file.is_file())
        self.assertEqual(bak_file.read_bytes(), tok_old.encode("utf-8"))
        self.assertEqual(stat.S_IMODE(bak_file.stat().st_mode), 0o600)

        meta_file = target_dir / ".agx-default-account"
        self.assertTrue(meta_file.is_file())
        self.assertEqual(stat.S_IMODE(meta_file.stat().st_mode), 0o600)
        meta_txt = meta_file.read_text(encoding="utf-8")
        self.assertIn("account=u1", meta_txt)
        self.assertIn("updated_at=", meta_txt)
        self.assertNotIn(tok_u1, meta_txt)
        self.assertNotIn(tok_old, meta_txt)

        # No leftover temp files
        self.assertEqual(list(target_dir.glob(".*.tmp.*")), [])

        # Zero plaintext token leakage across stdout/stderr
        for secret in (tok_old, tok_u1):
            self.assertNotIn(secret, r.stdout)
            self.assertNotIn(secret, r.stderr)

        # Directory target guard: if antigravity-oauth-token is a directory, fail cleanly
        dir_conflict = self.tmp / "default_cli_dir_conflict"
        (dir_conflict / "antigravity-oauth-token").mkdir(parents=True)
        r_dir = self.run_agx(["sync-default"], {"AGYX_DEFAULT_CLI_DIR": str(dir_conflict)})
        self.assertNotEqual(r_dir.returncode, 0)
        self.assertTrue((dir_conflict / "antigravity-oauth-token").is_dir())
        self.assertEqual(list(dir_conflict.glob(".*.tmp.*")), [])

    def test_sync_default_resolver_fail_closed_edge_cases(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_u_err = "fake-token-ultra-res-err"
        tok_u_empty = "fake-token-ultra-res-empty"
        tok_p_std = "fake-token-pro-res-std"
        make_account(
            self.pool,
            "u_err",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "100%", future)],
            token_text=tok_u_err,
        )
        make_account(
            self.pool,
            "u_empty",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "95%", future)],
            token_text=tok_u_empty,
        )
        make_account(
            self.pool,
            "p_std",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "80%", future)],
            token_text=tok_p_std,
        )

        target_dir = self.tmp / "default_cli_res_fail_closed"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"
        tok_file.write_text(tok_u_err, encoding="utf-8")
        tok_file.chmod(0o600)

        # 1. Nonexistent AGYX_AGY_RESOLVER -> strict fail-closed excludes all accounts, preserves token
        r_missing = self.run_agx(
            ["sync-default", "--json"],
            {
                "AGYX_DEFAULT_CLI_DIR": str(target_dir),
                "AGYX_AGY_BIN": str(self.fake_agy),
                "AGYX_AGY_RESOLVER": str(self.tmp / "no_such_resolver"),
            },
        )
        self.assertNotEqual(r_missing.returncode, 0)
        j_miss = json.loads(r_missing.stdout)
        self.assertEqual(j_miss["action"], "no-candidate")
        self.assertEqual(set(j_miss["excluded_resolver"]), {"u_err", "u_empty", "p_std"})
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_u_err)

        # 2. Non-executable AGYX_AGY_RESOLVER -> strict fail-closed excludes all accounts, preserves token
        non_exec = self.tmp / "non_exec_resolver"
        non_exec.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' {str(self.fake_agy)!r}\n", encoding="utf-8")
        non_exec.chmod(0o644)
        r_noexec = self.run_agx(
            ["sync-default", "--json"],
            {
                "AGYX_DEFAULT_CLI_DIR": str(target_dir),
                "AGYX_AGY_BIN": str(self.fake_agy),
                "AGYX_AGY_RESOLVER": str(non_exec),
            },
        )
        self.assertNotEqual(r_noexec.returncode, 0)
        j_noexec = json.loads(r_noexec.stdout)
        self.assertEqual(j_noexec["action"], "no-candidate")
        self.assertEqual(set(j_noexec["excluded_resolver"]), {"u_err", "u_empty", "p_std"})
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_u_err)

        # 3. Resolver exits non-zero for u_err and outputs empty string for u_empty; p_std resolves to default agy
        flaky_res = self.tmp / "flaky_resolver"
        write_executable(
            flaky_res,
            f"""#!/usr/bin/env bash
case "$1" in
    u_err) exit 7 ;;
    u_empty) printf '   \\n' ; exit 0 ;;
    *) printf '%s\\n' {str(self.fake_agy)!r} ;;
esac
""",
        )
        env_flaky = {
            "AGYX_DEFAULT_CLI_DIR": str(target_dir),
            "AGYX_AGY_BIN": str(self.fake_agy),
            "AGYX_AGY_RESOLVER": str(flaky_res),
        }

        # Current is u_err (non-zero resolver exit) -> must switch away to p_std
        r_err = self.run_agx(["sync-default", "--json"], env_flaky)
        self.assertEqual(r_err.returncode, 0, r_err.stderr)
        j_err = json.loads(r_err.stdout)
        self.assertEqual(j_err["action"], "switch")
        self.assertEqual(j_err["current"], "u_err")
        self.assertEqual(j_err["target"], "p_std")
        self.assertEqual(set(j_err["excluded_resolver"]), {"u_err", "u_empty"})
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_p_std)

        # Current is u_empty (empty stdout from resolver) -> must fail-closed & switch away to p_std
        tok_file.write_text(tok_u_empty, encoding="utf-8")
        r_emp = self.run_agx(["sync-default", "--json"], env_flaky)
        self.assertEqual(r_emp.returncode, 0, r_emp.stderr)
        j_emp = json.loads(r_emp.stdout)
        self.assertEqual(j_emp["action"], "switch")
        self.assertEqual(j_emp["current"], "u_empty")
        self.assertEqual(j_emp["target"], "p_std")
        self.assertEqual(set(j_emp["excluded_resolver"]), {"u_err", "u_empty"})
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_p_std)

    def test_sync_default_keep_zero_writes_fresh_cache_and_no_refresh(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_u1 = "fake-token-zero-write-u1"
        tok_u2 = "fake-token-zero-write-u2"
        u1 = make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "60%", future)],
            last_used=200,
            token_text=tok_u1,
        )
        u2 = make_account(
            self.pool,
            "u2",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "95%", future)],
            last_used=100,
            token_text=tok_u2,
        )

        # Sentinel fake agy that fails loudly if refresh ever executes
        sentinel_marker = self.tmp / "agy_invoked"
        sentinel_agy = self.tmp / "sentinel_agy"
        write_executable(
            sentinel_agy,
            f"#!/usr/bin/env bash\necho invoked > {str(sentinel_marker)!r}\nexit 0\n",
        )

        target_dir = self.tmp / "default_cli_keep_ro"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"
        tok_file.write_text(tok_u1, encoding="utf-8")
        tok_file.chmod(0o600)

        def snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
            snap: dict[str, tuple[int, int]] = {}
            for p in sorted(root.rglob("*")):
                st = p.lstat()
                snap[str(p.relative_to(root))] = (st.st_ino, st.st_mtime_ns)
            return snap

        # 1. Default AGYX_REFRESH_MIN=30 (env unset) with fresh cache (< 30m) -> strict zero writes in BOTH pool and target_dir
        env_default_30 = self.base_env(
            {"AGYX_DEFAULT_CLI_DIR": str(target_dir), "AGYX_AGY": str(sentinel_agy)}
        )
        env_default_30.pop("AGYX_REFRESH_MIN", None)
        snap_pool_before = snapshot_tree(self.pool)
        snap_tgt_before = snapshot_tree(target_dir)

        target_dir.chmod(0o555)
        try:
            r_fresh = subprocess.run(
                ["bash", str(AGX_BIN), "sync-default"],
                env=env_default_30,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(r_fresh.returncode, 0, r_fresh.stderr)
            self.assertIn("keep u1", r_fresh.stdout)
            self.assertFalse(sentinel_marker.exists(), "fresh cache should not invoke agy refresh")
            self.assertEqual(snapshot_tree(self.pool), snap_pool_before)
            self.assertEqual(snapshot_tree(target_dir), snap_tgt_before)
        finally:
            target_dir.chmod(0o700)

        # 2. Stale cache (2h old) + --no-refresh (even with AGYX_REFRESH_MIN=30) -> strict zero writes in BOTH pool and target_dir
        old_ts = time.time() - 7200
        for acc_p in (u1, u2):
            os.utime(acc_p / "usage.tsv", (old_ts, old_ts))
        snap_pool_stale = snapshot_tree(self.pool)
        snap_tgt_stale = snapshot_tree(target_dir)

        target_dir.chmod(0o555)
        try:
            r_noref = self.run_agx(
                ["sync-default", "--no-refresh"],
                {
                    "AGYX_DEFAULT_CLI_DIR": str(target_dir),
                    "AGYX_AGY": str(sentinel_agy),
                    "AGYX_REFRESH_MIN": "30",
                },
            )
            self.assertEqual(r_noref.returncode, 0, r_noref.stderr)
            self.assertIn("keep u1", r_noref.stdout)
            self.assertFalse(sentinel_marker.exists(), "--no-refresh must not invoke agy refresh")
            self.assertEqual(snapshot_tree(self.pool), snap_pool_stale)
            self.assertEqual(snapshot_tree(target_dir), snap_tgt_stale)
        finally:
            target_dir.chmod(0o700)

        # 3. Stale cache without --no-refresh -> target_dir STILL strictly zero-write on keep (0555 target_dir succeeds)
        target_dir.chmod(0o555)
        try:
            r_keep_ro = self.run_agx(
                ["sync-default"],
                {
                    "AGYX_DEFAULT_CLI_DIR": str(target_dir),
                    "AGYX_REFRESH_MIN": "30",
                },
            )
            self.assertEqual(r_keep_ro.returncode, 0, r_keep_ro.stderr)
            self.assertIn("keep u1", r_keep_ro.stdout)
            self.assertEqual(snapshot_tree(target_dir), snap_tgt_stale)
        finally:
            target_dir.chmod(0o700)

    def test_sync_default_refuses_all_symlinks_on_token_bak_meta(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_u1 = "fake-token-symlink-guard-u1"
        tok_outside = "OUTSIDE-SECRET-NEVER-READ-OR-OVERWRITE"
        make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "95%", future)],
            token_text=tok_u1,
        )

        outside_file = self.tmp / "outside_secret_file"
        outside_file.write_text(tok_outside, encoding="utf-8")
        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        dangling_target = self.tmp / "never_created_symlink_target"

        cases = [
            ("normal_file", outside_file),
            ("dangling", dangling_target),
            ("directory", outside_dir),
        ]
        target_names = [
            "antigravity-oauth-token",
            "antigravity-oauth-token.bak",
            ".agx-default-account",
        ]

        for tname in target_names:
            for kind, link_dst in cases:
                with self.subTest(path=tname, symlink_kind=kind):
                    tdir = self.tmp / f"sym_{tname.replace('.', '_')}_{kind}"
                    tdir.mkdir(mode=0o700)
                    # Put a valid non-matching token on disk when testing .bak or .agx-default-account so switch would otherwise write
                    if tname != "antigravity-oauth-token":
                        (tdir / "antigravity-oauth-token").write_text("fake-token-existing-other", encoding="utf-8")
                    link_path = tdir / tname
                    link_path.symlink_to(link_dst)

                    r = self.run_agx(["sync-default", "--json"], {"AGYX_DEFAULT_CLI_DIR": str(tdir)})
                    self.assertNotEqual(r.returncode, 0, f"symlink {tname} ({kind}) must be rejected")
                    data = json.loads(r.stdout)
                    self.assertEqual(data["action"], "error")
                    self.assertFalse(data["changed"])
                    self.assertTrue(link_path.is_symlink(), f"symlink {tname} ({kind}) must not be overwritten")
                    self.assertEqual(outside_file.read_text(encoding="utf-8"), tok_outside)
                    self.assertFalse(dangling_target.exists())
                    self.assertEqual(list(outside_dir.iterdir()), [])
                    self.assertEqual(list(tdir.glob(".*.tmp.*")), [])
                    self.assertNotIn(tok_outside, r.stdout + r.stderr)
                    self.assertNotIn(tok_u1, r.stdout + r.stderr)

    def test_sync_default_min_pct_validation_and_json_format(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_u1 = "fake-token-minpct-u1"
        tok_orig = "fake-token-minpct-orig"
        make_account(
            self.pool,
            "u1",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "80%", future)],
            token_text=tok_u1,
        )

        target_dir = self.tmp / "default_cli_minpct_val"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"
        tok_file.write_text(tok_orig, encoding="utf-8")
        st_before = tok_file.stat()

        # All invalid --min-pct inputs must fail BEFORE any disk writes (including 1e1 with --json)
        invalid_invocations: list[tuple[list[str], dict[str, str]]] = [
            (["sync-default", "--min-pct", "1e1", "--json"], {}),
            (["sync-default", "--min-pct=1E2", "--json"], {}),
            (["sync-default", "--min-pct", "-1", "--json"], {}),
            (["sync-default", "--min-pct=-5", "--json"], {}),
            (["sync-default", "--min-pct", "101", "--json"], {}),
            (["sync-default", "--min-pct", "100.1", "--json"], {}),
            (["sync-default", "--min-pct", "abc", "--json"], {}),
            (["sync-default", "--min-pct", "nan", "--json"], {}),
            (["sync-default", "--min-pct", "10.", "--json"], {}),
            (["sync-default", "--min-pct", ".5", "--json"], {}),
            (["sync-default", "--min-pct=", "--json"], {}),
            (["sync-default", "--min-pct"], {}),
            (["sync-default", "--min-pct", "--dry-run"], {}),
            (["sync-default", "--json"], {"AGYX_SYNC_DEFAULT_MIN_PCT": "1e1"}),
        ]
        for args, extra in invalid_invocations:
            with self.subTest(args=args, extra=extra):
                env = {"AGYX_DEFAULT_CLI_DIR": str(target_dir), **extra}
                r = self.run_agx(args, env)
                self.assertNotEqual(r.returncode, 0, f"expected rejection for {args} {extra}")
                self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_orig)
                self.assertEqual(tok_file.stat().st_ino, st_before.st_ino)
                self.assertFalse((target_dir / "antigravity-oauth-token.bak").exists())
                self.assertFalse((target_dir / ".agx-default-account").exists())

        # Valid decimal values serialize cleanly in JSON without guessing int() by dot presence
        for raw_val, expected in [("0", 0), ("0.0", 0), ("10", 10), ("10.5", 10.5), ("100", 100)]:
            with self.subTest(valid_min_pct=raw_val):
                r_ok = self.run_agx(
                    ["sync-default", "--dry-run", "--min-pct", raw_val, "--json"],
                    {"AGYX_DEFAULT_CLI_DIR": str(target_dir)},
                )
                # For 100, u1 (80%) is below 100 -> no-candidate (rc=1), still valid JSON with min_pct=100
                data = json.loads(r_ok.stdout)
                self.assertEqual(data["min_pct"], expected)
                self.assertIs(type(data["min_pct"]), type(expected))

    def test_sync_default_strict_lt_min_pct_and_env_isolation(self) -> None:
        future = "2099-01-01T00:00:00Z"
        tok_u0 = "fake-token-ultra-zero-pct"
        tok_p90 = "fake-token-pro-ninety-pct"
        u0 = make_account(
            self.pool,
            "u0",
            plan="Google AI Ultra",
            usage_rows=[("Gemini Models", "Five Hour", "0%", future)],
            token_text=tok_u0,
        )
        make_account(
            self.pool,
            "p90",
            plan="Google AI Pro",
            usage_rows=[("Gemini Models", "Five Hour", "90%", future)],
            token_text=tok_p90,
        )

        target_dir = self.tmp / "default_cli_minpct_boundary"
        target_dir.mkdir(mode=0o700)
        tok_file = target_dir / "antigravity-oauth-token"

        # 1. --min-pct 0: 0% non-exhausted/non-cooldown Ultra satisfies 0 >= 0, even when host AGYX_MIN_PCT=50
        r_pick0 = self.run_agx(
            ["sync-default", "--min-pct", "0"],
            {"AGYX_DEFAULT_CLI_DIR": str(target_dir), "AGYX_MIN_PCT": "50"},
        )
        self.assertEqual(r_pick0.returncode, 0, r_pick0.stderr)
        self.assertIn("switch unknown -> u0", r_pick0.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_u0)

        # Keep u0 at 0% with --min-pct 0 even under host AGYX_MIN_PCT=50
        r_keep0 = self.run_agx(
            ["sync-default", "--min-pct", "0"],
            {"AGYX_DEFAULT_CLI_DIR": str(target_dir), "AGYX_MIN_PCT": "50"},
        )
        self.assertEqual(r_keep0.returncode, 0, r_keep0.stderr)
        self.assertIn("keep u0", r_keep0.stdout)

        # 2. Default sync-default (min_pct=10) ignores higher host AGYX_MIN_PCT=50
        (u0 / "usage.tsv").write_text(f"Gemini Models\tFive Hour\t20%\t{future}\n", encoding="utf-8")
        r_env_iso = self.run_agx(
            ["sync-default"],
            {"AGYX_DEFAULT_CLI_DIR": str(target_dir), "AGYX_MIN_PCT": "50"},
        )
        self.assertEqual(r_env_iso.returncode, 0, r_env_iso.stderr)
        self.assertIn("keep u0", r_env_iso.stdout)

        # Also when switching from unknown with default min_pct=10 under host AGYX_MIN_PCT=50 -> picks u0 (20% >= 10%)
        tok_file.write_text("fake-token-unknown-trigger", encoding="utf-8")
        r_env_sw = self.run_agx(
            ["sync-default"],
            {"AGYX_DEFAULT_CLI_DIR": str(target_dir), "AGYX_MIN_PCT": "50"},
        )
        self.assertEqual(r_env_sw.returncode, 0, r_env_sw.stderr)
        self.assertIn("switch unknown -> u0", r_env_sw.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_u0)

        # 3. Fractional strict < boundary: 10.5% with --min-pct 10.5 keeps; 10.4% switches to p90
        (u0 / "usage.tsv").write_text(f"Gemini Models\tFive Hour\t10.5%\t{future}\n", encoding="utf-8")
        r_frac_eq = self.run_agx(
            ["sync-default", "--min-pct", "10.5"],
            {"AGYX_DEFAULT_CLI_DIR": str(target_dir)},
        )
        self.assertEqual(r_frac_eq.returncode, 0, r_frac_eq.stderr)
        self.assertIn("keep u0", r_frac_eq.stdout)

        (u0 / "usage.tsv").write_text(f"Gemini Models\tFive Hour\t10.4%\t{future}\n", encoding="utf-8")
        r_frac_lt = self.run_agx(
            ["sync-default", "--min-pct", "10.5"],
            {"AGYX_DEFAULT_CLI_DIR": str(target_dir)},
        )
        self.assertEqual(r_frac_lt.returncode, 0, r_frac_lt.stderr)
        self.assertIn("switch u0 -> p90", r_frac_lt.stdout)
        self.assertEqual(tok_file.read_text(encoding="utf-8"), tok_p90)


class AgxCompanionToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agx_tools_test_"))

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_agx_web_bind_guard_and_token_auth(self) -> None:
        real_home = self.tmp / "home"
        real_home.mkdir()
        pool = self.tmp / "pool"
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(real_home),
            "AGYX_REAL_HOME": str(real_home),
            "AGYX_ROOT": str(pool),
            "AGX_WEB_HOST": "0.0.0.0",
        }
        r_refuse = subprocess.run(
            ["python3", str(AGX_WEB_BIN)],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(r_refuse.returncode, 0)

        # Pick an ephemeral localhost port and verify token auth
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        env["AGX_WEB_HOST"] = "127.0.0.1"
        env["AGX_WEB_PORT"] = str(port)
        proc = subprocess.Popen(
            ["python3", str(AGX_WEB_BIN)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            tok_file = pool / "web.token"
            for _ in range(40):
                if tok_file.is_file():
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                            break
                    except OSError:
                        pass
                time.sleep(0.1)
            self.assertTrue(tok_file.is_file(), "web.token not created")
            token = tok_file.read_text(encoding="utf-8").strip()

            # Without token -> 401
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/pool", timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            # With X-AGX-Token -> 200 JSON
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/pool",
                headers={"X-AGX-Token": token},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("accounts", data)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_kaboo_sync(self) -> None:
        real_home = self.tmp / "home"
        pool = self.tmp / "pool"
        acc = make_account(pool, "acct1")
        conv = acc / "home" / ".gemini" / "antigravity-cli" / "conversations"
        (conv / "aaa.db").write_text("db", encoding="utf-8")
        (conv / "aaa.db-wal").write_text("wal", encoding="utf-8")

        target = real_home / ".gemini" / "antigravity-cli" / "conversations"
        target.mkdir(parents=True)
        # Existing real file must NOT be overwritten
        (target / "keep_real.db").write_text("real", encoding="utf-8")
        # Stale dangling pool symlink must be removed
        (target / "stale.db").symlink_to(pool / "accounts" / "old" / "home" / ".gemini" / "antigravity-cli" / "conversations" / "stale.db")

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(real_home),
            "AGYX_REAL_HOME": str(real_home),
            "AGYX_ROOT": str(pool),
        }
        r = subprocess.run(["python3", str(KABOO_SYNC_BIN)], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((target / "aaa.db").is_symlink())
        self.assertTrue((target / "aaa.db-wal").is_symlink())
        self.assertFalse((target / "stale.db").exists() or (target / "stale.db").is_symlink())
        self.assertFalse((target / "keep_real.db").is_symlink())
        self.assertEqual((target / "keep_real.db").read_text(encoding="utf-8"), "real")

    def test_statusline_tps_and_degradation(self) -> None:
        acct_home = self.tmp / "acct_home"
        cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        # Place transcript in antigravity-cli/brain while payload passes antigravity/brain (mimics real agy bug)
        t_dir = acct_home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
        t_dir.mkdir(parents=True)
        t_real = t_dir / "transcript.jsonl"
        t_real.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-11-26T10:00:00.000Z",
                            "output_tokens": 200,
                        }
                    ),
                    json.dumps(
                        {
                            "type": "GENERIC",
                            "source": "MODEL",
                            "created_at": "2026-11-26T10:00:04.000Z",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        t_passed = acct_home / ".gemini" / "antigravity" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        payload = {
            "model": {"display_name": "Gemini 4 Neon"},
            "workspace": {"current_dir": str(self.tmp)},
            "context_window": {
                "used_percentage": 25,
                "current_usage": {"input_tokens": 5000, "cache_read_input_tokens": 1000, "output_tokens": 200},
                "context_window_size": 1000000,
            },
            "transcript_path": str(t_passed),
            "antigravity": {"plan_tier": "Google AI Ultra"},
        }
        r = subprocess.run(
            ["bash", str(STATUSLINE_SH)],
            input=json.dumps(payload),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(acct_home)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Gemini 4 Neon", r.stdout)
        self.assertIn("TPS", r.stdout)

        # Corrupt transcript degrades silently
        t_real.write_text("{not-json\n", encoding="utf-8")
        r_bad = subprocess.run(
            ["bash", str(STATUSLINE_SH)],
            input=json.dumps(payload),
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(acct_home)},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r_bad.returncode, 0, r_bad.stderr)
        self.assertIn("Gemini 4 Neon", r_bad.stdout)
        self.assertNotIn("TPS", r_bad.stdout)

    def test_install_and_uninstall_isolated(self) -> None:
        fake_home = self.tmp / "install_home"
        fake_home.mkdir()
        hooks_json = fake_home / ".gemini" / "config" / "hooks.json"
        hooks_json.parent.mkdir(parents=True, exist_ok=True)
        existing_custom = {"custom-hook": {"PreInvocation": [{"type": "command", "command": "echo ok"}]}}
        hooks_json.write_text(json.dumps(existing_custom) + "\n", encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(fake_home)}

        r_in = subprocess.run(["bash", str(INSTALL_SH), "--all"], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r_in.returncode, 0, r_in.stderr)
        for rel in (
            ".local/bin/agx",
            ".local/bin/agyx",
            ".local/bin/agx-tui",
            ".local/bin/agx-web",
            ".local/bin/agx-appeal-watch",
            ".local/bin/agx-kaboo-sync",
            ".gemini/config/statusline.sh",
            ".gemini/config/title.sh",
            ".gemini/config/hooks/rehydrate_after_compact.py",
            ".gemini/config/hooks/silent_turn_nudge.py",
        ):
            p = fake_home / rel
            self.assertTrue(p.is_symlink(), f"missing symlink {rel}")
        self.assertTrue((fake_home / ".config" / "agx" / "config.env").is_file())

        merged = json.loads(hooks_json.read_text(encoding="utf-8"))
        self.assertEqual(merged.get("custom-hook"), existing_custom["custom-hook"])
        self.assertIn("post-compact-rehydrate", merged)
        self.assertIn("silent-turn-nudge", merged)

        r_un = subprocess.run(["bash", str(INSTALL_SH), "--uninstall"], env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(r_un.returncode, 0, r_un.stderr)
        for rel in (
            ".local/bin/agx",
            ".local/bin/agyx",
            ".local/bin/agx-tui",
            ".gemini/config/statusline.sh",
            ".gemini/config/hooks/rehydrate_after_compact.py",
            ".gemini/config/hooks/silent_turn_nudge.py",
        ):
            p = fake_home / rel
            self.assertFalse(p.exists() or p.is_symlink(), f"not removed: {rel}")
        after_un = json.loads(hooks_json.read_text(encoding="utf-8"))
        self.assertEqual(after_un.get("custom-hook"), existing_custom["custom-hook"])
        self.assertNotIn("post-compact-rehydrate", after_un)
        self.assertNotIn("silent-turn-nudge", after_un)
        # Uninstall keeps user config.env intact
        self.assertTrue((fake_home / ".config" / "agx" / "config.env").is_file())

    def test_preinvocation_hooks_contract(self) -> None:
        conv_dir = self.tmp / "brain" / "11111111-2222-3333-4444-555555555555" / ".system_generated" / "logs"
        conv_dir.mkdir(parents=True)
        t_compact = conv_dir / "transcript.jsonl"
        t_full = conv_dir / "transcript_full.jsonl"
        rows = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>Keep this requirement</USER_REQUEST>", "created_at": "2026-12-01T10:00:00Z"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "Working on it.", "created_at": "2026-12-01T10:00:02Z"},
            {"step_index": 2, "type": "CHECKPOINT", "created_at": "2026-12-01T10:00:05Z"},
        ]
        jsonl = "\n".join(json.dumps(r) for r in rows) + "\n"
        t_compact.write_text(jsonl, encoding="utf-8")
        t_full.write_text(jsonl, encoding="utf-8")

        payload = {"conversationId": "11111111-2222-3333-4444-555555555555", "transcriptPath": str(t_compact)}
        r1 = subprocess.run(["python3", str(REHYDRATE_HOOK)], input=json.dumps(payload), capture_output=True, text=True, timeout=10)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        out1 = json.loads(r1.stdout)
        self.assertIn("injectSteps", out1)
        msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[POST-COMPACT REHYDRATION v1 | checkpoint=2]", msg1)
        self.assertIn("Keep this requirement", msg1)

        # Idempotent on same checkpoint
        r2 = subprocess.run(["python3", str(REHYDRATE_HOOK)], input=json.dumps(payload), capture_output=True, text=True, timeout=10)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout), {})

        # Silent nudge hook: triggers after 5 silent tool turns, skips invocationNum=1 and after spoken reply
        t_nudge = conv_dir / "nudge.jsonl"
        nudge_rows = [
            {"step_index": 0, "type": "USER_INPUT", "content": "Run checks", "created_at": "2026-12-01T10:00:00Z"},
        ] + [
            {"step_index": i, "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "read_file"}], "created_at": f"2026-12-01T10:00:0{i}Z"}
            for i in range(1, 6)
        ]
        t_nudge.write_text("\n".join(json.dumps(r) for r in nudge_rows) + "\n", encoding="utf-8")

        n1 = subprocess.run(
            ["python3", str(SILENT_NUDGE_HOOK)],
            input=json.dumps({"invocationNum": 1, "transcriptPath": str(t_nudge)}),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(json.loads(n1.stdout), {})

        n2 = subprocess.run(
            ["python3", str(SILENT_NUDGE_HOOK)],
            input=json.dumps({"invocationNum": 6, "transcriptPath": str(t_nudge)}),
            capture_output=True, text=True, timeout=10,
        )
        out_n2 = json.loads(n2.stdout)
        self.assertIn("injectSteps", out_n2)
        self.assertIn("[进度轻推]", out_n2["injectSteps"][0]["systemMessage"]["systemMessage"])

        # After spoken response, silence counter resets
        nudge_rows.append({"step_index": 6, "type": "PLANNER_RESPONSE", "content": "已更新进度", "created_at": "2026-12-01T10:00:09Z"})
        t_nudge.write_text("\n".join(json.dumps(r) for r in nudge_rows) + "\n", encoding="utf-8")
        n3 = subprocess.run(
            ["python3", str(SILENT_NUDGE_HOOK)],
            input=json.dumps({"invocationNum": 7, "transcriptPath": str(t_nudge)}),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(json.loads(n3.stdout), {})

    def test_no_personal_or_internal_leaks(self) -> None:
        import re

        forbidden_patterns = [
            (r"(?<![A-Za-z0-9_/-])/home/[a-zA-Z][a-zA-Z0-9._-]*", "hardcoded /home/<user> path"),
            (r"(?<![A-Za-z0-9_/-])/Users/[a-zA-Z][a-zA-Z0-9._-]*", "hardcoded /Users/<user> path"),
            (r"\bbyted(ance)?\.(org|net|com)\b", "internal corporate domain"),
            (r"\bdevbox[0-9]+\b", "internal host alias"),
            (r"\b[0-9]{18,20}\b", "hardcoded numeric feed/chat ID"),
        ]
        hits: list[str] = []
        for path in sorted(REPO_ROOT.rglob("*")):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            if path == Path(__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for pat, desc in forbidden_patterns:
                for m in re.finditer(pat, text, flags=re.IGNORECASE):
                    hits.append(f"{path.relative_to(REPO_ROOT)}: {desc} ({m.group(0)})")
        self.assertEqual(hits, [], f"Sensitive/internal patterns found: {hits}")


class AgxPluginLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agx_plugin_test_"))
        self.real_home = self.tmp / "home"
        self.real_home.mkdir()
        self.pool = self.tmp / "pool"
        self.pool.mkdir()
        self.plugin_dir = self.tmp / "plugins"
        self.fake_agy = self.tmp / "fake_agy"
        write_executable(
            self.fake_agy,
            """#!/usr/bin/env bash
set -euo pipefail
printf 'ARGS=%s\\n' "$*"
printf 'CLOUD_CODE_URL=%s\\n' "${CLOUD_CODE_URL:-}"
printf 'NO_PROXY=%s\\n' "${NO_PROXY:-}"
printf 'WRAP_TRACE=%s\\n' "${TEST_WRAP_TRACE:-}"
printf 'RUN_FLAGS=%s\\n' "${AGX_PLUGIN_RUN_FLAGS:-}"
if [ -n "${AGX_KEEPALIVE_STATE_FILE:-}" ] && [ -f "$AGX_KEEPALIVE_STATE_FILE" ]; then
    printf 'STATE_EXISTS=1\\n'
    if [ -n "${TEST_STATUSLINE_SH:-}" ] && [ -f "$TEST_STATUSLINE_SH" ]; then
        sl_out=$(printf '{"session_id":"sess-e2e-1","model":{"display_name":"Gemini 4"},"workspace":{"current_dir":"%s"}}' "$PWD" | bash "$TEST_STATUSLINE_SH" 2>/dev/null || true)
        printf 'STATUSLINE=%s\\n' "$(printf '%s' "$sl_out" | tr '\\n' '|')"
    fi
else
    printf 'STATE_EXISTS=0\\n'
fi
""",
        )
        make_account(self.pool, "acct1", plan="Google AI Pro")

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        e = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.real_home),
            "AGYX_REAL_HOME": str(self.real_home),
            "AGYX_ROOT": str(self.pool),
            "AGYX_PLUGIN_DIR": str(self.plugin_dir),
            "AGYX_AGY": str(self.fake_agy),
            "AGYX_REFRESH_MIN": "0",
            "AGYX_PROXY": "keep",
            "AGYX_QUIET": "1",
        }
        if extra:
            e.update(extra)
        return e

    def run_agx(self, args: list[str], extra_env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(AGX_BIN), *args],
            env=self.env(extra_env),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def make_demo_plugin(self, root: Path, name: str = "demo-plug", run_flags: list[str] | None = None) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        (root / "plugin.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "version": "0.1.0",
                    "defaultEnabled": False,
                    "runFlags": run_flags if run_flags is not None else ["--demo-opt"],
                }
            ),
            encoding="utf-8",
        )
        write_executable(
            root / "commands" / "hello",
            "#!/usr/bin/env bash\nset -euo pipefail\necho \"HELLO_FROM_${AGX_PLUGIN_DIR##*/}:$*\"\n",
        )
        write_executable(
            root / "hooks" / "on_install.sh",
            "#!/usr/bin/env bash\nset -euo pipefail\nprintf 'ran\\n' > \"$AGX_PLUGIN_DIR/.on_install_ran\"\n",
        )
        write_executable(
            root / "hooks" / "wrap_agy",
            f"#!/usr/bin/env bash\nset -euo pipefail\nexport TEST_WRAP_TRACE=\"${{TEST_WRAP_TRACE:+${{TEST_WRAP_TRACE}},}}{name}\"\nexec \"$@\"\n",
        )
        write_executable(
            root / "statusline.d" / "10-demo.sh",
            "#!/usr/bin/env bash\nset -euo pipefail\ncat >/dev/null\nprintf 'demo-badge\\n'\n",
        )
        return root

    def test_zero_plugins_compat_readonly_list_and_zero_business_keywords(self) -> None:
        import re

        # Core agx files must contain zero keepalive/keeper business keywords
        for target in (AGX_BIN, STATUSLINE_SH):
            text = target.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"keepalive|keeper", text, flags=re.IGNORECASE),
                f"{target.name} must remain strictly generic without business keywords",
            )

        # plugin list is strictly read-only when plugin dir does not exist
        fresh_pool = self.tmp / "fresh_pool"
        r_list = self.run_agx(["plugin", "list"], extra_env={"AGYX_ROOT": str(fresh_pool)})
        self.assertEqual(r_list.returncode, 0, r_list.stderr)
        self.assertFalse(self.plugin_dir.exists())
        self.assertFalse(fresh_pool.exists())

        # Zero-plugin run and statusline preserve original behavior
        r_run = self.run_agx(["-a", "acct1", "--safe", "ping"])
        self.assertEqual(r_run.returncode, 0, r_run.stderr)
        self.assertIn("ARGS=ping", r_run.stdout)
        self.assertIn("WRAP_TRACE=\n", r_run.stdout)

        sl = subprocess.run(
            ["bash", str(STATUSLINE_SH)],
            input=json.dumps({"model": {"display_name": "Gemini"}, "workspace": {"current_dir": str(self.tmp)}}),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(sl.returncode, 0, sl.stderr)
        self.assertIn("Gemini", sl.stdout)
        self.assertNotIn("demo-badge", sl.stdout)

    def test_plugin_lifecycle_default_disabled_enable_disable_remove(self) -> None:
        src = self.make_demo_plugin(self.tmp / "src_demo")
        # Even if source erroneously contains .enabled, install must strip it (disabled by default)
        (src / ".enabled").write_text("1\n", encoding="utf-8")

        r_inst = self.run_agx(["plugin", "install", str(src)])
        self.assertEqual(r_inst.returncode, 0, r_inst.stderr)
        installed = self.plugin_dir / "demo-plug"
        self.assertTrue(installed.is_dir())
        self.assertFalse((installed / ".enabled").exists())

        r_list = self.run_agx(["plugin", "list"])
        self.assertEqual(r_list.returncode, 0, r_list.stderr)
        self.assertRegex(r_list.stdout, r"demo-plug\s+disabled")

        # While disabled: wrap_agy, commands/hello, runFlags, and statusline.d are inactive
        r_run_off = self.run_agx(["-a", "acct1", "--safe", "--demo-opt"])
        self.assertEqual(r_run_off.returncode, 0, r_run_off.stderr)
        self.assertIn("ARGS=--demo-opt", r_run_off.stdout)
        self.assertIn("WRAP_TRACE=\n", r_run_off.stdout)
        sl_off = subprocess.run(
            ["bash", str(STATUSLINE_SH)],
            input=json.dumps({"model": {"display_name": "Gemini"}, "workspace": {"current_dir": str(self.tmp)}}),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(sl_off.returncode, 0, sl_off.stderr)
        self.assertNotIn("demo-badge", sl_off.stdout)

        # Enable plugin
        r_en = self.run_agx(["plugin", "enable", "demo-plug"])
        self.assertEqual(r_en.returncode, 0, r_en.stderr)
        self.assertTrue((installed / ".enabled").is_file())
        self.assertTrue((installed / ".on_install_ran").is_file())

        r_cmd = self.run_agx(["hello", "world"])
        self.assertEqual(r_cmd.returncode, 0, r_cmd.stderr)
        self.assertEqual(r_cmd.stdout.strip(), "HELLO_FROM_demo-plug:world")

        r_run_on = self.run_agx(["-a", "acct1", "--safe", "--demo-opt", "task"])
        self.assertEqual(r_run_on.returncode, 0, r_run_on.stderr)
        self.assertIn("ARGS=task", r_run_on.stdout)
        self.assertNotIn("--demo-opt", r_run_on.stdout.splitlines()[0])
        self.assertIn("WRAP_TRACE=demo-plug", r_run_on.stdout)
        self.assertIn("RUN_FLAGS=--demo-opt", r_run_on.stdout)

        sl_on = subprocess.run(
            ["bash", str(STATUSLINE_SH)],
            input=json.dumps({"model": {"display_name": "Gemini"}, "workspace": {"current_dir": str(self.tmp)}}),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(sl_on.returncode, 0, sl_on.stderr)
        self.assertIn("demo-badge", sl_on.stdout)

        # Disable plugin
        r_dis = self.run_agx(["plugin", "disable", "demo-plug"])
        self.assertEqual(r_dis.returncode, 0, r_dis.stderr)
        self.assertFalse((installed / ".enabled").exists())
        r_run_after = self.run_agx(["-a", "acct1", "--safe", "ping"])
        self.assertEqual(r_run_after.returncode, 0, r_run_after.stderr)
        self.assertIn("WRAP_TRACE=\n", r_run_after.stdout)

        # Remove plugin
        r_rm = self.run_agx(["plugin", "remove", "demo-plug"])
        self.assertEqual(r_rm.returncode, 0, r_rm.stderr)
        self.assertFalse(installed.exists())

    def test_plugin_name_security_traversal_and_marketplace_and_git_install(self) -> None:
        sentinel = self.tmp / "do_not_delete"
        sentinel.mkdir()
        (sentinel / "keep.txt").write_text("safe", encoding="utf-8")

        for bad in ("../do_not_delete", "..", ".", "a/b", ".hidden", "-flag"):
            for sub in ("enable", "disable", "remove"):
                r = self.run_agx(["plugin", sub, bad])
                self.assertNotEqual(r.returncode, 0, f"{sub} should reject {bad}")
            r_inst_bad = self.run_agx(["plugin", "install", str(self.tmp), "--name", bad])
            self.assertNotEqual(r_inst_bad.returncode, 0, f"install --name should reject {bad}")
        self.assertTrue((sentinel / "keep.txt").is_file())

        # Reject traversal in plugin.json name
        bad_src = self.tmp / "bad_manifest"
        bad_src.mkdir()
        (bad_src / "plugin.json").write_text(json.dumps({"name": "../escape"}), encoding="utf-8")
        r_bad_m = self.run_agx(["plugin", "install", str(bad_src)])
        self.assertNotEqual(r_bad_m.returncode, 0)

        # Reject traversal in marketplace.json source
        bad_mp = self.tmp / "bad_mp"
        (bad_mp / ".claude-plugin").mkdir(parents=True)
        (bad_mp / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"name": "mp", "plugins": [{"name": "evil", "source": "../../do_not_delete"}]}),
            encoding="utf-8",
        )
        r_bad_mp = self.run_agx(["plugin", "install", str(bad_mp)])
        self.assertNotEqual(r_bad_mp.returncode, 0)

        # Valid marketplace.json install (default disabled)
        good_mp = self.tmp / "good_mp"
        (good_mp / ".claude-plugin").mkdir(parents=True)
        self.make_demo_plugin(good_mp / "subplug", name="mp-plug")
        (good_mp / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"name": "mp", "plugins": [{"name": "mp-plug", "source": "./subplug"}]}),
            encoding="utf-8",
        )
        r_mp = self.run_agx(["plugin", "install", str(good_mp)])
        self.assertEqual(r_mp.returncode, 0, r_mp.stderr)
        self.assertTrue((self.plugin_dir / "mp-plug").is_dir())
        self.assertFalse((self.plugin_dir / "mp-plug" / ".enabled").exists())

        # Local git URL install via file://
        git_src = self.make_demo_plugin(self.tmp / "git_plug_src", name="git-plug")
        subprocess.run(["git", "-C", str(git_src), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_src), "config", "user.name", "Tester"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_src), "config", "user.email", "test@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_src), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(git_src), "commit", "-m", "init"], check=True, capture_output=True)
        r_git = self.run_agx(["plugin", "install", f"file://{git_src}"])
        self.assertEqual(r_git.returncode, 0, r_git.stderr)
        self.assertTrue((self.plugin_dir / "git-plug").is_dir())
        self.assertFalse((self.plugin_dir / "git-plug" / ".enabled").exists())

    def test_multi_wrap_chain_and_double_dash_preservation(self) -> None:
        p1 = self.make_demo_plugin(self.tmp / "p1", name="01-first", run_flags=["--p1-flag"])
        p2 = self.make_demo_plugin(self.tmp / "p2", name="02-second", run_flags=["--p2-flag"])
        for p in (p1, p2):
            self.assertEqual(self.run_agx(["plugin", "install", str(p)]).returncode, 0)
        self.assertEqual(self.run_agx(["plugin", "enable", "01-first"]).returncode, 0)
        self.assertEqual(self.run_agx(["plugin", "enable", "02-second"]).returncode, 0)

        r = self.run_agx(["-a", "acct1", "--safe", "--p1-flag", "--", "--p2-flag"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WRAP_TRACE=01-first,02-second", r.stdout)
        self.assertIn("RUN_FLAGS=--p1-flag", r.stdout)
        self.assertIn("ARGS=-- --p2-flag", r.stdout)

    def test_e2e_standalone_keepalive_plugin_opt_in_double_guard(self) -> None:
        import re

        # Locate sibling standalone agx-keepalive repository without hardcoding user paths
        candidates = []
        if os.environ.get("AGX_KEEPALIVE_PLUGIN_DIR"):
            candidates.append(Path(os.environ["AGX_KEEPALIVE_PLUGIN_DIR"]))
        for anc in [REPO_ROOT, *REPO_ROOT.parents]:
            candidates.append(anc / "agx-keepalive")
        plugin_repo = next((c for c in candidates if (c / "plugin.json").is_file() and (c / "hooks" / "wrap_agy").is_file()), None)
        if plugin_repo is None:
            self.skipTest("standalone agx-keepalive sibling repo not present")

        keeper_dir = self.tmp / "keeper_state"
        extra = {
            "AGX_KEEPALIVE_DIR": str(keeper_dir),
            "TEST_STATUSLINE_SH": str(STATUSLINE_SH),
        }

        # 1. Install plugin -> disabled by default
        r_inst = self.run_agx(["plugin", "install", str(plugin_repo)], extra_env=extra)
        self.assertEqual(r_inst.returncode, 0, r_inst.stderr)
        self.assertFalse((self.plugin_dir / "agx-keepalive" / ".enabled").exists())

        r_disabled_run = self.run_agx(["-a", "acct1", "--safe"], extra_env=extra)
        self.assertEqual(r_disabled_run.returncode, 0, r_disabled_run.stderr)
        self.assertIn("CLOUD_CODE_URL=\n", r_disabled_run.stdout)

        # 2. Enable plugin -> builds binary via on_install.sh, but session default MUST remain off
        r_en = self.run_agx(["plugin", "enable", "agx-keepalive"], extra_env=extra, timeout=120)
        self.assertEqual(r_en.returncode, 0, r_en.stderr)
        self.assertTrue((self.plugin_dir / "agx-keepalive" / ".enabled").is_file())
        self.assertTrue((self.plugin_dir / "agx-keepalive" / "bin" / "agx-keepalive-proxy").is_file())

        r_status_default = self.run_agx(["keeper", "status"], extra_env=extra)
        self.assertEqual(r_status_default.returncode, 0, r_status_default.stderr)
        self.assertIn("有效开关:   off", r_status_default.stdout)

        # Enabled without explicit opt-in -> proxy does NOT start
        r_enabled_default_off = self.run_agx(["-a", "acct1", "--safe"], extra_env=extra)
        self.assertEqual(r_enabled_default_off.returncode, 0, r_enabled_default_off.stderr)
        self.assertIn("CLOUD_CODE_URL=\n", r_enabled_default_off.stdout)

        # 3. Explicit --keepalive activates proxy, strips flag, and renders statusline segment
        r_flag_on = self.run_agx(["-a", "acct1", "--safe", "--keepalive"], extra_env=extra)
        self.assertEqual(r_flag_on.returncode, 0, r_flag_on.stderr)
        self.assertRegex(r_flag_on.stdout, r"CLOUD_CODE_URL=http://127\.0\.0\.1:[0-9]+/[0-9a-f]{32,64}")
        self.assertIn("127.0.0.1", r_flag_on.stdout)
        self.assertNotIn("--keepalive", r_flag_on.stdout.splitlines()[0])
        self.assertIn("STATE_EXISTS=1", r_flag_on.stdout)
        self.assertIn("keeper on", r_flag_on.stdout)

        # 4. Explicit `agx keeper on` activates interactive sessions, skips -p, respects --no-keepalive
        r_on = self.run_agx(["keeper", "on"], extra_env=extra)
        self.assertEqual(r_on.returncode, 0, r_on.stderr)
        r_active = self.run_agx(["-a", "acct1", "--safe"], extra_env=extra)
        self.assertEqual(r_active.returncode, 0, r_active.stderr)
        self.assertRegex(r_active.stdout, r"CLOUD_CODE_URL=http://127\.0\.0\.1:[0-9]+/[0-9a-f]{32,64}")

        r_prompt_skip = self.run_agx(["-a", "acct1", "--safe", "-p", "quick"], extra_env=extra)
        self.assertEqual(r_prompt_skip.returncode, 0, r_prompt_skip.stderr)
        self.assertIn("CLOUD_CODE_URL=\n", r_prompt_skip.stdout)

        r_flag_off = self.run_agx(["-a", "acct1", "--safe", "--no-keepalive"], extra_env=extra)
        self.assertEqual(r_flag_off.returncode, 0, r_flag_off.stderr)
        self.assertIn("CLOUD_CODE_URL=\n", r_flag_off.stdout)

        # 5. `agx keeper off` turns sessions back off
        r_off = self.run_agx(["keeper", "off"], extra_env=extra)
        self.assertEqual(r_off.returncode, 0, r_off.stderr)
        r_after_off = self.run_agx(["-a", "acct1", "--safe"], extra_env=extra)
        self.assertEqual(r_after_off.returncode, 0, r_after_off.stderr)
        self.assertIn("CLOUD_CODE_URL=\n", r_after_off.stdout)

        # 6. Disable plugin cleanly removes hook and statusline integration
        r_dis = self.run_agx(["plugin", "disable", "agx-keepalive"], extra_env=extra)
        self.assertEqual(r_dis.returncode, 0, r_dis.stderr)
        r_after_dis = self.run_agx(["-a", "acct1", "--safe", "--keepalive"], extra_env=extra)
        self.assertEqual(r_after_dis.returncode, 0, r_after_dis.stderr)
        self.assertIn("CLOUD_CODE_URL=\n", r_after_dis.stdout)
        self.assertIn("ARGS=--keepalive", r_after_dis.stdout)

    def test_statusline_ignores_global_dropin_and_disabled_plugins_strictly(self) -> None:
        # 1. Global ~/.config/agx/statusline.d and AGYX_STATUSLINE_D must NEVER execute
        global_dropin = self.real_home / ".config" / "agx" / "statusline.d"
        global_dropin.mkdir(parents=True)
        custom_dropin = self.tmp / "custom_statusline_d"
        custom_dropin.mkdir(parents=True)
        global_marker = self.tmp / "global_dropin_ran"
        custom_marker = self.tmp / "custom_dropin_ran"
        disabled_marker = self.tmp / "disabled_plugin_ran"

        write_executable(
            global_dropin / "10-global.sh",
            f"#!/usr/bin/env bash\nprintf 'ran' > {str(global_marker)!r}\nprintf 'GLOBAL_BADGE\\n'\n",
        )
        write_executable(
            custom_dropin / "10-custom.sh",
            f"#!/usr/bin/env bash\nprintf 'ran' > {str(custom_marker)!r}\nprintf 'CUSTOM_BADGE\\n'\n",
        )

        # 2. Installed but disabled plugin statusline.d must NEVER execute
        disabled_plug = self.plugin_dir / "disabled-plug"
        (disabled_plug / "statusline.d").mkdir(parents=True)
        write_executable(
            disabled_plug / "statusline.d" / "10-disabled.sh",
            f"#!/usr/bin/env bash\nprintf 'ran' > {str(disabled_marker)!r}\nprintf 'DISABLED_BADGE\\n'\n",
        )

        sl = subprocess.run(
            ["bash", str(STATUSLINE_SH)],
            input=json.dumps({"model": {"display_name": "Gemini"}, "workspace": {"current_dir": str(self.tmp)}}),
            env=self.env({"AGYX_STATUSLINE_D": str(custom_dropin)}),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(sl.returncode, 0, sl.stderr)
        self.assertIn("Gemini", sl.stdout)
        self.assertNotIn("GLOBAL_BADGE", sl.stdout)
        self.assertNotIn("CUSTOM_BADGE", sl.stdout)
        self.assertNotIn("DISABLED_BADGE", sl.stdout)
        self.assertFalse(global_marker.exists(), "global ~/.config/agx/statusline.d must not execute")
        self.assertFalse(custom_marker.exists(), "AGYX_STATUSLINE_D must not execute")
        self.assertFalse(disabled_marker.exists(), "disabled plugin statusline.d must not execute")

    def test_statusline_hanging_plugin_fails_open_within_timeout(self) -> None:
        # Hanging plugin (foreground sleep 30) + background child holding stdout open + healthy plugin
        hang_plug = self.plugin_dir / "01-hang-plug"
        (hang_plug / "statusline.d").mkdir(parents=True)
        (hang_plug / ".enabled").write_text("1\n", encoding="utf-8")
        write_executable(
            hang_plug / "statusline.d" / "10-hang.sh",
            "#!/usr/bin/env bash\nsleep 30\nprintf 'SHOULD_NOT_APPEAR\\n'\n",
        )

        bg_hang_plug = self.plugin_dir / "02-bghang-plug"
        (bg_hang_plug / "statusline.d").mkdir(parents=True)
        (bg_hang_plug / ".enabled").write_text("1\n", encoding="utf-8")
        write_executable(
            bg_hang_plug / "statusline.d" / "10-bghang.sh",
            "#!/usr/bin/env bash\nsleep 30 &\nexit 0\n",
        )

        ok_plug = self.plugin_dir / "03-ok-plug"
        (ok_plug / "statusline.d").mkdir(parents=True)
        (ok_plug / ".enabled").write_text("1\n", encoding="utf-8")
        write_executable(
            ok_plug / "statusline.d" / "10-ok.sh",
            "#!/usr/bin/env bash\ncat >/dev/null\nprintf 'OK_AFTER_HANG\\n'\n",
        )

        t0 = time.monotonic()
        sl = subprocess.run(
            ["bash", str(STATUSLINE_SH)],
            input=json.dumps({"model": {"display_name": "Gemini"}, "workspace": {"current_dir": str(self.tmp)}}),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        elapsed = time.monotonic() - t0
        self.assertEqual(sl.returncode, 0, sl.stderr)
        self.assertLess(elapsed, 4.5, f"statusline took too long ({elapsed:.2f}s) on hanging plugins")
        self.assertIn("Gemini", sl.stdout)
        self.assertIn("OK_AFTER_HANG", sl.stdout)
        self.assertNotIn("SHOULD_NOT_APPEAR", sl.stdout)

    def test_keepalive_env_precedence_prompt_mode_signals_and_sanitized_marketplace(self) -> None:
        import re
        import signal

        candidates = []
        if os.environ.get("AGX_KEEPALIVE_PLUGIN_DIR"):
            candidates.append(Path(os.environ["AGX_KEEPALIVE_PLUGIN_DIR"]))
        for anc in [REPO_ROOT, *REPO_ROOT.parents]:
            candidates.append(anc / "agx-keepalive")
        plugin_repo = next((c for c in candidates if (c / "plugin.json").is_file() and (c / "hooks" / "wrap_agy").is_file()), None)
        if plugin_repo is None:
            self.skipTest("standalone agx-keepalive sibling repo not present")

        # 1. marketplace.json (and plugin metadata) must use neutral org/project owner with no personal/internal leaks
        mp_path = plugin_repo / ".claude-plugin" / "marketplace.json"
        mp_text = mp_path.read_text(encoding="utf-8")
        mp_data = json.loads(mp_text)
        owner_name = str((mp_data.get("owner") or {}).get("name") or "")
        self.assertEqual(owner_name, "agx-plugins")
        for pat in (r"/home/[a-zA-Z]", r"/Users/[a-zA-Z]", r"@", r"\bdevbox[0-9]+\b"):
            self.assertIsNone(re.search(pat, mp_text, flags=re.IGNORECASE), f"marketplace.json matched forbidden pattern {pat}")

        keeper_dir = self.tmp / "keeper_prec"
        extra = {
            "AGX_KEEPALIVE_DIR": str(keeper_dir),
            "TEST_STATUSLINE_SH": str(STATUSLINE_SH),
        }

        self.assertEqual(self.run_agx(["plugin", "install", str(plugin_repo)], extra_env=extra).returncode, 0)
        self.assertEqual(self.run_agx(["plugin", "enable", "agx-keepalive"], extra_env=extra, timeout=120).returncode, 0)

        # 2. Explicit AGX_KEEPALIVE=1 activates even in -p mode and even when global=off
        self.assertEqual(self.run_agx(["keeper", "off"], extra_env=extra).returncode, 0)
        r_env_p = self.run_agx(
            ["-a", "acct1", "--safe", "-p", "quick"],
            extra_env={**extra, "AGX_KEEPALIVE": "1"},
        )
        self.assertEqual(r_env_p.returncode, 0, r_env_p.stderr)
        self.assertRegex(r_env_p.stdout, r"CLOUD_CODE_URL=http://127\.0\.0\.1:[0-9]+/[0-9a-f]{32,64}")

        r_env_over_global_off = self.run_agx(
            ["-a", "acct1", "--safe"],
            extra_env={**extra, "AGX_KEEPALIVE": "1"},
        )
        self.assertEqual(r_env_over_global_off.returncode, 0, r_env_over_global_off.stderr)
        self.assertRegex(r_env_over_global_off.stdout, r"CLOUD_CODE_URL=http://127\.0\.0\.1:[0-9]+/[0-9a-f]{32,64}")

        # CLI --no-keepalive still beats AGX_KEEPALIVE=1
        r_cli_off_beats_env = self.run_agx(
            ["-a", "acct1", "--safe", "--no-keepalive"],
            extra_env={**extra, "AGX_KEEPALIVE": "1"},
        )
        self.assertEqual(r_cli_off_beats_env.returncode, 0, r_cli_off_beats_env.stderr)
        self.assertIn("CLOUD_CODE_URL=\n", r_cli_off_beats_env.stdout)

        # 3. Explicit AGX_KEEPALIVE=0 overrides global=on; CLI --keepalive beats AGX_KEEPALIVE=0
        self.assertEqual(self.run_agx(["keeper", "on"], extra_env=extra).returncode, 0)
        r_env_off_beats_global = self.run_agx(
            ["-a", "acct1", "--safe"],
            extra_env={**extra, "AGX_KEEPALIVE": "0"},
        )
        self.assertEqual(r_env_off_beats_global.returncode, 0, r_env_off_beats_global.stderr)
        self.assertIn("CLOUD_CODE_URL=\n", r_env_off_beats_global.stdout)

        r_cli_on_beats_env_off = self.run_agx(
            ["-a", "acct1", "--safe", "--keepalive", "-p", "quick"],
            extra_env={**extra, "AGX_KEEPALIVE": "0"},
        )
        self.assertEqual(r_cli_on_beats_env_off.returncode, 0, r_cli_on_beats_env_off.stderr)
        self.assertRegex(r_cli_on_beats_env_off.stdout, r"CLOUD_CODE_URL=http://127\.0\.0\.1:[0-9]+/[0-9a-f]{32,64}")

        # 4. Signal during proxy startup wait exits 143 and MUST NOT fall through to launching agy
        slow_proxy = self.tmp / "slow_proxy"
        slow_started = self.tmp / "slow_proxy_started"
        agy_ran_marker = self.tmp / "agy_should_not_run"
        write_executable(
            slow_proxy,
            f"#!/usr/bin/env bash\nprintf 'started' > {str(slow_started)!r}\nsleep 30\n",
        )
        marker_agy = self.tmp / "marker_agy"
        write_executable(
            marker_agy,
            f"#!/usr/bin/env bash\nprintf 'ran' > {str(agy_ran_marker)!r}\n",
        )
        wrap_bin = self.plugin_dir / "agx-keepalive" / "hooks" / "wrap_agy"
        proc = subprocess.Popen(
            ["bash", str(wrap_bin), str(marker_agy), "ping"],
            env=self.env(
                {
                    **extra,
                    "AGX_PLUGIN_DIR": str(self.plugin_dir / "agx-keepalive"),
                    "AGX_KEEPALIVE": "1",
                    "AGX_KEEPALIVE_BIN": str(slow_proxy),
                }
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            for _ in range(40):
                if slow_started.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(slow_started.exists(), "slow proxy did not start in time")
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 143, f"expected 143 on SIGTERM during startup wait, got {proc.returncode}, stderr={err}")
            self.assertFalse(agy_ran_marker.exists(), "wrap_agy must not fall through to launching agy after SIGTERM")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
