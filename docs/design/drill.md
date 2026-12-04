# 真实仓库演练：在 Pylons/waitress 上跑一次完整的循环

审查报告第 6 批（G4、G5、G6、E6）。到这一批之前，所有验证都在一个几十行的示例库（`scripts/run_scenario.py` 里的 textkit）上做的。
演练在一个生产级的在线服务的代码仓上，把“需求 → 方案 → 代码 → 测试 → 发布 → 线上事故 → 回滚 → 修复 → 重新上线”走一遍，
记下每一步的真实用时，并把走不通的地方修掉。带 `--remote` 时还接上远端和一个假的代码托管平台（A3、A4，见下面和 `02-engine.md` 第 21 节）。

## 组成

| 文件 | 作用 |
|---|---|
| `scripts/run_drill.py` | 演练脚本：复制或克隆仓库、接上 aipm、启动“线上”、扮演人和定时任务、出报告、收尾 |
| `scripts/drill_waitress.py` | 剧本：项目、需求、假 agent 的产出（真实的代码改动和测试）、项目级的发布脚本和健康探测 |
| `scripts/run_scenario.py` | 同一套机制（`Scenario` 类、`fake_agent`），示例库的场景也用它。演练是“换一个项目的剧本”，没有另抄一套 |
| `scripts/scenario_data.py` | 示例库 textkit 的剧本，和 `drill_waitress.py` 提供同样的接口（`dev_files`、`FIX`、`inject_latent`、`live_restored`……） |

引擎里没有任何为演练或 waitress 写的东西（`tests/test_drill.py` 扫描源码核对）：项目的差异都在项目的 `aipm.yaml` 和 `ops/` 下的脚本里。

## 演练做什么

1. **项目**：从 `--source`（默认 `$TMPDIR/practice/waitress`）用 `git clone --no-hardlinks` 复制出一个新目录（不改动原克隆，结束时核对它的 HEAD、引用、工作区状态没变），
   或用 `--repo-url` + `--ref` 自己克隆（克隆失败、取不到提交时如实报错）。主干建在所选的提交上，去掉原来的远端（演练不往任何真实的远端推送；`--remote` 时换成演练目录里的裸仓库）。
2. **接入**：`aipm init`；写项目自己的配置——测试命令（排除这台机器上起不来的 unix 套接字测试，配置里写明原因）、各角色能写的路径
   （`tests/**`、`src/**`，发布脚本 `ops/**` 谁都不能改）、健康探测、审批人（临时生成的密钥，只在演练目录里）；写进项目级的发布脚本
   （`ops/release/`）和 `CLAUDE.md`，以人的身份提交。
3. **线上**：127.0.0.1:`--port` 上的一个 waitress 进程（运行 waitress 自带的 echo 应用）。发布脚本把主干快进到被确认的提交、
   用这个提交的内容启动新进程、停掉旧的；回滚脚本换回上一个版本（主干不动，这是最常见的做法）；健康探测像普通用户那样发 HTTP 请求。
   接入时先把当时的版本跑起来。
4. **需求**：给 waitress 加一个可选的请求 ID（`request_id_header`）：上游带来了就沿用，没有就生成，放进 WSGI 环境和响应头。
   人写 intent，审批 plan、design、deploy；designer、architect、reviewer、dev、test、releaser 由调度器启动。
5. **带着上线的问题**：假 agent 的实现里，解析请求头时只在请求带了这个头时才设置 `request_id`，类上没有默认值。
   test 给测试用的假请求对象加了 `request_id = None`，单元测试测不出来；发布后检查像网关那样带着请求 ID，也测不出来。
   上线后，普通用户的请求（不带这个头）一访问就挂住。真实 agent 模式下实现是 agent 写的，演练在人确认发布之前提交一个同类的问题：只有线上的普通用户（健康探测的 User-Agent）没带请求 ID 的请求会报错，仓库里的测试和发布后检查都不发这样的请求。带着它的提交没能批准发布时，脚本停下并写明问题没有上线。
6. **事故到修复**：脚本只扮演定时任务（`aipm health check`、`aipm dispatch`）。引擎判定事故、回滚、确认恢复、建立修复变更、
   核对复现测试（`V9`，在出问题的提交上）、按 `auto_release` 策略发布、探测确认可用、把原变更收尾。
