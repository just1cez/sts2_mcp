<div align="center">

# STS2 MCP

**《杀戮尖塔 2》原生 MCP 自动化引擎、Mod 闭环测试框架与离线 `.dll`/`.pck` 分析套件**

*无需屏幕取色、无需模拟键鼠、无需抢占窗口焦点 — 让 AI 直接通过游戏原生 API、Godot SceneTree 与离线反编译引擎驱动和调试 Slay the Spire 2。*

<p>
  <img src="https://img.shields.io/badge/Slay_the_Spire_2-v0.111.1-c84b31?style=flat-square" alt="Slay the Spire 2 v0.111.1" />
  <img src="https://img.shields.io/badge/Version-v0.3.0-2563eb?style=flat-square" alt="Version v0.3.0" />
  <img src="https://img.shields.io/badge/MCP_SDK-v2_(stdio_%7C_HTTP)-7c3aed?style=flat-square" alt="MCP SDK v2" />
  <img src="https://img.shields.io/badge/Protocol-v1.2_(18_Routes)-0891b2?style=flat-square" alt="HTTP Protocol v1.2" />
  <img src="https://img.shields.io/badge/.NET-9.0-512bd4?style=flat-square&logo=dotnet&logoColor=white" alt=".NET 9" />
  <img src="https://img.shields.io/badge/Python-3.10+-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-16a34a?style=flat-square" alt="MIT License" /></a>
</p>

<p>
  <a href="#为什么选择-sts2-mcp">核心优势</a> •
  <a href="#3-步快速上手">快速上手</a> •
  <a href="#连接-mcp-客户端">客户端配置</a> •
  <a href="#实战-prompt-示例">实战 Prompt</a> •
  <a href="#系统架构">系统架构</a> •
  <a href="#完整能力参考">能力参考</a> •
  <a href="#独立脚本与离线-cli">独立脚本</a> •
  <a href="#常见问题排查">排查指南</a>
</p>

</div>

---

## 为什么选择 STS2 MCP？

| 维度 | ❌ 传统视觉 / 键鼠自动化 & 手工测 Mod | ✅ 使用 STS2 MCP |
| --- | --- | --- |
| **交互方式** | 截屏 OCR + 模拟键鼠，窗口必须置顶且极易点偏 | **游戏原生 API + Godot SceneTree**，后台无焦点稳定执行 |
| **Token 消耗** | 每步上传高清截图或冗长 JSON，长局上下文迅速膨胀 | **`format="compact"` 高密度 Markdown 常规省 65%–80%（完整战斗最高省 94%）** + `diff=True` 增量变更 |
| **Mod 调试闭环** | 改代码 → 手工编译 → 重启游戏 → 进图摸牌 → 翻日志 | **`rebuild_and_retest` 一键闭环**：编译 → 离线 `api_check` → 重启 → 诊断 → 出牌矩阵 → 泄漏检测 |
| **版本更新排查** | 游戏更新后进游戏撞崩溃，逐个猜哪个签名改了 | **纯 C# 离线引擎 `Sts2Inspector`**，无需启动游戏即可反编译 `sts2.dll`、查调用图、扫 API 漂移与读 `.pck` |
| **存档安全性** | 手工或脚本误操作容易覆盖真实进度 | **`should_save: false` 零落盘开局** + 独立快照目录，绝不触碰玩家真实存档 |

### 适用人群

- **Mod 开发者**：基于 `ModelDb.All` 运行时动态发现任意第三方角色、卡牌、遗物、药水、能力与事件（零硬编码）；内置 3 层本地化与 SmartFormat 审计、Harmony 多 Mod 补丁冲突检测、帧步进调特效、Godot 孤儿节点泄漏遥测以及零外部依赖的离线 `.dll`/`.pck` 分析工具链。
- **AI Agent 与自动化研究者**：覆盖主菜单、Neow/事件、全图拓扑、战斗（充能球、Osty 宠物、来袭总伤害）、5 种选卡弹窗、商店、营地、宝箱、结算以及联机 `run.players[]` 状态；提供声明式 `wait_for`、17 类 `CombatHistory` 因果事件流、乐观锁并发保护与脱离大模型的启发式 Bot 参考实现。

---

## 核心特性

1. **省 Token 的原生感知与因果事件流**
   `sts2_state` 支持 `format="compact"` Markdown 与会话缓存 `diff=True` 增量变更；`sts2_events` 实时记录 `CombatManager.History` 全部 **17 种强类型战斗事件**、战斗生命周期与 `MapPointHistory`，告别“看前后快照猜过程”。
2. **零硬编码 Mod 热回归与离线 `.dll`/`.pck` 分析**
   纯 `.NET 9` 离线引擎 `Sts2Inspector.exe`（无需 `ilspycmd` 或 GDRE Tools）直接反编译 `sts2.dll` / Mod DLL、追踪折叠 `async` 状态机的调用图、扫描 `TypeRef`/`MemberRef`/`[HarmonyPatch]` 版本漂移，并原生读取 Godot 4 `GDPC` `.pck` 资产与本地化表。
3. **无焦点视觉标注、自定义 UI 交互与帧级调试**
   支持 `clickable_only` 发现与短句柄 `ref`（`n0`/`n1`）点击任意自定义 Mod UI；`sts2_screenshot(annotate_clickable=True)` 在离屏副本上绘制可点击边框标注；`pause_tree` / `step_frames` 精确步进 1–120 帧调试 Spine 动画与 VFX；`perf` 监控 FPS、Draw Calls、VRAM、孤儿节点与 .NET GC 泄漏差值。
