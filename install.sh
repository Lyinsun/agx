#!/usr/bin/env bash
# 安装 / 卸载 agx 多账号工具集（软链模式，仓库更新即时生效，不动现有账号池数据）
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${AGX_INSTALL_BIN:-$HOME/.local/bin}"
GEMINI_CFG_DIR="${HOME}/.gemini/config"
AGX_CFG_DIR="${HOME}/.config/agx"

WITH_STATUSLINE=0
WITH_HOOKS=0
WITH_KABOO_SYNC=0
UNINSTALL=0

usage() {
	cat <<'EOF'
用法：./install.sh [选项]
  --all              安装 CLI + 状态栏/窗口标题 + PreInvocation Hooks + 配置文件模板（不动已有配置）
  --with-statusline  同时软链 statusline.sh 和 title.sh 到 ~/.gemini/config/
  --with-hooks       同时软链压缩回水/防静默 Hook 到 ~/.gemini/config/hooks/ 并安全合并进 hooks.json
  --with-kaboo-sync  同时软链 agx-kaboo-sync 到 ~/.local/bin/
  --uninstall        仅移除由本仓库创建的软链与对应 hooks.json 条目（不删账号池数据与配置文件）
  -h, --help         显示帮助
EOF
}

while [ $# -gt 0 ]; do
	case "$1" in
		--all) WITH_STATUSLINE=1; WITH_HOOKS=1; WITH_KABOO_SYNC=1; shift ;;
		--with-statusline) WITH_STATUSLINE=1; shift ;;
		--with-hooks) WITH_HOOKS=1; shift ;;
		--with-kaboo-sync) WITH_KABOO_SYNC=1; shift ;;
		--uninstall) UNINSTALL=1; shift ;;
		-h|--help) usage; exit 0 ;;
		*) echo "未知参数：$1" >&2; usage; exit 2 ;;
	esac
done

link_file() {
	local src="$1" dst="$2"
	mkdir -p "$(dirname "$dst")"
	if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$src" ]; then
		echo "  [已是最新] $dst -> $src"
		return 0
	fi
	if [ -e "$dst" ] || [ -L "$dst" ]; then
		local bak="${dst}.bak-$(date +%Y%m%d%H%M%S)"
		mv "$dst" "$bak"
		echo "  [已备份] $dst -> $bak"
	fi
	ln -s "$src" "$dst"
	echo "  [已安装] $dst -> $src"
}

