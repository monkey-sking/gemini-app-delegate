# gemini-app-delegate

[English](README.md) | **简体中文**

把 macOS 原生 **Gemini.app**（**任务模式 + 关联文件夹**、**支持切模型与思考等级的对话模式**、以及**原生 Deep Research 深度研究**）变成支持**纯 AX 零抢焦点自动添加授权目录、多会话并发安全保护、目录感知 `Ultra > Pro > Plus > Free` 多账号优先级路由与防静默降级自动切换**的**后台工作节点**——一套代码同时服务 **Claude Code、Codex、Antigravity、Cursor、OpenCode** 与任意脚本（**CLI + Stdio MCP Server + Agent Skill**）。

不抽 OAuth Token、不抓 Cookie、不逆向私有接口。完全基于标准 macOS 无障碍（纯标准库 Async-AX 极速通道 + `cua-driver` 跨桌面空间兜底 + 离线 Apple Vision OCR）与本地 `result.md` 自动闭环。

---

## v0.4.0 重磅升级（Wave 3）

- **纯 AX 零抢焦点自动授权关联文件夹（`folders add <path>` 与 `run --auto-authorize-folder`）**：
  - 在**会话级 `_FocusGuard`**（`NSWorkspace` 前台识别 + `AXFrontmost` 兜底 + 相对层级判定 + 关窗防回弹）保护下，通过 **100% 纯 macOS 原生 Accessibility 属性与动作**驱动 `Gemini.app` 的 `NSOpenPanel`（`AXWindow id="open-panel"`）及二次授权确认表（`AXSheet`「允许」/「Allow」）：`Sidebar` / `where popup`（含主目录中转回跳与中英系统目录别名兼容）→ `ListView` `AXScrollToVisible` + 逐级 `AXOpen` / `AXDisclosing` → 进入目标目录 → `OKButton` → 确认「允许」——窗口刚弹出即刻归还用户焦点，**零 `CGEvent` 模拟按键、零剪贴板占用**，异常时自动清理面板与确认表不留残影。
  - 内置严格安全校验（`FOLDER_PATH_NOT_FOUND`、`FOLDER_PATH_NOT_DIR`、拦截根目录 `ROOT_MOUNT_REFUSED`、默认拦截主目录 `HOME_MOUNT_REFUSED` 除非显式传 `--allow-home`、识别隐藏目录 `FOLDER_HIDDEN_IN_OPEN_PANEL`），已授权目录幂等秒回，并同步提供 MCP 工具 `gemini_app_add_folder`。
- **懒查额度策略（默认派单不再弹「设置 → 用量限额」窗口）**：
  - 常规 `run` 派发默认依靠主窗口内零弹窗的 **Layer 2（模型 Popover 上限拦截）+ Layer 3（输入框配额横幅检测）** 防静默降级；仅在手动执行 `accounts quota` / `accounts scan` / `run --check-quota`（强制实时刷新）、缓存已达高水位（`>= 80%`）且过期、确认冷却恢复、或 Layer 2/3 真正撞上限需要读取精确 `resets_at` 时才打开设置窗（可通过 `accounts config --lazy-quota {on,off}` 切换；关闭懒查后使用 30m/15m/5m 自适应 TTL）。
- **可读的 Gemini.app 侧边栏对话标题（`--title` + 自动提炼主题）**：
  - 任务模式默认自动从 `--workdir` 与 `--prompt` 提炼 `[项目名] 简短主题`（也支持显式传 `--title` / MCP `title`）放到发给输入框的首行，彻底告别满屏「任务文件执行与结果输出」「XX 任务自动化处理」，同时写入 `jobs` / `status` 元数据。