4. **克制而完备的 MCP SDK v2 工程体验**
   拒绝 60–150 工具的 Schema 爆炸，将全能力收敛为 **13 Tools / 8 Resources / 4 Prompts**；全量声明 MCP v2 `ToolAnnotations`（7 个纯只读工具支持客户端自动放行）、`structuredContent` 与 `Context` 进度流，兼容 `stdio` 与 `streamable-http`，并提供 `sts2-mcp doctor` 与 `sts2-mcp init-config`。

> [!IMPORTANT]
> **安全与存档隔离承诺**
> - **绝不污染真实存档**：`start_run` 默认 `should_save: false`；检查点快照独立保存在 `STS2_MCP_SNAPSHOT_DIR` 并以零落盘方式恢复；在主菜单调用 `abandon_run` 默认拒绝删除真实存档（除非显式传入 `delete_save: true`）。
> - **仅本机回环监听 + CSRF 防护**：游戏内 Bridge 强制仅绑定回环地址（默认 `127.0.0.1:15526`），拒绝带 `Origin` / 跨站头的浏览器请求，并对 `POST /scene/action` 实施危险方法与关键属性拦截。
> - **配置自动备份与纯净 stdio**：编辑 `settings.save` 前自动备份且保留 `steam_workshop` 等既有 Mod 来源；Python Server 所有日志严格输出到 `stderr`，`stdout` 仅保留 MCP JSON-RPC 帧。

---

## 3 步快速上手

### 前置要求

| 依赖 | 要求 | 说明 |
| --- | --- | --- |
| **Slay the Spire 2** | Steam 版（已验证 `v0.111.1` / Godot 4.5.1 Mono） | 自动探测 Steam 注册表与 `libraryfolders.vdf`，也可用 `STS2_GAME_DIR` 覆盖 |
| **.NET SDK** | `.NET 9.0+` | 用于编译游戏内 C# Bridge Mod 与离线 `Sts2Inspector` |
| **Python** | `3.10+`（推荐 `3.12`） | 用于运行 FastMCP Server、CLI 工具与自动化脚本 |

以下命令均在**仓库根目录**执行（无需切换目录）：

### Step 1：编译并部署 Bridge Mod 与离线分析工具

```powershell
# 1. 编译 C# Bridge Mod 并自动部署到 <STS2_GAME_DIR>\mods\Sts2McpBridge\
dotnet build .\bridge\Sts2McpBridge.csproj -c Release -p:DeployToGame=true
# 如游戏不在常规 Steam 库目录，可显式指定：
# dotnet build .\bridge\Sts2McpBridge.csproj -c Release -p:DeployToGame=true -p:Sts2GameDir="<STS2_GAME_DIR>"

# 2. 编译离线反编译 / API 漂移检测 / Godot .pck 读取工具 Sts2Inspector
dotnet build .\tools\Sts2Inspector\Sts2Inspector.csproj -c Release
```

### Step 2：创建虚拟环境并安装 Python MCP Server

```powershell
python -m venv .\server\.venv
.\server\.venv\Scripts\python.exe -m pip install -e ".\server[dev]"
```

### Step 3：运行 7 项只读环境体检

```powershell
.\server\.venv\Scripts\sts2-mcp.exe doctor
# 需要机器可读输出时：
.\server\.venv\Scripts\sts2-mcp.exe doctor --json
```

`doctor` 会依次检查 Python/MCP SDK、.NET 9 SDK、游戏目录（`sts2.dll` / `.pck`）、Bridge 部署与版本对齐、`Sts2Inspector.exe`、`settings.save` Mod 开关以及本机 Bridge 端口状态。

> [!TIP]
> 首次体检时如果尚未启动游戏，`bridge_http` 显示 `WARN` 属于正常现象。接入 AI 客户端后，AI 可直接调用 `sts2_process(operation="launch")` 自动窗口化、跳过开场并注入 `SteamAppId=2868840` 拉起游戏。

---

## 连接 MCP 客户端

### 推荐：使用 `init-config` 一键生成配置

```powershell
# 支持客户端：claude-desktop | claude-code | cursor | vscode | antigravity
.\server\.venv\Scripts\sts2-mcp.exe init-config --client claude-desktop
.\server\.venv\Scripts\sts2-mcp.exe init-config --client vscode
.\server\.venv\Scripts\sts2-mcp.exe init-config --client antigravity --transport streamable-http --host 127.0.0.1 --port 8000

# 如需固定自定义游戏目录或端口，会按需写入 env：
.\server\.venv\Scripts\sts2-mcp.exe init-config --client cursor --game-dir "<STS2_GAME_DIR>" --bridge-url "http://127.0.0.1:15526"
```

### 手动配置模板

<details>
<summary><b>Claude Desktop / Claude Code / Cursor / Antigravity（stdio，推荐）</b></summary>

```json
{
  "mcpServers": {
    "sts2-mcp": {
      "command": "<PATH_TO_REPO>\\server\\.venv\\Scripts\\sts2-mcp.exe",
      "args": [
        "--log-level",
        "WARNING"
      ],
      "env": {
        "STS2_GAME_DIR": "<STS2_GAME_DIR>"
      }
    }
  }
}
```

> 若游戏位于标准 Steam 库路径，可省略整个 `"env"` 块，服务端会自动探测。

</details>

<details>
<summary><b>VS Code / GitHub Copilot（<code>.vscode/mcp.json</code>）</b></summary>

