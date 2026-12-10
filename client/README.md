# AIPM 工作台（桌面客户端）

设计见 [docs/design/03-workbench.md](../docs/design/03-workbench.md)。技术栈：Tauri 2 + React + TypeScript + Vite，pnpm。

第一批是只读：能看项目、需求列表、每个需求的阶段和文档、流转记录。

第二批加上了不用讨论、一条命令就能做完的操作，都通过 `aipm` 命令做，做完马上刷新：

- **阶段审批卡片**：批准、退回修改（写理由）。等审批时先运行 `aipm check` 显示自动检查的结果；只差重新审查时（引擎在 `check` 的 `approve_after_review` 里说）写明“批准后审查者会再看一遍”，批准后卡片变成“已批准，审查者正在看”，可以撤回签名或退回修改；重新审查不通过、签名作废时写原因，可以看审查意见（`aipm review show`）。
- **待定问题**：批准前要答完。有候选答案的点一下（AI 建议的那个标出来），没有的写答案。
- **AI 上报的问题**：写回答发送，或者回答“这需要改方案”让 AI 提修改请求；项目级的问题（triager）在单独的事项页回答。
- **修改请求**：显示主张、证据、建议的改动、卡住的任务；同意（可以不写理由）或不同意（写理由）。
- **交给人的暂停**：恢复，或退回到更早的阶段。
- **更多操作**：暂缓、恢复、退回到更早的阶段、废弃，都先出确认框。

第三批是接入项目和设置：

- **接入项目**（设计第 2 节）：见下面“打开项目时自动做的”。
- **设置**（左栏底部的“设置”，中栏的一个标签页；设计 9.12，画布 Settings）：项目配置三项和审批人名单（`aipm config get/set`、`aipm config approver add|update|remove`），文件里改了、主干上还不是这样的写明“还没提交到主干”和主干上的旧值；最近一次项目初始化的结果和“重新了解项目”（`onboard start --again`）；隔离的开关和自检（初始化时自动跑过的结果，也能手动再跑）；这台电脑：定时任务（装没装、安装、移除）、签名密钥、环境检查、引擎命令。系统健康在总览里。
- **调度器在不在运行**（第 7 节）现在也看定时任务：没装、没加载、被停用时左栏写“调度器没有在运行”，横幅上有“去设置”。

第四批是讨论、新建需求和草稿，以及接入时的 Claude Code 命令和隔离：

- **和 AI 讨论**（设计第 5 节、3.2、9.3；画布 Main 的右栏）：右栏上面是讨论，下面是流转记录。能不能讨论、和哪个角色、是不是只读，看引擎给的 `discuss`（`status --json`），开不了时写引擎给的原因；卡片上的“先和 AI 讨论”展开右栏、光标放进输入框。第一次发送时运行 `aipm discuss <变更|草稿> --json`，这个进程一直开着：人说的话一行一个 JSON 写进它的标准输入，它的输出一行一行地作为事件到界面，AI 的回答一段一段出现，用到工具时写“AI 在用 Edit：spec.md”，每一轮结束写用时、花费、第一次请求的缓存读写；“停下这一轮”“结束讨论”。暂停在开发、发布阶段的讨论是只读的（标题写“AI 只看不改”，标着“只读”）。讨论开着时卡片上写明批准、回答等要先结束讨论；引擎拒绝时照样显示它的原话。讨论开始时记下文档的样子，AI 改过的块在中栏标“AI 刚改的”，文档标题旁有“看改动 · N 处”（文件变了监听会刷新）。切走、收起右栏、重新加载界面都不丢：讨论在命令层开着，重开时从引擎的讨论记录（`.aipm/agents/discussions/<对象>.jsonl`）补上之前说过的话。“不接着上次的会话”加 `--new`。
- **新建需求**（3.1、9.6；画布 NewChange）：左栏的“＋ 新建需求”。填标题、选来源（直接描述，或上传一份已有的需求文档）、先按哪条通道放模板，点了运行 `aipm draft new`，打开草稿，把描述（或者文档全文加一句“请整理成 intent.md”）作为第一条消息发给 AI。
- **草稿**：显示引擎在草稿上的核对（`aipm draft show` 的 `check`：P1–P3、成功标准的写法、待定问题、通道成不成立），都过了才能点“创建并批准”（`aipm new --draft`：一次签名建变更、提交、批准需求），做成就关掉草稿、打开新的变更；做了一半（退出码 2、`partial`）写明停在哪一步和接下来的命令。确认框里可以改通道（要写理由，先用 `aipm draft check --lane` 按那个通道核对）。“丢弃草稿”（`aipm draft discard`）、“上传已有的需求文档”（发给 AI 整理）、“接着和 AI 聊”。
- **启动 AI 的命令**（设置）：找 claude，给出一条现成的命令，“用这条命令”写进项目（`aipm config set agents.command`），见下面“Claude Code 的命令”。
- **隔离**（设置）：`isolation.mode`（用不上就不运行 / 照常运行）、`isolation.session.replace_claude_sandbox`（由引擎的隔离代替 Claude Code 自己的命令沙箱）两个开关，推荐（生产）配置是前者 required、后者 true，没按推荐时有“按推荐设置”；设置里旁边显示最近一次隔离自检的结果。

第五批（现在）让 `aipm inbox` 给出的每一种待办都能在客户端里处理，并且自动准备签名：

- **一个需求有几件事**：每件一张卡片，各有各的按钮；从左栏点哪一件就滚到哪一张。
- **发布**（3.6）：发布审核单（`aipm deploy show`：提交、三条命令、最近一次 R1–R5 和回滚演练），批准发布 / 退回修改；执行发布 / 撤回确认；回滚之后再发布一次 / 退回；“更多操作”里手动回滚。见下面“发布和回滚”。
- **需求讨论**：提交并批准（先 `submit`，通过了再 `approve`）。**测试争议**：三种裁决。**上线评估**：每条成功标准写结论和依据。**提醒、事故**：写理由忽略；事故对应到线上的发布时可以回滚。
- **新需求建议**（3.9）：评审页（需求文档、自动检查、待定问题、来源、和 AI 讨论），批准、否决、合并到另一条；列表上可以勾几条一起批准或否决。逾期的复盘也在这里处理。
- **签名自动准备**：见下面“签名”。
- **测试证据的两项配置**（设置）：逐个用例的测试命令 `commands.test_report`，和没有变异检查命令时要不要放弃那项核对 `test_evidence.mutation`。没配的话，新增函数的需求都会停在开发的检查 V7。放弃核对只由人点：初始化做完、没有变异检查命令时主窗口问一次，“以后再说”就不再问。

