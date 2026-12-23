# STS2 MCP — 《杀戮尖塔 2》全功能 Mod 测试与自动化 MCP 套件

面向 **Slay the Spire 2（`v0.111.1`，Godot 4.5.1 Mono / .NET 9）** 的 Model Context Protocol (MCP) 自动化与 Mod 闭环测试工具链（Bridge `v0.2.0` / Server `v0.2.0` / HTTP Protocol `v1.1`）。

无需屏幕取色、无需模拟键鼠、无需抢占窗口焦点，直接通过游戏内原生 API 与 Godot `SceneTree` / `Viewport` 驱动并观测游戏：
- **全界面与全弹窗覆盖**：主菜单、Neow/事件（含对话推进）、全图拓扑与开关地图、战斗（含手牌选择/药水/球体/宠物/来袭总伤害）、奖励与选卡（含跳过与替代按钮）、营地休息/锻造、商店购物与删牌、宝箱、死亡/胜利结算
- **零硬编码动态 Mod 支持**：基于运行时 `ModelDb.All` 自动发现所有第三方角色、卡牌、遗物、药水、能力等 Mod 实体，内置 3 层本地化/SmartFormat 审计与全卡回归矩阵
- **存档完全隔离**：`should_save: false` 开局 + 独立 `STS2_MCP_SNAPSHOT_DIR` 检查点快照，绝不污染玩家真实存档
- **完整 MCP 协议面**：**11 个高内聚工具 + 6 个 MCP Resources + 3 个 MCP Prompts**，支持 `stdio` 与 `streamable-http` 两种传输模式
- **开箱自动寻路**：自动探测本机 Steam `libraryfolders.vdf` 与常见磁盘下的《杀戮尖塔 2》安装目录，也支持通过 `STS2_GAME_DIR` 显式覆盖

---

## 1. 三层架构

```text
+-----------------------------------+
| AI / MCP 客户端 / 自动化脚本        |  (Claude Desktop / Cursor / Antigravity / scripts/)
+-----------------+-----------------+
                  | MCP JSON-RPC (stdio [默认] 或 streamable-http)
+-----------------v-----------------+
| Python FastMCP Server (v0.2.0)    |  server/  (sts2-mcp)
| - 11 Tools / 6 Resources / 3 Prompts
| - 进程生命周期 / dotnet 构建部署    |  - 自动注入 SteamAppId / 窗口化 / 跳过开场
| - settings.save 自动备份与安全编辑  |  - 离线 godot.log 解析 + 离线 Sts2Inspector 反编译
+-----------------+-----------------+
                  | HTTP/1.1 JSON (http://127.0.0.1:15526, docs/protocol.md v1.1, 15 路由)
+-----------------v-----------------+
| 游戏内 C# Bridge Mod (v0.2.0)      |  bridge/  (Sts2McpBridge.dll, .NET 9)
| - MainThreadDispatcher            |  - Callable.CallDeferred 线程安全主线程调度
| - StateReader / ActionExecutor    |  - 球体/宠物/来袭伤害/5 种选卡界面/15 原生动作/乐观锁
| - SnapshotManager / ModDiagnostics|  - 零落盘隔离快照存取、3 层本地化与 Mod 加载诊断
| - CatalogReader / DevConsoleBridge|  - ModelDb.All 动态目录、原生控制台与 16 测试助手
| - SceneInspector / LogBuffer      |  - SceneTree/Spine 动画列表与切换、节点裁剪无焦点截图、日志环缓冲
+-----------------------------------+
```

---

## 2. 目录结构

