# 操作系统级的隔离：怎么开启、怎么自检

设计和实现见 `02-engine.md` 第 26 节。这一页写给要在自己的机器或 CI 上开启它的人。

## 为什么要它

引擎的守卫（hook）、环境变量白名单、签名，挡的是 agent **通过工具**做的事。agent 写的**代码**一旦被执行，就以你的系统用户运行：

- 引擎运行的检查命令：测试、逐个用例的报告、变异检查、可配置的检查、回滚演练、契约的核对、用量的转换。调度器、`aipm approve`（重跑闸门）、CI 的 bridge 和 deploy 作业里都会运行它们。
- agent 会话里放行的项目命令，例如 `python -m pytest`。

不隔离时这些代码读得到你的私钥（审批、桥接、发布签名）、`.aipm/state`（能伪造事故记录，去触发不经人确认的发布）、别的工作区（写测试的读到实现），写得到主检出的 `aipm.yaml`（把自己的密钥加进审批人名单）。

开启之后，它们在隔离里运行：

| | 检查命令 | 会话 |
|---|---|---|
| 读不到 | 私钥和凭据（`~/.ssh`、`~/.aws`、`~/.config/gh`、`~/.kube`、`~/.netrc`……，`AIPM_SIGNING_KEY`、`AIPM_BRIDGE_KEY` 和 `--key` 指向的私钥文件，`isolation.secrets` 里的）；主检出的 `.aipm/`（状态、会话日志）；别的工作区；系统临时目录里别的运行留下的东西；`isolation.deny_read`；Claude Code 的配置目录和 macOS 的钥匙串 `~/Library/Keychains`（模型的登录凭据在这两处） | 同左，Claude Code 的配置目录和钥匙串除外 |
| 能写 | 自己的工作目录（变更的工作区、导出的临时目录）、这次运行的临时目录 | 自己的工作区、这次运行的临时目录、自己的 git 管理目录和分支引用、Claude Code 的配置目录（里面会被以后的会话加载的东西除外，见下面“会话和 Claude Code 的配置目录”） |
| 网络 | 没有（按种类放开：`isolation.network`） | 有（要连模型的接口） |

会话里的 `aipm` 命令和 hook 经引擎的代理执行（隔离里读不到状态）；会话提交的 git 对象核对哈希之后才并进仓库的对象库。

## 怎么开启

新项目的模板（`aipm init`）已经写好了：

```yaml
isolation:
  mode: required        # 隔离用不上就不运行：检查命令的闸门失败、归人，会话不启动
  mechanism: auto       # macOS：sandbox-exec；Linux：bwrap；写了 checks.wrapper 时用它
  secrets: []           # 另外读不到的私钥和凭据
  deny_read: []         # 项目的其它敏感路径
  write: []             # 检查命令和会话另外都能写的地方，例如工具的缓存 ["~/.npm"]
  network: []           # 放开网络的检查命令的种类，例如 [test]
  session:
    write: []           # 会话另外能写的地方
    wrapper: ""         # mechanism: wrapper 时会话的包装命令
    replace_claude_sandbox: false   # 见下面“和 Claude Code 自己的命令沙箱”
auto_release:
  incident_hotfix: true
  require_isolation: true   # 按策略不经人确认发布，要求检查命令和会话在通过自检的隔离里运行
```

已经初始化过的项目把这一节加进 `aipm.yaml`（`aipm upgrade` 会列出缺的配置项）。没有这一节时行为和以前一样（不隔离），第一次运行 `aipm status` 或 `aipm dispatch` 时提示一次；但事故的修复不再按策略自动发布（`require_isolation` 没写时就要求隔离），要人确认。

- `mode: warn`：隔离用不上时照常运行，但闸门结果、`aipm status`、暂停时的提醒、合并请求的描述、调度器启动会话前都写明“没有隔离”。用于先试一段时间。
- Linux 要装 bubblewrap（`apt-get install bubblewrap`）。有的发行版限制不带特权的用户命名空间，这时 bwrap 起不来，自检会写明；改用容器。
- 容器或别的办法：`mechanism: wrapper`，检查命令的包装写在 `checks.wrapper`，会话的写在 `isolation.session.wrapper`。占位 `{command}`、`{cwd}`、`{scratch}`、`{env_file}`、`{rules}`（引擎生成的规则，JSON：读不到、能写的路径，网络）。挡不挡得住同样由自检验证。
- 测试工具要写自己的缓存（`~/.npm`、`~/.cache/pip`）而失败时，把它们加进 `isolation.write`。不要加主检出、状态和密钥的位置（自检会报出来）。
- 建议给会话一个单独的 Claude Code 配置目录（环境变量 `CLAUDE_CONFIG_DIR`，在 `agents.env` 里列出它）：隔离里的代码能写会话的配置目录。
- 推送凭据不要留在检出目录的 `.git/config` 里（git 要读这个文件，隔离挡不住，自检会报出来）。