```json
{
  "servers": {
    "sts2-mcp": {
      "type": "stdio",
      "command": "<PATH_TO_REPO>\\server\\.venv\\Scripts\\sts2-mcp.exe",
      "args": [
        "--log-level",
        "WARNING"
      ]
    }
  }
}
```

</details>

<details>
<summary><b>Streamable HTTP 模式（远程 / 多客户端共享）</b></summary>

先启动常驻 HTTP 服务：

```powershell
.\server\.venv\Scripts\sts2-mcp.exe --transport streamable-http --host 127.0.0.1 --port 8000 --log-level INFO
```

再在客户端配置中指向 `http://127.0.0.1:8000/mcp`（VS Code 使用 `"type": "http"`，其余客户端在 `mcpServers` 下使用 `"url"`）。

</details>

---

## 实战 Prompt 示例

接好客户端后，把下面任意一句直接发给你的 AI 助手即可验证效果：

### 1. 30 秒验证全链路连通性（Your First Prompt）
> 启动《杀戮尖塔 2》，用铁甲战士（`IRONCLAD`）以不存档模式开一局种子为 `MCPTEST001` 的测试局，用 `compact` 模式告诉我当前手牌、能量和敌人意图，并截一张带可点击边框标注的图。

### 2. 自定义角色 Mod 一键热回归测试
> 帮我对 `MyCharacterMod`（角色 `CHARACTER.SAMPLE_HERO`，工程 `<PATH_TO_MOD>\MyCharacterMod.csproj`）执行一次 `rebuild_and_retest`：先编译部署并离线跑 `api_check` 与 `.pck` 本地化检查，再重启游戏检查 Harmony 补丁冲突、批量实测角色卡牌并报告孤儿节点泄漏和异常日志。

### 3. 游戏热更新后的 Mod 迁移排查（无需启动游戏）
> 《杀戮尖塔 2》刚更新了版本，请离线扫描 `MyCharacterMod` 对 `sts2.dll` 的引用和 `[HarmonyPatch]` 目标有没有 API 漂移；如果发现失效签名，请直接反编译新版本相关类并查一下调用图，给我修改方案。

### 4. 逐帧调试特效 / UI 与低 Token 自动游玩
> 帮我进入一场战斗，暂停场景树后逐帧步进 3 帧截图检查特效表现；然后解除暂停，使用 `compact` + `diff` 模式观察每回合变化，配合 `sts2_events` 验证能力触发顺序并打通前 3 层。

> 支持 MCP Prompts 的客户端也可直接触发 4 个内置引导模板：`test_character_mod`、`diagnose_mod_crash`、`play_sts2_run`、`migrate_mod_after_game_update`。

---

## 系统架构

```mermaid
flowchart TB
    Client["AI / MCP 客户端 & 自动化脚本<br/>(Claude Desktop / Claude Code / Cursor / VS Code / Antigravity / scripts/)"]

    subgraph ServerLayer["Python FastMCP Server (server/, v0.3.0, MCP SDK v2)"]
        MCP["sts2-mcp CLI & Server<br/>13 Tools · 8 Resources · 4 Prompts<br/>compact Markdown / diff / doctor / init-config"]
        Proc["进程与配置管理<br/>SteamAppId 注入 · 窗口化 · settings.save 自动备份"]
    end

    subgraph OfflineLayer["离线分析引擎 (无需启动游戏)"]
        Inspector["Sts2Inspector.exe (.NET 9, v0.3.0)<br/>sts2.dll 反编译 / 调用图 / api-check<br/>纯 C# Godot 4 .pck 读取与本地化审计"]
        OfflineFiles["sts2.dll · SlayTheSpire2.pck · Mod DLL/PCK · godot.log"]
    end

    subgraph GameLayer["游戏内 C# Bridge Mod (bridge/, .NET 9, 127.0.0.1:15526)"]
        Http["HttpBridgeServer (Protocol v1.2, 18 Routes)<br/>+ MainThreadDispatcher (CallDeferred) + 变更互斥锁"]
        Core["StateReader · ActionExecutor (16 Actions / wait_for)<br/>EventRecorder (17 CombatHistory) · SnapshotManager"]
        Debug["SceneInspector (短 ref / 自定义 UI / 标注截图) · PerfMonitor<br/>ModDiagnostics (Harmony 冲突) · DevConsole & 帧步进"]
    end

    Client <-->|"MCP JSON-RPC<br/>(stdio [默认] / streamable-http)"| MCP
    MCP --- Proc
    MCP -->|"CLI 子进程 (离线)"| Inspector
    Inspector --> OfflineFiles
    MCP <-->|"HTTP/1.1 JSON<br/>(仅本机 127.0.0.1)"| Http
    Http --> Core
    Http --> Debug
```

<details>
<summary><b>展开查看仓库目录结构</b></summary>

