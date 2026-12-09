# AIPM 工作台（桌面客户端）

设计见 [docs/design/03-workbench.md](../docs/design/03-workbench.md)。技术栈：Tauri 2 + React + TypeScript + Vite，pnpm。

这是第一批：**只读**。能看项目、需求列表、每个需求的阶段和文档、流转记录；批准、退回、回答、新建需求等按钮都显示出来但不可点（提示“下一批实现”）。命令层只放行白名单里的只读 `aipm` 子命令。

## 目录

| 位置 | 内容 |
|---|---|
| `src/` | 界面（React）。`model/` 是数据到界面的对应（纯函数，有测试），`components/` 是界面，`engine/` 是调用引擎的入口 |
| `src/mock/fixtures/` | 浏览器预览用的样例数据：真实引擎在示例项目上的输出（见下面“样例数据”） |
| `src-tauri/core/` | 命令层的核心，不依赖 Tauri：调用引擎和只读白名单（`engine.rs`）、读项目文件（`files.rs`）、最近打开的项目（`recent.rs`）、监听哪些目录和去抖（`watch.rs`） |
| `src-tauri/src/` | Tauri 那一层，只做转接：命令（`lib.rs`）、文件监听（`watch.rs`，用 notify） |
| `scripts/make_fixtures.py` | 生成样例数据 |

## 开发

先装依赖（仓库里的 `pnpm-lock.yaml` 是 lockfile v9）：

```sh
cd client
pnpm install
```

**浏览器预览（mock 模式）**：不在 Tauri 里运行时自动用样例数据，不运行引擎。

```sh
pnpm dev          # 打开 http://localhost:1420
```

**桌面应用**：要 Rust 工具链。

```sh
pnpm tauri dev
```

### 引擎命令

客户端在项目目录里运行 `<引擎命令> <子命令> --json`。引擎命令按这个顺序找：

1. 环境变量 `AIPM_WORKBENCH_ENGINE`，例如 `AIPM_WORKBENCH_ENGINE="PYTHONPATH=/path/to/AIPM/src /path/to/AIPM/.venv/bin/python -m aipm" pnpm tauri dev`。开头的 `名字=值` 是环境变量，其余按空白分开（不支持引号，路径里不能有空格）。
2. 没设时用这个仓库自己的引擎：`PYTHONPATH=<仓库>/src <仓库>/.venv/bin/python -m aipm`（仓库的位置在编译时确定）。

把引擎打包进客户端是后面的事（设计 1.1）。从父进程继承的 `AIPM_` 开头的环境变量不会传给引擎（那些是给角色会话用的）。

### 只读白名单

`src-tauri/core/src/engine.rs` 的 `READ_ONLY`：`inbox`、`status [--all | --change <编号>]`、`history --change <编号>`、`draft list`。别的子命令、别的选项、格式不对的编号一律拒绝，引擎不会被启动。参数直接交给进程，不经过 shell。

## 测试

```sh
pnpm test                      # vitest：数据对应（左栏分组、阶段进度条和能不能点、卡片、调度器状态、标签页、流转记录）
pnpm build                     # 类型检查 + 打包
cd src-tauri/core && cargo test   # 命令层：白名单、参数、运行引擎（用 /bin/sh 扮演）、读文件、最近的项目、监听哪些目录、去抖
```

`cargo test` 里有一条用仓库里真实的引擎（在不是项目的目录里运行，核对错误的样子）。再加一条要指定项目才跑的：

```sh
WORKBENCH_TEST_PROJECT=<示例项目目录> cargo test -- --ignored   # 在真实项目上跑白名单里的每条命令
```

## 样例数据

`src/mock/fixtures/` 不是手写的。重新生成（在仓库根目录，大约一分钟）：

```sh
.venv/bin/python client/scripts/make_fixtures.py --dir "$TMPDIR/aipm-workbench-demo"
```

它借用 `scripts/run_scenario.py` 的场景（示例库 textkit、假 agent、脚本扮演人）建一个示例项目，停在几个有事等人的位置：一个走完上线的需求、功能方案等批准、designer 上报的问题、AI 在写功能方案、需求等批准、暂缓、废弃、一条新需求建议、一份草稿。然后运行客户端用到的只读命令，把输出和会读到的文档存进 `src/mock/fixtures/`（项目路径换成 `/demo/textkit`，本机的 Python 和仓库路径也换掉）。项目已经建好、只想重新存输出时加 `--capture-only`。

## 客户端自己存什么

只有最近打开的项目（应用配置目录下的 `recent-projects.json`）和窗口状态（窗口大小位置由 tauri-plugin-window-state 存；右栏收起没有存在 webview 的 localStorage）。别的都从 `aipm ... --json` 和项目里的文件读。

## 引擎输出的缺口（第一批发现的）

界面要的东西引擎没有直接给的，客户端没有自己推断规则，列在这里等引擎补：

1. **阶段的文档是哪个文件、在哪里**：`status --json` 没有给。现在用 `src/model/labels.ts` 的 `STAGE_DOCS`（照引擎 `gates.STAGE_ARTIFACTS` 抄的）和 `src/model/docs.ts` 的两个位置（变更的工作区 `.aipm/worktrees/<变更>/change/changes/<变更>/`，没有就主检出的 `changes/<变更>/`）。
2. **通道走哪些阶段**：`status --json` 没有给，客户端读项目的 `lanes.yaml` 里 `lanes.<通道>.stages`（只读数据，不解释别的规则）。
3. **调度器的定时任务装没装**（第 7 节“在运行”的第一个条件）：要客户端向系统查询，接入项目那一批才装定时任务，这一批只看 inbox 的 `dispatcher`。“可能卡住了”的 60 分钟是设计里的起步值，引擎的输出里没有。
4. **批准前的闸门结果**：设计是批准前运行 `aipm check`。`check` 会运行闸门（develop 阶段会跑测试，闸门可能记下偶发失败、保存状态），不算只读，这一批没放进白名单；卡片上显示流转记录里这个阶段最近一次 `gates` 记录的结果。