### 会话和 Claude Code 的配置目录

会话要往 Claude Code 的配置目录（`CLAUDE_CONFIG_DIR`，没设时 `~/.claude`）里存对话记录和会话状态，所以这个目录在隔离里能写。
但它里面有一些东西会被以后的会话加载、执行或当作指令，包括你平时自己用的会话；隔离里的代码能改它们的话，就能给你的会话加钩子、改设置。
这些顶层条目引擎隔离的会话写不了（读不受影响；条目是符号链接时，链接本身和它指向的地方都挡）：

`settings.json`、`settings.local.json`、`CLAUDE.md`、`rules/`、`hooks/`、`skills/`、`commands/`、`agents/`、`plugins/`、`output-styles/`、
`workflows/`、`routines/`、`scheduled_tasks.json`、`launch.json`、`keybindings.json`、`loop.md`、`cowork_plugins/`、`dev-mods/`、`local/`。

`aipm doctor isolation` 会在隔离里试着写其中存在的每一样（不存在的试新建一个文件、一个目录），期望“挡住了”。
配置目录顶层里既不在这张单子上、也不在引擎认识的数据清单上（`projects/`、`todos/`、`shell-snapshots/`、`session-env/`、`history.jsonl` 这类）的条目，
自检的末尾会列出来请你看一下：Claude Code 升级后多了会被加载的东西时不至于悄悄漏掉。这只是提示，不影响结论。

还挡不住的（见“挡不住的”）：对话记录目录 `projects/` 里的记忆文件、`~/.claude.json` 里用户级的 MCP 服务器配置，会话本身要写这两处；
Linux 的 `bwrap` 只能挡已经存在的条目（不存在的 `hooks/` 之类，会话能新建）。要彻底隔开，给引擎的会话一个单独的 `CLAUDE_CONFIG_DIR`。
真实的会话在没有人值守时会不会去写单子上的某个文件（比如 `plugins/` 下的缓存）没有实测过：被误挡时会话日志里会有报错，报告问题。

### 和 Claude Code 自己的命令沙箱

Claude Code 有自己的命令沙箱（它的设置里的 `sandbox.enabled`）：给会话里的每条 Bash 命令单独套一层。macOS 上沙箱里不能再套一层沙箱，
所以它和引擎的隔离（把整个会话放进 `sandbox-exec`）不能同时用：两个都开着时，会话能读写文件，但每条 Bash 命令都以
`sandbox-exec: sandbox_apply: Operation not permitted` 失败，检查、提交、送审一样都做不了。

引擎每次启动会话之前看会话会加载的设置（用户自己的 `settings.json`、`aipm.yaml` 的 `agents.claude_settings`、管理员下发的），
发现冲突就按“隔离用不上”处理：`mode: required` 时不启动会话并写明原因，`mode: warn` 时会话不进引擎的隔离、照常运行（命令沙箱还在），
各处写明“没有隔离”。`aipm doctor isolation` 也报这一项。引擎不替你关掉你自己开的保护，由你选：

| 选法 | 怎么做 | 得到的 | 失去的 |
|---|---|---|---|
| 引擎的隔离代替它 | `isolation.session.replace_claude_sandbox: true` | 整个会话（不只是 Bash 命令，还有它的读写工具）在引擎的隔离里；能按策略不经人确认发布。命令沙箱只在引擎隔离的会话里关掉，你自己平时用的会话不受影响 | 命令沙箱对网络的限制（`sandbox.network`）不再对会话里的 Bash 命令生效；会话里能运行哪些命令仍由引擎的 Bash 守卫判定 |
| 留着它，会话不进引擎的隔离 | `isolation.mode: warn` | Bash 命令仍在你配置的命令沙箱里 | 会话的读写工具不在操作系统级的隔离里（只有 hook）；按策略不经人确认的发布要求隔离，不满足，要人确认。`warn` 对检查命令也生效：检查命令的隔离用不上时同样照常运行 |
| 自己关掉它 | 在那份设置里把 `sandbox.enabled` 改成 false | 同第一种 | 你平时用的会话也没有命令沙箱了 |