```text
sts2_mcp/
├── bridge/                        # 游戏内 C# (.NET 9) HTTP Bridge Mod (v0.3.0)
│   ├── Sts2McpBridge.csproj       # 自动探测 sts2.dll / GodotSharp.dll / 0Harmony.dll，支持 DeployToGame=true
│   ├── Sts2McpBridge.json         # 纯 DLL Mod 清单 (has_pck: false, has_dll: true, affects_gameplay: false)
│   ├── ModEntry.cs                # [ModInitializer] 入口、18 个 HTTP 路由与变更互斥锁
│   ├── HttpBridgeServer.cs        # 本地回环 HttpListener JSON 服务、Origin/CSRF 防护与统一响应封装
│   ├── MainThreadDispatcher.cs    # Godot 主线程 CallDeferred 安全调度器
│   ├── BridgeRuntimeNode.cs       # SceneTree.ProcessFrame 帧步进与暂停控制器
│   ├── StateReader.cs             # 全界面/联机 players[]/战斗(球体、Osty、来袭伤害)/选卡/商店/营地/宝箱状态
│   ├── ActionExecutor.cs          # 16 种原生动作（单步/批处理、乐观锁、wait_for 谓词等待、ActionQueue 结算）
│   ├── EventRecorder.cs           # 线程安全事件环缓冲（17 类 CombatHistory + 生命周期 + MapPointHistory）
│   ├── PerfMonitor.cs             # Godot Performance.GetMonitor + .NET GC + 孤儿节点基线差值监控
│   ├── SnapshotManager.cs         # 隔离式 Run 快照保存/加载/列举/删除（零落盘恢复）
│   ├── ModDiagnostics.cs          # GET /mod/diagnose：Mod 加载、实体计数、3 层本地化与 Harmony 补丁冲突审计
│   ├── DevConsoleBridge.cs        # 原生 DevConsole 与 18 个高层测试助手（含 pause_tree / step_frames）
│   ├── CatalogReader.cs           # 基于 ModelDb.All 的动态实体目录（自动包含所有 Mod 实体）
│   ├── SceneInspector.cs          # SceneTree 短 ref/过滤、POST /scene/action、Spine 动画、裁剪与标注截图
│   ├── LogBuffer.cs               # 线程安全日志与异常环形缓冲区 (Log.LogCallback + 全局异常钩子)
│   ├── BridgeConfig.cs            # 环境变量加载与回环地址校验
│   ├── BridgeException.cs         # 规范化 HTTP 状态码与错误码异常体系
│   ├── GameHelpers.cs             # ModelDb 解析、本地化文本与 BBCode 清理辅助
│   └── ProtocolModels.cs          # Protocol v1.2 请求/响应 DTO 与参数解析器
├── server/                        # Python FastMCP Server (v0.3.0, mcp >= 2.0)
│   ├── pyproject.toml             # 包配置与 CLI 入口 sts2-mcp
│   ├── README.md                  # Server 子模块安装、CLI 与单测说明
│   ├── src/sts2_mcp/              # server.py / bridge_client.py / state_formatter.py / doctor.py / code_inspector.py / process_manager.py / config.py / models.py / cli.py
│   └── tests/                     # 48 项 pytest 单元、stdio、compact/diff、doctor 与离线反编译测试
├── scripts/                       # 4 个独立真机验证、Mod 回归与零 LLM 自动游玩脚本
│   ├── live_smoke_test.py         # 快速真机 MCP stdio 冒烟测试
│   ├── live_full_suite.py         # 全能力端到端真机集成测试套件（覆盖全部 v0.3.0 / Protocol v1.2 特性）
│   ├── mod_card_tester.py         # 角色/Mod 全卡牌回归测试（api-check + Harmony + 孤儿节点泄漏 + 事件追踪报告）
│   └── auto_play_bot.py           # 零 LLM 确定性启发式自动游玩机器人（含 /events 遥测与 --use-compact）
├── tools/
│   └── Sts2Inspector/             # .NET 9 离线工具（v0.3.0）：.dll 反编译/调用图/API 漂移检测 + 纯 C# Godot 4 .pck 读取器
├── docs/
│   ├── protocol.md                # Bridge <-> Server HTTP JSON 协议规范 (v1.2, 18 路由)
│   ├── sts2-api-notes.md          # STS2 v0.111.1 已验证的 sts2.dll API 与内部机制参考手册
│   └── mcp-design-benchmark.md    # 13 款标杆 MCP 调研与 v0.3.0 架构设计记录 (ADR)
├── AGENTS.md                      # 仓库开发、协议对齐与公共仓脱敏规范
└── LICENSE                        # MIT License
```

</details>

---

## 完整能力参考

### 能力分组总览（13 Tools · 8 Resources · 4 Prompts）

| 场景分组 | 包含工具 | 权限属性 | 核心能力 |
| --- | --- | --- | --- |
| **状态观测与事件** | `sts2_state`、`sts2_events`、`sts2_logs`、`sts2_catalog` | 🟢 全只读 | `compact` Markdown / 增量 `diff`、17 类战斗事件流、在线+离线崩溃日志、`ModelDb.All` 动态目录 |
| **动作执行与调试** | `sts2_act`、`sts2_debug`、`sts2_snapshot` | 🟠 状态变更 | 16 原生动作 + `wait_for`、18 调试助手 + `pause_tree`/`step_frames`、零落盘隔离快照 |
| **场景视觉与性能** | `sts2_scene`、`sts2_screenshot` | 🟢/🟠 混合 | 短 `ref` 交互任意自定义 Mod UI、无焦点标注/裁剪截图、FPS/孤儿节点/GC 泄漏遥测 |
| **Mod 闭环与离线分析** | `sts2_process`、`sts2_test_flow`、`sts2_inspect_code`、`sts2_assets` | 🟢/🟠 混合 | 编译部署与多实例启停、`rebuild_and_retest` 闭环、离线反编译/`api_check`/`callgraph`/`.pck` |

<details>
<summary><b>🔧 展开查看全部 13 个 MCP Tools 详细参考（含 ToolAnnotations 与核心参数）</b></summary>