2026-12-10 按高密度 macOS 原型重做了样式和布局（设计第 2 节），并加上了：

- **总览**：左栏最上面，全部需求一张表，每个需求的花费来自 `aipm stats`；下面是系统健康（`aipm metrics`、`aipm stats`、`aipm health report`）。
- **流转历史**：`aipm history` 的全部记录，可以筛选。
- **已上线、暂缓和废弃**：一个标签页里的三个列表。

上面各批说的“卡片”现在是页面顶上的操作条加下面的内容（`Task.tsx`），能做的事没有变。

系统通知（9.8）、打包仍然没有做，设置里写明“还没做”。引擎拒绝时（检查没通过、状态不对、签名不了、讨论开着）卡片上显示它的原话，客户端不自己判断能不能做。

## 目录

| 位置 | 内容 |
|---|---|
| `src/` | 界面（React）。`model/` 是数据到界面的对应（纯函数，有测试），`components/` 是界面，`engine/` 是调用引擎的入口 |
| `src/mock/fixtures/` | 浏览器预览用的样例数据：真实引擎在示例项目上的输出（见下面“样例数据”） |
| `src-tauri/core/` | 命令层的核心，不依赖 Tauri：调用引擎和只读、写两张白名单、签名密钥从哪里来（`engine.rs`）、讨论的进程（`discuss.rs`）、找 claude 和推荐的命令（`claude.rs`）、Claude 登录令牌存进钥匙串（`keychain.rs`）、读项目文件和人选的需求文档（`files.rs`）、最近打开的项目（`recent.rs`）、监听哪些目录和去抖（`watch.rs`）、客户端自己的设置（`settings.rs`）、读签名密钥旁边的公钥（`keys.rs`）、定时任务和启动脚本（`schedule.rs`）、自动准备签名（`identity.rs`）、打开项目时自动做的那一串（`connect.rs`） |
| `src-tauri/src/` | Tauri 那一层，只做转接：命令（`lib.rs`）、文件监听（`watch.rs`，用 notify） |
| `scripts/make_fixtures.py` | 生成样例数据 |
| `scripts/e2e_seed.py` | 给端到端检查准备一个全新的项目和草稿的内容 |
| `scripts/fake_discuss.py` | 示例项目用的假讨论 agent（照 Claude Code 的 stream-json 一行一行地输出，草稿上第一轮把需求文档写好） |

## 开发

先装依赖（仓库里的 `pnpm-lock.yaml` 是 lockfile v9）：

```sh
cd client
pnpm install
```

**浏览器预览（mock 模式）**：不在 Tauri 里运行时自动用样例数据，不运行引擎。按钮、确认框都能点开，但写操作不会执行：卡片上写明“浏览器预览（mock 模式）里不能执行写操作”和本来要运行的命令，不假装成功。批准前的自动检查用样例数据里存下的 `check` 输出。讨论回放示例项目上存下的一次讨论（`discuss-D-0001.json`、`discuss-CHG-0002.json`，假 agent 的回答），窗格上方和开头都写明是回放的样例、文档不会改；别的对象的讨论被拒绝。新建草稿、丢弃、交给引擎、改隔离、写 claude 的启动脚本、删 Claude 登录令牌都不执行；推荐的 claude 命令是模拟的。点“打开其他项目…”会选到 `/demo/new-project`：先是令牌页（粘贴的内容不保存，随便填 20 个以上的字母），再进主窗口，正在初始化。

```sh
pnpm dev          # 打开 http://localhost:1420
```

项目初始化的别的状态用网址参数看，例如 `http://localhost:1420/?onboard=done`，再打开任何一个示例项目：`queued`（排着队）、`running`、`done`、`blocked`、`claude`（找不到 claude）、`token`（没有令牌）、`schedule`（定时任务装不了）、`folder`（选的是子目录，只对“打开其他项目…”）。不带参数时示例项目 textkit 照旧。

打开项目页的卡片用 `?recent=0` 到 `?recent=12` 看不同的个数；除了 textkit 都是编的（待办数、读取中、找不到、打不开、很长的名字），点了打不开。

**桌面应用**：要 Rust 工具链。

```sh
pnpm tauri dev
```

### 引擎命令

客户端在项目目录里运行 `<引擎命令> <子命令> --json`。引擎命令按这个顺序找：

1. 环境变量 `AIPM_WORKBENCH_ENGINE`，例如 `AIPM_WORKBENCH_ENGINE="PYTHONPATH=/path/to/AIPM/src /path/to/AIPM/.venv/bin/python -m aipm" pnpm tauri dev`。开头的 `名字=值` 是环境变量，其余按空白分开（不支持引号，路径里不能有空格）。
2. 没设时用这个仓库自己的引擎：`PYTHONPATH=<仓库>/src <仓库>/.venv/bin/python -m aipm`（仓库的位置在编译时确定）。

把引擎打包进客户端是后面的事（设计 1.1）。从父进程继承的 `AIPM_` 开头的环境变量不会传给引擎（那些是给角色会话用的），只有 `AIPM_SIGNING_KEY` 例外。定时任务运行的也是这一条引擎命令（见“定时任务”）。

### 打开项目时自动做的

项目选择页是最近项目的卡片，最后一张是“打开其他项目…”：选了目录就打开它，从最近的项目打开也走同一条路。人最多给一样东西，Claude 登录令牌；别的由 Tauri 命令 `connect_project`（`src-tauri/core/src/connect.rs`）做，返回能不能进主窗口、停在哪里、为什么：