```text
sts2_mcp/
├── bridge/                        # 游戏内 C# (.NET 9) HTTP Bridge Mod (v0.2.0)
│   ├── Sts2McpBridge.csproj       # 自动探测 sts2.dll / GodotSharp.dll / 0Harmony.dll，支持 DeployToGame=true
│   ├── Sts2McpBridge.json         # 纯 DLL Mod 清单 (has_pck: false, has_dll: true, affects_gameplay: false)
│   ├── ModEntry.cs                # [ModInitializer] 入口与 15 个 HTTP 路由注册
│   ├── HttpBridgeServer.cs        # 本地 127.0.0.1 HttpListener JSON 服务与统一响应封装
│   ├── MainThreadDispatcher.cs    # Godot 主线程 CallDeferred 调度器
│   ├── StateReader.cs             # 全界面/战斗(含球体、Osty 宠物、来袭伤害)/选卡/商店/营地/宝箱状态与合法动作
│   ├── ActionExecutor.cs          # 15 种原生动作（单步/批处理、乐观锁、ActionQueue 结算等待）
│   ├── SnapshotManager.cs         # 隔离式 Run 快照保存/加载/列举/删除（绝不触碰玩家真实存档）
│   ├── ModDiagnostics.cs          # GET /mod/diagnose：Mod 加载状态、实体计数与 3 层本地化审计
│   ├── DevConsoleBridge.cs        # 原生 DevConsole 与 16 个高层 Mod 测试助手
│   ├── CatalogReader.cs           # 基于 ModelDb.All 的动态实体目录（自动包含所有 Mod 实体）
│   ├── SceneInspector.cs          # SceneTree / Spine 动画列表与切换、节点裁剪与全屏无焦点 PNG 截图
│   └── LogBuffer.cs               # 线程安全日志与异常环形缓冲区 (Log.LogCallback + 全局异常钩子)
├── server/                        # Python FastMCP Server (v0.2.0, mcp >= 2.0)
│   ├── pyproject.toml             # 包配置与 CLI 入口 sts2-mcp
│   ├── src/sts2_mcp/              # server.py / bridge_client.py / process_manager.py / code_inspector.py / config.py / cli.py
│   └── tests/                     # pytest 单元与集成测试（含真实 stdio 与离线反编译测试）
├── scripts/                       # 4 个独立真机验证、Mod 回归与零 LLM 自动游玩脚本
│   ├── live_smoke_test.py         # 快速真机 MCP stdio 冒烟测试
│   ├── live_full_suite.py         # 全能力 13 阶段真机端到端集成测试套件
│   ├── mod_card_tester.py         # 角色 Mod 全卡牌回归测试与 Markdown/JSON 报告生成器
│   └── auto_play_bot.py           # 零 LLM 确定性启发式自动游玩机器人
├── tools/
│   └── Sts2Inspector/             # .NET 9 sts2.dll / Mod DLL 离线反射与反编译 CLI 工具
└── docs/
    ├── protocol.md                # Bridge <-> Server HTTP JSON 协议规范 (v1.1)
    └── sts2-api-notes.md          # STS2 v0.111.1 已验证的 sts2.dll API 参考手册
```

---

## 3. 快速上手

### 前置要求
- **Slay the Spire 2**（Steam 版，已针对 `v0.111.1` 验证）
- **.NET 9 SDK**（用于构建 `bridge/` 与 `tools/Sts2Inspector/`）
- **Python 3.10+**（推荐 Python 3.12）

### 3.1 克隆仓库并构建、部署 C# Bridge Mod & 离线反编译工具

以下命令均在**仓库根目录**执行：

```powershell
# 1) 编译并自动部署 Sts2McpBridge.dll + Sts2McpBridge.json 到游戏 mods\Sts2McpBridge\
# 会自动探测常见 Steam 安装目录；若安装位置特殊，可通过 STS2_GAME_DIR 或 -p:Sts2GameDir 显式指定：
dotnet build .\bridge\Sts2McpBridge.csproj -c Release -p:DeployToGame=true

# 手动指定游戏目录示例：
# dotnet build .\bridge\Sts2McpBridge.csproj -c Release -p:DeployToGame=true -p:Sts2GameDir="C:\Program Files (x86)\Steam\steamapps\common\Slay the Spire 2"

# 2) 构建离线反编译工具 Sts2Inspector（供 sts2_inspect_code 工具使用）
dotnet build .\tools\Sts2Inspector\Sts2Inspector.csproj -c Release
```

部署完成后，游戏目录的 `<STS2_GAME_DIR>\mods\Sts2McpBridge\` 下会生成 `Sts2McpBridge.dll` 和 `Sts2McpBridge.json`。

### 3.2 安装 Python MCP Server

```powershell
cd server
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

直接测试启动：

```powershell
# 1) 默认 MCP stdio 模式（stdout 仅输出 JSON-RPC，日志严格输出到 stderr）
.\.venv\Scripts\sts2-mcp.exe --log-level WARNING

# 2) 可选 Streamable HTTP 模式（便于远程/多客户端调试）
.\.venv\Scripts\sts2-mcp.exe --transport streamable-http --host 127.0.0.1 --port 8765 --log-level INFO
```

---

## 4. MCP 客户端配置

在支持 MCP 的客户端（Claude Desktop / Claude Code / Cursor / Antigravity / VS Code 等）中加入以下配置，将 `<PATH_TO_REPO>` 替换为你的本地克隆路径（若游戏不在常见 Steam 路径下，可取消注释或填写 `STS2_GAME_DIR`）：

