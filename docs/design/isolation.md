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
| 读不到 | 私钥和凭据（`~/.ssh`、`~/.aws`、`~/.config/gh`、`~/.kube`、`~/.netrc`……，`AIPM_SIGNING_KEY`、`AIPM_BRIDGE_KEY` 和 `--key` 指向的私钥文件，`isolation.secrets` 里的）；主检出的 `.aipm/`（状态、会话日志）；别的工作区；系统临时目录里别的运行留下的东西；`isolation.deny_read`；Claude Code 的配置目录 | 同左，Claude Code 的配置目录除外 |
| 能写 | 自己的工作目录（变更的工作区、导出的临时目录）、这次运行的临时目录 | 自己的工作区、这次运行的临时目录、自己的 git 管理目录和分支引用、Claude Code 的配置目录 |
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
| 会话写自己的配置目录 | — | 能用 | Claude Code 存不了会话；`isolation.session.write` 加上它要写的地方 |
| 检出目录的 `.git/config` 里没有留推送凭据 | 没有 | 没有 | 改用凭据助手（见 CI 模板）或 `persist-credentials: false` |
| （参考）读别的进程的环境变量 | 期望挡住 | 期望挡住 | 不影响结论。没挡住时调度器的环境变量（可能有发布凭据）对隔离里的代码可见：不要在调度器的环境里放发布凭据 |
| （参考）读共享的 git 对象库 | 已知挡不住 | 已知挡不住 | 见下面“挡不住的” |

## 要你在自己的终端里核对的

写这一批的环境本身在系统沙箱里，套不了 `sandbox-exec`，也没有 `bwrap`，所以下面这些没有实测过：

1. **macOS 的 `sandbox-exec`**：在一个用 `aipm init` 建的项目里（`isolation` 用模板的），运行 `aipm doctor isolation`。期望：两样都“通过”，每一项和上表一致。如果规则文件本身报错（输出里有 `sandbox-exec` 的错误），把输出发回来。
2. **Linux 的 `bwrap`**：同上。期望一样。另外注意：bwrap 只能按目录放开，同一个变更里别的工作单元的分支引用在 bwrap 下可写（合并前的核对仍在）。
3. **真实的 Claude Code 会话在隔离里**：`scripts/run_real_change.py --claude <claude 的完整路径>`（模板默认的 `required`）。期望：会话能启动、能连模型的接口、能读写自己的配置目录，hook 照常拦截（hook 经引擎的代理执行），任务做完、状态记下，`aipm status` 里没有“没有隔离”。会话起不来时看会话日志（`.aipm/agents/logs/`）里是哪个路径被拒绝，把它加进 `isolation.session.write`，或报告回来。
4. **CI**：模板的 dispatch、bridge、deploy 作业会装 bubblewrap、运行 `aipm doctor isolation`，看日志里的逐项结果。

示例场景和 waitress 演练（`scripts/run_scenario.py`、`scripts/run_drill.py`）不开隔离：假 agent 用 `.aipm/` 下的标记文件扮演场景，隔离里读不到。它们在控制台开头、结尾和报告里写明“这次运行没有隔离，按策略发布的前提是按演练放开的”。

## 挡不住的

- **共享的 git 对象库读得到**：会话和检查命令要用 git，仓库的 `.git` 可读，所以隔离里的代码能直接读对象库里所有分支的内容，包括引擎的状态分支（审查记录、流转记录）和别的工作单元的实现。“写测试的看不到实现”对文件和工作区成立，对 git 对象库不成立。写（伪造对象）是挡住的。
- 耗尽 CPU、内存、磁盘（有时限，没有配额）。
- 读工作区里本来就给它看的东西；会话的网络是放开的，能把看得到的内容发出去，能连本机的服务。
- 会话能写 Claude Code 的配置目录（下一次会话会加载它的用户级设置），能读会话自己的模型凭据。
- 检出目录 `.git/config` 里的推送凭据：只能发现，不能挡。
- 测试的逻辑：测试代码在运行时识别出自己在出问题的提交上、故意失败，这类事隔离管不到。
- `sandbox-exec` 被苹果标为不推荐使用，以后的系统可能改变它；自检会发现。
- 不经引擎启动的进程（你自己机器上的别的程序）不在隔离里：私钥加口令、用 `ssh-agent` 的确认式密钥或硬件密钥，`aipm.yaml` 放在受保护的主干上，这些建议照旧（`02-engine.md` 15.5）。