1. `init --check`。接入不了（不是仓库、没有提交、在别的项目里面）就显示原因和“改好了，重新识别”；选的是子目录时有“改用 <仓库根目录>”。
2. 没有令牌（钥匙串里没有，引擎命令里也没写，而且系统支持钥匙串；只在工作台自己的环境里有的不算，定时任务拿不到）：什么都不动，先到令牌页。页上是能直接运行的完整命令，可以复制，也可以“在终端里运行”（命令层写好固定内容的 `claude-setup-token.command`，用 `/usr/bin/open` 打开，不接受界面传来的命令）。这时连 claude 也找不到的话，说明先装什么，可以重新找，也可以先进主窗口去设置里填启动命令。
3. `init`（只补没有的）→ 签名身份（见“签名”，没准备成不挡）→ `agents.command` 空着就写找到的 claude → 把 `CLAUDE_CODE_OAUTH_TOKEN` 加进 `agents.env` → 隔离两项按推荐设 → `onboard start` → 装定时任务。先记下要初始化再装，装上马上调度的那一次就开始做。找不到 claude 时别的照做，只是不 `onboard start`；在设置里填了命令就自动接着做。
4. 进主窗口，顶上一条提示（`src/model/onboard.ts`）：做到哪一步、做完的结果（项目是什么、测试指令能不能用、`todo` 里要人处理的事，别的折叠；关掉后不再出现）、没做成的原因和下一步。做到哪一步来自 `aipm onboard show`，随文件监听刷新，进行中再每 5 秒看一次。定时任务没在运行、三分钟没有调度时写明原因，不会一直“正在初始化”。

什么时候动手只看引擎：还没接入的，或者没初始化过而且配置有空着的（`onboard show` 的 `state` 是 `none`、`needed` 是 true），从头做；`queued` 的只看定时任务；别的（以前配好的、做完的、停下来的）什么都不改。只填空着的项。隔离的两项和定时任务每个项目只自动做一次，记在 `connect.json` 里，之后人改了、移除了，不改回去；装着的定时任务不重装（安装会先 `bootout`，杀掉正在运行的调度）。几处同时触发时用 `connect.lock` 排队。

### 签名

批准、退回、回答、裁决、暂缓、恢复、退回阶段、废弃都要人签名（引擎用 SSH 密钥，从 `AIPM_SIGNING_KEY` 找）。用哪把密钥，按这个顺序：

1. 启动工作台的环境里的 `AIPM_SIGNING_KEY`，例如 `AIPM_SIGNING_KEY=~/.ssh/id_ed25519 pnpm tauri dev`；
2. `AIPM_WORKBENCH_ENGINE` 开头写的 `AIPM_SIGNING_KEY=…`；
3. 设置里选的（存在客户端自己的设置里，见“客户端自己存什么”）。

前两样在时，设置里选的不生效，界面上写明。从 Finder 打开的应用读不到 shell 里的环境变量，所以一般用第 3 样。

**没选过密钥时自动准备**（`src-tauri/core/src/identity.rs`，Tauri 命令 `prepare_signing`）。自动接入时 `aipm init` 之后、打开已经接入的项目而签名用不了时运行：

1. 上面三样都没有时，用工作台自己的密钥 `~/.ssh/aipm_workbench_ed25519`，所有项目共用。没有就生成：`/usr/bin/ssh-keygen -t ed25519 -N "" -C "AIPM Workbench" -f <路径>`；一对都在就接着用；只有一半就停下说明，不覆盖已有的文件。放在 `~/.ssh` 是因为引擎的隔离默认挡住这个目录（`isolation.DEFAULT_SECRETS`），定时任务没有 `AIPM_SIGNING_KEY`，放在别处挡不住。`settings.json` 里只存路径。
2. 项目**没有审批人**时用 `aipm config approver add … --can all` 登记。名字取 `git config user.name`，改成引擎认的写法，用不了就是 `owner`；在设置的审批人名单里可以改（`aipm config approver rename`，签过名的名字引擎不让改）。
3. 项目**已经有审批人**、这把密钥不在里面：不生成、不登记，页面顶上提示，由人点“把我加为审批人”或者选别的密钥。示例项目就是这样，它自己的密钥在 `<示例项目目录>-bin/approver-key`。

准备好了不提示，密钥和名字在设置里看、在设置里改；要人决定的和没做成的才在页面顶上写明，没做成的有“重试”。几处同时触发时用应用配置目录下的 `signing.lock` 排队，重复运行不会多登记。签名好了提示自己消失，不用重启。

自动的只有准备：有记录的签名只在人点了操作时产生。`doctor signing` 会用密钥试签一段不记录的内容，所以只在打开项目、签名用不了、设置改了、操作失败之后运行。定时任务、plist、启动脚本和 AI 会话都拿不到密钥和它的路径。生成的密钥没有密码，以你的身份运行的别的程序读得到它，设置里写明了。

在界面上选密钥：选私钥文件（`选择文件…` 从 `~/.ssh` 开始，也可以直接写路径）。客户端**不读私钥**，只确认文件在，读它旁边的 `<路径>.pub`（也可以直接选 `.pub`，这时私钥是去掉 `.pub` 的那个），显示公钥的类型和最后几位，在审批人名单里找这把公钥：登记过的显示是谁，点“用这把密钥签名”；没登记的填名字，“登记并用它签名”运行 `aipm config approver add --name <名字> --public-key <公钥那一行> --can all`，做成之后再存路径。存的只有私钥的路径，写命令运行时作为 `AIPM_SIGNING_KEY=<路径>` 交给引擎；只读命令和定时任务都不带。

签名能不能用由 `aipm doctor signing` 判断（只读：用这把密钥签一段不记录的内容，再按 `aipm.yaml` 的审批人名单核对是谁，什么都不写）。签名不了时引擎报错，卡片上显示它的原话。

### 白名单

`src-tauri/core/src/engine.rs` 里有两张，别的子命令、别的选项、格式不对的编号一律拒绝，引擎不会被启动。参数直接交给进程，不经过 shell，最后都加 `--json`。