| # | 工具 | ToolAnnotations | 核心职责与常用参数 |
| --- | --- | --- | --- |
| 1 | `sts2_process` | `destructive` | 游戏进程、Mod 编译部署与 `settings.save`：`operation`（`status` / `launch` / `stop` / `restart` / `build_and_deploy` / `ensure_mod_enabled`），支持 `bridge_port` 多实例端口、`deploy_dir`、结构化 MSBuild `file:line:col` 诊断与 `Context` 进度流 |
| 2 | `sts2_logs` | `read_only` | 在线日志环缓冲与离线 `godot.log` 堆栈解析：`source`（`bridge` / `godot_file` / `both`）、`since_seq`、`level`、`contains`、`category`、`errors_only`（游戏崩溃后仍可离线读取） |
| 3 | `sts2_state` | `read_only` | 结构化游戏状态快照与合法动作：`detail`（`summary` / `standard` / `full`）、`format`（`json` / `compact`）、`diff=True`；涵盖充能球、Osty 宠物、来袭总伤害、卡牌附魔/诅咒/星能费用、真实 `CardSelectorPrefs`、联机 `run.players[]` |
| 4 | `sts2_act` | `stateful` | 执行单步或批量原生动作（16 种）：`start_run`（默认 `should_save: false`）、`abandon_run`、`continue_run`、`play_card`、`use_potion`、`discard_potion`、`end_turn`、`choose_option`、`choose_cards`（`confirm`/`cancel`）、`proceed`、`skip`、`map_move`、`open_map`、`close_map`、`wait_idle`、`wait_for`；支持 `expected_state_version`、`return_state="compact"`、`return_diff=True` |
| 5 | `sts2_debug` | `destructive` | 原生 `DevConsole`（`mode="console"`）与 18 个测试助手（`mode="helper"`）：`set_timescale`、`spawn_card`、`spawn_relic`、`spawn_potion`、`set_hp`、`set_gold`、`set_energy`、`set_block`、`apply_power`、`kill_all_enemies`、`win_combat`、`start_encounter`、`open_room`、`draw_cards`、`heal_full`、`pause_tree`、`step_frames`、`list_helpers` |
| 6 | `sts2_catalog` | `read_only` | 动态查询运行时 `ModelDb.All` 与已加载 Mod：`kind`（`characters` / `cards` / `relics` / `potions` / `powers` / `encounters` / `events` / `monsters` / `acts` / `mods`）、`mod_only`、`query`、`character_id`、`limit`、`offset` |
| 7 | `sts2_scene` | `stateful` | Godot `SceneTree` 调试与性能遥测：`mode="inspect"`（`clickable_only`、`type_filter`、短 `ref`、`global_rect`、Spine 动画列表）；`mode="set"`（支持 `path`/`ref` 修改属性或切换动画）；`mode="click"\|"focus"\|"hover"\|"set_text"\|"invoke"`（安全操作自定义 Mod UI）；`mode="perf"`（FPS / 孤儿节点 / GC 基线差值） |
| 8 | `sts2_screenshot` | `read_only` | 无焦点 Godot GPU `Viewport` PNG 截图：支持全屏、`crop_node_path` / `crop_rect` 局部裁剪、`annotate_clickable=True` / `highlight_paths` 离屏边框标注、`max_width` 缩放及 `return_image=True` 内联返回 `ImageContent` |
| 9 | `sts2_test_flow` | `destructive` | 6 种一键式 Mod 闭环工作流：`verify_mod_loaded`、`launch_and_start_run`、`quick_combat_check`、`audit_mod_localization`（3 层本地化 + Harmony 补丁冲突）、`card_play_matrix`（全卡自动出牌回归 + 进度流）、`rebuild_and_retest`（编译 → 离线 `api_check` → 重启 → 诊断 → 快照/出牌矩阵 → 泄漏与事件审计） |
| 10 | `sts2_snapshot` | `destructive` | 隔离式 Run 快照存取：`operation`（`save` / `load` / `list` / `delete`），将 `RunState` 存入 `STS2_MCP_SNAPSHOT_DIR` 并以零落盘方式恢复，绝不改动真实存档 |
| 11 | `sts2_inspect_code` | `read_only` | 离线 .NET 程序集反射、反编译、调用图与 API 漂移校验：`mode`（`find` / `subclasses` / `members` / `decompile` / `strings` / `refs` / `callgraph` / `api_check`）、`queries` 批量查询、`target`（`sts2`、Mod 名或任意 `.dll` 路径） |
| 12 | `sts2_events` | `read_only` | 实时游戏事件时间线：覆盖 17 种 `CombatManager.History` 战斗事件 + 7 种生命周期/界面事件，支持 `since_seq`、`limit`、`kind`、`round`、`actor` 与 `include_run_history=True`（`MapPointHistory`） |
| 13 | `sts2_assets` | `read_only` | 离线 Godot 4 `.pck` 资产与本地化读取：`mode`（`list` / `search` / `read_text` / `localization` / `check_loc`），支持 `target="sts2"` 或自定义 Mod `.pck`，无需启动游戏或 GDRE Tools |

</details>

<details>
<summary><b>📦 展开查看全部 8 个 MCP Resources 与 4 个 MCP Prompts</b></summary>

#### MCP Resources（7 个静态 + 1 个资源模板）

