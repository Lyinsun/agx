#!/usr/bin/env python3
"""Antigravity PreInvocation hook: Post-Compaction State Rehydration (+ /fork lineage stitching)."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import unicodedata

MARKER_PREFIX = "[POST-COMPACT REHYDRATION v1"

BUDGET_ALL_USER_CHARS = 24_000
BUDGET_RECENT_TURNS_CHARS = 42_000
BUDGET_SKILLS_SPECS_CHARS = 20_000
BUDGET_FILES_TOTAL_CHARS = 48_000
BUDGET_SINGLE_FILE_CHARS = 12_000

RECENT_USER_VERBATIM_COUNT = 75
SHORT_USER_MAX_CHARS = 4
FOLD_PASTE_THRESHOLD_CHARS = 800
FOLD_PASTE_HEAD_CHARS = 300
FOLD_PASTE_TAIL_CHARS = 200

MAX_MODIFIED_FILES = 3
MAX_REFERENCED_FILES = 3
MAX_REPO_RULE_FILES = 6
MAX_FORK_DEPTH = 8
FRESH_CHECKPOINT_MAX_GAP = 8
MAX_INJECT_STEP_BYTES = 44_000  # Stay safely under AGY's 49,152-byte (48 KiB) per-SystemMessageStep cap

REPO_RULE_NAMES = ("AGENTS.md", "GEMINI.md")
SKIP_SYSTEM_PATH_PREFIXES = (
    "/usr/", "/bin/", "/sbin/", "/etc/", "/proc/", "/sys/", "/dev/",
    "/var/", "/tmp/", "/System/", "/Library/", "/opt/",
)

# agy CLI (2.0) uses read_file/write_file/edit_file + Path;
# legacy Antigravity 1.x Desktop IDE uses view_file + AbsolutePath and write_to_file/replace_file_content + TargetFile.
READ_TOOL_NAMES = {"read_file", "view_file", "view_file_outline", "view_code_item"}
WRITE_TOOL_NAMES = {
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}

SKIP_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico",
    ".pdf", ".pptx", ".docx", ".xlsx", ".zip", ".tar", ".gz", ".tgz", ".7z",
    ".mp4", ".mov", ".avi", ".mp3", ".wav", ".ogg",
    ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a",
    ".pt", ".pth", ".ckpt", ".safetensors", ".onnx", ".npy", ".npz", ".ply",
    ".db", ".sqlite", ".sqlite3", ".wal", ".shm", ".pb", ".pyc",
}

SKIP_PATH_SUBSTRINGS = (
    "/.system_generated/",
    "/node_modules/",
    "/.git/",
    "/__pycache__/",
    "/dev/shm/",
    "/tmp/",
    "/antigravity-cli/log/",
    "/antigravity-cli/history.jsonl",
    "/antigravity-cli/builtin/skills/antigravity_guide/",
    "/antigravity-cli/builtin/skills/agy-customizations/",
)

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
ASCII_ALNUM_OR_SLASH_RE = re.compile(r"[A-Za-z0-9/]")
ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])(/[A-Za-z0-9_./+-]{3,})")


def extract_user_text(raw: str) -> str:
    if not raw:
        return ""
    matches = USER_REQ_RE.findall(raw)
    if matches:
        return "\n".join(m.strip() for m in matches if m.strip())
    cleaned = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", raw, flags=re.S)
    return cleaned.strip()


def is_low_info_short_turn(txt: str) -> bool:
    """Filter ultra-short backchannels/elliptical turns (<=4 non-punct chars, no ASCII/digits/slash)."""
    if ASCII_ALNUM_OR_SLASH_RE.search(txt) or any(ch.isdigit() for ch in txt):
        return False
    core = "".join(
        ch for ch in txt
        if not ch.isspace() and unicodedata.category(ch)[0] not in ("P", "S", "Z", "C")
    )
    return len(core) <= SHORT_USER_MAX_CHARS


def fold_user_paste(txt: str, seg_path: Path | None, line_no: int, step_idx: int) -> tuple[str, bool]:
    if len(txt) <= FOLD_PASTE_THRESHOLD_CHARS:
        return txt, False
    omitted = len(txt) - FOLD_PASTE_HEAD_CHARS - FOLD_PASTE_TAIL_CHARS
    if omitted <= 120:
        return txt, False
    loc = f"{seg_path} line {line_no} (step {step_idx})" if seg_path else f"step {step_idx}"
    folded = (
        f"{txt[:FOLD_PASTE_HEAD_CHARS]}\n"
        f"  ...[folded {omitted} chars of pasted content; read_file {loc} if exact text needed]...\n"
        f"{txt[-FOLD_PASTE_TAIL_CHARS:]}"
    )
    return folded, True


def extract_tool_file_path(args: dict[str, Any]) -> str:
    for key in ("Path", "TargetFile", "AbsolutePath", "File"):
        val = args.get(key)
        if isinstance(val, str) and val.startswith("/"):
            return val
    return ""


def summarize_tool_calls(tool_calls: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for tc in tool_calls[:8]:
        name = tc.get("name", "?")
        args = tc.get("args") or {}
        if name in READ_TOOL_NAMES or name in WRITE_TOOL_NAMES:
            p = extract_tool_file_path(args)
            parts.append(f"{name}({os.path.basename(p) or p})")
        elif name in ("run_command", "run_in_terminal"):
            cmd = (args.get("CommandLine") or args.get("Command") or "").strip().replace("\n", " ")
            if len(cmd) > 60:
                cmd = cmd[:57] + "..."
            parts.append(f"{name}(`{cmd}`)")
        else:
            parts.append(name)
    if len(tool_calls) > 8:
        parts.append(f"+{len(tool_calls) - 8} more")
    return ", ".join(parts)


def is_eligible_text_file(path_str: str) -> bool:
    if not path_str or not path_str.startswith("/"):
        return False
    for sub in SKIP_PATH_SUBSTRINGS:
        if sub in path_str:
            return False
    if Path(path_str).suffix.lower() in SKIP_EXTS:
        return False
    p = Path(path_str)
    try:
        if not p.is_file():
            return False
        st = p.stat()
        return 0 < st.st_size <= 2 * 1024 * 1024
    except OSError:
        return False


def is_skill_or_spec(path_str: str) -> bool:
    name = os.path.basename(path_str)
    upper = name.upper()
    return name == "SKILL.md" or (
        upper.endswith(".MD") and any(k in upper for k in ("SPEC", "PLAN", "TEMPLATE", "HANDOFF"))
    )


def find_repo_rule_files(path_touch: dict[str, int]) -> list[tuple[str, int]]:
    """Discover AGENTS.md / GEMINI.md at git roots of touched paths (paths only, zero content bloat)."""
    if not path_touch:
        return []
    dir_to_root: dict[str, Path | None] = {}
    repo_rules: dict[str, int] = {}

    for raw_path, step_idx in path_touch.items():
        if not raw_path or not raw_path.startswith("/"):
            continue
        if raw_path.startswith(SKIP_SYSTEM_PATH_PREFIXES):
            continue
        if any(sub in raw_path for sub in SKIP_PATH_SUBSTRINGS):
            continue
        p = Path(raw_path)
        try:
            if not p.exists():
                continue
            cur = p if p.is_dir() else p.parent
        except OSError:
            continue

        cur_key = str(cur)
        if cur_key in dir_to_root:
            root = dir_to_root[cur_key]
        else:
            root = None
            walk = cur
            visited: list[str] = []
            for _ in range(7):
                wkey = str(walk)
                if wkey in dir_to_root:
                    root = dir_to_root[wkey]
                    break
                visited.append(wkey)
                try:
                    if (walk / ".git").exists():
                        root = walk
                        break
                except OSError:
                    break
                parent = walk.parent
                if parent == walk:
                    break
                walk = parent
            for vk in visited:
                dir_to_root[vk] = root

        if root is None:
            continue
        for rule_name in REPO_RULE_NAMES:
            rpath = root / rule_name
            try:
                if rpath.is_file():
                    rkey = str(rpath)
                    if step_idx > repo_rules.get(rkey, -1):
                        repo_rules[rkey] = step_idx
            except OSError:
                continue

    return sorted(repo_rules.items(), key=lambda x: x[1], reverse=True)[:MAX_REPO_RULE_FILES]


def read_text_clipped(path_str: str, max_chars: int) -> str | None:
    try:
        with open(path_str, "r", encoding="utf-8") as f:
            text = f.read(max_chars * 3)
    except (OSError, UnicodeDecodeError):
        return None
    if len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.68)
    tail_len = max_chars - head_len - 80
    omitted = len(text) - head_len - max(0, tail_len)
    return (
        f"{text[:head_len]}\n"
        f"... [truncated ~{omitted} chars in middle; read_file for full content] ...\n"
        f"{text[-tail_len:] if tail_len > 0 else ''}"
    )


def parse_iso_epoch(ts_str: Any) -> float | None:
    if not isinstance(ts_str, str) or not ts_str:
        return None
    try:
        norm = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
        return datetime.fromisoformat(norm).timestamp()
    except ValueError:
        return None


def infer_cid_from_transcript_path(tpath: Path) -> str:
    parts = tpath.parts
    if len(parts) >= 4 and parts[-2] == "logs" and parts[-3] == ".system_generated":
        return parts[-4]
    return tpath.parent.name


def read_first_step_info(jsonl_path: Path) -> tuple[int, float | None] | None:
    try:
        with open(jsonl_path, "rb") as f:
            for _ in range(16):
                raw = f.readline()
                if not raw:
                    return None
                if not raw.strip():
                    continue
                obj = json.loads(raw.decode("utf-8", "replace"))
                sidx = obj.get("step_index")
                if isinstance(sidx, int):
                    return sidx, parse_iso_epoch(obj.get("created_at"))
    except (OSError, json.JSONDecodeError):
        return None
    return None


def find_step_epoch_in_transcript(jsonl_path: Path, target_step: int) -> tuple[int, float | None] | None:
    try:
        st_size = jsonl_path.stat().st_size
        if st_size <= 0:
            return None
        tail_window = 65536
        with open(jsonl_path, "rb") as fb:
            seek_pos = max(0, st_size - tail_window)
            fb.seek(seek_pos)
            chunk = fb.read()
        raw_lines = chunk.splitlines()
        if seek_pos > 0 and raw_lines:
            raw_lines = raw_lines[1:]

        last_step: int | None = None
        for raw in reversed(raw_lines):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue
            sidx = obj.get("step_index")
            if not isinstance(sidx, int):
                continue
            if last_step is None:
                last_step = sidx
                if last_step < target_step:
                    return None
            if sidx == target_step:
                return last_step, parse_iso_epoch(obj.get("created_at"))
            if sidx < target_step:
                return None

        step_pat = re.compile(rb'"step_index"\s*:\s*' + str(target_step).encode("ascii") + rb"\b")
        with open(jsonl_path, "rb") as fb:
            for raw in fb:
                if step_pat.search(raw[:160]):
                    try:
                        obj = json.loads(raw.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        continue
                    if obj.get("step_index") == target_step:
                        return (last_step or target_step), parse_iso_epoch(obj.get("created_at"))
        return None
    except OSError:
        return None


def load_history_fork_hints(brain_dir: Path) -> tuple[dict[str, set[str]], list[tuple[str, float]]]:
    cid_workspaces: dict[str, set[str]] = {}
    fork_events: list[tuple[str, float]] = []
    hist_path = brain_dir.parent / "history.jsonl"
    if not hist_path.is_file():
        return cid_workspaces, fork_events
    try:
        st_size = hist_path.stat().st_size
        with open(hist_path, "rb") as fb:
            seek_pos = max(0, st_size - 524288)
            fb.seek(seek_pos)
            lines = fb.read().splitlines()
        if seek_pos > 0 and lines:
            lines = lines[1:]
        for raw in lines:
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue
            cid = obj.get("conversationId")
            ws = obj.get("workspace")
            if isinstance(cid, str) and cid:
                if isinstance(ws, str) and ws:
                    cid_workspaces.setdefault(cid, set()).add(ws)
                if obj.get("display") == "/fork" and isinstance(obj.get("timestamp"), (int, float)):
                    fork_events.append((cid, float(obj["timestamp"]) / 1000.0))
    except OSError:
        pass
    return cid_workspaces, fork_events


def validate_cached_ancestors(cached: Any, cur_first_step: int) -> list[dict[str, Any]] | None:
    if not isinstance(cached, list) or not cached:
        return None
    cleaned: list[dict[str, Any]] = []
    for item in cached:
        if not isinstance(item, dict):
            return None
        p_str, cid, s_min, s_max = item.get("path"), item.get("cid"), item.get("min_step"), item.get("max_step")
        if (
            not isinstance(p_str, str) or not isinstance(cid, str)
            or not isinstance(s_min, int) or not isinstance(s_max, int)
            or s_min > s_max or not Path(p_str).is_file()
        ):
            return None
        cleaned.append({"cid": cid, "path": p_str, "min_step": s_min, "max_step": s_max})
    for idx in range(len(cleaned) - 1):
        if cleaned[idx]["max_step"] + 1 != cleaned[idx + 1]["min_step"]:
            return None
    return cleaned if cleaned[-1]["max_step"] + 1 == cur_first_step else None


def resolve_fork_ancestors(full_path: Path, cached_ancestors: Any = None) -> list[dict[str, Any]]:
    first_info = read_first_step_info(full_path)
    if first_info is None or first_info[0] <= 0:
        return []
    cur_first_step, cur_first_epoch = first_info
    valid_cache = validate_cached_ancestors(cached_ancestors, cur_first_step)
    if valid_cache is not None:
        return valid_cache

    parts = full_path.parts
    if len(parts) < 5 or parts[-2] != "logs" or parts[-3] != ".system_generated":
        return []
    brain_dir = full_path.parents[3]
    if not brain_dir.is_dir():
        return []

    cid_workspaces, fork_events = load_history_fork_hints(brain_dir)
    cur_cid = infer_cid_from_transcript_path(full_path)
    visited: set[str] = {cur_cid}
    ancestors_rev: list[dict[str, Any]] = []
    child_cid, child_first_step, child_first_epoch = cur_cid, cur_first_step, cur_first_epoch

    for _ in range(MAX_FORK_DEPTH):
        if child_first_step <= 0:
            break
        need_prev = child_first_step - 1
        child_ws = cid_workspaces.get(child_cid, set())
        best_score: tuple[int, int, int, float] | None = None
        best_seg: tuple[str, Path, int, float | None] | None = None

        try:
            cand_dirs = list(brain_dir.iterdir())
        except OSError:
            break

        for cand_dir in cand_dirs:
            cand_cid = cand_dir.name
            if cand_cid in visited or not cand_dir.is_dir():
                continue
            cand_logs = cand_dir / ".system_generated" / "logs"
            cand_full = cand_logs / "transcript_full.jsonl"
            if not cand_full.is_file():
                cand_full = cand_logs / "transcript.jsonl"
                if not cand_full.is_file():
                    continue
            cand_first = read_first_step_info(cand_full)
            if cand_first is None or cand_first[0] < 0 or cand_first[0] > need_prev:
                continue
            hit = find_step_epoch_in_transcript(cand_full, need_prev)
            if hit is None:
                continue
            cand_last_step, prev_epoch = hit
            if child_first_epoch is not None and prev_epoch is not None:
                if prev_epoch > child_first_epoch + 5.0:
                    continue
                time_delta = max(0.0, child_first_epoch - prev_epoch)
            else:
                time_delta = 1e9

            fork_cmd_match = int(any(
                fcid == cand_cid
                and (prev_epoch is None or fts >= prev_epoch - 5.0)
                and (child_first_epoch is None or fts <= child_first_epoch + 5.0)
                for fcid, fts in fork_events
            ))
            cand_ws = cid_workspaces.get(cand_cid, set())
            same_ws = int(bool(child_ws and cand_ws and (child_ws & cand_ws)))
            exact_tip = int(cand_last_step == need_prev)
            score = (fork_cmd_match, same_ws, exact_tip, -time_delta)
            if best_score is None or score > best_score:
                best_score = score
                best_seg = (cand_cid, cand_full, cand_first[0], cand_first[1])

        if best_seg is None:
            break
        p_cid, p_path, p_first_step, p_first_epoch = best_seg
        ancestors_rev.append({"cid": p_cid, "path": str(p_path), "min_step": p_first_step, "max_step": need_prev})
        visited.add(p_cid)
        child_cid, child_first_step, child_first_epoch = p_cid, p_first_step, p_first_epoch
        if p_first_step <= 0:
            break

    ancestors_rev.reverse()
    return ancestors_rev


def find_transcript_files(payload: dict[str, Any]) -> tuple[Path | None, Path | None, Path | None]:
    tp = payload.get("transcriptPath") or ""
    ad = payload.get("artifactDirectoryPath") or ""
    cid = payload.get("conversationId") or ""
    candidates: list[Path] = []
    if tp:
        candidates.append(Path(tp))
    if ad:
        candidates.append(Path(ad) / ".system_generated" / "logs" / "transcript.jsonl")
    if cid:
        candidates.append(
            Path.home() / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        )
    compact_path = next((c for c in candidates if c.is_file()), None)
    if compact_path is None:
        return None, None, None
    logs_dir = compact_path.parent
    full_path = logs_dir / "transcript_full.jsonl"
    return compact_path, (full_path if full_path.is_file() else compact_path), logs_dir / "rehydrate_state.json"


def scan_compact_tail(compact_path: Path, prev_offset: int, prev_cp: int | None) -> tuple[int | None, int, int]:
    st_size = compact_path.stat().st_size
    if st_size == prev_offset and prev_offset > 0:
        return prev_cp, -1, st_size
    use_incremental = False
    if 0 < prev_offset < st_size:
        with open(compact_path, "rb") as fb_chk:
            fb_chk.seek(prev_offset - 1)
            use_incremental = fb_chk.read(1) == b"\n"
    latest_cp = prev_cp if use_incremental else None
    max_step = -1
    with open(compact_path, "rb") as fb:
        if use_incremental:
            fb.seek(prev_offset)
        for raw_line in fb:
            if not raw_line.strip():
                continue
            if b'"CHECKPOINT"' in raw_line:
                try:
                    obj = json.loads(raw_line.decode("utf-8", "replace"))
                    sidx = obj.get("step_index", -1)
                    max_step = max(max_step, sidx)
                    if obj.get("type") == "CHECKPOINT":
                        latest_cp = sidx
                except json.JSONDecodeError:
                    pass
            else:
                m = re.search(rb'"step_index"\s*:\s*(\d+)', raw_line[:128])
                if m:
                    max_step = max(max_step, int(m.group(1)))
    return latest_cp, max_step, st_size


def format_user_timeline(
    user_messages: list[tuple[int, str, Path | None, int]],
) -> tuple[str, int, int, int, int]:
    total_real = sum(1 for _, txt, _, _ in user_messages if not txt.startswith("--- [/fork branch "))

    def render_pass(fold_before_recent: int) -> tuple[list[str], int, int, int]:
        lines: list[str] = []
        idx = 0
        kept_real = 0
        filtered_short = 0
        folded_pastes = 0
        verbatim_cutoff = total_real - RECENT_USER_VERBATIM_COUNT
        fold_cutoff = total_real - fold_before_recent
        for step_s, txt, spath, lno in user_messages:
            if txt.startswith("--- [/fork branch "):
                lines.append(f"- {txt}")
                continue
            idx += 1
            if idx > 1 and idx <= verbatim_cutoff and is_low_info_short_turn(txt):
                filtered_short += 1
                continue
            out_txt = txt
            if idx <= fold_cutoff:
                out_txt, did_fold = fold_user_paste(txt, spath, lno, step_s)
                if did_fold:
                    folded_pastes += 1
            kept_real += 1
            lines.append(f"- [#{idx} @ step {step_s}]: {out_txt}")
        return lines, kept_real, filtered_short, folded_pastes

    user_lines, kept_count, filtered_short_count, folded_paste_count = render_pass(RECENT_USER_VERBATIM_COUNT)
    all_user_block = "\n".join(user_lines)

    if len(all_user_block) > BUDGET_ALL_USER_CHARS and total_real > 10:
        user_lines, kept_count, filtered_short_count, folded_paste_count = render_pass(10)
        all_user_block = "\n".join(user_lines)

    if len(all_user_block) > BUDGET_ALL_USER_CHARS and len(user_lines) > 8:
        head_part = "\n".join(user_lines[:5])
        tail_lines: list[str] = []
        used = len(head_part) + 100
        for ul in reversed(user_lines[5:]):
            if used + len(ul) + 1 > BUDGET_ALL_USER_CHARS:
                break
            tail_lines.append(ul)
            used += len(ul) + 1
        tail_lines.reverse()
        all_user_block = f"{head_part}\n- [... earlier middle prompts omitted for budget ...]\n" + "\n".join(tail_lines)

    return all_user_block, total_real, kept_count, filtered_short_count, folded_paste_count


def build_rehydration(
    full_path: Path,
    up_to_checkpoint_step: int | None = None,
    ancestors: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    checkpoints: list[int] = []
    already_rehydrated_after: set[int] = set()
    with open(full_path, "r", encoding="utf-8", errors="replace") as f:
        last_cp: int | None = None
        for line in f:
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            step_idx = obj.get("step_index", -1)
            if up_to_checkpoint_step is not None and step_idx > up_to_checkpoint_step:
                break
            stype = obj.get("type")
            if stype == "CHECKPOINT":
                checkpoints.append(step_idx)
                last_cp = step_idx
            elif stype == "SYSTEM_MESSAGE" and last_cp is not None:
                if MARKER_PREFIX in str(obj.get("content") or ""):
                    already_rehydrated_after.add(last_cp)

    if not checkpoints:
        return None
    target_cp = checkpoints[-1]
    if up_to_checkpoint_step is None and target_cp in already_rehydrated_after:
        return None

    cur_cid = infer_cid_from_transcript_path(full_path)
    cur_first_info = read_first_step_info(full_path)
    cur_first_step = cur_first_info[0] if cur_first_info is not None else 0
    resolved_ancestors = ancestors if ancestors is not None else resolve_fork_ancestors(full_path)
    segments: list[dict[str, Any]] = [
        *resolved_ancestors,
        {"cid": cur_cid, "path": str(full_path), "min_step": cur_first_step, "max_step": target_cp - 1},
    ]

    user_messages: list[tuple[int, str, Path | None, int]] = []
    dialogue_entries: list[str] = []
    modified_touch: dict[str, int] = {}
    read_touch: dict[str, int] = {}
    skill_spec_touch: dict[str, int] = {}
    touched_paths: dict[str, int] = {}
    pending_tools: list[str] = []

    for seg_idx, seg in enumerate(segments):
        seg_path = Path(seg["path"])
        seg_min = int(seg["min_step"])
        seg_max = min(int(seg["max_step"]), target_cp - 1)
        if seg_min > seg_max or not seg_path.is_file():
            continue
        if seg_idx > 0:
            fork_banner = f"--- [/fork branch {str(segments[seg_idx - 1]['cid'])[:8]} -> {str(seg['cid'])[:8]} @ step {seg_min}] ---"
            user_messages.append((seg_min, fork_banner, None, 0))
            dialogue_entries.append(fork_banner)

        with open(seg_path, "r", encoding="utf-8", errors="replace") as f:
            for line_no, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                step_idx = obj.get("step_index", -1)
                if step_idx < seg_min:
                    continue
                if step_idx > seg_max:
                    break
                stype = obj.get("type")
                if stype == "USER_INPUT":
                    utext = extract_user_text(str(obj.get("content") or ""))
                    if utext:
                        user_messages.append((step_idx, utext, seg_path, line_no))
                        dialogue_entries.append(f"[Step {step_idx} | User]:\n{utext}")
                    pending_tools.clear()
                elif stype == "PLANNER_RESPONSE":
                    tcs = obj.get("tool_calls") or []
                    if tcs:
                        pending_tools.append(summarize_tool_calls(tcs))
                        for tc in tcs:
                            tname = tc.get("name")
                            targs = tc.get("args") or {}
                            fpath = extract_tool_file_path(targs)
                            if fpath:
                                touched_paths[fpath] = step_idx
                                if is_skill_or_spec(fpath) and is_eligible_text_file(fpath):
                                    skill_spec_touch[fpath] = step_idx
                                elif tname in WRITE_TOOL_NAMES:
                                    modified_touch[fpath] = step_idx
                                elif tname in READ_TOOL_NAMES:
                                    read_touch[fpath] = step_idx
                            elif tname in ("run_command", "run_in_terminal"):
                                cmd_str = str(targs.get("CommandLine") or targs.get("Command") or "")
                                for cand in ABS_PATH_RE.findall(cmd_str)[:8]:
                                    cleaned = cand.rstrip(".,;:)'\"`")
                                    if len(cleaned) >= 4:
                                        touched_paths[cleaned] = step_idx
                    mcontent = str(obj.get("content") or "").strip()
                    if mcontent:
                        tool_prefix = ""
                        if pending_tools:
                            joined_tools = " -> ".join(pending_tools[:6])
                            if len(pending_tools) > 6:
                                joined_tools += f" (+{len(pending_tools) - 6} steps)"
                            tool_prefix = f"  (Tools run: {joined_tools})\n"
                            pending_tools.clear()
                        dialogue_entries.append(f"[Step {step_idx} | Assistant]:\n{tool_prefix}{mcontent}")

    if pending_tools:
        dialogue_entries.append(f"[Pre-Compaction In-Progress Tools]: {' -> '.join(pending_tools[:6])}")

    (
        all_user_block,
        real_user_count,
        kept_user_count,
        filtered_short_count,
        folded_paste_count,
    ) = format_user_timeline(user_messages)

    kept_turns: list[str] = []
    used_turns = 0
    for entry in reversed(dialogue_entries):
        clipped_entry = entry if len(entry) <= 6000 else (entry[:4500] + "\n...[turn clipped]...\n" + entry[-1200:])
        if used_turns + len(clipped_entry) > BUDGET_RECENT_TURNS_CHARS and kept_turns:
            break
        kept_turns.append(clipped_entry)
        used_turns += len(clipped_entry) + 2
    kept_turns.reverse()

    skill_blocks: list[str] = []
    used_skills = 0
    for spath, sstep in sorted(skill_spec_touch.items(), key=lambda x: x[1], reverse=True):
        if not is_eligible_text_file(spath):
            continue
        rem = BUDGET_SKILLS_SPECS_CHARS - used_skills
        if rem < 800:
            break
        content = read_text_clipped(spath, min(BUDGET_SINGLE_FILE_CHARS, rem))
        if content:
            block = f"### `{spath}` (touched @ step {sstep})\n```\n{content}\n```"
            skill_blocks.append(block)
            used_skills += len(block)

    mod_candidates = [
        (p, st) for p, st in sorted(modified_touch.items(), key=lambda x: x[1], reverse=True)
        if p not in skill_spec_touch and is_eligible_text_file(p)
    ][:MAX_MODIFIED_FILES]
    mod_set = {p for p, _ in mod_candidates}
    ref_candidates = [
        (p, st) for p, st in sorted(read_touch.items(), key=lambda x: x[1], reverse=True)
        if p not in skill_spec_touch and p not in mod_set and is_eligible_text_file(p)
    ][:MAX_REFERENCED_FILES]

    file_blocks: list[str] = []
    used_files = 0
    for role_label, items in (("Modified", mod_candidates), ("Referenced", ref_candidates)):
        for fpath, fstep in items:
            rem = BUDGET_FILES_TOTAL_CHARS - used_files
            if rem < 1000:
                break
            content = read_text_clipped(fpath, min(BUDGET_SINGLE_FILE_CHARS, rem))
            if content:
                block = f"### [{role_label} @ step {fstep}] `{fpath}`\n```\n{content}\n```"
                file_blocks.append(block)
                used_files += len(block)

    lineage_tag = ""
    if resolved_ancestors:
        chain_parts = [
            f"{str(seg['cid'])[:8]}({seg['min_step']}..{min(int(seg['max_step']), target_cp - 1)})"
            for seg in segments
            if int(seg["min_step"]) <= min(int(seg["max_step"]), target_cp - 1)
        ]
        lineage_tag = f" | fork_lineage={'->'.join(chain_parts)}"

    if filtered_short_count > 0 or folded_paste_count > 0:
        sec1_hdr = (
            f"## 1. Complete User Request Timeline "
            f"({kept_user_count}/{real_user_count} messages; last {min(real_user_count, RECENT_USER_VERBATIM_COUNT)} verbatim, "
            f"{filtered_short_count} older <={SHORT_USER_MAX_CHARS}-char elliptical turns filtered)"
        )
    else:
        sec1_hdr = f"## 1. Complete User Request Timeline ({real_user_count} messages verbatim)"

    repo_rule_entries = find_repo_rule_files(touched_paths)
    raw_transcript_paths: list[str] = []
    for seg in segments:
        sp_str = str(seg.get("path") or "")
        if sp_str and sp_str not in raw_transcript_paths:
            raw_transcript_paths.append(sp_str)
    transcript_list_md = "\n".join(f"  - `{p}`" for p in raw_transcript_paths)

    header_note = (
        "The harness just compacted earlier history into `<CONTEXT_SUMMARY>`, which is lossy.\n"
        "Below is a PARTIAL verbatim slice rehydrated from local logs and disk "
        "(user request timeline, recent pre-compaction turns, and a few recently touched files).\n"
        "- Whenever `<CONTEXT_SUMMARY>` conflicts with the verbatim text or live files below, "
        "ALWAYS trust the records below.\n"
        "- Do NOT treat this slice as the complete world state: earlier tool outputs, environment setups, "
        "and older files are NOT all included here.\n"
        "- Absence from `<CONTEXT_SUMMARY>` or this block does NOT mean a capability, file, or prior setup "
        "does not exist. Before claiming something is unavailable or asking the user to check manually, "
        "verify on disk or search the full raw transcript(s):\n"
        f"{transcript_list_md}"
    )

    sections = [
        f"{MARKER_PREFIX} | checkpoint={target_cp}{lineage_tag}]",
        header_note,
        f"{sec1_hdr}\n{all_user_block}",
        (
            f"## 2. Recent Pre-Compaction Verbatim Dialogue ({len(kept_turns)} entries kept verbatim)\n"
            "*(Note: The messages below are the actual pre-compaction turns kept verbatim.)*\n\n"
            + "\n\n".join(kept_turns)
        ),
    ]
    sec3_parts: list[str] = []
    if repo_rule_entries:
        sec3_parts.append(
            "### Touched Repo Rule Files (Paths Only)\n"
            "*(AGY only auto-loads rules from cwd upward; read the relevant file below when working in that repo.)*\n"
            + "\n".join(f"- `{rpath}` (repo touched @ step {rstep})" for rpath, rstep in repo_rule_entries)
        )
    sec3_parts.extend(skill_blocks)
    if sec3_parts:
        sections.append("## 3. Restored Active Skills, Spec Docs & Repo Rule Pointers\n" + "\n\n".join(sec3_parts))
    if file_blocks:
        sections.append("## 4. Restored Active Workspace Files (Live Disk Read)\n" + "\n\n".join(file_blocks))

    full_msg = "\n\n".join(sections)
    chunks = split_into_inject_chunks(sections, max_bytes=MAX_INJECT_STEP_BYTES, checkpoint=target_cp)
    return full_msg, {
        "checkpoint": target_cp,
        "fork_hops": len(resolved_ancestors),
        "user_msgs": real_user_count,
        "kept_user_msgs": kept_user_count,
        "filtered_short_msgs": filtered_short_count,
        "folded_paste_msgs": folded_paste_count,
        "kept_turns": len(kept_turns),
        "repo_rules": len(repo_rule_entries),
        "skills": len(skill_blocks),
        "files": len(file_blocks),
        "chars": len(full_msg),
        "utf8_bytes": len(full_msg.encode("utf-8")),
        "inject_chunks": len(chunks),
        "chunks": chunks,
        "est_tokens": len(full_msg) // 3,
    }


def _split_oversized_block(text: str, max_bytes: int) -> list[str]:
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]
    pieces: list[str] = []
    cur_lines: list[str] = []
    cur_bytes = 0
    for line in text.split("\n"):
        lb = len(line.encode("utf-8")) + 1
        if lb > max_bytes:
            if cur_lines:
                pieces.append("\n".join(cur_lines))
                cur_lines, cur_bytes = [], 0
            # Hard-slice an ultra-long single line safely by characters
            buf: list[str] = []
            bb = 0
            for ch in line:
                cb = len(ch.encode("utf-8"))
                if bb + cb > max_bytes - 64 and buf:
                    pieces.append("".join(buf))
                    buf, bb = [], 0
                buf.append(ch)
                bb += cb
            if buf:
                pieces.append("".join(buf))
            continue
        if cur_lines and cur_bytes + lb > max_bytes:
            pieces.append("\n".join(cur_lines))
            cur_lines, cur_bytes = [line], lb
        else:
            cur_lines.append(line)
            cur_bytes += lb
    if cur_lines:
        pieces.append("\n".join(cur_lines))
    return pieces


def split_into_inject_chunks(
    sections: list[str],
    max_bytes: int = MAX_INJECT_STEP_BYTES,
    checkpoint: int | None = None,
) -> list[str]:
    """Pack sections into <=max_bytes UTF-8 chunks so no single SystemMessageStep hits AGY's 48 KiB cap."""
    header_reserve = 96
    limit = max(4096, max_bytes - header_reserve)
    atomic_blocks: list[str] = []
    for sec in sections:
        if len(sec.encode("utf-8")) <= limit:
            atomic_blocks.append(sec)
        else:
            # Prefer splitting on turn/file boundaries so fenced code blocks stay intact
            sub_items = re.split(r"\n\n(?=### |\[Step |\[Pre-Compaction |--- \[/fork )", sec)
            for item in sub_items:
                if len(item.encode("utf-8")) <= limit:
                    atomic_blocks.append(item)
                else:
                    for para in item.split("\n\n"):
                        atomic_blocks.extend(_split_oversized_block(para, limit))

    raw_chunks: list[str] = []
    cur_parts: list[str] = []
    cur_bytes = 0
    for blk in atomic_blocks:
        bb = len(blk.encode("utf-8"))
        sep = 2 if cur_parts else 0
        if cur_parts and cur_bytes + sep + bb > limit:
            raw_chunks.append("\n\n".join(cur_parts))
            cur_parts = [blk]
            cur_bytes = bb
        else:
            cur_parts.append(blk)
            cur_bytes += sep + bb
    if cur_parts:
        raw_chunks.append("\n\n".join(cur_parts))

    if len(raw_chunks) <= 1:
        return raw_chunks

    cp_note = f" | checkpoint={checkpoint}" if checkpoint is not None else ""
    total = len(raw_chunks)
    tagged: list[str] = []
    for idx, ch in enumerate(raw_chunks, 1):
        if idx == 1:
            tagged.append(ch)
        else:
            tagged.append(f"[POST-COMPACT REHYDRATION cont. part {idx}/{total}{cp_note}]\n\n{ch}")
    return tagged