**只读**（`READ_ONLY`，Tauri 命令 `engine_run`，选项顺序不限）：`inbox`、`status [--all | --change <编号>]`、`history --change <编号>`、`metrics`、`stats`、`health report`（这三条不带选项；`health check` 会判定事故、自动回滚，不在里面）、`draft list`、`open-question list --change <编号>`、`review show --change <编号> --kind spec|plan`、`init --check`、`config get`、`doctor signing`、`onboard show`。`init --check`、`config get`、`doctor signing` 是第三批加的，都核对过只读：`init --check` 只运行 `git` 的查询命令，不建文件；`config get` 只读 `aipm.yaml` 和主干上的那份（`git show`）；`doctor signing` 用 `ssh-keygen -Y sign` 签一段内存里的内容再核对，不写审计、不提交状态。`init --check` 和 `doctor signing` 的否定回答（不能接入、签名用不了）退出码是 1，输出照样是 JSON，所以对这两条退出码 1 也算答案；别的只读命令退出码 1 仍算出错。第五批加了 `candidate show CAND-n`、`open-question list --candidate CAND-n`、`deploy show --change CHG-n`、`outcome show --change CHG-n`，都核对过只读。`open-question list` 也接受 `--draft D-n`。

**写**（`WRITE`，Tauri 命令 `engine_act`）：每条命令只有下面这几种写法，顺序固定。`CHG-n` 这样的编号按种类核对格式；自由文字（理由、回答）只能出现在 `--reason`、`--text` 后面，去掉首尾空白后不能是空的，最多 4000 字，不能有换行和制表以外的控制字符，交给引擎时写成一个参数 `--reason=<文字>`，以 `-` 开头也不会被当成选项。

| 按钮 | 参数 |
|---|---|
| 批准前的自动检查 | `check --change CHG-n` |
| 批准 | `approve --change CHG-n` |
| 撤回签名（等重新审查时） | `approve --withdraw --change CHG-n --reason <文字>` |
| 退回修改 | `reject --change CHG-n --reason <文字>` |
| 回答待定问题 | `open-question resolve <文档>.md:<8 位十六进制> --change CHG-n --text <文字>`，或 `… --option <1–99>` |
| 回答上报的问题 | `answer Q-n --change CHG-n --text <文字> [--allow-write <文件>]…`（后者同时放开方案分给角色的文件） |
| 回答项目级的问题 | `answer SIG-n --text <文字>` |
| 裁决修改请求 | `cr resolve CR-n --change CHG-n --accept\|--reject --reason <文字>` |
| 暂缓 / 恢复 / 废弃 | `suspend\|resume\|cancel --change CHG-n --reason <文字>` |
| 退回到更早的阶段 | `regress --change CHG-n --to plan\|design\|architect --reason <文字>` |
| 自动接入 | `init` |
| 开始项目初始化、重试 / 重新了解项目 | `onboard start` / `onboard start --again` |
| 改主干分支 | `config set base_branch <分支名>` |
| 改启动 AI 的命令 / 测试命令 | `config set agents.command\|commands.test <一行文字>` |
| 登记审批人 | `config approver add --name <名字> --public-key <公钥> --can <权限>` |
| 改审批人 | `config approver update --name <名字>` 再加 `--public-key <公钥>`、`--can <权限>` 之一或两样（按这个顺序） |
| 删审批人 | `config approver remove --name <名字>` |
| 隔离自检 | `doctor isolation`（真的在隔离里试一遍，会写 `.aipm/` 下的缓存，所以放在写的这张里） |
| 新建草稿 | `draft new --title <一行标题> --lane minor\|feature\|critical`，或再加 `--reason <文字>` |
| 丢弃草稿 | `draft discard D-n` |
| 创建并批准（交给引擎） | `new --draft D-n`，或 `new --draft D-n --lane minor\|feature\|critical --reason <文字>` |
| 加进 agents.env / 从 agents.env 去掉 | `config env add\|remove CLAUDE_CODE_OAUTH_TOKEN`（只放行这一个名字） |
| 提交需求 | `submit --change CHG-n` |
| 执行发布 | `deploy run --change CHG-n` |
| 手动回滚 | `rollback run --change CHG-n --reason <文字>` |
| 裁决测试争议 | `cr arbitrate CR-n --change CHG-n --verdict code_wrong\|test_wrong [--cite <文字>]… --reasoning <文字>`，或 `… --verdict spec_ambiguous --retarget tech-plan\|contract\|spec [--cite <文字>]… --reasoning <文字>` |
| 记录评估的结论 | `outcome set SC-n met\|not_met --change CHG-n --note <文字>` |
| 忽略提醒、误报的事故 | `signal dismiss SIG-n --reason <文字>` |
| 批准新需求建议 | `candidate approve CAND-n…`，或一条加 `--lane minor\|feature\|critical --reason <文字>` |
| 否决 / 合并新需求建议 | `candidate reject CAND-n --reason <文字>`、`candidate merge <留下的 CAND-n> <并进去的 CAND-n>` |
| 回答新需求建议的待定问题 | `open-question resolve <编号> --candidate CAND-n --text <文字>`，或 `… --option <1–99>` |
| 回答草稿的待定问题 | `open-question resolve <编号> --draft D-n --text <文字>`，或 `… --option <1–99>`（不签名） |
| 改审批人的名字 | `config approver rename --name <名字> --to <名字>` |
| 测试证据 | `config set commands.test_report <一行文字>`、`config set test_evidence.mutation required\|off` |
| 隔离的两个开关 | `config set isolation.mode required\|warn`、`config set isolation.session.replace_claude_sandbox true\|false` |

第四批的只读加了两条，编号是子命令后面的一个位置参数（前缀固定）：`draft show D-n`、`draft check D-n [--lane minor|feature|critical]`（不能交时退出码 1，输出照样是 JSON，算答案）。草稿的标题一行、不空、最多 200 字、没有控制字符，交给引擎时写成一个参数 `--title=<标题>`。`new --draft` 做了一半时退出码是 2，但标准输出是带 `"partial": true` 的 JSON（停在哪一步、接下来的命令），这时按结果否定交回输出；别的退出码 2 照旧算出错。