7. **收尾**：不论成功、失败、被中断（Ctrl-C、SIGTERM、SIGHUP），停掉线上进程、确认端口空出来、核对原克隆没变。
   假 agent 模式下脚本和它启动的一切用演练目录里的 HOME；脚本不往 AIPM 仓库里写任何东西（包括 `__pycache__`）。

## 怎么运行

假 agent（几分钟，不花钱；检验的是引擎在真实仓库上的行为）：

```sh
cd <AIPM 仓库的根目录>
.venv/bin/python scripts/run_drill.py --agents fake --dir "$TMPDIR/aipm-drill-1/waitress"
```

带着远端和代码托管平台（`--remote`）：远端是演练目录里的一个裸仓库（`<目录>-remote.git`，从项目 `clone --bare` 出来），
平台是 `scripts/fake_forge.py`（请求和评审存成 `<目录>-forge/forge.json`）。项目配置 `state.remote`、`remote.name` 都是 `origin`，
`forge` 的三条命令指向假平台，审批人登记了平台账号（`drill-approver-gh`），另有一把只用于桥接的密钥（`can: [bridge]`，私钥在 `AIPM_BRIDGE_KEY`）。
人的批准（plan、design、deploy）都不在本机签名：脚本扮演的人在平台上批准请求，`aipm forge sync`（扮演 CI 的桥接作业）读到评审、核对、用桥接密钥记下。
事故、回滚、修复、按策略发布照旧。报告最后多一节“远端和代码托管平台”：经平台回流的批准有几条、本机签名的有没有（应当没有）、
远端的主干和状态分支是否和本地一致；不满足时以非零退出。

```sh
.venv/bin/python scripts/run_drill.py --agents fake --remote --dir "$TMPDIR/aipm-drill-2/waitress" --port 18781
```

“远端中途不可用时回滚照常完成、之后补推”在 `tests/test_remote.py` 里测（`test_rollback_happens_and_is_recorded_while_the_remote_is_down`），演练里没有注入。

真实 agent（只给需求文字，不给预先写好的产出）。要在普通终端里运行，不在沙箱里；`claude` 不在 PATH 上，写它的完整路径
（Claude 桌面应用自带的可执行文件，路径见你的环境）：

```sh
cd <AIPM 仓库的根目录>
.venv/bin/python scripts/run_drill.py --agents real --claude /完整路径/claude \
    --dir "$TMPDIR/aipm-drill-real/waitress" --port 18760 --budget 2.00 --minutes 20 --max-cost 15
```

其余参数：`--repo-url https://github.com/Pylons/waitress.git --ref <提交>`（自己克隆）、`--base-branch`（主干的名字）、
`--no-reuse`（关掉检查结果的复用，对比用时）、`--full-suite`（在能绑定 unix 套接字的机器上不排除那些测试）、
`--engine <目录>`（用另一份引擎，例如改动之前的，对比行为和用时）、`--expect <json>`（结论和预期不一致时以非零退出）。

真实 agent，在操作系统级的隔离里（`--isolated`，只用于 `--agents real`）。不加时演练不开隔离，按策略发布的隔离条件是放开的；
加上之后才是生产的配置：

```sh
.venv/bin/python scripts/run_drill.py --agents real --isolated --replace-claude-sandbox --claude /完整路径/claude \
    --dir "$TMPDIR/aipm-drill-isolated/waitress" --port 18761 --budget 2.00 --minutes 20 --max-cost 15
```

- 项目的 `aipm.yaml` 保留模板的 `isolation.mode: required` 和 `auto_release.require_isolation: true`：检查命令和会话用不上隔离就不运行，
  修复不经人确认发布要有成立的 `isolated` 条件。
- 运行测试的三种检查命令（`test`、`test_report`、`mutation`）放开网络（`isolation.network`）：检查命令默认没有网络，本机回环也不行，
  而 waitress 的测试要在 127.0.0.1 上绑定端口。隔离不分本机和外面，放开之后这三种命令里 agent 写的测试也能连外面。
- 接入时脚本扮演人运行一次 `aipm doctor isolation`，没通过就停下、不启动会话，输出里是逐项结果。
- `--replace-claude-sandbox`：你的 Claude Code 设置里开着命令沙箱时加上（和 `run_real_change.py` 的同名参数一样，由你决定）；
  不加时自检不过，演练停下并说明原因。
- 报告多一节“隔离”：按引擎的记录数出每个会话、每次真的运行的检查命令是不是在隔离里，修复按策略发布时 `isolated` 条件成立没有。
  有一个会话或一次检查没在隔离里，演练以非零退出。