- **多 Agent / 多会话并发安全架构（`switch.lease` + `in_flight.json` + `accounts init` + `peer-bus`）**：
  - **切号重启租约（`switch.lease`）**：切号重启 `Gemini.app` 期间写入 35 秒租约并将窗口查找移入 `dispatch.lock` 内，并发进程会自动等待新 PID 就绪，彻底消除重启瞬间的 `GEMINI_WINDOW_NOT_FOUND` 竞态报错。
  - **跨进程在途任务账本（`in_flight.json`）**：跨会话实时登记已派发任务（检测到完成标记或超过 2 小时自动清理），与侧边栏 `"进行中"` / `stop_button` 联合判定，堵住任务刚提交、侧边栏尚未刷出 `"进行中"` 标签前被另一会话误切号重启的窗口期（`ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK`）。
  - **一条命令完成多账号固化初始化（`accounts init --scan`）**：空闲时一键扫描所有已登录账号（新增左下角无徽标胶囊自动识别为 `free` / `vision_ocr_no_badge`），自动开启 `auto_switch: true` 并将已识别等级固化写入 `~/.config/gemini-app-delegate/accounts.json`，让多会话共享确定性等级表。
  - **可选 `peer-bus` 协同广播**：当环境安装且工作区启用 `peer-bus` 时，切号、配额冷却、故障转移与任务完工回流会自动发送 `[FYI|NO_REPLY]` 非阻塞通知。
- **层 2 自动上下文与技能打包（`--auto-context` / `--no-auto-context` + `--skill <name>`）**：
  - 任务模式写入 `task.md` 前，`--auto-context`（默认开启）会在 `.git/info/exclude` 忽略的 `<job_dir>/context/` 中自动打包：若 `~/.local/bin/sync-gemini-context.sh` 存在且 `~/dev/_agent-context/README.md` 超过 5 分钟未刷新则静默刷新（3s 超时 fail-open）；调用 `ai-memory-hub capture recall "<title + repo>" --limit 5` 并（当 `_agent-context` 未挂载时）附带 `~/.ai-memory/BOOTSTRAP.md` 写入 `context/amh-recall.md`（附正则密钥脱敏兜底）；采集只读 `git status --short` + `peer-bus roster` 写入 `context/workspace-live-state.md`，并在 `task.md` 顶部生成索引。
  - 支持可重复 `--skill <name>` 及自动扫描 prompt 中的 `skill://<name>`，从 `~/.config/organon/skills/<name>/` 或 `~/.agents/skills/<name>/` 拷贝纯 `.md` 文件（`SKILL.md` + `references/*.md`）至 `<job_dir>/context/skills/<name>/`，带大小限制与 fail-closed 密钥守卫。
- **层 3 完成幂等回流（`wait` / `read`）**：
  - `wait` 或 `read` 首次检测到 `result.md` 完成标记时（通过 `synced_back: true` 保证幂等只跑一次），自动发送精简 `[FYI|NO_REPLY]` `peer-bus broadcast`，并解析可选 `<!-- AMH_DECISIONS_JSON [...] -->` 尾部块，经脱敏校验后通过 `ai-memory-hub record "<fact>" --source gemini --kind workflow|project --project <repo>` 自动持久化（fail-open，不阻塞返回）。
  - **全屏看视频 / 跨 Space 无打扰派发三层架构（`display on|off|status` + `--virtual-display off|auto|persistent`）**：
    1. **Layer 1 — 全图层独立弹窗扫描与并发异步 `NSMenu` 轮询**：通过 `cua-driver list_windows({"pid": pid})` 扫描全部图层（优先命中 `layer=101` `NSPopUpMenuWindowLevel` 独立菜单窗），并在后台线程发起异步 `AXPress` 的同时主线程高频并发轮询菜单项，无需苦等 AppKit `NSEventTrackingRunLoopMode` 的 `-25204` 阻塞返回（内置瞬时 `user_busy` 自动退避重试）。
    2. **Layer 2 — 父目录挂载匹配与历史增强零菜单线程复用（`--reuse-conversation <cid|auto>`）**：当 macOS WindowServer 在全屏视频 Space 彻底抑制后台 Space 实例化 `NSMenu`（`FOLDER_MENU_EMPTY`）时，自动从最近任务历史补全 `mounted_folders`，按“精确同目录 → 最窄已挂载父目录优先”匹配空闲线程并执行兄弟项目标题防串台校验，零菜单完成派发。
    3. **Layer 3 — 后台虚拟扩展屏常驻与按需救援（`cua-driver agent_display` / `CGVirtualDisplay`）**：看全屏视频前执行一次 `gemini-app-delegate display on`（内置 180 秒 TTL 自动保活、`(0, 0)` 镜像屏安全熔断与 `display off` 原坐标归位），让 `Gemini.app` 在独立虚拟屏拥有常驻活跃 Space（`on_current_space: true`）；或按需开启 `--virtual-display auto|persistent`（支持 `accounts config --virtual-display` 与 `GEMINI_DELEGATE_VIRTUAL_DISPLAY`，默认 `off` 确保零闪屏）。