**讨论**（`discuss.rs`，Tauri 命令 `discuss_start`、`discuss_send`、`discuss_interrupt`、`discuss_end`、`discuss_list`、`discuss_history`，事件 `discuss-event`）不在上面两张表里，单独核对：参数只有 `discuss CHG-n|D-n --json` 和 `discuss CHG-n|D-n --new --json` 两种（需求候选的讨论是评审页的事，这一批不放）；写进标准输入的只有命令层拼的三种行：`{"type":"message","text":…,"id":…}`（人说的话整段是 JSON 里的一个字符串，最多 20 万字，换行和制表以外没有控制字符；`id` 是界面给的编号）、`{"type":"interrupt"}`、`{"type":"end"}`。同一个项目、同一个对象只开一个，界面重新加载后接上开着的那个。讨论的进程不带人的签名密钥（设置里选的、引擎命令里写的 `AIPM_` 变量都去掉），它启动的 AI 会话更拿不到。

第三批的这几条另有核对：分支名只用安全的字符（字母、数字和 `. _ / -`，以字母或数字开头，不含 `..`、`//`、`/.`，不以 `/`、`.`、`.lock` 结尾）；`agents.command`、`commands.test` 是一行、最多 1000 字、没有控制字符、不以 `-` 开头，交给引擎时是一个参数（引擎自己再按它的规则核对）；审批人的名字照引擎的 `signing.NAME`（字母或数字开头，字母、数字和 `. _ @ -`，最多 64 个字）；公钥是一行 `<类型> <base64> [注释]`，类型只能是 ssh-ed25519、ssh-rsa、ecdsa-sha2-nistp256/384/521、sk-ssh-ed25519@openssh.com、sk-ecdsa-sha2-nistp256@openssh.com；权限是 `all`，或者引擎的动作名（`approve`、`deploy`……），或者 `approve:<阶段>` 这样的，逗号隔开、不重复。名字、公钥、权限交给引擎时写成 `--name=…`、`--public-key=…`、`--can=…` 一个参数。分支存不存在、公钥对不对、是不是最后一个能批准的人，由引擎判断。

`check` 不算只读（develop 阶段会跑测试），所以放在写的这张里；工作台只在需求、功能方案、技术方案等批准时运行它，这时它不提交状态。

退出码 0、1（做完了但结果否定，例如批准时检查没通过，输出里有原因）、4、5（同 0、1，但状态还没推到远端）算命令跑完，交回输出；2 和别的算出错，交回标准错误。

### 定时任务

调度器靠定时任务每分钟运行一次（设计 1.1、第 7 节）。只支持 macOS（用户自己的 LaunchAgent，不要管理员权限）；别的系统上设置里写“现在只支持 macOS”，建议先自己用 cron 每分钟运行一次 `aipm dispatch`。逻辑在 `src-tauri/core/src/schedule.rs`，生成的内容和“装没装”的判断是纯函数，有测试。

- **标签**：`dev.aipm.workbench.dispatch.<项目目录名>-<8 位十六进制>`（目录名转成小写，只留字母、数字和 `-`，最多 32 个字，没有剩下的就写 `project`；后面是规范路径的 FNV-1a 散列，不同目录下同名的项目不冲突）。
- **文件**：`~/Library/LaunchAgents/<标签>.plist`。
- **运行什么**：`<启动脚本 aipm> dispatch`，工作目录是项目目录。脚本运行的引擎命令和工作台用的同一条（`AIPM_WORKBENCH_ENGINE` 或仓库自己的），开头的 `名字=值` 也放进 plist 的 `EnvironmentVariables`（`CLAUDE_CODE_OAUTH_TOKEN` 除外，它不写进文件）；另外设 `PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`（launchd 给的 PATH 很短，找不到 git）和 `LANG=en_US.UTF-8`。`AIPM_` 开头的变量不写进去，所以**调度器不带人的签名密钥**。
- **启动脚本 `aipm`**：`~/Library/Application Support/AIPM Workbench/bin/aipm`，运行和客户端同一条引擎命令（不带 `AIPM_` 开头的环境变量），安装时写好，定时任务运行的就是它，目录也放在定时任务 PATH 的最前面。运行引擎之前，环境里没有 `CLAUDE_CODE_OAUTH_TOKEN`、又不在 AI 会话里（没有 `AIPM_ROLE`）时，从钥匙串读 Claude 登录令牌（见下面“Claude 登录令牌”）；没存、读不了就照常运行。AI 会话在 Bash 里直接运行 `aipm submit` 等命令，hook 也按 PATH 找 `aipm`；引擎没装在 PATH 上时没有它会话就失败（“No such file or directory: 'aipm'”）。脚本和现在要写的不一样（或者没有）时状态是“和现在的引擎命令不一样：重新安装一次”。移除定时任务时脚本留着（别的项目也用）。
- **多久一次**：`StartInterval` 60 秒，`RunAtLoad`。上一次还没跑完时 launchd 不会再起一个，引擎自己也有锁。
- **日志**：标准输出和标准错误都写到 `~/Library/Logs/AIPM/<标签>.log`。
- **安装**：第一次由自动接入装（令牌页上有一句说明，见“打开项目时自动做的”）。在设置里装时先显示要装的东西（命令、间隔、文件、日志、plist 全文），人点了“安装”才装：写 plist，`launchctl bootout gui/<uid>/<标签>`（没装过时失败不管）、`launchctl enable gui/<uid>/<标签>`、`launchctl bootstrap gui/<uid> <plist>`。
- **移除**：`launchctl bootout`，删掉 plist；日志留着。
- **装没装**：plist 在不在、内容和现在会生成的一样不一样（不一样是“要重新安装”，例如换了引擎命令）、`launchctl print-disabled gui/<uid>` 里是不是被停用、`launchctl print gui/<uid>/<标签>` 能不能找到（找到时显示状态和上次的退出码）。

项目在“文稿”“桌面”“下载”或 iCloud 云盘里时，确认框上提示：macOS 可能不让后台的定时任务读那里的文件（日志里会是 Operation not permitted），装好后看一眼日志；读不了的话把项目放到别处，或者在“系统设置 › 隐私与安全性 › 完全磁盘访问”里允许引擎用的程序。

### Claude Code 的命令

自动接入时 `agents.command` 空着就写下面这条；设置的“启动 AI 的命令”下面也给出它（`src-tauri/core/src/claude.rs`，有测试）：