def save_state(state_path: Path, cp: int | None, offset: int, fork_ancestors: list[dict[str, Any]] | None = None) -> None:
    try:
        data: dict[str, Any] = {"last_rehydrated_checkpoint": cp, "checked_offset": offset}
        if fork_ancestors:
            data["fork_ancestors"] = fork_ancestors
        state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def main() -> None:
    try:
        raw_in = sys.stdin.read()
        if not raw_in.strip():
            print("{}")
            return
        payload = json.loads(raw_in)
        compact_path, full_path, state_path = find_transcript_files(payload)
        if compact_path is None or full_path is None or state_path is None:
            print("{}")
            return

        had_state = state_path.is_file()
        state: dict[str, Any] = {}
        if had_state:
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                had_state = False

        prev_cp = state.get("last_rehydrated_checkpoint")
        prev_offset = int(state.get("checked_offset") or 0)
        cached_ancestors = state.get("fork_ancestors")
        latest_cp, max_step, new_offset = scan_compact_tail(compact_path, prev_offset, prev_cp)

        if latest_cp is None or latest_cp == prev_cp:
            save_state(state_path, latest_cp, new_offset, cached_ancestors)
            print("{}")
            return

        if not had_state and max_step > latest_cp and (max_step - latest_cp) > FRESH_CHECKPOINT_MAX_GAP:
            ancestors = resolve_fork_ancestors(full_path, cached_ancestors)
            save_state(state_path, latest_cp, new_offset, ancestors)
            print("{}")
            return

        ancestors = resolve_fork_ancestors(full_path, cached_ancestors)
        res = build_rehydration(full_path, ancestors=ancestors)
        save_state(state_path, latest_cp, new_offset, ancestors)
        if res is None:
            print("{}")
            return

        full_msg, stats = res
        chunks = stats.get("chunks") or [full_msg]
        print(
            json.dumps(
                {"injectSteps": [{"systemMessage": {"systemMessage": c}} for c in chunks]},
                ensure_ascii=False,
            )
        )
    except Exception:
        print("{}")


if __name__ == "__main__":
    main()