unlink_if_repo() {
	local dst="$1"
	if [ -L "$dst" ]; then
		local tgt; tgt=$(readlink "$dst")
		case "$tgt" in
			"$REPO_DIR"/*) rm -f "$dst"; echo "  [已卸载] $dst" ;;
			*) echo "  [跳过] $dst 指向 $tgt（非本仓库）" ;;
		esac
	fi
}

merge_hooks_json() {
	local hooks_file="$GEMINI_CFG_DIR/hooks.json"
	local py_bin="${AGX_HOOK_PYTHON:-python3}"
	python3 -I - "$hooks_file" "$py_bin" <<'PY'
import json, os, sys
from pathlib import Path

hooks_file = Path(sys.argv[1])
py_bin = sys.argv[2].strip() or "python3"
hooks_file.parent.mkdir(parents=True, exist_ok=True)

data = {}
if hooks_file.exists():
    try:
        loaded = json.loads(hooks_file.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            print(f"  [跳过] {hooks_file} 顶层不是 JSON 对象，未修改", file=sys.stderr)
            sys.exit(0)
        data = loaded
    except Exception as exc:
        print(f"  [跳过] {hooks_file} 解析失败（{exc}），未修改", file=sys.stderr)
        sys.exit(0)

desired = {
    "post-compact-rehydrate": {
        "enabled": True,
        "PreInvocation": [
            {
                "type": "command",
                "command": f"{py_bin} ~/.gemini/config/hooks/rehydrate_after_compact.py",
                "timeout": 10,
            }
        ],
    },
    "silent-turn-nudge": {
        "enabled": True,
        "PreInvocation": [
            {
                "type": "command",
                "command": f"{py_bin} ~/.gemini/config/hooks/silent_turn_nudge.py",
                "timeout": 5,
            }
        ],
    },
}

changed = False
for key, val in desired.items():
    if data.get(key) != val:
        data[key] = val
        changed = True

if changed or not hooks_file.exists():
    tmp = hooks_file.with_name(f".hooks.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, hooks_file)
    print(f"  [已注册] {hooks_file}（post-compact-rehydrate / silent-turn-nudge）")
else:
    print(f"  [已是最新] {hooks_file}（post-compact-rehydrate / silent-turn-nudge）")
PY
}

remove_hooks_json() {
	local hooks_file="$GEMINI_CFG_DIR/hooks.json"
	[ -f "$hooks_file" ] || return 0
	python3 -I - "$hooks_file" <<'PY'
import json, os, sys
from pathlib import Path

hooks_file = Path(sys.argv[1])
try:
    data = json.loads(hooks_file.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)
if not isinstance(data, dict):
    sys.exit(0)

markers = {
    "post-compact-rehydrate": "rehydrate_after_compact.py",
    "silent-turn-nudge": "silent_turn_nudge.py",
}
removed = []
for key, script_name in markers.items():
    entry = data.get(key)
    if isinstance(entry, dict) and script_name in json.dumps(entry, ensure_ascii=False):
        data.pop(key, None)
        removed.append(key)

if removed:
    tmp = hooks_file.with_name(f".hooks.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, hooks_file)
    print(f"  [已移除] {hooks_file} 条目：{', '.join(removed)}")
PY
}

if [ "$UNINSTALL" -eq 1 ]; then
	for f in "$BIN_DIR/agx" "$BIN_DIR/agyx" "$BIN_DIR/agx-tui" "$BIN_DIR/agx-web" "$BIN_DIR/agx-appeal-watch" "$BIN_DIR/agx-kaboo-sync" \
		"$GEMINI_CFG_DIR/statusline.sh" "$GEMINI_CFG_DIR/title.sh" \
		"$GEMINI_CFG_DIR/hooks/rehydrate_after_compact.py" "$GEMINI_CFG_DIR/hooks/silent_turn_nudge.py"; do
		unlink_if_repo "$f"
	done
	remove_hooks_json
	exit 0
fi

chmod 755 "$REPO_DIR/bin/"* "$REPO_DIR/config/"*.sh "$REPO_DIR/config/hooks/"*.py "$REPO_DIR/install.sh"

echo "1. 安装核心 CLI 到 $BIN_DIR"
link_file "$REPO_DIR/bin/agx" "$BIN_DIR/agx"
link_file "$REPO_DIR/bin/agx" "$BIN_DIR/agyx"
link_file "$REPO_DIR/bin/agx-tui" "$BIN_DIR/agx-tui"
link_file "$REPO_DIR/bin/agx-web" "$BIN_DIR/agx-web"
link_file "$REPO_DIR/bin/agx-appeal-watch" "$BIN_DIR/agx-appeal-watch"

if [ "$WITH_KABOO_SYNC" -eq 1 ]; then
	echo "2. 安装用量统计同步工具"
	link_file "$REPO_DIR/bin/agx-kaboo-sync" "$BIN_DIR/agx-kaboo-sync"
fi

if [ "$WITH_STATUSLINE" -eq 1 ]; then
	echo "3. 安装 Antigravity CLI 状态栏与窗口标题脚本"
	link_file "$REPO_DIR/config/statusline.sh" "$GEMINI_CFG_DIR/statusline.sh"
	link_file "$REPO_DIR/config/title.sh" "$GEMINI_CFG_DIR/title.sh"
fi

if [ "$WITH_HOOKS" -eq 1 ]; then
	echo "4. 安装 Antigravity CLI PreInvocation Hooks（压缩回水与防静默轻推）"
	link_file "$REPO_DIR/config/hooks/rehydrate_after_compact.py" "$GEMINI_CFG_DIR/hooks/rehydrate_after_compact.py"
	link_file "$REPO_DIR/config/hooks/silent_turn_nudge.py" "$GEMINI_CFG_DIR/hooks/silent_turn_nudge.py"
	merge_hooks_json
fi

mkdir -p "$AGX_CFG_DIR"
if [ ! -f "$AGX_CFG_DIR/config.env" ]; then
	cp "$REPO_DIR/config.env.example" "$AGX_CFG_DIR/config.env"
	chmod 600 "$AGX_CFG_DIR/config.env"
	echo "5. 已生成默认配置文件：$AGX_CFG_DIR/config.env（按需修改代理等配置）"
else
	echo "5. 保留已有配置：$AGX_CFG_DIR/config.env"
fi

echo ""
echo "安装完成。确认 $BIN_DIR 在 PATH 中后可运行：agx --help / agx ls / agx pick --explain"