- 发布、回滚、发布后检查、健康探测是项目级的脚本，由引擎在隔离之外执行（它们要启动和停掉线上的进程）：开不开隔离都一样。
- 终端里设了 `CLAUDE_CODE_OAUTH_TOKEN`（`claude setup-token` 的长期令牌）或 `ANTHROPIC_API_KEY` 时，脚本把它的名字列进 `agents.env`
  传给会话（只列名字，值留在环境里；检查命令拿不到）。macOS 上隔离里的会话刷新不了钥匙串里的登录凭据，访问令牌到期时会话启动不了
  （`isolation.md`“会话在隔离里起不来时”）。没设时会话照旧用钥匙串里的登录。
- 2026-12-03 实际运行过三次，经过见审查报告的处理记录：一次走到修复等待发布；一次因为登录凭据要刷新，一个会话都没有启动起来；
  一次全程走完（事故、回滚、修复按策略自动发布、原变更收尾，没有人介入）。带冲突的返工在隔离里还没有走到过。

真实 agent 模式会遇到待定问题：脚本按剧本里写好的决定（`DECISIONS`）代人填进文档；`--ask` 时停下来让你在终端里回答。

## 报告怎么看

报告在 `<项目目录>/.aipm/scenario-report.md`，机器可读的结果在 `.aipm/scenario-result.json`，每次闸门和检查命令的明细在 `.aipm/drill-timings.json`。

- **故障记分**：这里只有一个故障“上线之后服务不可用”，期望“自己恢复”：引擎发现了、自己恢复了、没有人介入，才是“符合预期”。
- **事故演练**：从判定事故到回滚完成、到确认恢复（目标 5 分钟），从判定事故到修复上线（目标 60 分钟），修复怎么发布的（按策略 / 人确认），
  埋点还原的过程。探测间隔压到了 1 秒，“从第一次探测失败到判定事故”不代表生产环境。
- **用时**：
  - 接入：复制仓库、`aipm init`。
  - 每个阶段：每个变更在每个阶段待了多久（来自流转记录；回滚之后重新进入 deploy 的单独一行）。
  - 闸门：每个闸门运行了几次、其中几次的检查结果是复用的、总用时、最长一次、失败几次（失败多是角色还没写完时调度器的判断，正常）。
  - 检查命令：测试命令、逐个用例的测试报告，在哪里运行（变更的工作区、改动之前的代码、出问题的提交……），真的运行了几次、复用了几次、各花了多少时间。
  - 导出：V7、V9 摆出某个提交的内容花了多少；最后一行是改动之前的做法（`git archive` 整个导出一份）量一次的参照。
- **收尾**：在输出的最后几行：线上进程停了没有、端口空出来没有、原克隆有没有被改动。

## 会话里怎么运行测试

演练的项目不给 dev、test 放行任意的 pytest 调用。会话里运行测试只有一条命令：`<python> ops/quick_test.py <测试文件或用例>`
（`aipm.yaml` 的 `agents.quick_check`，脚本由演练写进 `ops/`，agent 改不了）。它带好 pytest 的选项和排除，不写目标不运行，
起不了的 `tests/test_functional.py` 直接拒绝（不等它卡到超时），整次运行限时 120 秒。全部测试（`commands.test`）由引擎在合并之后运行。
原因：2026-12-03 两次真实运行里 dev 都在会话里把全部测试运行了一遍，连同起不了的功能测试，29 个用例逐个等到超时，
一次会话多花约 10 分钟；`CLAUDE.md` 里写“不要运行”没有用。

## 已知的限制

- 这台机器（沙箱）不能绑定 unix 域套接字：`tests/test_functional.py` 和 `test_server.py` 的 `TestUnixWSGIServer` 被排除。它们是 waitress 自己的功能测试，
  在能运行它们的机器上用 `--full-suite`。
- 假 agent 模式下 agent 的会话几乎不花时间：“从判定事故到修复上线”几乎全是引擎和测试的用时，不代表真实 agent 写复现测试和修复要多久（真实 agent 模式量这个）。
- 线上是本机的一个进程：发布、回滚就是重启进程，不到一秒。真实服务的发布（构建、滚动更新）要更久，演练量不出来。
- waitress 不大（约 5100 行源码、80 个文件，完整的测试 3 秒多）。大仓库上的导出和测试用时只能按这里的比例估计。