| URI | MIME 类型 | 说明 |
| --- | --- | --- |
| `sts2://health` | `application/json` | 本地进程状态 + 实时 Bridge 健康信息 |
| `sts2://state` | `application/json` | 当前游戏标准状态快照（`detail="standard"`） |
| `sts2://events` | `application/json` | 最近战斗事件时间线与 `MapPointHistory` |
| `sts2://perf` | `application/json` | 实时 Godot `Performance.GetMonitor` 与 .NET GC / 孤儿节点遥测 |
| `sts2://logs/errors` | `application/json` | Bridge 实时缓冲区 + 离线 `godot.log` 中的错误与异常 |
| `sts2://catalog/{kind}` | `application/json` | 运行时 `ModelDb` 指定类别目录（资源模板） |
| `sts2://docs/protocol` | `text/markdown` | Bridge ↔ Server HTTP 协议规范全文（`docs/protocol.md`） |
| `sts2://docs/api-notes` | `text/markdown` | STS2 `v0.111.1` 已验证的 `sts2.dll` API 参考全文（`docs/sts2-api-notes.md`） |

#### MCP Prompts（4 个内置引导模板）

- `test_character_mod(mod_id, character_id="", seed="MCPTEST001")` — 角色 Mod 编译部署、本地化与 Harmony 审计、全卡回归、Spine/UI 截图与泄漏检测引导
- `diagnose_mod_crash(mod_id="", symptom="")` — 离线 `godot.log` + 实时异常环缓冲 + 反编译联合定位引导
- `play_sts2_run(character_id="IRONCLAD", seed="", goal="complete Act 1")` — 使用 `compact` + `diff` + `legal_actions` 的低 Token 自动游玩引导
- `migrate_mod_after_game_update(mod_id, game_version="")` — 游戏版本更新后基于 `api_check` + `callgraph` + `sts2_assets` 的 Mod 迁移修复引导

</details>

<details>
<summary><b>⚙️ 展开查看全部环境变量参考</b></summary>

| 变量名 | 生效侧 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `STS2_GAME_DIR` | Bridge(构建) / Server / Inspector | Steam 自动探测 | Slay the Spire 2 安装目录覆盖 |
| `STS2_DLL` | Server / Inspector | `<STS2_GAME_DIR>\data_sts2_windows_x86_64\sts2.dll` | 显式指定 `sts2.dll` 路径 |
| `STS2_PCK` | Server / Inspector | `<STS2_GAME_DIR>\SlayTheSpire2.pck` | 显式指定基础游戏 `.pck` 路径 |
| `STS2_APPDATA_DIR` | Server | `%APPDATA%\SlayTheSpire2` | 存档与 `godot.log` 根目录 |
| `STS2_SETTINGS_PATH` | Server | 自动探测最新 Steam profile | 显式指定 `settings.save` 路径 |
| `STS2_STEAM_APP_ID` | Server | `2868840` | 启动游戏时注入 `SteamAppId`/`SteamGameId`，确保创意工坊 Mod 正常加载 |
| `STS2_MCP_PORT` | Bridge / Server | `15526` | Bridge 本地 HTTP 监听端口（支持多实例隔离） |
| `STS2_MCP_HOST` | Bridge | `127.0.0.1` | Bridge 监听地址（强制校验为本机回环地址） |
| `STS2_MCP_BRIDGE_URL` | Server | `http://127.0.0.1:<port>` | 覆盖 Server 连接的完整 Bridge URL |
| `STS2_MCP_TIMEOUT_MS` | Bridge | `15000` | Bridge 主线程调度默认超时（毫秒，`500..120000`） |
| `STS2_MCP_LOG_CAPACITY` | Bridge | `2000` | Bridge 内存日志环缓冲容量（`100..50000`） |
| `STS2_MCP_SCREENSHOT_DIR` | Bridge / Server | 仓库内 `<repo>\screenshots`，其余 `<temp>\sts2_mcp_screenshots` | 截图默认输出目录 |
| `STS2_MCP_SNAPSHOT_DIR` | Bridge / Server | `<temp>\sts2_mcp_snapshots` | 隔离式 Run 检查点快照目录 |
| `STS2_BRIDGE_PROJECT` | Server | `<repo>\bridge\Sts2McpBridge.csproj` | 覆盖 Bridge `.csproj` 路径 |
| `STS2_INSPECTOR_EXE` | Server | `<repo>\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe` | 覆盖 `Sts2Inspector.exe` 路径 |
| `STS2_MCP_HTTP_TIMEOUT_S` | Server | `15.0` | Server 访问 Bridge 的默认 HTTP 超时（秒） |
| `STS2_MCP_SERVER_HOST` | Server CLI | `127.0.0.1` | `streamable-http` / `sse` 默认监听地址 |
| `STS2_MCP_SERVER_PORT` | Server CLI | `8000` | `streamable-http` / `sse` 默认监听端口 |
| `STS2_MCP_LOG_LEVEL` | Server CLI | `WARNING` | Server 端 `stderr` 日志级别（`DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`） |

</details>

<details>
<summary><b>🔁 展开查看自定义角色 Mod 闭环工作流（工具调用级示例）</b></summary>

以虚构的自定义角色 Mod `MyCharacterMod`（角色 ID `CHARACTER.SAMPLE_HERO`）为例：

1. **离线防雷（无需启动游戏）**
   - `sts2_inspect_code(mode="api_check", target="MyCharacterMod")` — 核查 Mod DLL 对 `sts2.dll` 的全部 `TypeRef`/`MemberRef` 与 `[HarmonyPatch]` 目标。
   - `sts2_assets(mode="check_loc", target="MyCharacterMod", lang="eng")` — 离线校验 Mod `.pck` 本地化 JSON 合法性与占位符。