```json
{
  "mcpServers": {
    "sts2": {
      "command": "<PATH_TO_REPO>\\server\\.venv\\Scripts\\sts2-mcp.exe",
      "args": [
        "--log-level",
        "WARNING"
      ],
      "env": {
        "STS2_MCP_PORT": "15526",
        "STS2_STEAM_APP_ID": "2868840"
      }
    }
  }
}
```

### 常用环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `STS2_MCP_PORT` | `15526` | Bridge 与 Server 使用的本地 TCP 端口 |
| `STS2_MCP_HOST` | `127.0.0.1` | Bridge 监听地址（仅限本机回环） |
| `STS2_MCP_BRIDGE_URL` | `http://127.0.0.1:<port>` | 覆盖 Server 连接的完整 Bridge URL |
| `STS2_GAME_DIR` | 自动探测 Steam `libraryfolders.vdf` / 常见路径 | 游戏安装目录 |
| `STS2_APPDATA_DIR` | `%APPDATA%\SlayTheSpire2` | 存档与 `godot.log` 目录 |
| `STS2_SETTINGS_PATH` | 自动探测最新 Steam profile | 显式指定 `settings.save` 路径 |
| `STS2_MCP_SCREENSHOT_DIR` | `<repo>/screenshots`（Bridge 端默认 `<temp>/sts2_mcp_screenshots`） | 截图默认输出目录 |
| `STS2_MCP_SNAPSHOT_DIR` | `<temp>/sts2_mcp_snapshots` | 隔离式 Run 快照目录（绝不触碰玩家真实存档） |
| `STS2_INSPECTOR_EXE` | 自动探测 `tools/Sts2Inspector/bin/...` | 显式指定 `Sts2Inspector.exe` 路径 |
| `STS2_STEAM_APP_ID` | `2868840` | 启动游戏时注入 `SteamAppId`/`SteamGameId`，确保 Steamworks 与创意工坊 Mod 正常加载 |
| `STS2_MCP_LOG_LEVEL` | `WARNING` | Server 端 `stderr` 日志级别 |

---

## 5. 完整 MCP 能力参考（11 工具 / 6 资源 / 3 提示词）

### 5.1 全部 11 个 MCP Tools

| # | 工具 | 核心职责 | 常用参数 / 操作 |
| --- | --- | --- | --- |
| 1 | `sts2_process` | 游戏进程、Mod 构建部署与 `settings.save` 管理 | `status`, `launch`（自动注入 `SteamAppId` + 窗口化 + 跳过开场）, `stop`, `restart`, `build_and_deploy`（支持 `deploy_dir` 与结构化 MSBuild `file:line:col` 诊断）, `ensure_mod_enabled`（自动备份原配置且保留现有 `steam_workshop` 来源） |
| 2 | `sts2_logs` | 实时日志环缓冲与离线 `godot.log` 诊断 | `source`: `bridge` / `godot_file` / `both`；支持 `since_seq`, `level`, `contains`, `category`, `errors_only`（崩溃后仍可离线读取 `godot.log`） |
| 3 | `sts2_state` | 结构化游戏状态快照与合法动作 | `detail`: `summary` / `standard` / `full`；含 `combat.player.orbs`（故障机器人球体）、`combat.allies`（亡灵契约师 Osty 宠物）、`combat.incoming_damage`、卡牌 `star_cost`/`keywords`/`enchantment`/`affliction`、真实 `CardSelectorPrefs` 选卡元数据、`legal_actions`、`is_idle`、`state_version` |
| 4 | `sts2_act` | 执行单步或批量原生游戏动作（15 种） | `start_run`（默认 `should_save: false`）, `abandon_run`, `continue_run`, `play_card`, `use_potion`, `discard_potion`, `end_turn`, `choose_option`, `choose_cards`（支持 `confirm` / `cancel`）, `proceed`, `skip`, `map_move`, `open_map`, `close_map`, `wait_idle`；支持 `expected_state_version` 乐观锁与 `wait_for_idle` |
| 5 | `sts2_debug` | 原生 `DevConsole` 与 16 个高层测试助手 | `mode="console"` 执行原始控制台命令（如 `block 5`, `die`, `godmode`）；`mode="helper"` 支持 `set_timescale`, `spawn_card`, `spawn_relic`, `spawn_potion`, `set_hp`, `set_gold`, `set_energy`, `set_block`, `apply_power`, `kill_all_enemies`, `win_combat`, `start_encounter`, `open_room`（自动规范化 `rest`→`RestSite` 等）, `draw_cards`, `heal_full`, `list_helpers` |
| 6 | `sts2_catalog` | 动态查询运行时 `ModelDb` 与已加载 Mod | `kind`: `characters`, `cards`, `relics`, `potions`, `powers`, `encounters`, `events`, `monsters`, `acts`, `mods`；支持 `mod_only=true`, `query`, `character_id`, `limit`, `offset` |
| 7 | `sts2_scene` | 检查实时 Godot `SceneTree` 或调试节点属性 | `mode="inspect"` 返回 `props.global_rect` 与完整 `animation.animations` 列表；`mode="set"` 可实时切换 `SpineSprite`/`AnimationPlayer` 动画或修改节点属性 |
| 8 | `sts2_screenshot` | 无焦点 Godot `Viewport` PNG 截图 | 直接从 GPU Viewport 抓取，支持全屏或按 `crop_node_path` / `crop_rect` 局部裁剪、`max_width` 缩放以及 `return_image=true` 内联返回 MCP `ImageContent` |
| 9 | `sts2_test_flow` | 一键式 Mod 闭环测试工作流（5 种） | `verify_mod_loaded`, `launch_and_start_run`, `quick_combat_check`, `audit_mod_localization`（调用 `/mod/diagnose` 审计本地化）, `card_play_matrix`（批量发牌出牌 + 自动处理选卡弹窗 + 零异常断言） |
| 10 | `sts2_snapshot` | 隔离式 Run 状态快照存取 | `operation`: `save` / `load` / `list` / `delete`；将实时 `RunState` 存盘至 `STS2_MCP_SNAPSHOT_DIR` 并以零落盘方式恢复，绝不改动玩家真实存档 |
| 11 | `sts2_inspect_code` | 离线 .NET 程序集反射与反编译 | 封装 `Sts2Inspector.exe`，支持 `find`, `subclasses`, `members`, `decompile`（`Type` 或 `Type::Method`）, `strings`, `refs`；`target` 可填 `sts2`、Mod 名称或任意 `.dll` 路径，无需启动游戏 |