- **目录感知路由、免误伤冷却的目录故障转移与双账本原子同步**：
  - 同等级账号间，`rank_accounts()` 自动优先选择已授权当前 `--workdir` 的账号（`True > unknown > False`），并在 `dispatch.lock` 锁内基于最终目标账号生成交接目录。
  - 任务模式下遇到账号未授权 `--workdir` 时：若开启 `--auto-authorize-folder`（或 `auto_authorize_folders: true`），直接在当前高等级账号原地完成纯 AX 授权并重试；否则自动切往下一个已授权账号，且**绝不会把前一个账号误标为配额耗尽冷却**。
  - 每次读取或新增目录都会原子同步 `folders_cache.json` 与 `accounts_state.json`（`authorized_folders_count`、`folders_updated_at`）。

*（完整保留 v0.2.0 与 v0.3.0 全部特性：`--mode {task,ask,deep-research}`、`--model`、`--thinking {low,medium,high}`、`设置 → 用量限额` 实时读取、三层防静默降级弱模型守卫、Deep Research 两阶段研究计划自动确认、以及 `PasteboardGuard` 零污染剪贴板无损提取。）*

---

## 为什么做这个？

如果你订阅了 **Google AI Pro / Ultra**（或在 `Gemini.app` 登录了多个账号），每个账号的 **Gemini App 额度池**与 Antigravity / Claude Code / Codex 等编码代理额度**互相独立**：

```mermaid
flowchart LR
    A["多会话并发宿主 Agent\n(Claude Code / Codex /\nAntigravity / Cursor)"] -->|"1. CLI 或 MCP 后台派单\n(dispatch.lock + switch.lease +\nin_flight.json)"| R["目录感知多账号路由 &\n三层防静默降级守卫\n(Ultra > Pro > Plus > Free)"]
    R -->|"2. 纯 AX NSOpenPanel 目录授权\n+ 零抢焦点后台派发"| G["macOS Gemini.app\n(多账号独立额度池)"]
    G -->|"3. Task 写回或无损剪贴板\n自动提取 Ask / Deep Research 报告"| FS["本地交接产物\n(result.md + 完成标记)"]
    FS -->|"4. 检测到完成标记\n收回产物做编译/测试/提交"| A
```

---

## 三种执行模式对比

| 维度 | `--mode task` *（默认）* | `--mode ask` | `--mode deep-research` |
| :--- | :--- | :--- | :--- |
| **对应界面** | 任务模式（`chat-input-mode-assign`） | 对话模式（`chat-input-mode-ask`） | 对话模式 + `Deep Research` 工具（`⌘U`） |
| **是否需要关联文件夹？** | 需要（按账号挂载最窄已授权目录，或用 `--auto-authorize-folder` 自动授权） | **不需要** | **不需要** |
| **模型选择（`--model`）** | ✅ `helium`、`neon`、`carbon` 等 | ✅ `auto`、`helium`、`hydrogen`、`neon`、`carbon` 等 | ✅ 可选（`neon`、`carbon` 等） |
| **思考等级（`--thinking`）** | ❌ 任务模式无此开关 | ✅ `low` / `medium` / `high` | ❌ 开启 Deep Research 时无此开关 |
| **直接改项目文件（`--direct`）** | ✅ 可选开启 | ❌ 拒绝（`DIRECT_EDIT_REQUIRES_TASK_MODE`） | ❌ 拒绝（`DIRECT_EDIT_REQUIRES_TASK_MODE`） |
| **`--context-file` 处理** | 在 `task.md` 中列出路径供沙箱直接读取 | 自动内联进提示词（48k 字符安全预算） | 自动内联进提示词（48k 字符安全预算） |
| **结果回收方式** | Gemini 任务代理直接写回 `result.md` | 完成后无损提取回答落盘 `result.md` | 自动点“开始研究”并在完成后提取报告落盘 `result.md` |

