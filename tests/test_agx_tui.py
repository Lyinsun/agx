#!/usr/bin/env python3
"""Unit tests for bin/agx-tui reset-time parsing, layout, and rendering."""
from __future__ import annotations

import curses
import datetime
import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
AGX_TUI_BIN = REPO_ROOT / "bin" / "agx-tui"


def load_agx_tui_module(pool_root: Path, real_home: Path):
    """Load bin/agx-tui as an isolated Python module pointing at a temp pool."""
    env_patch = {
        "AGYX_ROOT": str(pool_root),
        "AGYX_REAL_HOME": str(real_home),
        "AGX_CONFIG": str(real_home / ".config/agx/config.env"),
        "AGYX_PROXY": "keep",
    }
    loader = importlib.machinery.SourceFileLoader("agx_tui_mod", str(AGX_TUI_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    with mock.patch.dict(os.environ, env_patch, clear=False):
        loader.exec_module(mod)
    return mod


def make_tui_account(
    pool_root: Path,
    name: str,
    *,
    status: str = "ok",
    plan: str = "Google AI Ultra",
    email: str = "",
    usage_rows: list[tuple[str, ...]] | None = None,
    last_429_ts: int | None = None,
    log_line: str | None = None,
) -> Path:
    acc = pool_root / "accounts" / name
    tok_dir = acc / "home" / ".gemini" / "antigravity-cli"
    (tok_dir / "log").mkdir(parents=True, exist_ok=True)
    (tok_dir / "antigravity-oauth-token").write_text("dummy-token\n", encoding="utf-8")
    (acc / "status").write_text(status + "\n", encoding="utf-8")
    (acc / "email").write_text((email or f"{name}@example.com") + "\n", encoding="utf-8")
    if plan:
        (acc / "plan").write_text(plan + "\n", encoding="utf-8")
    if usage_rows is not None:
        (acc / "usage.tsv").write_text(
            "\n".join("\t".join(r) for r in usage_rows) + "\n",
            encoding="utf-8",
        )
    if last_429_ts is not None:
        (acc / "last_429.gemini").write_text(f"{last_429_ts}\n", encoding="utf-8")
    if log_line is not None:
        (tok_dir / "log" / "cli-20990101_000001.log").write_text(log_line + "\n", encoding="utf-8")
    return acc


class FakeCursesWindow:
    """In-memory curses window validating display-width bounds on every write."""

    def __init__(self, max_y: int, max_x: int, str_width_fn) -> None:
        self.max_y = max_y
        self.max_x = max_x
        self._str_width = str_width_fn
        self.calls: list[tuple[int, int, str, int]] = []
        self.rows: dict[int, list[tuple[int, str, int]]] = {}
        self.overflow_errors: list[str] = []

    def getmaxyx(self) -> tuple[int, int]:
        return self.max_y, self.max_x

    def erase(self) -> None:
        self.calls.clear()
        self.rows.clear()
        self.overflow_errors.clear()

    def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        w = self._str_width(text)
        limit = self.max_x - 1 if y == self.max_y - 1 else self.max_x
        if y < 0 or y >= self.max_y or x < 0 or x + w > limit:
            self.overflow_errors.append(
                f"OOB write at y={y}, x={x}, w={w}, limit={limit}, text={text!r}"
            )
        self.calls.append((y, x, text, attr))
        self.rows.setdefault(y, []).append((x, text, attr))

    def refresh(self) -> None:
        pass

    def row_text(self, y: int) -> str:
        segs = sorted(self.rows.get(y, []), key=lambda t: t[0])
        return "".join(s for _, s, _ in segs)

    def row_attrs(self, y: int) -> list[int]:
        return [a for _, _, a in self.rows.get(y, [])]

    def row_max_end(self, y: int) -> int:
        segs = self.rows.get(y, [])
        if not segs:
            return 0
        return max(x + self._str_width(s) for x, s, _ in segs)


class AgxTuiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agx_tui_test_"))
        self.real_home = self.tmp / "home"
        self.real_home.mkdir()
        self.pool = self.tmp / "pool"
        self.pool.mkdir()
        self.mod = load_agx_tui_module(self.pool, self.real_home)
        self.now_dt = datetime.datetime(2026, 12, 4, 4, 0, 0, tzinfo=datetime.timezone.utc)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fmt_reset_future_cross_day_overdue_placeholders_and_invalid(self) -> None:
        fmt_reset = self.mod.fmt_reset
        now = self.now_dt

        # 1. Placeholders: empty, '-', epoch 0, negative, 1970, pre-2020
        for bad_val in ("", "  ", "-", "none", "N/A", "0", "-10", "1970-01-01T00:00:00Z", "2019-12-31T23:59:59Z"):
            self.assertEqual(fmt_reset(bad_val, now), "-", f"full failed for {bad_val!r}")
            self.assertEqual(fmt_reset(bad_val, now, compact=True), "-", f"compact failed for {bad_val!r}")

        # 2. Invalid timestamps
        for invalid in ("not-a-timestamp", "2026-99-99T00:00:00Z", "abc123"):
            self.assertEqual(fmt_reset(invalid, now), "-", f"full failed for {invalid!r}")
            self.assertEqual(fmt_reset(invalid, now, compact=True), "-", f"compact failed for {invalid!r}")

        # 3. Overdue / exact now -> '待刷', never negative countdown
        past_1h = (now - datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        exact_now = now.isoformat().replace("+00:00", "Z")
        for ts in (past_1h, exact_now):
            r_full = fmt_reset(ts, now)
            r_comp = fmt_reset(ts, now, compact=True)
            self.assertEqual(r_full, "待刷")
            self.assertEqual(r_comp, "待刷")
            self.assertNotIn("-", r_full)

        # 4. Future < 1m
        f_30s = (now + datetime.timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        self.assertEqual(fmt_reset(f_30s, now, compact=True), "<1m")
        self.assertTrue(fmt_reset(f_30s, now).startswith("<1m("))

        # 5. Future 45m
        f_45m = (now + datetime.timedelta(minutes=45)).isoformat().replace("+00:00", "Z")
        loc_45m = (now + datetime.timedelta(minutes=45)).astimezone().strftime("%H:%M")
        self.assertEqual(fmt_reset(f_45m, now, compact=True), "45m")
        self.assertEqual(fmt_reset(f_45m, now), f"45m({loc_45m})")

        # 6. Future 2h15m
        f_2h15 = (now + datetime.timedelta(hours=2, minutes=15)).isoformat().replace("+00:00", "Z")
        loc_2h15_dt = (now + datetime.timedelta(hours=2, minutes=15)).astimezone()
        self.assertEqual(fmt_reset(f_2h15, now, compact=True), "2h15m")
        self.assertIn("2h15m(", fmt_reset(f_2h15, now))
        self.assertIn(loc_2h15_dt.strftime("%H:%M"), fmt_reset(f_2h15, now))

        # 7. Future >= 24h (cross-day / weekly): compact shows MM-DD HH:MM, full shows XdYh(MM-DD HH:MM)
        f_5d3h = (now + datetime.timedelta(days=5, hours=3, minutes=44)).isoformat().replace("+00:00", "Z")
        loc_5d3h = (now + datetime.timedelta(days=5, hours=3, minutes=44)).astimezone().strftime("%m-%d %H:%M")
        self.assertEqual(fmt_reset(f_5d3h, now, compact=True), loc_5d3h)
        self.assertEqual(fmt_reset(f_5d3h, now), f"5d3h({loc_5d3h})")

    def test_usage_tsv_disabled_preserves_weekly_and_five_hour_resets(self) -> None:
        now = self.now_dt
        gw_ts = (now + datetime.timedelta(days=5, hours=4)).isoformat().replace("+00:00", "Z")
        c5_ts = (now + datetime.timedelta(hours=2, minutes=10)).isoformat().replace("+00:00", "Z")
        cw_ts = (now + datetime.timedelta(days=6, hours=2)).isoformat().replace("+00:00", "Z")

        make_tui_account(
            self.pool,
            "weekly_zero",
            usage_rows=[
                ("Gemini Models", "Five Hour", "disabled", "1970-01-01T00:00:00Z"),
                ("Gemini Models", "Weekly", "0%", gw_ts),
                ("Claude and GPT models", "Five Hour", "disabled", c5_ts),
                ("Claude and GPT models", "Weekly", "0%", cw_ts),
            ],
        )
        # Also test 3-column disabled line without reset column
        make_tui_account(
            self.pool,
            "three_col_dis",
            usage_rows=[
                ("Gemini Models", "Five Hour", "disabled"),
                ("Gemini Models", "Weekly", "0%", gw_ts),
            ],
        )

        items, _, _ = self.mod.load_accounts(model="", now_dt=now)
        by_name = {a.name: a for a in items}

        acc = by_name["weekly_zero"]
        self.assertTrue(acc.g5_disabled)
        self.assertEqual(acc.g5, 0.0)
        self.assertEqual(acc.gw, 0.0)
        self.assertEqual(acc.gw_reset, gw_ts)
        self.assertTrue(acc.c5_disabled)
        self.assertEqual(acc.c5, 0.0)
        self.assertEqual(acc.c5_reset, c5_ts)
        self.assertEqual(acc.cw, 0.0)
        self.assertEqual(acc.cw_reset, cw_ts)
        self.assertFalse(acc.usable)
        self.assertEqual(self.mod.fmt_quota_pair(acc.g5, acc.gw, acc.g5_disabled, acc.gw_disabled), "  停/0%  ")

        acc3 = by_name["three_col_dis"]
        self.assertTrue(acc3.g5_disabled)
        self.assertEqual(acc3.gw, 0.0)
        self.assertEqual(acc3.gw_reset, gw_ts)
        self.assertFalse(acc3.usable)

    def test_select_primary_reset_priorities_and_group_switch(self) -> None:
        now = self.now_dt
        r_2h15 = (now + datetime.timedelta(hours=2, minutes=15)).isoformat().replace("+00:00", "Z")
        r_45m = (now + datetime.timedelta(minutes=45)).isoformat().replace("+00:00", "Z")
        r_5d = (now + datetime.timedelta(days=5, hours=1)).isoformat().replace("+00:00", "Z")
        r_6d = (now + datetime.timedelta(days=6, hours=2)).isoformat().replace("+00:00", "Z")
        r_past = (now - datetime.timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
        loc_5d = (now + datetime.timedelta(days=5, hours=1)).astimezone().strftime("%m-%d %H:%M")
        loc_6d = (now + datetime.timedelta(days=6, hours=2)).astimezone().strftime("%m-%d %H:%M")

        def mk(**kw):
            base = dict(
                name="a", idx=0, email="a@example.com", plan_raw="Google AI Ultra",
                plan_short="Ultra", plan_rank=0, weight=20.0,
                status_raw="ok", status_kind="ok", status_short="ok",
            )
            base.update(kw)
            return self.mod.AccountInfo(**base)

        # 1. 5h partial (<100%), weekly 80% -> 5h countdown
        a_partial = mk(g5=60.0, gw=80.0, g5_reset=r_2h15, gw_reset=r_5d)
        self.assertEqual(self.mod.select_primary_reset(a_partial, now, "gemini"), ("5h:2h15m", "partial"))

        # 2. 5h exhausted (0%), weekly 80% -> 5h exhausted
        a_5h_zero = mk(g5=0.0, gw=80.0, g5_reset=r_2h15, gw_reset=r_5d)
        self.assertEqual(self.mod.select_primary_reset(a_5h_zero, now, "gemini"), ("5h:2h15m", "exhausted"))

        # 3. Weekly 0% + 5h disabled -> prioritizes weekly reset
        a_wk_zero = mk(
            g5=0.0, g5_disabled=True, g5_reset="1970-01-01T00:00:00Z",
            gw=0.0, gw_reset=r_5d,
            c5=40.0, c5_reset=r_45m,
            cw=90.0, cw_reset=r_6d,
        )
        self.assertEqual(self.mod.select_primary_reset(a_wk_zero, now, "gemini"), (f"周{loc_5d}", "exhausted"))
        # Switching to Claude group shows Claude 5h reset instead
        self.assertEqual(self.mod.select_primary_reset(a_wk_zero, now, "claude"), ("5h:45m", "partial"))

        # 4. 5h full (100%), weekly partial (65%) -> weekly reset
        a_wk_partial = mk(g5=100.0, g5_reset="1970-01-01T00:00:00Z", gw=65.0, gw_reset=r_5d)
        self.assertEqual(self.mod.select_primary_reset(a_wk_partial, now, "gemini"), (f"周{loc_5d}", "partial"))

        # 5. All full (100%/100%) -> '-'
        a_full = mk(g5=100.0, gw=100.0, g5_reset="1970-01-01T00:00:00Z", gw_reset="1970-01-01T00:00:00Z")
        self.assertEqual(self.mod.select_primary_reset(a_full, now, "gemini"), ("-", "none"))

        # 6. Overdue reset (past valid timestamp) -> '5h:待刷'
        a_overdue = mk(g5=100.0, gw=100.0, g5_reset=r_past, gw_reset="1970-01-01T00:00:00Z")
        self.assertEqual(self.mod.select_primary_reset(a_overdue, now, "gemini"), ("5h:待刷", "overdue"))

        # 7. Claude weekly exhausted
        a_c_wk = mk(c5=0.0, c5_disabled=True, c5_reset="", cw=0.0, cw_reset=r_6d)
        self.assertEqual(self.mod.select_primary_reset(a_c_wk, now, "claude"), (f"周{loc_6d}", "exhausted"))

    def test_format_reset_pair_shows_both_windows(self) -> None:
        now = self.now_dt
        r_2h15 = (now + datetime.timedelta(hours=2, minutes=15)).isoformat().replace("+00:00", "Z")
        r_1h = (now + datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        r_5d3h = (now + datetime.timedelta(days=5, hours=3)).isoformat().replace("+00:00", "Z")
        r_6d1h = (now + datetime.timedelta(days=6, hours=1)).isoformat().replace("+00:00", "Z")
        date_5d = (now + datetime.timedelta(days=5, hours=3)).astimezone().strftime("%m-%d")
        date_6d = (now + datetime.timedelta(days=6, hours=1)).astimezone().strftime("%m-%d")

        def mk(**kw):
            base = dict(
                name="a", idx=0, email="a@example.com", plan_raw="Google AI Ultra",
                plan_short="Ultra", plan_rank=0, weight=20.0,
                status_raw="ok", status_kind="ok", status_short="ok",
            )
            base.update(kw)
            return self.mod.AccountInfo(**base)

        # Gemini: 5h countdown + weekly date-only (>=24h) in one labeled cell
        a = mk(g5=60.0, gw=85.0, g5_reset=r_2h15, gw_reset=r_5d3h)
        self.assertEqual(self.mod.format_reset_pair(a, now, "gemini"), f"5h:2h15m 周:{date_5d}")

        # Exhausted weekly with missing reset -> 周:未知; healthy 5h keeps its own slot
        a_miss = mk(g5=80.0, gw=0.0, g5_reset=r_1h, gw_reset="")
        self.assertEqual(self.mod.format_reset_pair(a_miss, now, "gemini"), "5h:1h 周:未知")

        # Full windows with epoch placeholders -> '-' slots (epoch rejected as invalid)
        a_full = mk(g5=100.0, gw=100.0, g5_reset="1970-01-01T00:00:00Z", gw_reset="1970-01-01T00:00:00Z")
        self.assertEqual(self.mod.format_reset_pair(a_full, now, "gemini"), "5h:- 周:-")

        # Claude group uses c5/cw fields
        a_c = mk(c5=30.0, cw=70.0, c5_reset=r_2h15, cw_reset=r_6d1h)
        self.assertEqual(self.mod.format_reset_pair(a_c, now, "claude"), f"5h:2h15m 周:{date_6d}")

    def test_wide_and_narrow_screen_rendering_and_width_bounds(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
        r_2h15 = (now + datetime.timedelta(hours=2, minutes=15)).isoformat().replace("+00:00", "Z")
        r_45m = (now + datetime.timedelta(minutes=45)).isoformat().replace("+00:00", "Z")
        r_5d = (now + datetime.timedelta(days=5, hours=3)).isoformat().replace("+00:00", "Z")
        r_6d = (now + datetime.timedelta(days=6, hours=1)).isoformat().replace("+00:00", "Z")
        loc_5d = (now + datetime.timedelta(days=5, hours=3)).astimezone().strftime("%m-%d %H:%M")
        loc_6d = (now + datetime.timedelta(days=6, hours=1)).astimezone().strftime("%m-%d %H:%M")

        make_tui_account(
            self.pool,
            "acct_partial",
            usage_rows=[
                ("Gemini Models", "Five Hour", "60%", r_2h15),
                ("Gemini Models", "Weekly", "85%", r_5d),
                ("Claude and GPT models", "Five Hour", "30%", r_45m),
                ("Claude and GPT models", "Weekly", "70%", r_6d),
            ],
        )
        make_tui_account(
            self.pool,
            "acct_wk_zero",
            status="exhausted:gemini:2026-12-04T03:00:00+0800",
            usage_rows=[
                ("Gemini Models", "Five Hour", "disabled", "1970-01-01T00:00:00Z"),
                ("Gemini Models", "Weekly", "0%", r_5d),
                ("Claude and GPT models", "Five Hour", "100%", "1970-01-01T00:00:00Z"),
                ("Claude and GPT models", "Weekly", "100%", "1970-01-01T00:00:00Z"),
            ],
        )
        (self.pool / "order").write_text("acct_partial\nacct_wk_zero\n", encoding="utf-8")

        # Sweep compute_table_layout across all terminal widths 50..160
        for width in range(50, 161):
            lay = self.mod.compute_table_layout(width)
            self.assertLessEqual(lay["total_width"], width, f"layout overflow at width={width}: {lay}")

        with mock.patch.object(curses, "color_pair", side_effect=lambda n: n * 256):
            tui = self.mod.AgxTui(model="", pick_mode=True)
            tui.filter_idx = 4  # all
            tui.rebuild_view()
            self.assertEqual(tui.reset_group, "gemini")

            # Wide screen (140x30): reset column shown, zero overflow.
            # Paired reset cell shows both 5h countdown and weekly date.
            win_wide = FakeCursesWindow(30, 140, self.mod.str_width)
            tui.draw(win_wide, now_dt=now)
            self.assertEqual(win_wide.overflow_errors, [])
            hdr_wide = win_wide.row_text(2)
            self.assertIn("重置(G)", hdr_wide)
            all_wide = "\n".join(win_wide.row_text(y) for y in range(30))
            self.assertIn("5h:2h15m", all_wide)
            self.assertIn(f"周:{loc_5d[:5]}", all_wide)
            self.assertIn("停/0%", all_wide)

            # Toggle to Claude group: header switches to 重置(C) and paired
            # cell shows Claude 5h reset + Claude weekly date.
            tui.toggle_reset_group()
            self.assertEqual(tui.reset_group, "claude")
            tui.draw(win_wide, now_dt=now)
            self.assertEqual(win_wide.overflow_errors, [])
            self.assertIn("重置(C)", win_wide.row_text(2))
            all_claude = "\n".join(win_wide.row_text(y) for y in range(30))
            self.assertIn("5h:45m", all_claude)
            self.assertIn(f"周:{loc_6d[:5]}", all_claude)

            # Model arg starting with Claude defaults to claude reset_group
            tui_c = self.mod.AgxTui(model="claude-sonnet-5-5-high", pick_mode=True)
            self.assertEqual(tui_c.reset_group, "claude")

            # Narrow screen (76x24): reset column collapses cleanly, zero overflow
            win_narrow = FakeCursesWindow(24, 76, self.mod.str_width)
            tui.toggle_reset_group()  # back to gemini
            tui.draw(win_narrow, now_dt=now)
            self.assertEqual(win_narrow.overflow_errors, [])
            self.assertNotIn("重置", win_narrow.row_text(2))
            for y in range(24):
                limit = 75 if y == 23 else 76
                self.assertLessEqual(win_narrow.row_max_end(y), limit, f"row {y} exceeded width")

            # Ultra-narrow & short screen (50x11): still zero overflow
            win_tiny = FakeCursesWindow(11, 50, self.mod.str_width)
            tui.draw(win_tiny, now_dt=now)
            self.assertEqual(win_tiny.overflow_errors, [])

    def test_footer_shows_four_windows_and_preserves_resets_for_exhausted_vs_bad(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
        r_g5 = (now + datetime.timedelta(hours=1, minutes=20)).isoformat().replace("+00:00", "Z")
        r_gw = (now + datetime.timedelta(days=4, hours=5)).isoformat().replace("+00:00", "Z")
        r_c5 = (now + datetime.timedelta(minutes=50)).isoformat().replace("+00:00", "Z")
        r_cw = (now + datetime.timedelta(days=6, hours=3)).isoformat().replace("+00:00", "Z")

        # 1. Exhausted + 429 cooldown account WITH error_hint in log (NOT is_bad!)
        make_tui_account(
            self.pool,
            "exh_429",
            status="exhausted:gemini:2026-12-04T03:00:00+0800",
            usage_rows=[
                ("Gemini Models", "Five Hour", "disabled", "1970-01-01T00:00:00Z"),
                ("Gemini Models", "Weekly", "0%", r_gw),
                ("Claude and GPT models", "Five Hour", "40%", r_c5),
                ("Claude and GPT models", "Weekly", "75%", r_cw),
            ],
            last_429_ts=int(now.timestamp()) - 60,
            log_line="E1204 03:59:00 RESOURCE_EXHAUSTED (code 429)",
        )
        # 2. Truly bad account (VALIDATION_REQUIRED) WITH error_hint
        make_tui_account(
            self.pool,
            "bad_verify",
            status="bad:需账号验证:2026-12-04T03:00:00+0800",
            usage_rows=[
                ("Gemini Models", "Five Hour", "50%", r_g5),
                ("Gemini Models", "Weekly", "80%", r_gw),
                ("Claude and GPT models", "Five Hour", "50%", r_c5),
                ("Claude and GPT models", "Weekly", "80%", r_cw),
            ],
            log_line="E1204 03:59:00 403 VALIDATION_REQUIRED Verify your account to continue",
        )
        (self.pool / "order").write_text("exh_429\nbad_verify\n", encoding="utf-8")

        with mock.patch.object(curses, "color_pair", side_effect=lambda n: n * 256):
            tui = self.mod.AgxTui(model="", pick_mode=True)
            tui.filter_idx = 4  # all
            tui.rebuild_view()

            # Select exh_429
            exh_idx = next(i for i, a in enumerate(tui.view_accounts) if a.name == "exh_429")
            tui.sel_idx = exh_idx
            cur_exh = tui.current_account()
            assert cur_exh is not None
            self.assertFalse(cur_exh.is_bad)
            self.assertIn("429", cur_exh.error_hint)

            win = FakeCursesWindow(24, 140, self.mod.str_width)
            tui.draw(win, now_dt=now)
            self.assertEqual(win.overflow_errors, [])

            # Footer lines: det_y = 24 - 6 = 18; detail lines at y=20 (Gemini) and y=21 (Claude)
            g_det = win.row_text(20)
            c_det = win.row_text(21)
            self.assertIn("Gemini重置:", g_det)
            self.assertIn("停(周耗尽)", g_det)
            self.assertIn("4d5h(", g_det)
            self.assertIn("Claude重置:", c_det)
            self.assertIn("50m(", c_det)
            self.assertIn("6d3h(", c_det)
            # Not replaced by pure '诊断:' and NOT rendered with A_DIM
            self.assertNotIn("诊断:", g_det)
            for attr in win.row_attrs(20) + win.row_attrs(21):
                self.assertEqual(attr & curses.A_DIM, 0, "Reset detail lines must not use A_DIM")

            # Even on a 76-col narrow screen, all 4 windows remain visible for exhausted+429
            win76 = FakeCursesWindow(24, 76, self.mod.str_width)
            tui.draw(win76, now_dt=now)
            self.assertEqual(win76.overflow_errors, [])
            self.assertIn("停(周耗尽)", win76.row_text(20))
            self.assertIn("4d5h(", win76.row_text(20))
            self.assertIn("50m(", win76.row_text(21))
            self.assertIn("6d3h(", win76.row_text(21))

            # Verify disabled 5h with a real future 5h reset preserves both '停/' and countdown
            cur_exh.g5_reset = r_g5
            det_with_5h = self.mod.format_detail_lines(cur_exh, now, active_group="gemini", two_lines=True)
            self.assertIn("停/1h20m(", det_with_5h[0][0])
            self.assertIn("4d5h(", det_with_5h[0][0])

            # Select bad_verify -> prioritizes '诊断:' in red bold AND keeps reset summary on next line
            bad_idx = next(i for i, a in enumerate(tui.view_accounts) if a.name == "bad_verify")
            tui.sel_idx = bad_idx
            cur_bad = tui.current_account()
            assert cur_bad is not None
            self.assertTrue(cur_bad.is_bad)

            tui.draw(win, now_dt=now)
            self.assertEqual(win.overflow_errors, [])
            diag_line = win.row_text(20)
            rst_line = win.row_text(21)
            self.assertIn("诊断:", diag_line)
            self.assertIn("VALIDATION_REQUIRED", diag_line)
            self.assertIn("G5h", rst_line)
            self.assertIn("G周", rst_line)
            self.assertIn("C5h", rst_line)
            self.assertIn("C周", rst_line)
            for attr in win.row_attrs(21):
                self.assertEqual(attr & curses.A_DIM, 0)

    def test_snapshot_cli_displays_reset_column_and_disabled(self) -> None:
        future_w = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=4, hours=2)).isoformat().replace("+00:00", "Z")
        make_tui_account(
            self.pool,
            "snap_dis",
            usage_rows=[
                ("Gemini Models", "Five Hour", "disabled", "1970-01-01T00:00:00Z"),
                ("Gemini Models", "Weekly", "0%", future_w),
            ],
        )
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.real_home),
            "AGYX_REAL_HOME": str(self.real_home),
            "AGYX_ROOT": str(self.pool),
            "AGYX_PROXY": "keep",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        r = subprocess.run(
            ["python3", str(AGX_TUI_BIN), "--snapshot"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("重置(G)", r.stdout)
        self.assertIn("snap_dis", r.stdout)
        self.assertIn("停/0%", r.stdout)

    def test_exhausted_missing_reset_never_falls_back_to_other_window(self) -> None:
        now = self.now_dt
        r_1h = (now + datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        r_5d = (now + datetime.timedelta(days=5, hours=2)).isoformat().replace("+00:00", "Z")

        def mk(**kw):
            base = dict(
                name="a", idx=0, email="a@example.com", plan_raw="Google AI Ultra",
                plan_short="Ultra", plan_rank=0, weight=20.0,
                status_raw="ok", status_kind="ok", status_short="ok",
            )
            base.update(kw)
            return self.mod.AccountInfo(**base)

        # Weekly 0% with missing weekly reset, while 5h is 80% resetting in 1h -> must NOT show 5h:1h
        a_w_miss = mk(g5=80.0, g5_reset=r_1h, gw=0.0, gw_reset="")
        txt, sev = self.mod.select_primary_reset(a_w_miss, now, "gemini")
        self.assertEqual((txt, sev), ("周:未知", "exhausted"))
        self.assertNotIn("5h", txt)

        # Weekly disabled with epoch-0 placeholder reset, 5h has 1h reset -> still 周:未知
        a_w_dis_miss = mk(g5=50.0, g5_reset=r_1h, gw=0.0, gw_disabled=True, gw_reset="1970-01-01T00:00:00Z")
        self.assertEqual(self.mod.select_primary_reset(a_w_dis_miss, now, "gemini"), ("周:未知", "exhausted"))

        # Reverse: 5h 0% with missing 5h reset, while weekly is 80% resetting in 5d -> must NOT show weekly reset
        a_5h_miss = mk(g5=0.0, g5_reset="", gw=80.0, gw_reset=r_5d)
        txt5, sev5 = self.mod.select_primary_reset(a_5h_miss, now, "gemini")
        self.assertEqual((txt5, sev5), ("5h:未知", "exhausted"))
        self.assertNotIn("周", txt5)

        # Claude group symmetric checks
        a_c_w_miss = mk(c5=80.0, c5_reset=r_1h, cw=0.0, cw_reset="")
        self.assertEqual(self.mod.select_primary_reset(a_c_w_miss, now, "claude"), ("周:未知", "exhausted"))
        a_c_5h_miss = mk(c5=0.0, c5_disabled=True, c5_reset="", cw=90.0, cw_reset=r_5d)
        self.assertEqual(self.mod.select_primary_reset(a_c_5h_miss, now, "claude"), ("5h:未知", "exhausted"))

        # Verify --snapshot also shows 周:未知 instead of falling back to 5h:1h
        real_now = datetime.datetime.now(datetime.timezone.utc)
        real_1h = (real_now + datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        make_tui_account(
            self.pool,
            "wk_no_rst",
            usage_rows=[
                ("Gemini Models", "Five Hour", "80%", real_1h),
                ("Gemini Models", "Weekly", "0%", ""),
            ],
        )
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.real_home),
            "AGYX_REAL_HOME": str(self.real_home),
            "AGYX_ROOT": str(self.pool),
            "AGYX_PROXY": "keep",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        r = subprocess.run(
            ["python3", str(AGX_TUI_BIN), "--snapshot"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        # 配对重置列同时显示两个窗口：耗尽且无重置的周窗口仍 fail-closed 标「周:未知」，
        # 5h 窗口的倒计时只出现在它自己的「5h:」标签槽位（不再是单主列的回退显示）。
        self.assertIn("周:未知", r.stdout)
        wk_rows = [ln for ln in r.stdout.splitlines() if "wk_no_rst" in ln]
        self.assertEqual(len(wk_rows), 1, r.stdout)
        wk_row = wk_rows[0]
        self.assertIn("周:未知", wk_row)
        self.assertRegex(wk_row, r"5h:(<1m|\d+m|\d+h\d*m|\d+h)\s+周:未知")
        self.assertNotIn("5h:未知", wk_row)

    def test_parse_usage_tsv_strict_window_names_and_malformed_rows_ignored(self) -> None:
        now = self.now_dt
        g5_ts = (now + datetime.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        gw_ts = (now + datetime.timedelta(days=5)).isoformat().replace("+00:00", "Z")
        c5_ts = (now + datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        cw_ts = (now + datetime.timedelta(days=6)).isoformat().replace("+00:00", "Z")

        # Valid rows followed by malformed/empty/ambiguous window rows must NOT overwrite weekly/5h or mark exhausted
        tsv_after = "\n".join([
            f"Gemini Models\tFive Hour\t80%\t{g5_ts}",
            f"Gemini Models\tWeekly\t75%\t{gw_ts}",
            "Gemini Models\tgarbage\tdisabled\t",
            "Gemini Models\t\t0%\t",
            "Gemini Models\tfive week\t0%\t",
            f"Claude and GPT models\t5-hour\t60%\t{c5_ts}",
            f"Claude and GPT models\t7d\t90%\t{cw_ts}",
            "Claude and GPT models\tgarbage\tdisabled\t",
        ])
        parsed = self.mod.parse_usage_tsv(tsv_after, now, "Gemini Models")
        self.assertEqual(parsed["g5"], 80.0)
        self.assertEqual(parsed["g5_reset"], g5_ts)
        self.assertEqual(parsed["gw"], 75.0)
        self.assertEqual(parsed["gw_reset"], gw_ts)
        self.assertFalse(parsed["gw_disabled"])
        self.assertEqual(parsed["c5"], 60.0)
        self.assertEqual(parsed["c5_reset"], c5_ts)
        self.assertEqual(parsed["cw"], 90.0)
        self.assertEqual(parsed["cw_reset"], cw_ts)
        self.assertFalse(parsed["cw_disabled"])
        self.assertFalse(parsed["quota_exhausted"])
        self.assertEqual(parsed["target_vals"], [0.8, 0.75])

        # Also test reversed order (garbage before valid rows) and Chinese '周' window name
        tsv_before = "\n".join([
            "Gemini Models\tgarbage\tdisabled\t",
            f"Gemini Models\t5h\t50%\t{g5_ts}",
            f"Gemini Models\t周\t70%\t{gw_ts}",
        ])
        parsed2 = self.mod.parse_usage_tsv(tsv_before, now, "Gemini Models")
        self.assertEqual(parsed2["g5"], 50.0)
        self.assertEqual(parsed2["gw"], 70.0)
        self.assertEqual(parsed2["gw_reset"], gw_ts)
        self.assertFalse(parsed2["quota_exhausted"])
        self.assertEqual(parsed2["target_vals"], [0.5, 0.7])

    def test_short_narrow_screen_shows_all_four_windows_without_truncation(self) -> None:
        now = datetime.datetime.now(datetime.timezone.utc).replace(second=0, microsecond=0)
        r_g5 = (now + datetime.timedelta(hours=1, minutes=20)).isoformat().replace("+00:00", "Z")
        r_gw = (now + datetime.timedelta(days=4, hours=5)).isoformat().replace("+00:00", "Z")
        r_c5 = (now + datetime.timedelta(minutes=50)).isoformat().replace("+00:00", "Z")
        r_cw = (now + datetime.timedelta(days=6, hours=3)).isoformat().replace("+00:00", "Z")

        make_tui_account(
            self.pool,
            "narrow_4win",
            status="exhausted:gemini:2026-12-04T03:00:00+0800",
            usage_rows=[
                ("Gemini Models", "Five Hour", "0%", r_g5),
                ("Gemini Models", "Weekly", "20%", r_gw),
                ("Claude and GPT models", "Five Hour", "35%", r_c5),
                ("Claude and GPT models", "Weekly", "65%", r_cw),
            ],
            last_429_ts=int(now.timestamp()) - 60,
        )
        (self.pool / "order").write_text("narrow_4win\n", encoding="utf-8")

        with mock.patch.object(curses, "color_pair", side_effect=lambda n: n * 256):
            tui = self.mod.AgxTui(model="", pick_mode=True)
            tui.filter_idx = 4  # all
            tui.rebuild_view()

            for max_y, max_x in ((10, 60), (11, 60), (10, 50)):
                win = FakeCursesWindow(max_y, max_x, self.mod.str_width)
                tui.draw(win, now_dt=now)
                self.assertEqual(win.overflow_errors, [], f"overflow at {max_y}x{max_x}")
                for y in range(max_y):
                    limit = max_x - 1 if y == max_y - 1 else max_x
                    self.assertLessEqual(win.row_max_end(y), limit, f"row {y} exceeded {limit} at {max_y}x{max_x}")
                # Detail line at det_y + 2 = (max_y - 5) + 2 = max_y - 3
                det_line = win.row_text(max_y - 3)
                for expected in ("G5h", "1h20m", "G周", "4d5h", "C5h", "50m", "C周", "6d3h"):
                    self.assertIn(expected, det_line, f"missing {expected!r} in {det_line!r} at {max_y}x{max_x}")

    def test_non_finite_floats_and_extreme_timestamps_safely_discarded(self) -> None:
        now = self.now_dt
        g5_ts = (now + datetime.timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        gw_ts = (now + datetime.timedelta(days=3)).isoformat().replace("+00:00", "Z")

        # 1. nan / inf / -inf must be ignored without polluting quotas or target_vals
        tsv_non_finite = "\n".join([
            f"Gemini Models\tFive Hour\t60%\t{g5_ts}",
            f"Gemini Models\tFive Hour\tnan\t{g5_ts}",
            f"Gemini Models\tWeekly\tinf\t{gw_ts}",
            f"Claude and GPT models\tFive Hour\t-inf%\t{g5_ts}",
            f"Claude and GPT models\tWeekly\tNaN%\t{gw_ts}",
        ])
        parsed = self.mod.parse_usage_tsv(tsv_non_finite, now, "Gemini Models")
        self.assertEqual(parsed["g5"], 60.0)
        self.assertIsNone(parsed["gw"])
        self.assertIsNone(parsed["c5"])
        self.assertIsNone(parsed["cw"])
        self.assertEqual(parsed["target_vals"], [0.6])
        self.assertFalse(parsed["quota_exhausted"])

        # 2. Extreme timestamps (OverflowError / OSError) must return None / '-' without raising
        extreme_inputs = (
            "0001-01-01T00:00:00+23:00",
            "9999-12-31T23:59:59-23:00",
            "9" * 20,
        )
        for bad_ts in extreme_inputs:
            self.assertIsNone(self.mod.parse_reset_dt(bad_ts), f"parse_reset_dt failed for {bad_ts!r}")
            self.assertEqual(self.mod.fmt_reset(bad_ts, now), "-", f"fmt_reset failed for {bad_ts!r}")
            self.assertEqual(self.mod.fmt_reset(bad_ts, now, compact=True), "-", f"fmt_reset compact failed for {bad_ts!r}")


if __name__ == "__main__":
    unittest.main()