1. 先找装好的 `claude`：客户端的 PATH 上，再看 `~/.local/bin`、`~/.claude/local`、`/opt/homebrew/bin`、`/usr/local/bin`（从 Finder 打开的应用 PATH 很短）。找到了命令里写它的完整路径，这些位置升级时不变。
2. 都没有时用 Claude 桌面应用自带的那一份：`~/Library/Application Support/Claude/claude-code/<版本>/<哈希>/claude.app/Contents/MacOS/claude`。这个路径带版本号，应用一更新旧目录就可能没了，写进 `aipm.yaml` 会失效；所以客户端写一个自己的启动脚本 `~/Library/Application Support/AIPM Workbench/bin/aipm-claude`（和定时任务的启动脚本 `aipm` 放在一起），每次运行时现找版本号最大、可执行的那一份，命令里写这个脚本。脚本不叫 `claude`：那个目录在引擎进程 PATH 的最前面，叫 claude 会挡住人自己装的 claude。写进 `aipm.yaml` 之前先写脚本，再运行 `config set agents.command`。

命令照 `templates/config/aipm.yaml` 的写法、和 `scripts/run_real_change.py` 跑通过的那条一样，写成一行：

```
CLAUDE_CODE_PROMPT_CACHE_TTL=5m <claude> -p "$(cat "$AIPM_PROMPT_FILE")" --model "$AIPM_MODEL" --effort "$AIPM_EFFORT" --settings "$AIPM_CLAUDE_SETTINGS" --setting-sources user --tools Bash,Read,Edit,Write,Glob,Grep --permission-mode acceptEdits --allowedTools Bash Read Edit Write Glob Grep --output-format stream-json --verbose --exclude-dynamic-system-prompt-sections --disable-slash-commands --strict-mcp-config --max-budget-usd 2 $AIPM_SESSION_ARGS
```

讨论用的也是它（引擎要求命令带 `AIPM_CLAUDE_SETTINGS`，`agents.discussion.command` 没写时用 `agents.command`）。

### Claude 登录令牌

macOS 上会话在隔离里刷新不了钥匙串里的 Claude 登录（[isolation.md](../docs/design/isolation.md) “会话在隔离里起不来时”），要给引擎一个不用刷新的长期令牌。打开项目时在令牌页粘贴一次，后两件自动做；也可以在设置的“启动 AI 的命令”下面做：

1. 运行页面上给出的 `<claude 的完整路径> setup-token`（可以点“在终端里运行”），把令牌粘贴进来，点“存进钥匙串”；
2. 点“加进 agents.env”：`aipm config env add CLAUDE_CODE_OAUTH_TOKEN`，`aipm.yaml` 里只有名字，没列的话引擎不把令牌交给会话；
3. 定时任务的状态是“要重新安装”时（这个功能之前装的都是），重新安装一次。

**存在哪里**：登录钥匙串的一个通用密码，服务 `AIPM Workbench`、账号 `claude-oauth-token`，这台电脑上的项目共用。`aipm.yaml`、plist、启动脚本、`settings.json` 里都没有它。逻辑在 `src-tauri/core/src/keychain.rs`，用系统的 `/usr/bin/security`：

| 做什么 | 怎么运行 |
|---|---|
| 存 | `security -i`，标准输入一行 `add-generic-password -U -s "AIPM Workbench" -a "claude-oauth-token" -w "<令牌>"`。令牌不在命令行参数里，`ps` 看不到。存完读一次核对 |
| 有没有 | `security find-generic-password -s "AIPM Workbench" -a claude-oauth-token`（不带 `-w`，不取出令牌） |
| 读 | 同上，加 `-w` |
| 删 | `security delete-generic-password -s "AIPM Workbench" -a claude-oauth-token` |

存之前核对：一行，20 到 400 个字，只有字母、数字和 `. _ -`，不以 `-` 开头。命令层没有把令牌交给界面的命令，报错里也不写它。

**谁读它**：启动脚本 `aipm`（定时任务），和开讨论时的命令层（工作台的环境、引擎命令里都没有 `CLAUDE_CODE_OAUTH_TOKEN` 时才读，只放进那一个 `aipm discuss` 进程的环境变量）。别的引擎命令不带。

**要知道的**：条目是 `security` 建的，以你的身份运行的程序用 `security` 都读得到它，不会弹框。检查命令在隔离里读不到钥匙串；AI 会话在隔离里读得到（和 Claude Code 自己的登录凭据一样，见 isolation.md）。发布类命令（发布、回滚、健康探测）用调度器完整的环境变量运行，引擎在那里去掉这个令牌（`repo.command_env`）。

**客户端启动的引擎进程的 PATH**：每个引擎进程（只读、写、讨论）的 PATH 最前面都是启动脚本所在的目录；开讨论之前，启动脚本 `aipm` 没有或者和现在的引擎命令不一样就先写好（和装定时任务时写的是同一个文件，`schedule::ensure_shim`）。这样讨论里的 AI 会话在 Bash 里、hook 里都找得到 `aipm`。

### 时限

只读命令 60 秒，写命令 5 分钟，超过就停掉进程，卡片上写明超时。会重新运行闸门的写命令（`check`、`approve`、`submit`、`resume`、`new`、`candidate approve`）是 90 分钟：发布前的检查要跑全部测试和回滚演练，引擎给它们各 30 分钟。`deploy run`、`rollback run` 没有时限，见“发布和回滚”。讨论的一轮和空闲由引擎自己限时（`agents.discussion.turn_minutes` 默认 15、`idle_minutes` 默认 60），到了就打断或关闭；客户端另有一道保险：开讨论之后 2 分钟还没有任何输出，或者打开之后比引擎的两个时限都长出 5 分钟还没有输出，就当它卡住了，先发 `end` 请引擎收尾，20 秒内没退出才结束进程。“结束讨论”、换项目、关窗口也是先发 `end`（引擎打断进行中的一轮、记账、清标记），客户端退出时标准输入关上，引擎读到 EOF 一样结束。写命令本身不等 AI（批准后的重新审查由调度器另外启动审查者，`approve` 记下签名就返回，示例项目上一秒左右），但批准、恢复、自动检查会重新运行闸门（项目配置的检查命令可能要跑一阵），签名可能要等 ssh-agent 确认，所以留得长一些。命令在 Rust 的后台线程里运行，界面不会卡住：运行中的按钮写“正在……”，同一个需求的别的按钮先不可点，别的需求照常能看能点；切到别的标签页再回来，还看得到正在运行和上一次的结果。

