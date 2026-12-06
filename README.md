# agx

轻量、无守护进程的多账号 [Antigravity CLI](https://antigravity.google)（`agy`）管理工具集：自动挑选有额度的账号、按模型组隔离 429 冷却、并在单个账号耗尽时将正在进行的会话无损移交到下一个账号续跑。

## 核心机制：自动选号与耗尽处理

### 1. 运行 `agx` 自动选择额度最高的账号

平时直接运行 `agx` 即可，无需手动加 `-a` 挑号：

```bash
# 直接启动：自动选当前可用容量最高的账号（考虑 Ultra/Pro 套餐权重、剩余比例与本机活跃会话数）
agx

# 指定模型或无头执行：按目标模型对应的额度组自动选余量最高的号
agx --model gemini-4-neon-high
agx -p "总结当前仓库的目录结构"

# 查看当前全池实时打分与自动选中的账号
agx pick --explain gemini-4-neon-high
```

每次不带 `-a` 启动时，内部按 4 步自动选号：

1. **按模型映射额度组**：根据目标模型对应到 `Gemini`、`Claude/GPT` 或 `Argon` 额度组。
2. **过滤不可用账号**：跳过 `bad:`、目标组处于 `exhausted:<组>` 或 15 分钟 429 冷却中、任一未到期窗口剩余 ≤ 2%，以及 `models.txt` 中不含目标模型的账号。
3. **过期缓存自动复查**：额度缓存超过 30 分钟时，自动执行官方 `/usage` 刷新并重新判定。
4. **按可用容量最高排序 + LRU 轮转**：实时统计本机各账号正在运行的 `agy` 活跃会话数 `LIVE`，按 **`AVAIL = (套餐权重 × 剩余比例) / (1 + LIVE)`** 从高到低选号（Ultra 默认权重 `20.0`、Pro 权重 `1.0`、Free/Starter `0.2`，反映 Ultra 与 Pro 约 20 倍的真实额度差异），相对 5% 同档位按最久未用（LRU）轮转——活跃会话多的号自动降权分流，新会话优先落到余量最高的 Ultra/Pro 号。

### 2. 一个账号额度用完了怎么办？

| 场景 | 你需要做什么 | `agx` 背后的自动处理 |
| --- | --- | --- |
| **新开会话 / 下一个任务** | 直接照常跑 `agx` | 上一次会话退出时，`agx` 已扫描本次新建日志，将耗尽的模型组标为 `exhausted:<组>` 并写入 15 分钟冷却；下次 `agx` **自动跳过该号**，切到下一个有额度的号。 |
| **Claude 组用完，但想继续跑 Gemini** | 直接跑 `agx --model gemini-...` | 耗尽状态与冷却**按模型组隔离**（`exhausted:claude` 不会挡住同一账号剩余的 Gemini 额度）。 |
| **正在聊的交互会话跑到一半用完了** | 退出后运行 **`agx handoff <会话ID>`** | 自动排除原号并挑选下一个有额度的最优账号，通过 SQLite `backup()` 原子复制 WAL 会话库、`brain/`、`annotations/` 与当前目录信任记录，并直接 `--conversation` 接着聊（原账号副本保留不删）。 |
| **窗口重置、额度恢复后** | 无需操作（或手动 `agx usage <账号>`） | 过冷却期且满 30 分钟后，下次选号自动 `/usage` 复查并恢复 `ok`；也可在 `agx -a` 菜单按 `r` 立即刷新恢复。 |

![agx 自动加权选号与 handoff 跨账号续跑](docs/agx-rotate.png)

## 界面预览

### 交互式选号与运维 TUI（`agx -a` / `agx ui`）

需要手动挑号或排查池内状态时执行 `agx -a`（或 `agx ui`）：零依赖 `curses` 交互界面，支持自适应宽窄屏防花屏、滚动视口、套餐着色、`LIVE` 活跃会话数、过滤（`Tab`/`1-5`）、模糊搜索（`/`）、排序（`s`）、异步刷新当前号（`r`）或批量补刷待补刷号（`R`）、验证链接弹窗（`v`）、日志查看（`l`）与状态切换（`x`）；设 `AGYX_LEGACY_TUI=1` 可随时切回原 Bash 菜单：

![agx -a 交互式选号菜单](docs/agx-menu.png)

### 本地登录与测活面板（`agx-web`）

面向远程开发机批量添加账号的可选本地 Web 页面（默认仅监听 `127.0.0.1:8789`，需 `web.token` 鉴权）：生成 OAuth 登录链接、提交回调授权码自动收编、在隔离环境实测可用性与额度（坏号仅标 `bad`，不会暂停整池）：

![agx-web 本地管理面板](docs/agx-web.png)

## 设计原则

- **每个账号独立 `HOME`**：每个账号拥有独立的 `~/.local/share/agy-pool/accounts/<账号名>/home/`，多终端并发互不覆盖 OAuth 凭据与会话库；真实家目录的 `git`、`ssh`、`.gemini/skills`、`.gemini/config` 等通过软链共享。
- **零守护进程、不读取凭据文件**：所有登录、额度查询、模型列表和推理请求都交给官方 `agy` 进程完成，工具本身不读取、不解析、不打印 `antigravity-oauth-token`。
- **加权负载均衡与模型组隔离**：按 `(套餐权重 × 目标模型组剩余比例) / (1 + 当前活跃会话数)` 动态选号，同档位按最久未用（LRU）轮转；Gemini / Claude&GPT / Argon 三个额度组的 429 冷却与耗尽状态彼此独立。
- **跨账号无损续跑（`handoff`）**：某个账号额度耗尽后，通过 SQLite `backup()` 原子复制 WAL 会话库、`brain/`、`annotations/` 与当前目录信任记录到下一个可用账号并直接 `--conversation` 续跑。

## 目录结构

```text
agx/
├── bin/
│   ├── agx                 # 核心 CLI（多账号隔离、轮转选号、验证链接提取、handoff、模型目录缓存）
│   ├── agx-tui             # 零依赖 curses 交互式 TUI（agx -a / agx ui：过滤、搜索、异步刷新、验证/日志弹窗）
│   ├── agx-web             # 本地 Web 登录与隔离实测面板（默认仅监听 127.0.0.1 + token 鉴权）
│   ├── agx-kaboo-sync      # 将各账号会话库软链同步到 ~/.gemini/antigravity-cli/conversations/
│   └── agx-appeal-watch    # 隔离式异常/申诉账号定期存活巡检（恢复时自动落盘 usage.tsv 与 plan）
├── config/
│   ├── statusline.sh       # Antigravity CLI 3 行状态栏（模型、上下文、TPS、5h/周额度、目录/分支）
│   ├── title.sh            # 终端窗口标题脚本
│   └── hooks/
│       ├── rehydrate_after_compact.py  # PreInvocation Hook：压缩后无损回水 + 跨 /fork 祖先溯源
│       └── silent_turn_nudge.py        # PreInvocation Hook：长工具链防静默轻推
├── deploy/
│   ├── agx-sync-default.service.example # systemd --user 定时巡检服务模板（保护宿主机默认 agy）
│   └── agx-sync-default.timer.example   # systemd --user 每 5 分钟触发器模板
├── tests/
│   └── test_agx.py         # 隔离环境单元测试与脱敏守卫
├── config.env.example      # ~/.config/agx/config.env 配置模板
└── install.sh              # 软链安装 / 卸载脚本
```

## 快速安装

前置依赖：`bash`、`python3`（3.9+）、已安装的 `agy`（可选：`tmux` 用于 `agx-web`）。

```bash
git clone <你的仓库地址> ~/Code/agx
cd ~/Code/agx

# 仅安装核心 CLI（agx / agyx / agx-web / agx-appeal-watch）
./install.sh

# 安装全套（含状态栏、窗口标题、PreInvocation Hooks、agx-kaboo-sync 和默认 ~/.config/agx/config.env）
./install.sh --all

# 仅追加安装压缩回水与防静默 Hooks（安全合并进 ~/.gemini/config/hooks.json，不覆盖已有 Hook）
./install.sh --with-hooks

# 卸载（仅移除由本仓库创建的软链与对应 hooks.json 条目，不删账号池数据与配置文件）
./install.sh --uninstall
```

确保 `~/.local/bin` 在 `PATH` 中，验证：

```bash
agx --help
agx ls
```

## 配置说明

配置文件路径默认为 `~/.config/agx/config.env`（可用 `AGX_CONFIG` 覆盖），模板见 [config.env.example](config.env.example)。

命令行显式传入的环境变量优先级高于 `config.env`。常用配置项：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGYX_ROOT` | `~/.local/share/agy-pool` | 账号池数据目录 |
| `AGYX_AGY` | `~/.local/bin/agy`（回退 `PATH`） | `agy` 可执行文件路径 |
| `AGYX_PROXY` | `keep` | `keep` 沿用当前 shell 代理；也可固定指定如 `http://127.0.0.1:7890` |
| `AGYX_NO_PROXY` | `localhost,127.0.0.1,::1,10.0.0.0/8` | 固定代理时的直连列表 |
| `AGYX_HAKIMI_MODE` | `auto` | 哈基米地区补丁路由：`auto` 仅标记账号走补丁（地区失败自动标记+重建+同号重试）；`on` 全池走共享补丁副本；`off` 关闭内置路由 |
| `AGYX_HAKIMI_DIR` / `AGYX_HAKIMI_BIN` | `~/Code/antigravity-hakimi` / `$AGYX_ROOT/bin/agy-hakimi` | 哈基米源码 checkout 与全池共享补丁副本路径；另有 `AGYX_HAKIMI_PATCHER` / `AGYX_HAKIMI_ANALYZER` / `AGYX_HAKIMI_AUTO_UPDATE_PATCHER` |
| `AGYX_PICK_STRATEGY` | `spread` | `spread` 动态加权轮转；`order` 按 `order` 文件固定顺序用尽再换 |
| `AGYX_ULTRA_WEIGHT` / `AGYX_PRO_WEIGHT` | `20.0` / `1.0` | Ultra 与 Pro 套餐容量权重（匹配 20 倍真实额度差） |
| `AGYX_PREFER_PLAN` | 空 | 留空为全池加权轮转；支持单值（如 `pro`）或逗号分隔有序多档（如 `ultra,pro`，严格先 Ultra 档内分流，全不可用才兜底 Pro）；CLI `--prefer-plan` 覆盖 |
| `AGYX_ALLOW_PLANS` | 空 | 逗号分隔的套餐白名单（如 `ultra,pro`），仅允许已明确识别为列表内套餐的账号，自动排除 Free 与未知套餐；CLI `--allow-plans` 覆盖 |
| `AGYX_EXCLUDE_PLANS` | 空 | 逗号分隔的排除套餐列表（如 `free` 或 `free,unknown`）；排除 `free` 时对未知套餐默认 fail-closed；CLI `--exclude-plan` 覆盖 |
| `AGYX_ALLOW_FREE` | `1` | 默认允许 Free 兜底；设 `0` 等价于排除 `free` 且对未知套餐 fail-closed；CLI `--allow-free` 与 `--exclude-plan free` 按先后顺序以后出现者为准 |
| `AGYX_MIN_PCT` | `2` | 目标模型组任一未到期窗口剩余 < 该百分比视为耗尽 |
| `AGYX_COOLDOWN_MIN` | `15` | 触发 429 后该模型组的短冷却分钟数（`0` 关闭） |
| `AGYX_REFRESH_MIN` | `30` | 额度缓存超过该分钟数时 `auto` 选号先自动刷新 `/usage`（`0` 关闭） |
| `AGYX_PER_ACCOUNT` | `0` | 单账号并发上限（`0` 表示不限） |
| `AGYX_AUTO_ONBOARD` / `AGYX_DEFAULT_THEME` | `1` / `terminal` | 自动跳过首次向导并设置默认主题（不覆盖用户自定义 `colorScheme`） |
| `AGYX_AUTO_TRUST` | `1` | 启动前自动将当前目录（含软链物理路径）加入该账号 `trustedWorkspaces` |
| `AGYX_TELEMETRY_OFF` | `1` | 新账号入池时自动关闭服务端 `Enable Telemetry`（也可用 `agx telemetry off all` 批量关闭存量号） |
| `AGX_WEB_HOST` / `AGX_WEB_PORT` | `127.0.0.1` / `8789` | `agx-web` 监听地址与端口（默认拒绝 `0.0.0.0`） |

## 常用命令

### 1. 添加账号与查看状态

```bash
# 在隔离临时目录登录新账号（不动默认 ~/.gemini），完成后按邮箱前缀入池
agx login

# 把登录中断留下的临时目录收编进池
agx adopt

# 把默认 ~/.gemini 当前登录的账号导入账号池
agx save

# 查看账号池状态、套餐、缓存额度与冷却标签
agx ls

# 刷新额度（默认跳过 bad 账号，全量刷新间隔 20 秒）
agx usage [账号名|all]

# 通过临时 statusLine 零 token 探测套餐类型（Ultra / Pro）
agx plan [账号名|all]

# 缓存各账号的 agy models 可用模型目录（零 token，选号时自动跳过不支持目标模型的号）
agx models-sync [账号名|all]
# 提取（或在线刷新）VALIDATION_REQUIRED 账号的 Google 验证链接；若已通过则自动恢复 ok
agx verify <账号名> [--refresh]

# 批量关闭（或查看）所有可用账号的服务端 Enable Telemetry（数据上传）开关
agx telemetry off [账号名|all]
agx telemetry status [账号名|all]
```

### 2. 启动与选号

```bash
# 自动按加权轮转选一个最优账号启动（默认透传 --dangerously-skip-permissions）
agx [agy 参数...]

# 不带 --dangerously-skip-permissions 启动
agx --safe [agy 参数...]

# 打开交互式 TUI 选号与管理面板（支持过滤/搜索/排序/异步刷新/验证链接/日志弹窗）
agx -a [agy 参数...]
agx ui [agy 参数...]

# 指定账号启动
agx -a <账号名> [agy 参数...]

# 查看当前自动选号结果与全池实时排位明细
agx pick --explain [模型名]

# 临时限定优先套餐（支持单值或有序多档 ultra,pro + 白名单/排除 free）
agx pick --prefer-plan pro --explain gemini-4-neon-high
agx pick --prefer-plan ultra,pro --allow-plans ultra,pro --explain gemini-4-neon-high
agx pick --prefer-plan ultra,pro --exclude-plan free --explain gemini-4-neon-high
```

### 3. 跨账号无损续跑（handoff）

当某个会话所在账号触发限流或额度耗尽时，将会话完整复制到下一个可用账号继续对话（原账号副本保留不删）：

```bash
# 自动选择下一个最优可用账号并直接 --conversation 续跑
agx handoff <会话ID>

# 指定目标账号，并透传参数给 agy
agx handoff <会话ID> <目标账号> -p "继续刚才的步骤"

# 仅复制文件不立即启动，打印续跑命令
agx handoff <会话ID> --no-run
```

### 4. 宿主机默认账号自动巡检兜底（`sync-default`）

部分外部工具（如桌面 IDE / 托管 Bot / 定时任务）直接调用宿主机默认 `agy` 并读取 `~/.gemini/antigravity-cli/antigravity-oauth-token`。`agx sync-default` 通过 SHA-256 哈希反查当前默认账号（绝不输出任何 token 明文），在默认账号耗尽、低余量、冷却、异常、不兼容或高优先级档位恢复时原子切换，健康同档时严格 no-op 防抖：

```bash
# 仅演练判定（零写盘，不建目录不改文件）
agx sync-default --dry-run

# 执行巡检与按需同步（默认 Ultra 优先 → Pro 兜底 → 严禁 Free/未知；AGYX_AGY_RESOLVER 严格 fail-closed 排除补丁/异常账号）
agx sync-default

# 仅按本地缓存巡检（跳过过期缓存刷新；keep 时号池目录与目标目录均严格零写盘）
agx sync-default --no-refresh

# 自定义阈值、模型组或输出 JSON（供脚本/监控消费；--min-pct 严格按 < min_pct 判定，不受宿主机 AGYX_MIN_PCT 覆盖）
agx sync-default --min-pct 15 --model gemini --json

# 强制同步为当前最优候选账号（跳过粘性防抖）
agx sync-default --force
```

零写盘与安全语义：
- 常规 `keep` 路径下，目标目录 `$target_dir`（`antigravity-oauth-token` / `.bak` / `.agx-default-account`）100% 严格零写盘；当号池缓存新鲜（默认 `AGYX_REFRESH_MIN=30` 且缓存 mtime 在 30 分钟内）或显式传 `--no-refresh` / `--dry-run` 时，号池目录与目标目录均为严格零写盘。
- 切换前与读取哈希前会严格拒绝 `antigravity-oauth-token` / `.bak` / `.agx-default-account` 路径上的任何符号链接（含正常软链、悬空软链、指向目录的软链）与同名目录冲突；切换时自动将旧登录文件以 `0600` 权限备份到 `antigravity-oauth-token.bak`，新文件以同目录临时文件 `0600` 原子替换并写入 `.agx-default-account`（仅含账号名与时间戳）；若池内无合规兼容账号，保持原登录文件不动并返回非 0。

#### systemd 用户级定时巡检（每 5 分钟）一键启停与回退

```bash
# 安装并启用（使用仓库 deploy/ 模板，零个人路径硬编码）
mkdir -p ~/.config/systemd/user
cp deploy/agx-sync-default.service.example ~/.config/systemd/user/agx-sync-default.service
cp deploy/agx-sync-default.timer.example   ~/.config/systemd/user/agx-sync-default.timer
systemctl --user daemon-reload
systemctl --user enable --now agx-sync-default.timer

# 查看状态与最近日志
systemctl --user status agx-sync-default.timer
journalctl --user -u agx-sync-default.service -n 20 --no-pager

# 停用与回退（恢复切换前自动保存的 0600 备份）
systemctl --user disable --now agx-sync-default.timer
cp -p ~/.gemini/antigravity-cli/antigravity-oauth-token.bak \
      ~/.gemini/antigravity-cli/antigravity-oauth-token
```

### 5. 地区不可用自动修复（内置哈基米补丁）

部分 Google 账号即使走支持地区的出口，服务端仍返回 `Account ineligible: ... not currently available in your location`。agx 内置 [cli117/antigravity-hakimi](https://github.com/cli117/antigravity-hakimi) 的 CLI 地区补丁集成（Linux x86-64/arm64）：补丁改写 `agy` 的 `authclient.checkFreeTierEligibility` / `ValidateAndOnboardAccount` 资格分支，只作用于二进制，账号隔离仍由各账号 `HOME` 完成，因此全池共用一个补丁副本 `$AGYX_ROOT/bin/agy-hakimi`。

```bash
agx hakimi status                 # 查看补丁副本指纹状态、补丁工具与账号路由标记
agx hakimi enable <名字>          # 手动标记账号并立即构建/刷新补丁副本
agx hakimi disable <名字>         # 取消路由标记（保留补丁副本）
agx hakimi ensure [名字]          # 按当前共用 agy 指纹确保副本就绪（一致时秒回，不重建）
agx hakimi rebuild [名字]         # 强制重建
agx hakimi update                 # ff-only 更新 ~/Code/antigravity-hakimi 源码后重建
```

自动闭环（`AGYX_HAKIMI_MODE=auto`，默认）：

1. 任意 `agx` 调用（含 `models` / `usage` / `plan` 探测）的日志扫描到地区类失败时，自动写入 `$AGYX_ROOT/accounts/<名字>/hakimi` 标记；
2. `bin/agy-hakimi` 持文件锁从当前共用 `agy` 复制临时副本、应用哈基米补丁、用 `scripts/cli-unlock.js` 校验 `status=patched` 后原子替换共享副本并写指纹状态；任一步失败保留旧副本并明确报错；
3. 同一次调用用补丁副本对同一账号重试一次（重试扫描忽略 `bad` 短路）；成功后状态恢复 `ok`，后续所有 agx / agx-web / agx-appeal-watch 调用直接路由补丁副本；
4. 共用 `agy` 升级导致补丁模式失配时，管理器默认自动 `git pull --ff-only` 更新哈基米源码并重试一次（`AGYX_HAKIMI_AUTO_UPDATE_PATCHER=0` 可关）；上游通常在新版 agy 发布后一两天内适配。

`agx sync-default` 会自动排除带哈基米标记的账号，避免把其 token 同步给未打补丁的宿主机默认 `agy`。显式设置 `AGYX_AGY` 时所有哈基米路由与自愈均跳过（手动覆盖/测试优先）；旧的外部 `AGYX_AGY_RESOLVER` 钩子仍保留兼容。

### 6. 风控与暂停恢复

- 单次运行的日志中若出现 `TOS_VIOLATION` 或 `violation of Terms of Service`，该账号会标记为 `bad:` 并自动写入 `$AGYX_ROOT/PAUSED` 暂停整池；人工确认后运行 `agx resume` 恢复。
- 单账号自身无有效许可（`valid license of this product` / `SUBSCRIPTION_REQUIRED` / `#3501`）或资格不符（`UNSUPPORTED_LOCATION`、地区限制、年龄未验证、`VALIDATION_REQUIRED`、`invalid_grant`）只将该账号标为 `bad:` 隔离出池，不暂停整池；`-a auto` 启动/预检或非交互 `-p` 阶段命中此类单号报错会自动隔离并切换到下一个可用账号。
- 429 额度耗尽按模型组隔离（`exhausted:gemini` / `exhausted:claude` / `exhausted:argon`），只过滤该模型组并写入对应冷却文件 `last_429.<组>`，不影响其他模型组。
- `scan_logs` 基于运行前记录的日志文件起始字节偏移与时间戳，仅扫描本次运行新增的日志内容（已标 `bad` 账号及早于 `agx resume` 的过期进程不再重复写入 `PAUSED`），不会因历史长日志或后台 `writeTrajectoryAcls` 偶发 429 产生误判。

### 7. 配套小工具

#### `agx-web`：本地浏览器登录与隔离实测面板

适合远程开发机通过 SSH 端口转发批量登录账号并隔离测活（不可用账号只标 `bad:`，不会暂停整池）：

```bash
# 服务端启动（首次启动在 $AGYX_ROOT/web.token 生成 600 权限随机 token）
agx-web

# 本机 SSH 端口转发后打开终端打印的带 #token=... 链接
ssh -L 8789:127.0.0.1:8789 <你的远程主机>
```

#### `agx-kaboo-sync`：多账号会话统计软链同步

`agy` 各账号会话分散在 `$AGYX_ROOT/accounts/*/home/.gemini/antigravity-cli/conversations/`。运行 `agx-kaboo-sync` 会将所有 `.db`/`.db-wal`/`.db-shm` 以软链同步到 `~/.gemini/antigravity-cli/conversations/`，方便用量统计工具（如 `kaboo-cli`）一次扫齐：

```bash
agx-kaboo-sync
```

#### `agx-appeal-watch`：异常/申诉账号定期巡检

在隔离环境中逐个探测 `bad:` 账号（或指定 `--watchlist` 名单），若真实请求恢复通过则自动改回 `ok`；可选通过 `--notify-cmd`（或 `AGX_WATCH_NOTIFY_CMD`）把 Markdown 报告经 stdin 交给任意外部通知脚本：

```bash
# 仅探测并打印报告，不改状态
agx-appeal-watch --dry-run

# 自动扫描池中所有 bad: 账号并接入自定义通知脚本
agx-appeal-watch --notify-cmd '/path/to/notify.sh'
```

#### `config/hooks/`：Antigravity CLI `PreInvocation` Hooks

通过 `./install.sh --with-hooks`（或 `--all`）软链至 `~/.gemini/config/hooks/` 并安全合并进 `~/.gemini/config/hooks.json`（保留用户已有的其他 Hook，不覆盖）：

- **`rehydrate_after_compact.py`（`post-compact-rehydrate`）**：检测到长对话触发上下文压缩（`CHECKPOINT`）后，自动从本地 `transcript_full.jsonl` 与磁盘回水用户请求时间线、压缩前最近对话原文、相关 `SKILL.md`/规格文档与近期读写文件（支持跨 `/fork` 祖先溯源与 44 KB 自动分片防超限，幂等不重复注入）。
- **`silent_turn_nudge.py`（`silent-turn-nudge`）**：当模型连续多步静默调用工具未输出进度时，注入一条轻量 `[进度轻推]` 系统提示（默认阈值 `AGY_SILENT_NUDGE_TURNS=5`、`AGY_SILENT_NUDGE_SECONDS=60`、`AGY_SILENT_NUDGE_MAX=1`）。

## 运行测试

所有单元测试均在临时隔离目录中运行，不会读取或修改真实的 `~/.local/share/agy-pool`：

```bash
python3 -m unittest discover -s tests -v
```