2. **一键构建、重启、诊断与卡牌矩阵**
   - `sts2_test_flow(flow="rebuild_and_retest", project_path="<PATH_TO_MOD>\\MyCharacterMod.csproj", mod_id="MyCharacterMod", character_id="CHARACTER.SAMPLE_HERO", max_cards=40, timescale=4.0)`
   - 若编译失败会直接返回精确 `file:line:col` 诊断，**不会中止正在运行的游戏**；编译与 `api_check` 通过后自动重启、审计本地化与 Harmony 补丁冲突并跑完卡牌回归。
3. **快照复现、事件追踪与自定义 UI / 动画精调**
   - `sts2_snapshot(operation="save", name="sample_combat")` / `sts2_snapshot(operation="load", name="sample_combat")` 反复复现同一场战斗。
   - `sts2_events(since_seq=0, include_run_history=True)` 核对卡牌/遗物/能力真实触发顺序。
   - `sts2_scene(mode="inspect", clickable_only=True)` 获取短句柄 `ref` → `sts2_scene(mode="click", ref="n3")` 交互自定义 UI → `sts2_debug(mode="helper", helper="pause_tree", params={"paused": True})` + `step_frames(frames=3)` 逐帧配合 `sts2_screenshot(annotate_clickable=True, return_image=True)` 核查画面。
4. **性能泄漏检查与崩溃排查**
   - `sts2_scene(mode="perf", diff_baseline=True)` 检查 Godot `orphan_node_delta` 与 .NET GC 堆增长。
   - 如遇异常，通过 `sts2_logs(errors_only=True)` 与 `sts2_inspect_code(mode="callgraph", query="CombatManager::SetUpCombat")` 快速定位根因。

</details>

---

## 独立脚本与离线 CLI

不依赖大模型即可直接从命令行运行全量测试、Mod 回归、启发式自动爬塔与离线分析（均在仓库根目录执行）：

| 工具 / 脚本 | 定位 | 需启动游戏？ | 快速命令 |
| --- | --- | :---: | --- |
| **Python 单元与 stdio 测试** | 48 项单测（含真实 stdio、`compact`/`diff`、`doctor`、离线反编译） | ❌ 否 | `.\server\.venv\Scripts\pytest.exe .\server\tests -v` |
| [`scripts/live_smoke_test.py`](./scripts/live_smoke_test.py) | 快速真机 MCP stdio 冒烟测试 | ✅ 是 | `.\server\.venv\Scripts\python.exe .\scripts\live_smoke_test.py` |
| [`scripts/live_full_suite.py`](./scripts/live_full_suite.py) | 全能力端到端真机集成套件（13 工具 / 8 资源 / 4 提示词 / 全房间与弹窗） | ✅ 是 | `.\server\.venv\Scripts\python.exe .\scripts\live_full_suite.py --timescale 3.0` |
| [`scripts/mod_card_tester.py`](./scripts/mod_card_tester.py) | 角色/Mod 全卡牌回归 + `api-check` + Harmony + 孤儿节点泄漏报告 | ✅ 是 | `.\server\.venv\Scripts\python.exe .\scripts\mod_card_tester.py --max-cards 15 --timescale 4.0` |
| [`scripts/auto_play_bot.py`](./scripts/auto_play_bot.py) | 零 LLM 确定性启发式自动爬塔机器人（支持 `--use-compact` 与事件遥测） | ✅ 是 | `.\server\.venv\Scripts\python.exe .\scripts\auto_play_bot.py --character IRONCLAD --max-floors 5 --timescale 4.0 --use-compact --launch --stop-on-exit` |
| [`Sts2Inspector.exe`](./tools/Sts2Inspector/Program.cs) | 离线 `.dll` 反编译 / 调用图 / API 漂移 & Godot `.pck` 读取 CLI | ❌ 否 | `.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe find CombatManager` |

<details>
<summary><b>📖 展开查看自定义 Mod 测试参数与 Sts2Inspector 完整 CLI 示例</b></summary>

#### 测试自定义 Mod（支持任意运行时发现的 Mod）

```powershell
# 对指定自定义 Mod 执行全套真机验收（--strict-mod-loc 在存在本地化问题时直接判失败）
.\server\.venv\Scripts\python.exe .\scripts\live_full_suite.py --mod MyCharacterMod --strict-mod-loc

# 对指定自定义 Mod 执行全卡牌回归，输出 Markdown + JSON 报告（默认写入 reports\mod_card_tester\）
.\server\.venv\Scripts\python.exe .\scripts\mod_card_tester.py `
  --mod MyCharacterMod `
  --character CHARACTER.SAMPLE_HERO `
  --max-orphan-delta 50 `
  --record-all-events `
  --timescale 4.0

# 用零 LLM 自动游玩机器人跑自定义角色（默认自动复用运行中的游戏；带 --launch --stop-on-exit 自动启停）
.\server\.venv\Scripts\python.exe .\scripts\auto_play_bot.py `
  --character CHARACTER.SAMPLE_HERO --max-floors 5 --timescale 4.0 --seed AUTOBOT001 --use-compact --launch --stop-on-exit
```

#### `Sts2Inspector` 离线 CLI 常用命令