### 5.2 全部 6 个 MCP Resources

| URI | MIME 类型 | 说明 |
| --- | --- | --- |
| `sts2://health` | `application/json` | 本地进程状态 + 实时 Bridge 健康信息 |
| `sts2://state` | `application/json` | 当前游戏标准状态快照（`detail="standard"`） |
| `sts2://logs/errors` | `application/json` | Bridge 实时缓冲区 + 离线 `godot.log` 中的全部错误与异常 |
| `sts2://catalog/{kind}` | `application/json` | 运行时 `ModelDb` 指定类别目录（资源模板） |
| `sts2://docs/protocol` | `text/markdown` | HTTP 协议规范全文（`docs/protocol.md`） |
| `sts2://docs/api-notes` | `text/markdown` | 已验证的 STS2 `v0.111.1` `sts2.dll` API 参考全文（`docs/sts2-api-notes.md`） |

### 5.3 全部 3 个 MCP Prompts

- `test_character_mod(mod_id, character_id="", seed="MCPTEST001")` — 角色 Mod 全流程自动化测试引导
- `diagnose_mod_crash(mod_id="", symptom="")` — Mod 崩溃与报错日志 + 反编译联合定位引导
- `play_sts2_run(character_id="IRONCLAD", seed="MCPPLAY001", target_floors=5)` — 规范化策略自动游玩引导

---

## 6. 自定义角色 Mod 闭环测试工作流示例

以下展示如何用 MCP 彻底替代 Computer Use 测试任意自定义角色 Mod（将 `MyCharacterMod` 替换为你的 Mod ID）：

1. **构建、启用并启动游戏**
   - `sts2_process(operation="build_and_deploy", project_path="<path/to/MyCharacterMod.csproj>", deploy_dir="<STS2_GAME_DIR>/mods/MyCharacterMod")`
   - `sts2_process(operation="ensure_mod_enabled", mod_id="Sts2McpBridge", enabled=True)`
   - `sts2_process(operation="launch", renderer="vulkan", windowed=True, skip_intro=True, wait_ready=True)`
2. **Mod 加载与 3 层本地化审计**
   - `sts2_test_flow(flow="audit_mod_localization", mod_id="MyCharacterMod")` → 校验 Mod 加载状态、实体数量以及本地化/SmartFormat 完整性
