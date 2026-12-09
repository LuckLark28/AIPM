# AIPM 工作台（桌面客户端）

设计见 [docs/design/03-workbench.md](../docs/design/03-workbench.md)。技术栈：Tauri 2 + React + TypeScript + Vite，pnpm。

第一批是只读：能看项目、需求列表、每个需求的阶段和文档、流转记录。

第二批（现在）加上了不用讨论、一条命令就能做完的操作，都通过 `aipm` 命令做，做完马上刷新：

- **阶段审批卡片**：批准、退回修改（写理由）。等审批时先运行 `aipm check` 显示自动检查的结果；只差重新审查时（引擎在 `check` 的 `approve_after_review` 里说）写明“批准后审查者会再看一遍”，批准后卡片变成“已批准，审查者正在看”，可以撤回签名或退回修改；重新审查不通过、签名作废时写原因，可以看审查意见（`aipm review show`）。
- **待定问题**：批准前要答完。有候选答案的点一下（AI 建议的那个标出来），没有的写答案。
- **AI 上报的问题**：写回答发送，或者回答“这需要改方案”让 AI 提修改请求；项目级的问题（triager）在单独的事项页回答。
- **修改请求**：显示主张、证据、建议的改动、卡住的任务；同意（可以不写理由）或不同意（写理由）。
- **交给人的暂停**：恢复，或退回到更早的阶段。
- **更多操作**：暂缓、恢复、退回到更早的阶段、废弃，都先出确认框。

讨论、草稿、新建需求（第三批），开发、上线、维护的面板和健康、完整的流转历史（第四批），接入项目、通知、打包（第五批）的按钮仍然显示但不可点（提示“下一批实现”）。引擎拒绝时（检查没通过、状态不对、签名不了）卡片上显示它的原话，客户端不自己判断能不能做。

## 目录

| 位置 | 内容 |
|---|---|
| `src/` | 界面（React）。`model/` 是数据到界面的对应（纯函数，有测试），`components/` 是界面，`engine/` 是调用引擎的入口 |
| `src/mock/fixtures/` | 浏览器预览用的样例数据：真实引擎在示例项目上的输出（见下面“样例数据”） |
| `src-tauri/core/` | 命令层的核心，不依赖 Tauri：调用引擎和只读、写两张白名单（`engine.rs`）、读项目文件（`files.rs`）、最近打开的项目（`recent.rs`）、监听哪些目录和去抖（`watch.rs`） |
| `src-tauri/src/` | Tauri 那一层，只做转接：命令（`lib.rs`）、文件监听（`watch.rs`，用 notify） |
| `scripts/make_fixtures.py` | 生成样例数据 |

## 开发

先装依赖（仓库里的 `pnpm-lock.yaml` 是 lockfile v9）：

```sh
cd client
pnpm install
```

**浏览器预览（mock 模式）**：不在 Tauri 里运行时自动用样例数据，不运行引擎。按钮、确认框都能点开，但写操作不会执行：卡片上写明“浏览器预览（mock 模式）里不能执行写操作”和本来要运行的命令，不假装成功。批准前的自动检查用样例数据里存下的 `check` 输出。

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

把引擎打包进客户端是后面的事（设计 1.1）。从父进程继承的 `AIPM_` 开头的环境变量不会传给引擎（那些是给角色会话用的），只有 `AIPM_SIGNING_KEY` 例外。

### 签名

批准、退回、回答、裁决、暂缓、恢复、退回阶段、废弃都要人签名（引擎用 SSH 密钥）。引擎从 `AIPM_SIGNING_KEY` 找密钥，所以要在启动工作台的环境里设好，例如 `AIPM_SIGNING_KEY=~/.ssh/id_ed25519 pnpm tauri dev`，或者写进 `AIPM_WORKBENCH_ENGINE` 开头的 `名字=值`。从 Finder 打开的应用读不到 shell 里的环境变量；在设置里选密钥是接入项目那一批的事。签名不了时引擎报错，卡片上显示它的原话。

### 白名单

`src-tauri/core/src/engine.rs` 里有两张，别的子命令、别的选项、格式不对的编号一律拒绝，引擎不会被启动。参数直接交给进程，不经过 shell，最后都加 `--json`。

**只读**（`READ_ONLY`，Tauri 命令 `engine_run`，选项顺序不限）：`inbox`、`status [--all | --change <编号>]`、`history --change <编号>`、`draft list`、`open-question list --change <编号>`、`review show --change <编号> --kind spec|plan`。

**写**（`WRITE`，Tauri 命令 `engine_act`）：每条命令只有下面这几种写法，顺序固定。`CHG-n` 这样的编号按种类核对格式；自由文字（理由、回答）只能出现在 `--reason`、`--text` 后面，去掉首尾空白后不能是空的，最多 4000 字，不能有换行和制表以外的控制字符，交给引擎时写成一个参数 `--reason=<文字>`，以 `-` 开头也不会被当成选项。

| 按钮 | 参数 |
|---|---|
| 批准前的自动检查 | `check --change CHG-n` |
| 批准 | `approve --change CHG-n` |
| 撤回签名（等重新审查时） | `approve --withdraw --change CHG-n --reason <文字>` |
| 退回修改 | `reject --change CHG-n --reason <文字>` |
| 回答待定问题 | `open-question resolve <文档>.md:<8 位十六进制> --change CHG-n --text <文字>`，或 `… --option <1–99>` |
| 回答上报的问题 | `answer Q-n --change CHG-n --text <文字>` |
| 回答项目级的问题 | `answer SIG-n --text <文字>` |
| 裁决修改请求 | `cr resolve CR-n --change CHG-n --accept\|--reject --reason <文字>` |
| 暂缓 / 恢复 / 废弃 | `suspend\|resume\|cancel --change CHG-n --reason <文字>` |
| 退回到更早的阶段 | `regress --change CHG-n --to plan\|design\|architect --reason <文字>` |