```powershell
# 搜索类型 / 子类 / 成员 / 反编译指定方法
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe find CombatManager
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe subclasses CardModel
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe members CombatManager,RunManager
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe decompile MegaCrit.Sts2.Core.Models.CardModel::IsValidTarget

# 调用图追踪（自动折叠 async 状态机）与 Mod API 漂移校验
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe callgraph CombatManager::SetUpCombat --direction both --depth 2 --max 50 --json
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe api-check ".\bridge\bin\Release\Sts2McpBridge.dll"

# 纯 C# 离线读取 Godot 4 .pck 资产与中英文本地化表
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe pck-list localization/eng --max 50
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe pck-search "Strike" --ext .json,.tscn --max 50
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe pck-loc STRIKE --lang eng --max 20 --json
.\tools\Sts2Inspector\bin\Release\net9.0\Sts2Inspector.exe pck-read res://localization/eng/cards.json --max-chars 20000
```

</details>

---

## 常见问题排查

<details>
<summary><b>1. 找不到游戏目录或 <code>sts2.dll</code> / <code>SlayTheSpire2.pck</code></b></summary>

先运行 `.\server\.venv\Scripts\sts2-mcp.exe doctor` 确认探测结果。若游戏安装在非默认 Steam 库或自定义路径，设置环境变量 `STS2_GAME_DIR="<STS2_GAME_DIR>"`（或在构建 Bridge 时传入 `-p:Sts2GameDir="<STS2_GAME_DIR>"`）；也可单独用 `STS2_DLL` / `STS2_PCK` 精确覆盖。

</details>

<details>
<summary><b>2. 游戏已启动但连不上 <code>http://127.0.0.1:15526</code></b></summary>

1. 确认已执行 `dotnet build .\bridge\Sts2McpBridge.csproj -c Release -p:DeployToGame=true`，且 `<STS2_GAME_DIR>\mods\Sts2McpBridge\` 下存在 `Sts2McpBridge.dll` 和 `Sts2McpBridge.json`。
2. 确认 `settings.save` 中 `mod_settings.mods_enabled` 为 `true` 且 `Sts2McpBridge` 未被禁用（可调用 `sts2_process(operation="ensure_mod_enabled", mod_id="Sts2McpBridge")` 自动备份并启用）。
3. 若端口 `15526` 被其他程序占用或需双开联机测试，设置 `STS2_MCP_PORT` 或在 `sts2_process(operation="launch", bridge_port=15527)` 中指定独立端口。

</details>

<details>
<summary><b>3. 直启游戏后 Steam 创意工坊 Mod 未加载</b></summary>

请确认 Steam 客户端已登录运行，并通过 `sts2_process(operation="launch")` 启动游戏（会自动向子进程注入 `SteamAppId=2868840` 与 `SteamGameId=2868840`，可通过 `STS2_STEAM_APP_ID` 覆盖）。

</details>

<details>
<summary><b>4. 无焦点截图异常或渲染驱动兼容性问题</b></summary>

`sts2_process(operation="launch", renderer="vulkan")` 默认使用 Vulkan；如本机显卡驱动在后台 Viewport 抓图时异常，可切换 `renderer="d3d12"` 或 `renderer="opengl3"`。

</details>

<details>
<summary><b>5. 游戏启动即崩溃，Bridge 还没起来怎么办？</b></summary>

无需 Bridge 在线即可诊断：直接调用 `sts2_logs(source="godot_file", errors_only=True)` 离线读取聚合后的崩溃堆栈，再配合 `sts2_inspect_code(mode="api_check", target="<ModId>")` 检查是否因游戏更新导致签名不兼容。

</details>

---

## 文档导航与开发校验

### 延伸文档
- **[docs/protocol.md](./docs/protocol.md)** — Bridge ↔ Server HTTP JSON 协议规范（`v1.2`，18 条路由与完整错误码）
- **[docs/sts2-api-notes.md](./docs/sts2-api-notes.md)** — Slay the Spire 2 `v0.111.1` 已验证的 `sts2.dll` API 与内部机制笔记
- **[docs/mcp-design-benchmark.md](./docs/mcp-design-benchmark.md)** — 13 款业界标杆 MCP 设计横评与 `v0.3.0` 架构设计记录
- **[server/README.md](./server/README.md)** — Python MCP Server 子模块安装、CLI 与测试说明
- **[AGENTS.md](./AGENTS.md)** — 仓库开发、协议同步与公共仓库脱敏规范

### 开发验证命令（仓库根目录 / Windows PowerShell 5.1）

```powershell
# 1. 构建 C# Bridge 与离线分析工具
dotnet build .\bridge\Sts2McpBridge.csproj -c Release
dotnet build .\tools\Sts2Inspector\Sts2Inspector.csproj -c Release

# 2. 运行 Python 单元与 stdio 集成测试（48 项）
.\server\.venv\Scripts\pytest.exe .\server\tests -v

# 3. 检查全部脚本语法（PowerShell 5.1 显式展开通配符）
.\server\.venv\Scripts\python.exe -W error -m py_compile (Get-ChildItem .\scripts\*.py | ForEach-Object FullName)
```

---

## License & 致谢

本项目基于 **[MIT License](./LICENSE)** 开源。

感谢 [Mega Crit](https://www.megacrit.com/)（Slay the Spire 2）、[Godot Engine](https://godotengine.org/)、[Harmony](https://github.com/pardeike/Harmony)、[ICSharpCode.Decompiler](https://github.com/icsharpcode/ILSpy) 以及 [Model Context Protocol](https://modelcontextprotocol.io/) 开源社区；设计与交互范式参考了 `playwright-mcp`、`chrome-devtools-mcp`、`unity-mcp`、`godot-mcp`、`ida-pro-mcp`、`context7` 等优秀 MCP 项目。