### 发布和回滚

`deploy run` 和 `rollback run` 会动线上：

- 只从各自的确认框里发出，写明提交、要运行的命令、失败会怎样。点确认时再读一次审核单，提交或命令变了就重新问。没有自动运行，没有自动重试。
- 客户端不停掉它们：没有时限，引擎自成一个进程组，输出写进文件，切标签页、重新加载界面、关掉应用都不影响它。时限由引擎管：发布、发布后检查、回滚每一步最多 1 小时（`release.STEP_TIMEOUT`）。
- 引擎运行期间在 `.aipm/` 里留一个标记，`status --json` 的 `release_run` 说正在发布、正在回滚，还是中断了（进程没了、也没有记下结果）。重新打开应用时按它显示。运行期间引擎拒绝再次发布、回滚，以及撤回、暂缓、退回阶段、废弃。
- 电脑关机、断电会让它停在一半。重新打开后卡片写明“中断了”，线上是什么状态要人去确认，再决定重新执行还是回滚。

## 测试

```sh
pnpm test                      # vitest：数据对应（左栏分组、阶段进度条和能不能点、卡片、按钮对应的命令和确认框、调度器状态、标签页、流转记录、接入和设置的参数和说法）
pnpm build                     # 类型检查 + 打包
cd src-tauri/core && cargo test   # 命令层：两张白名单、参数、自由文字只占一个参数、运行引擎（用 /bin/sh 扮演）、签名密钥从哪里来、读文件、最近的项目、监听哪些目录、去抖、设置文件、读公钥不读私钥、定时任务的 plist 和装没装（用一个假的 launchctl）、自动接入（真的引擎、临时的 HOME、假的 launchctl）、Claude 登录令牌（用一个假的 security，不碰真的钥匙串）
cd ../.. && .venv/bin/python -m pytest tests/test_connect.py tests/test_config_cmd.py -q   # 引擎：init --check、doctor signing、config 的隔离开关
```

`cargo test` 里有一条用仓库里真实的引擎（在不是项目的目录里运行，核对错误的样子）。再加一条要指定项目才跑的：

```sh
WORKBENCH_TEST_PROJECT=<示例项目目录> cargo test -- --ignored real_engine   # 在真实项目上跑只读白名单里的命令

# 照工作台的写法运行写命令：文件里每行一个 JSON 数组（和 src/model/actions.ts 拼出来的一样），会改动项目
WORKBENCH_TEST_PROJECT=<示例项目目录> WORKBENCH_ACT_SCRIPT=<文件> AIPM_SIGNING_KEY=<密钥> \
  cargo test -- --ignored --nocapture act_script
```

讨论照工作台的写法在真实项目上开一次（参数、标准输入的每一行都和界面一样），打印每个事件：

```sh
WORKBENCH_TEST_PROJECT=<示例项目目录> WORKBENCH_DISCUSS_TARGET=D-0001 WORKBENCH_DISCUSS_SAY="想导出 CSV" \
  [WORKBENCH_DISCUSS_FRESH=1] [WORKBENCH_DISCUSS_INTERRUPT=1] cargo test -- --ignored --nocapture discuss_on_a_project
```

一个人从接入走到发布成功（临时的 HOME、真的 `ssh-keygen`、假 agent、本地的发布脚本，大约一分钟；`E2E_KEEP=<新目录>` 留下项目）：

```sh
cargo test -- --ignored --nocapture one_person_from_connect
```

它照界面的写法接入、自动准备签名、写草稿、创建并批准，用定时任务那样的环境运行 `dispatch`，再处理出现的每一件待办，直到 `deploy run` 成功。全程 `aipm.yaml` 没有提交到主干。项目由 `client/scripts/e2e_seed.py` 准备。

示例项目的讨论用假 agent（`make_fixtures.py` 写进 `agents.discussion.command`），不花钱。

示例项目的签名密钥在 `<示例项目目录>-bin/approver-key`。也可以用 `WORKBENCH_SIGNING_KEY=<密钥>` 代替 `AIPM_SIGNING_KEY`，这时走的是“设置里选的密钥”那条路。`act_script` 里只读白名单里的命令（`init --check`、`config get`、`doctor signing`）照只读的方式运行，所以接入的整个流程可以写在一个文件里：在一个临时的 Git 仓库上依次 `["init","--check"]`、`["init"]`、`["config","approver","add",…]`、`["doctor","signing"]`、`["config","set",…]`……

定时任务的真正安装（`launchctl`、写 `~/Library`）测试里不做，在桌面应用里手动核对：装上之后 `launchctl print gui/$(id -u)/<标签>` 能看到，一分钟后日志里有 dispatch 的输出，移除之后都没了。

## 样例数据

`src/mock/fixtures/` 不是手写的。重新生成（在仓库根目录，大约一分钟）：

```sh
.venv/bin/python client/scripts/make_fixtures.py --dir "$TMPDIR/aipm-workbench-demo"
```

它借用 `scripts/run_scenario.py` 的场景（示例库 textkit、假 agent、脚本扮演人）建一个示例项目，停在几个有事等人的位置：一个走完上线的需求、功能方案等批准、designer 上报的问题、AI 在写功能方案、需求等批准、暂缓、废弃、一条新需求建议、一份草稿。讨论用假的讨论 agent（`scripts/fake_discuss.py`）：草稿 D-0001 上聊一轮（它把简版需求文档写好，草稿可以交给引擎），CHG-0002 上聊一轮（只回话）；存下草稿的 `draft show`、三个通道的 `draft check`，和两次讨论的第一轮（`discuss-<对象>.json`）。然后运行客户端用到的只读命令（等批准的变更再加 `open-question list` 和 `check`，新需求建议加 `candidate show`，发布过的变更加 `deploy show`），把输出和会读到的文档（`status` 的 `docs` 说在哪里）存进 `src/mock/fixtures/`（项目路径换成 `/demo/textkit`，本机的 Python 和仓库路径也换掉）。项目已经建好、只想重新存输出时加 `--capture-only`。