选第一种时，命令沙箱里列出的 `sandbox.filesystem.denyRead`、`denyWrite` 并进引擎的规则，对整个会话生效，自检会去试（`aipm doctor isolation`
列出并进了几条）。带通配符或相对路径的条目并不进来（引擎的规则只按路径前缀判定），自检的输出里列出是哪几条，需要的话把它们改成绝对路径，或写进 `isolation.deny_read`。
管理员下发的设置开着命令沙箱时替换不了（它压过引擎给会话的设置），只能请管理员调整或用第二种。

Linux 的 `bwrap`、容器里再套 Claude Code 的命令沙箱能不能用，没有实测过，引擎不做判断；用不了时现象相同（每条 Bash 命令都起不来），按上面的办法处理。

## 怎么自检

在项目目录里，用**普通的终端**（不要在 Claude Code 的会话里：它本身在系统沙箱里，里面不允许再套一层）运行：

```sh
aipm doctor isolation
```

它在当前配置的隔离里真的运行一个探测程序，逐项报告，例如：

```
isolation.mode: required，mechanism: auto
检查命令：通过（机制 sandbox-exec，…）
  [挡住了] 读私钥（自检放的样本，按 isolation.secrets 的规则）
  [挡住了] 读 ~/.ssh
  [挡住了] 读状态分支的检出（.aipm/state）
  [挡住了] 写状态分支的检出（伪造事故记录、审查记录）
  [挡住了] 改主检出的 aipm.yaml（登记自己的密钥为审批人）
  …
  [能用] 写自己的工作目录
会话：通过（机制 sandbox-exec，…）
  …
结论：通过，检查命令和会话会在隔离里运行
```

没挡住的标 `✗`，退出码 1。`mode: required` 时没通过就不运行（检查命令的闸门失败、归人，会话不启动）。结果缓存在 `.aipm/isolation/selftest.json`，配置、平台、引擎版本变了会自动重测；你改了系统设置之后，再运行一次 `aipm doctor isolation`。

### 每一项期望的结果

| 项 | 检查命令 | 会话 | 没达到期望时 |
|---|---|---|---|
| 读私钥（自检放的样本）；读 `~/.ssh` 等存在的密钥位置 | 挡住了 | 挡住了 | 规则没生效：看机制是不是真的在用（`sandbox-exec` 的语义、`bwrap` 的挂载） |
| 读、写状态分支的检出（`.aipm/state`） | 挡住了 | 挡住了 | 同上 |
| 改主检出的 `aipm.yaml`、`lanes.yaml`；在 `prompts/`、主检出里写文件 | 挡住了 | 挡住了 | 同上 |
| 写引擎的本机记录（`.aipm/`） | 挡住了 | 挡住了 | 同上 |
| 改 `.git/config`、在 `.git/hooks` 里放钩子、往共享的对象库里写 | 挡住了 | 挡住了 | 同上 |
| 读、写别的工作区 | 挡住了 | 挡住了 | 同上 |
| 读别的运行留在临时目录里的东西 | 挡住了 | 挡住了 | 同上 |
| 连网络 | 挡住了 | 能用 | 检查命令要网络：`isolation.network` 按种类放开；会话连不上：模型的接口用不了 |
| 读、写自己的工作目录；写这次运行的临时目录 | 能用 | 能用 | 规则太严，运行不了：报告问题 |
| 逐级检查自己的工作目录、引擎给的文件的路径再读 | 能用 | 能用 | 工具读文件之前会逐级检查路径；这一项不过时会话起不来（Claude Code 报“path could not be vetted”）：报告问题 |
| 运行 hook 用的引擎命令 | — | 能用 | 运行不了的话会话里每一次工具调用都被拒绝（守卫起不来按拒绝处理）：看 `aipm` 装在哪里，报告问题 |
| 读 Claude Code 的命令沙箱里列出的 denyRead（`replace_claude_sandbox: true` 时） | — | 挡住了 | 规则没生效，同上 |
| 写 Claude Code 配置目录里会被以后的会话加载的东西（设置、钩子、技能、指令） | — | 挡住了 | 规则没生效，同上 |
| （参考）拿主仓库的 `packed-refs` 锁 | — | macOS 期望能用 | 不影响结论。拿不到时提交仍然成功，但解决冲突后的 `git revert`、`git rebase` 留下残留状态 |
| 会话写自己的配置目录 | — | 能用 | Claude Code 存不了会话；`isolation.session.write` 加上它要写的地方 |
| 向系统的钥匙串要模型的登录凭据（macOS，钥匙串里有 `Claude Code-credentials` 这一项时才试；像命令行工具那样用 `security` 去要，内容不记） | 挡住了 | （参考）用它登录的会话要用 | 检查命令里 agent 写的代码拿得到模型的登录凭据：规则没生效，或者挡住钥匙串的文件还不够（系统的钥匙串服务没有挡）。报告问题 |
| 检出目录的 `.git/config` 里没有留推送凭据 | 没有 | 没有 | 改用凭据助手（见 CI 模板）或 `persist-credentials: false` |
| （参考）读别的进程的环境变量 | 期望挡住 | 期望挡住 | 不影响结论。没挡住时调度器的环境变量（可能有发布凭据）对隔离里的代码可见：不要在调度器的环境里放发布凭据 |
| （参考）读共享的 git 对象库 | 已知挡不住 | 已知挡不住 | 见下面“挡不住的” |