---

## 前置准备与安装

1. **Apple Silicon Mac（macOS 15+）**，安装官方原生 **`/Applications/Gemini.app`** 并登录一个或多个账号。
2. **安装开源驱动 [`cua-driver`](https://github.com/trycua/cua)** 并授予辅助功能权限：
   ```bash
   brew install --cask cuadriver
   cua-driver permissions grant
   ```
3. *（仅 `--mode task` 需要）* 通过 `gemini-app-delegate folders add ~/dev`（或派单时加 `--auto-authorize-folder`）一键完成目录授权，也可在 `Gemini.app` 内手动添加。（`--mode ask` 与 `--mode deep-research` 无需任何关联文件夹。）

安装并验证环境：
```bash
uv tool install git+https://github.com/monkey-sking/gemini-app-delegate.git

gemini-app-delegate doctor
gemini-app-delegate accounts list
gemini-app-delegate accounts quota --refresh
```

**多账号用户推荐 1 条一次性初始化命令（零手填邮箱、零 Chrome）：**
```bash
gemini-app-delegate accounts init --scan
```
空闲时自动扫描全部已登录账号（识别 `Ultra` / `Pro` / `Plus` / `Free` 等级 + 实时配额 + 关联文件夹），自动开启 `auto_switch: true`，将非 `unknown` 等级固化至本机 `~/.config/gemini-app-delegate/accounts.json`，并切回最高等级账号。

---

## CLI 快速上手

```bash
# 0. 一键初始化多账号 + 纯 AX 自动添加关联文件夹（配置仅保存在本机 ~/.config/gemini-app-delegate/）
gemini-app-delegate accounts init --scan
gemini-app-delegate folders add ~/dev/my-app
gemini-app-delegate accounts switch user-a@example.com
gemini-app-delegate accounts set-tier user-a@example.com ultra --priority 1
gemini-app-delegate accounts config --quota-threshold 95 --auto-switch on --auto-authorize-folders off --lazy-quota on --virtual-display off

# 可选：全屏看视频前一键开启零打扰后台虚拟屏（结束后 display off 自动归位主屏）
gemini-app-delegate display on
gemini-app-delegate display status
gemini-app-delegate display off

# 1. 任务模式 + 目录感知 Ultra > Pro > Plus > Free 自动路由 + 可读侧边栏标题 + 缺目录自动纯 AX 授权
gemini-app-delegate run \
  --account auto \
  --mode task \
  --model neon \
  --title "架构审查与最小重构方案" \
  --workdir ~/dev/my-app \
  --auto-authorize-folder \
  --context-file ~/dev/my-app/README.md \
  --prompt "审查当前架构并输出最小可行重构方案" \
  --no-wait

# 2. 对话推理模式 + Neon 模型 + 高思考等级（拦截静默降级，额度满自动切下一账号）
gemini-app-delegate run \
  --account auto \
  --mode ask \
  --model neon \
  --thinking high \
  --context-file ~/dev/my-app/docs/spec.md \
  --prompt "严苛审视这份状态机设计是否存在竞态条件与死锁风险" \
  --no-wait

# 3. 原生 Deep Research 深度研究（自动点击“开始研究”并在完成后提取报告至 result.md）
gemini-app-delegate run \
  --account auto \
  --mode deep-research \
  --prompt "系统对比 2026 年主流本地优先 CRDT 同步引擎的架构取舍，附一手参考链接" \
  --no-wait

# 4. 查询状态 / 等待完成（遇到“需要注意”确认卡立即返回退出码 3）/ 响应确认卡 / 读取结果
gemini-app-delegate status <job_id> --check-ui
gemini-app-delegate wait <job_id> --timeout 900
gemini-app-delegate respond <job_id> --action continue --wait   # 或 --action stop / --button "<按钮文案>"
gemini-app-delegate read <job_id>
gemini-app-delegate jobs
```

---

## 接入 MCP（Claude Code / Codex / Antigravity / Cursor）

`gemini-app-delegate --mcp` 暴露 **13 个 MCP 工具**：
- `gemini_app_doctor` — 检查 `cua-driver`、`Gemini.app` 窗口、原生 AX 极速通道、账号状态、虚拟屏策略及目录缓存
- `gemini_app_folders` — 查看已预授权关联文件夹并测试 `workdir` 最小权限匹配
- `gemini_app_add_folder` — 通过纯 AX `NSOpenPanel` 自动在 `Gemini.app` 中添加关联文件夹（`path`、`allow_home`、`account`）
- `gemini_app_models` — 查看 `ask` 或 `task` 模式下的可用模型（含 `enabled` / `quota_reached` 状态）与思考等级选项
- `gemini_app_accounts` — 多账号 `list`、`quota`、`scan`、`init`、`set_tier` 与 `config`（含 `virtual_display_mode`）
- `gemini_app_display` — 管理后台 `CGVirtualDisplay` 虚拟扩展屏（`action`: `"on"` | `"status"` | `"off"`、`width`、`height`、`name`），全屏看视频时保持 `Gemini.app` 拥有独立活跃 Space
- `gemini_app_switch_account` — 安全切换 `Gemini.app` 当前登录账号（带 `in_flight.json` + UI 在途任务安全锁）
- `gemini_app_delegate` — 后台派发 `task` / `ask` / `deep-research` 任务（支持 `title`、`account`、`auto_authorize_folder`、`auto_context`、`skills`、`reuse_conversation`、`max_concurrent`、`virtual_display`、`quota_threshold`、`force_switch`、`failover`、`mode`、`model`、`thinking`）
- `gemini_app_status`、`gemini_app_wait`、`gemini_app_respond`（检测并零抢焦点响应 `needs_attention` 确认卡，如 10 万文件备份上限提示或权限/命令审批）、`gemini_app_read_result`、`gemini_app_jobs`

```json
{
  "mcpServers": {
    "gemini-app-delegate": {
      "command": "gemini-app-delegate",
      "args": ["--mcp"]
    }
  }
}
```

同时提供通用 Agent Skill（[`skills/gemini-app-delegate/SKILL.md`](skills/gemini-app-delegate/SKILL.md)），放进任意支持 Skill 的 Agent 即可自动按场景选择执行模式、目录自动授权策略、模型与多账号防降级路由。

---

## 注意事项与免责声明

- **并发切号重启保护**：`Gemini.app` 切换 Google 账号时会重启应用。`gemini-app-delegate` 通过 `dispatch.lock`、`switch.lease`（35 秒重启宽限租约）以及 `in_flight.json` + 侧边栏 `"进行中"` / `stop_button` 联合守护，默认拒绝打断任何在途任务（`ACCOUNT_SWITCH_BLOCKED_BY_ACTIVE_TASK`），绝不误杀后台任务。并发预检守卫默认上限为 `15`（与 Google Gemini Tasks 官方全套餐并发运行上限一致；可通过 `--max-concurrent`、`GEMINI_DELEGATE_MAX_CONCURRENT` 或 `accounts.json` 的 `max_concurrent_tasks` 覆盖，`0` 关闭预检）。
- **`NSOpenPanel` 当前桌面空间要求**：首次新增关联文件夹（`folders add <path>` 或 `--auto-authorize-folder`）要求 `Gemini.app` 位于当前 macOS 桌面空间（若在其他 Space 会明确返回 `OPEN_PANEL_REQUIRES_CURRENT_SPACE`）；常规任务派发仍可通过 `cua-driver` 跨 Space 运行。
- **本地隐私隔离**：所有账号配置、在途账本与配额状态仅保存在本机 `~/.config/gemini-app-delegate/` 与 `~/.cache/gemini-app-delegate/`，绝不写入项目仓库。
- **合规说明**：本项目是非官方的本地 macOS 无障碍效率桥接工具，仅供个人单机合理使用自己已安装的官方 `Gemini.app`。不提取账号凭据、不逆向私有接口、不绕过安全沙箱，请遵守 Google 服务条款。

## 开源协议

[MIT](LICENSE)