`check` 不算只读（develop 阶段会跑测试），所以放在写的这张里；工作台只在需求、功能方案、技术方案等批准时运行它，这时它不提交状态。

退出码 0、1（做完了但结果否定，例如批准时检查没通过，输出里有原因）、4、5（同 0、1，但状态还没推到远端）算命令跑完，交回输出；2 和别的算出错，交回标准错误。

### 时限

只读命令 60 秒，写命令 5 分钟，超过就停掉进程，卡片上写明超时。写命令本身不等 AI（批准后的重新审查由调度器另外启动审查者，`approve` 记下签名就返回，示例项目上一秒左右），但批准、恢复、自动检查会重新运行闸门（项目配置的检查命令可能要跑一阵），签名可能要等 ssh-agent 确认，所以留得长一些。命令在 Rust 的后台线程里运行，界面不会卡住：运行中的按钮写“正在……”，同一个需求的别的按钮先不可点，别的需求照常能看能点；切到别的标签页再回来，还看得到正在运行和上一次的结果。

## 测试

```sh
pnpm test                      # vitest：数据对应（左栏分组、阶段进度条和能不能点、卡片、按钮对应的命令和确认框、调度器状态、标签页、流转记录）
pnpm build                     # 类型检查 + 打包
cd src-tauri/core && cargo test   # 命令层：两张白名单、参数、自由文字只占一个参数、运行引擎（用 /bin/sh 扮演）、读文件、最近的项目、监听哪些目录、去抖
```

`cargo test` 里有一条用仓库里真实的引擎（在不是项目的目录里运行，核对错误的样子）。再加一条要指定项目才跑的：

```sh
WORKBENCH_TEST_PROJECT=<示例项目目录> cargo test -- --ignored real_engine   # 在真实项目上跑只读白名单里的命令

# 照工作台的写法运行写命令：文件里每行一个 JSON 数组（和 src/model/actions.ts 拼出来的一样），会改动项目
WORKBENCH_TEST_PROJECT=<示例项目目录> WORKBENCH_ACT_SCRIPT=<文件> AIPM_SIGNING_KEY=<密钥> \
  cargo test -- --ignored --nocapture act_script
```

示例项目的签名密钥在 `<示例项目目录>-bin/approver-key`。

## 样例数据

`src/mock/fixtures/` 不是手写的。重新生成（在仓库根目录，大约一分钟）：

```sh
.venv/bin/python client/scripts/make_fixtures.py --dir "$TMPDIR/aipm-workbench-demo"
```

它借用 `scripts/run_scenario.py` 的场景（示例库 textkit、假 agent、脚本扮演人）建一个示例项目，停在几个有事等人的位置：一个走完上线的需求、功能方案等批准、designer 上报的问题、AI 在写功能方案、需求等批准、暂缓、废弃、一条新需求建议、一份草稿。然后运行客户端用到的只读命令（等批准的变更再加 `open-question list` 和 `check`），把输出和会读到的文档（`status` 的 `docs` 说在哪里）存进 `src/mock/fixtures/`（项目路径换成 `/demo/textkit`，本机的 Python 和仓库路径也换掉）。项目已经建好、只想重新存输出时加 `--capture-only`。

## 客户端自己存什么

只有最近打开的项目（应用配置目录下的 `recent-projects.json`）和窗口状态（窗口大小位置由 tauri-plugin-window-state 存；右栏收起没有存在 webview 的 localStorage）。别的都从 `aipm ... --json` 和项目里的文件读。

## 引擎输出的缺口

界面要的东西引擎没有直接给的，客户端没有自己推断规则，列在这里等引擎补：

第二批补上了两项：`status --json` 的每个变更现在带 `lane_stages`（通道走哪些阶段，读 `lanes.yaml`）和 `docs`（`dir` 是文档所在的目录，相对项目根目录，工作区收掉之后是 null；`files` 是每个阶段的文档文件名，照引擎的 `gates.STAGE_ARTIFACTS`）；`check --json` 带 `approve_after_review`（只差重新审查、批准会请审查者再看一遍时是 `spec`/`plan`，否则 null）。客户端里照抄的规则（`STAGE_DOCS`、两个位置、读 `lanes.yaml`）都删掉了。

1. **调度器的定时任务装没装**（第 7 节“在运行”的第一个条件）：要客户端向系统查询，接入项目那一批才装定时任务，这一批只看 inbox 的 `dispatcher`。“可能卡住了”的 60 分钟是设计里的起步值，引擎的输出里没有。
2. **批准前的闸门结果**：现在批准前运行 `aipm check`（在写命令的白名单里，见上）；检查还没跑完、跑不了时，卡片显示流转记录里这个阶段最近一次 `gates` 记录的结果。
3. **“AI 改过 N 处”**：设计 3.2 写的是改过几处，引擎只给出“审查过的内容变了”（D4/A4 没通过），没有处数，卡片上不写数字。
4. **签名密钥**：只能从环境变量 `AIPM_SIGNING_KEY` 来（见“签名”）。