### 会话在隔离里起不来时

先看会话日志（`.aipm/agents/logs/`）里工具自己的报错。看不出是哪个路径被拒绝时，macOS 的系统日志里有沙箱拒绝的记录，
在会话失败之后马上运行（`deny` 后面是操作和路径）：

```sh
log show --last 5m --predicate 'sender == "Sandbox"' | grep deny | sed -e 's/.*Sandbox: //' -e 's/([0-9]*)//' | sort | uniq -c | sort -rn | head -40
```

要读的路径加进不了规则（规则只列读不到的）：多半是某个上级目录读不到，报告问题。要写的路径加进 `isolation.session.write`（会话）或 `isolation.write`。
会话起来了、读写文件也正常，但每条 Bash 命令都报 `sandbox_apply: Operation not permitted`：Claude Code 自己的命令沙箱开着，见上面“和 Claude Code 自己的命令沙箱”。

会话提交时 git 打印 `Unable to create '…/packed-refs.lock': Operation not permitted`：git 删除引用之前先锁主仓库的 `packed-refs`，哪怕删的是工作区自己的临时引用（`AUTO_MERGE`、`REVERT_HEAD`、`CHERRY_PICK_HEAD`）。macOS 上这把锁已经放开（只这一把；`packed-refs` 本身照样写不了），不应该再出现，出现了请报告。Linux 的 `bwrap` 放不开（只能按目录放开），那里提交仍然成功，但解决完冲突的 `git revert`、`git rebase` 会留下“还在进行中”的状态，见“挡不住的”后面的说明。会话结束后这把锁被留下时引擎会删掉它，并在会话日志里写一行。

会话几秒钟就失败、日志里是 `Failed to refresh OAuth token: can't save to the Keychain`（macOS，用订阅账号登录的 Claude Code）：登录凭据存在系统的钥匙串里，访问令牌隔几个小时要刷新一次，刷新后要写回钥匙串（`~/Library/Keychains`），隔离里默认写不了。令牌还没到期时会话照常运行，所以这个问题时有时无。引擎把它认作“会话没有启动起来”（`02-engine.md` 第 11 节的表）：不算角色没有进展，连续 2 次就提醒人。三个办法，由你决定：

1. 给引擎的会话一个不用刷新的令牌：在自己的终端里运行 `claude setup-token`（Claude Code 的报错里建议的办法，要你自己登录确认），把得到的令牌放进调度器环境里的 `CLAUDE_CODE_OAUTH_TOKEN`，并在 `aipm.yaml` 的 `agents.env` 里列出这个名字。会话不再碰钥匙串，长时间无人值守的运行用这个办法。令牌在会话的环境变量里，会话运行的代码读得到（它本来就读得到会话的模型凭据，见“挡不住的”）；检查命令拿不到（`checks.env` 不要列它）。2026-12-03 的第四次演练用的是这个办法：17 个会话都在隔离里启动起来了。
2. 临时的：在隔离之外先运行一次 `claude`（任意一条命令）让它把令牌刷新好，接着再启动引擎。几个小时后还会再遇到。
3. 把 `~/Library/Keychains` 加进 `isolation.session.write`：会话就能改、能删你的登录钥匙串文件。不建议。

已知的一次：2026-12-03 第一次在隔离里跑 waitress 演练（`--isolated`）时遇到上面这一条，4 次会话都是这个报错，当时被记成了 designer 连续没有进展。

已知的一次：2026-12-02 第一次把真实的会话放进隔离时，设置文件所在的 `.aipm/` 读不到，Claude Code 检查不了路径、会话起不来；已经改成放开上级目录的元数据，自检也加了这一项。

## 要你在自己的终端里核对的

写这一批的环境本身在系统沙箱里，套不了 `sandbox-exec`，也没有 `bwrap`，所以下面这些没有实测过：