3. **无污染开局、快照检查点与批量卡牌回归**
   - `sts2_act(action="start_run", params={"character_id": "CHARACTER.MY_CHARACTER", "seed": "MODTEST001", "should_save": false, "force": true})`
   - `sts2_snapshot(operation="save", name="floor1_check")` 保存检查点，随时通过 `sts2_snapshot(operation="load", name="floor1_check")` 回档复现边界场景
   - `sts2_test_flow(flow="card_play_matrix", mod_id="MyCharacterMod", character_id="CHARACTER.MY_CHARACTER", max_cards=40, timescale=4.0)` 自动发牌、出牌、处理选卡弹窗并断言零异常
4. **Spine 视觉检查与节点局部截图**
   - `sts2_scene(mode="inspect", path="/root", max_depth=12, filter="Spine")` 获取角色的 Spine 节点路径与全部动画列表
   - `sts2_scene(mode="set", path="<spine_node_path>", property="current_animation", value="attack")` 实时触发指定动画
   - `sts2_screenshot(crop_node_path="<node_path>", return_image=True)` 无焦点截取全屏或指定 UI 节点区域供视觉核查
5. **离线反编译排查（如遇异常）**
   - `sts2_inspect_code(mode="decompile", target="MyCharacterMod", query="...")` 或 `target="sts2"` 直接定位源码逻辑

---

## 7. 测试与独立脚本运行指南

以下命令均在**仓库根目录**执行：

### 7.1 Python 单元测试与 Mock 集成测试（无需启动游戏）

```powershell
cd server
.\.venv\Scripts\pytest.exe -v
```

### 7.2 快速真机冒烟测试（`scripts/live_smoke_test.py`）

默认使用原版角色 `IRONCLAD`，也可通过 `--mod` / `--character` 测试自定义 Mod：

```powershell
.\server\.venv\Scripts\python.exe .\scripts\live_smoke_test.py
# 测试指定 Mod 示例：
# .\server\.venv\Scripts\python.exe .\scripts\live_smoke_test.py --mod MyCharacterMod
```

### 7.3 全能力 13 阶段真机集成测试套件（`scripts/live_full_suite.py`）

覆盖全部 11 工具 / 6 资源 / 3 提示词、离线反编译、`/mod/diagnose`、主菜单、Neow、地图、战斗（自目标/敌目标/药水/手牌选择/卡牌矩阵/结束回合）、奖励与选卡、营地锻造、商店购物与删牌、宝箱、隔离快照存取、故障机器人球体、亡灵契约师 Osty 宠物、Spine 动画切换、全屏+节点裁剪无焦点截图、死亡结算回主菜单与零 Bridge 报错检查：

```powershell
.\server\.venv\Scripts\python.exe .\scripts\live_full_suite.py
# 如需同时校验指定自定义 Mod：
# .\server\.venv\Scripts\python.exe .\scripts\live_full_suite.py --mod MyCharacterMod --strict-mod-loc
```

### 7.4 角色 Mod 全卡牌回归测试与报告生成（`scripts/mod_card_tester.py`）

自动对目标 Mod 执行 `/mod/diagnose` 本地化审计、逐张实测全部自定义卡牌、检查 Spine 动画与截图，并生成 Markdown + JSON 回归报告（默认输出到 `reports/mod_card_tester/`）：

```powershell
.\server\.venv\Scripts\python.exe .\scripts\mod_card_tester.py `
  --mod MyCharacterMod `
  --timescale 4.0
```

可选参数：`--character <ID>`、`--upgraded`（测试升级+版本）、`--max-cards <N>`、`--strict-localization`、`--report-dir <dir>`、`--keep-running` / `--stop-on-exit`。

### 7.5 零 LLM 确定性自动游玩机器人（`scripts/auto_play_bot.py`）

直接调用 `BridgeClient` 驱动游戏完成多层真实爬塔（含战斗意图与来袭伤害评分、药水、手牌选择、地图选路、营地/商店/宝箱/事件决策、死锁检测与每层统计 JSON）：

```powershell
# 原版角色（铁甲战士，5 层，4 倍速）
.\server\.venv\Scripts\python.exe .\scripts\auto_play_bot.py `
  --character IRONCLAD --max-floors 5 --timescale 4.0 --seed AUTOBOT001 --launch --stop-on-exit

# 自定义 Mod 角色示例
.\server\.venv\Scripts\python.exe .\scripts\auto_play_bot.py `
  --character CHARACTER.MY_CHARACTER --max-floors 4 --timescale 4.0 --seed AUTOBOT002 --launch --stop-on-exit
```

### 7.6 `Sts2Inspector` 离线反编译 CLI

```powershell
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe find CombatManager
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe decompile MegaCrit.Sts2.Core.Models.CardModel::IsValidTarget
```

---

## License

[MIT](LICENSE)