接入和初始化的样例（`connect-*.json`）另外做：在一个临时的新 Git 仓库（路径换成 `/demo/new-project`）和临时密钥上照自动接入的写法走一遍，初始化用假的 surveyor，测试指令由引擎真的运行，存下 `onboard show` 的四种状态（queued、running、done、blocked）和主窗口、设置要读的输出。隔离的结果是改过的：生成的环境里可能套不了系统沙箱，用 `warn` 跑，`isolation` 换成用得上时的样子。只重做这几个、别的样例不动：

```sh
.venv/bin/python client/scripts/make_fixtures.py --connect-only
```

只重新生成系统健康和费用的那三份（示例项目已经建好，别的样例不动）：

```bash
.venv/bin/python client/scripts/make_fixtures.py --health-only --dir "$TMPDIR/aipm-workbench-demo"
```

## 客户端自己存什么

- 最近打开的项目：应用配置目录下的 `recent-projects.json`；
- 设置：应用配置目录下的 `settings.json`，现在只有 `signing_key`（签名私钥的路径，不是内容）；
- 自动接入只做一次的事做过没有：应用配置目录下的 `connect.json`，每个项目两项（隔离设过、定时任务装过）；排队用的 `connect.lock`、`signing.lock` 也在那里；
- Claude 登录令牌：在登录钥匙串里，不在文件里（见“Claude 登录令牌”）；
- 启动脚本：`~/Library/Application Support/AIPM Workbench/bin/` 下的 `aipm`（定时任务和讨论用）、`aipm-claude`（用 Claude 桌面应用自带的 claude 时）、`claude-setup-token.command`（“在终端里运行”）；
- 讨论里 AI 改过哪些地方的标记：讨论开始时文档的样子只在内存里，重新加载界面就没了。草稿、讨论的记录都在引擎那里（`.aipm/drafts/`、`.aipm/agents/discussions/`）；
- 窗口状态：窗口大小位置由 tauri-plugin-window-state 存；右栏收起没有、初始化的结果关掉了哪一次、变异检查“以后再说”存在 webview 的 localStorage；
- 每个项目的定时任务：`~/Library/LaunchAgents/<标签>.plist`，日志在 `~/Library/Logs/AIPM/`（见“定时任务”）。

别的都从 `aipm ... --json` 和项目里的文件读，写都通过 `aipm` 命令。

## 引擎输出的缺口

界面要的东西引擎没有直接给的，客户端没有自己推断规则，列在这里等引擎补：

第二批补上了两项：`status --json` 的每个变更现在带 `lane_stages`（通道走哪些阶段，读 `lanes.yaml`）和 `docs`（`dir` 是文档所在的目录，相对项目根目录，工作区收掉之后是 null；`files` 是每个阶段的文档文件名，照引擎的 `gates.STAGE_ARTIFACTS`）；`check --json` 带 `approve_after_review`（只差重新审查、批准会请审查者再看一遍时是 `spec`/`plan`，否则 null）。客户端里照抄的规则（`STAGE_DOCS`、两个位置、读 `lanes.yaml`）都删掉了。

第五批给引擎加了：只读的 `aipm deploy show`；`status --json` 的 `release_run` 和发布期间的互斥（`src/aipm/release.py`，测试在 `tests/test_release.py`）；`aipm config approver rename`；`config set/get` 的 `commands.test_report`、`test_evidence.mutation`，和只读的 `commands.mutation`（测试在 `tests/test_config_cmd.py`）。

第四批给 `aipm config set/get` 加了隔离的两个键 `isolation.mode`（required、warn）和 `isolation.session.replace_claude_sandbox`（true、false），只改那一行、保留注释，缺的层级照缩进补上（`src/aipm/configedit.py`，测试在 `tests/test_config_cmd.py`）。别的引擎命令没改。

第三批给引擎加了两条只读命令（`src/aipm/cli.py`，测试在 `tests/test_connect.py`）：`aipm init --check`（能不能接入：Git 在不在、是不是仓库的顶层、有没有提交、现在的分支、没提交的改动、是不是已经接入、在不在别的项目里面、接入会建什么；能接入时退出码 0，否则 1）和 `aipm doctor signing`（现在的签名密钥能不能用、登记的是谁、能做什么；能用时 0，否则 1；角色会话里拒绝）。`aipm init` 本身没改。

1. **调度器在不在运行**（第 7 节）：定时任务装没装由客户端向系统查询（见“定时任务”），查不了（不是 macOS、浏览器预览）时只看 inbox 的 `dispatcher`。“可能卡住了”的 60 分钟是设计里的起步值，引擎的输出里没有。
2. **批准前的闸门结果**：现在批准前运行 `aipm check`（在写命令的白名单里，见上）；检查还没跑完、跑不了时，卡片显示流转记录里这个阶段最近一次 `gates` 记录的结果。
3. **“AI 改过 N 处”**：设计 3.2 写的是改过几处，引擎只给出“审查过的内容变了”（D4/A4 没通过），没有处数，卡片上不写数字。讨论窗格开着时，客户端自己按 markdown 的块和讨论开始时的那一份比，在文档上标出改过的块（只是显示，不是规则）。
7. **AI 建议的通道**：草稿讨论里 AI 不能改 `draft.yaml`，它对通道的建议只在对话里说；交给引擎的确认框里由人选通道（和草稿里写的不同要写理由）。引擎没有“AI 建议的通道”这个字段。
4. **发布凭据**：设计第 2 节的环境检查有“发布凭据是否配置”，但引擎不登记发布要用哪些凭据（发布命令写在每个需求的发布方案里），所以查不了，界面上写明“这里查不了”和原因。
5. **AI 工具登录**：画布的环境检查有“claude 已登录”，引擎没有对应的检查，没做。`doctor isolation` 只核对隔离。
6. **健康检查不在定时任务里**：定时任务只运行 `dispatch`；健康检查（`aipm health`）和系统通知（9.8）是下一批。