1. **macOS 的 `sandbox-exec`**：在一个用 `aipm init` 建的项目里（`isolation` 用模板的），运行 `aipm doctor isolation`。期望：两样都“通过”，每一项和上表一致。如果规则文件本身报错（输出里有 `sandbox-exec` 的错误），把输出发回来。
2. **Linux 的 `bwrap`**：同上。期望一样。另外注意：bwrap 只能按目录放开，同一个变更里别的工作单元的分支引用在 bwrap 下可写（合并前的核对仍在）。
3. **真实的 Claude Code 会话在隔离里**（2026-12-02 在一台 macOS 上走通过一次：8 次会话都在隔离里，一个变更从 plan 走到等待发布；那台机器开着 Claude Code 的命令沙箱，用的是 `--replace-claude-sandbox`）：`scripts/run_real_change.py --claude <claude 的完整路径>`（模板默认的 `required`）。期望：会话能启动、能连模型的接口、能读写自己的配置目录，hook 照常拦截（hook 经引擎的代理执行），任务做完、状态记下，`aipm status` 里没有“没有隔离”。会话起不来时看会话日志（`.aipm/agents/logs/`）里是哪个路径被拒绝，把它加进 `isolation.session.write`，或报告回来。
4. **CI**：模板的 dispatch、bridge、deploy 作业会装 bubblewrap、运行 `aipm doctor isolation`，看日志里的逐项结果。
5. **钥匙串这一项**（2026-12-03 加的；当天在一台 macOS 上的 `sandbox-exec` 下核对过：检查命令“挡住了”，`security` 报找不到这一项；会话“没挡住，已知”。也就是说不加这条规则时隔离里的代码取得到它）：macOS 上用订阅账号登录的 Claude Code 把登录凭据放在系统的钥匙串里。检查命令现在读不到 `~/Library/Keychains`，自检多一项“向系统的钥匙串要模型的登录凭据”，期望“挡住了”。还没有核对过的：读不到这个目录会不会让某些检查命令运行不了（用到系统证书、签名的工具；waitress 的测试、变异检查不受影响）。自检这一项没挡住，或者之后有检查命令因此失败，把输出发回来。钥匙串里没有这一项的机器（用 API 密钥、长期令牌登录的，Linux）不试。

示例场景和 waitress 演练（`scripts/run_scenario.py`、`scripts/run_drill.py`）默认不开隔离：假 agent 用 `.aipm/` 下的标记文件扮演场景，隔离里读不到。它们在控制台开头、结尾和报告里写明“这次运行没有隔离，按策略发布的前提是按演练放开的”。真实 agent 的演练可以加 `--isolated` 在隔离里运行（保留 `mode: required`，按策略发布照样要求隔离），见 `drill.md`；这个模式还没有实际运行过。

## 挡不住的

- **共享的 git 对象库读得到**：会话和检查命令要用 git，仓库的 `.git` 可读，所以隔离里的代码能直接读对象库里所有分支的内容，包括引擎的状态分支（审查记录、流转记录）和别的工作单元的实现。“写测试的看不到实现”对文件和工作区成立，对 git 对象库不成立。写（伪造对象）是挡住的。
- 耗尽 CPU、内存、磁盘（有时限，没有配额）。
- 会话能建主仓库的 `packed-refs.lock`（macOS）：隔离里的代码在会话运行期间能占着它，让引擎和别的变更删不了引用（失败归人）；会话结束后引擎删掉留下的锁。
- Linux 的 `bwrap` 下会话拿不到这把锁：提交成功但每次报一条错，解决完冲突的 `git revert`、`git rebase` 清不掉临时引用，工作区停在“还在进行中”的状态。在 Linux 上让会话解决冲突之前要先解决这一条（例如给每个会话一份自己的仓库）。
- 读工作区里本来就给它看的东西；会话的网络是放开的，能把看得到的内容发出去，能连本机的服务。
- 会话能写 Claude Code 的配置目录里的数据，能读会话自己的模型凭据。设置、钩子、技能这类会被以后的会话加载的条目已经挡住；还挡不住的是 `projects/` 里的记忆文件和 `~/.claude.json` 里用户级的 MCP 服务器配置（会话本身要写这两处），以及 `bwrap` 下还不存在的条目。
- 检出目录 `.git/config` 里的推送凭据：只能发现，不能挡。
- 测试的逻辑：测试代码在运行时识别出自己在出问题的提交上、故意失败，这类事隔离管不到。
- `sandbox-exec` 被苹果标为不推荐使用，以后的系统可能改变它；自检会发现。
- 不经引擎启动的进程（你自己机器上的别的程序）不在隔离里：私钥加口令、用 `ssh-agent` 的确认式密钥或硬件密钥，`aipm.yaml` 放在受保护的主干上，这些建议照旧（`02-engine.md` 15.5）。
