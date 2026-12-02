# 在自己的 GitHub 仓库上验证远端、合并请求和 CI

审查报告第 6 批的下半部分（A3、A4）。引擎这一侧在本机用裸仓库当远端、用一个假平台（`scripts/fake_forge.py`）测过、演练过（`tests/test_remote.py`、`tests/test_forge.py`、`scripts/run_drill.py --remote`）。
**和真实 GitHub 打交道的部分没有运行过**：`templates/forge/github/forge.py`、`templates/ci/github-actions.yml`、GitHub 的权限、事件和分支保护。
这份文档是给人在自己的仓库上一步一步核对用的。设计见 `02-engine.md` 第 21 节。

全程用一个**练手的仓库**（新建的私有仓库就行），不要直接在生产项目上试。下面的 `<owner>/<repo>`、`<主干>` 换成你自己的。

## 0. 先想清楚的三件事

- **三把钥匙**：审批人自己的签名密钥（在你的电脑上，`aipm approve` 用）；桥接密钥（只放在 CI 的 bridge 作业里，把你在 GitHub 上点的“批准”记成签名的审批）；发布用的签名密钥和发布凭据（只放在 deploy 作业的 production 环境里）。三把分开生成，不要复用。
- **审批人在 GitHub 上的账号**：`aipm.yaml` 里每个审批人写上 `forge: <GitHub 用户名>`。只有这些账号的批准算数。
- **不要在 GitHub 上合并 aipm 开的请求**：请求只是“请人看、请人批准”的地方，合进主干是发布命令的事（发布成功后引擎把被发布的提交快进到主干，请求会自动显示为已合并）。

## 1. 仓库设置

1. 新建仓库，推一个最小的项目上去（主干 `<主干>`），本地 `aipm init`，提交 `aipm.yaml`、`lanes.yaml`、`prompts/`。
2. Settings → Actions → General → Workflow permissions：选 “Read repository contents and packages permissions”（默认只读，作业自己在 `permissions:` 里要写权限），勾上 “Allow GitHub Actions to create and approve pull requests”（bridge 作业要开请求；它**不会**替人批准，引擎也不认机器人的批准）。
3. Settings → Environments → New environment：`production`。Deployment branches 限定为 `<主干>`。不必加 Required reviewers（人的批准已经在 aipm 里签过名）；要加也可以，代价是每次发布都要在 GitHub 上再点一次。
4. 主干的保护（Settings → Rules → Rulesets，或 Branches → Branch protection rules）：
   - 禁止强推、禁止删除。
   - 引擎发布成功后会用 deploy 作业的 `GITHUB_TOKEN` 把主干**快进**到被发布的提交。如果主干要求“只能经请求合并”，这一步会被拒绝：在规则里把 “GitHub Actions” 加进 bypass 列表，或者不要求请求。被拒绝时引擎不强推，命令输出“主干没推上去”，状态里的发布记录照常（见下面第 6 步怎么看）。
   - `aipm-state`、`chg/*` 两类分支不要加保护（引擎要能推）；也可以只禁止强推和删除。
5. 把 `.github/` 写进 `aipm.yaml` 的 `always_deny`（模板默认就有）：agent 改不了工作流和平台命令。

## 2. 密钥

在你的电脑上：

```sh
ssh-keygen -t ed25519 -C aipm-bridge -f ./aipm-bridge        # 桥接密钥，不设口令（CI 里没人输入）
ssh-keygen -t ed25519 -C aipm-deploy -f ./aipm-deploy        # 发布作业签 deploy run 用
```

`aipm.yaml` 的 `approvals.approvers`（公钥写进去，私钥放进 GitHub 的 Secrets 后从本机删掉）：

```yaml
approvals:
  signing: required
  approvers:
    - name: alice                     # 你自己
      key: "ssh-ed25519 AAAA... alice@laptop"
      can: [all]
      forge: alice-github-login       # 你在 GitHub 上的用户名
    - name: ci-bridge
      key: "ssh-ed25519 AAAA... aipm-bridge"
      can: [bridge]                   # 只能是 bridge：不能同时有别的权限，也不能写 forge
    - name: ci-deploy
      key: "ssh-ed25519 AAAA... aipm-deploy"
      can: [deploy]
```

GitHub → Settings → Secrets and variables → Actions：

| Secret | 内容 | 给哪个作业 |
|---|---|---|
| `AIPM_AGENT_API_KEY` | Claude Code 用的 API 密钥 | dispatch（会话里叫 `ANTHROPIC_API_KEY`，`agents.env` 要列它） |
| `AIPM_BRIDGE_PRIVATE_KEY` | `./aipm-bridge` 的内容 | bridge |
| `AIPM_DEPLOY_SIGNING_KEY` | `./aipm-deploy` 的内容（建在 production 环境里） | deploy |
| `DEPLOY_TOKEN` 等 | 发布命令要的凭据（建在 production 环境里） | deploy |

平台的令牌不用建：每个作业有 GitHub 给的 `GITHUB_TOKEN`，权限按作业写在工作流里。

## 3. 项目配置

```yaml
state:
  branch: aipm-state
  remote: origin
remote:
  name: origin
  timeout_seconds: 30
forge:
  open: "python3 .github/aipm/forge.py open"
  update: "python3 .github/aipm/forge.py update"
  reviews: "python3 .github/aipm/forge.py reviews"
  bots: ["github-actions[bot]"]
  secret_env: [GH_TOKEN]
agents:
  env: [ANTHROPIC_API_KEY]
```

把 `templates/forge/github/forge.py` 复制到 `.github/aipm/forge.py`，`templates/ci/github-actions.yml` 复制到 `.github/workflows/aipm.yml`，
按“改这里”的注释补上安装 aipm、项目依赖、Claude Code 的步骤（版本固定）。提交、推到主干。

## 4. 先在本机把平台命令跑通（不经过 CI）

在你的电脑上（装了 `gh` 并 `gh auth login` 过），在项目的主检出里：

```sh
export GITHUB_REPOSITORY=<owner>/<repo>
aipm new --title "试一下合并请求" --by alice
# 在变更的工作区里写好 intent.md 和 trace.yaml，提交，然后
aipm submit --change CHG-0001
AIPM_BRIDGE_KEY=./aipm-bridge aipm forge sync        # 应该输出“开了请求 N（https://github.com/...）”
```

到 GitHub 上看：

- 有一个 `chg/CHG-0001 → <主干>` 的请求，标题是 `[aipm] CHG-0001 ...：plan 阶段等人批准`，描述里有要批准的提交、AI 做的假设、待定问题、闸门结果、怎么批准。
- 远端多了 `aipm-state`、`chg/CHG-0001` 两个分支。

然后在 GitHub 上用 alice 的账号 **Approve** 这个请求，回到本机：

```sh
AIPM_BRIDGE_KEY=./aipm-bridge aipm forge sync        # 应该输出“记下了平台上的批准”
aipm status --change CHG-0001                         # 进入 design
aipm verify                                           # 没有发现问题
aipm history --change CHG-0001                        # 有一条 human（via: forge、bridge: ci-bridge）和 approval
```

`.aipm/state/changes/CHG-0001/status.yaml` 里最后一条审批：`via: forge`、`by: alice`、`bridge: ci-bridge`，`forge:` 下有请求的编号和地址、你的 GitHub 用户名、评审的编号、评审针对的提交。

本机这一步就要核对的“不算数”的情况（每种做一次，`forge sync` 的输出和 `.aipm/state/forge/CHG-0001.json` 里写明了为什么不算）：

| 做什么 | 期望 |
|---|---|
| 用一个没写进 `forge:` 的账号批准 | 不算：不是登记的审批人 |
| 只留评论（Comment） | 不算：只是评论 |
| 批准之后，在变更的工作区里再提交一次（`forge sync` 会更新请求） | 之前的批准不算，要对新提交重新批准 |
| 批准之后在 GitHub 上 Dismiss 这条评审，再 `forge sync` | 不算（发布已确认时：确认作废） |
| Request changes 并写几句话 | 记成驳回，变更回到这个阶段的进行中，你写的话在审批记录的 comment 里 |
| 不设 `AIPM_BRIDGE_KEY`，或设成你自己的审批密钥 | 不记，输出写明没有桥接密钥 / 没有登记成桥接密钥 |

## 5. 在 CI 里跑

1. Actions → aipm → Run workflow（`workflow_dispatch`）：dispatch、bridge、deploy-check 三个作业应当都成功（没有事做时什么都不改）。
2. 新建一个变更、提交到等审批（本机或让 dispatch 推进），等 bridge 作业（定时或手动）开出请求。
3. 在 GitHub 上批准请求。`pull_request_review` 事件应当立刻触发 bridge 作业；**这一点没有验证过**：如果没有触发，等下一次定时（`*/10`，GitHub 常常推迟），或手动 Run workflow。
4. 看 bridge 作业的日志：“记下了平台上的批准”。远端的 `aipm-state` 多了一个提交（`git log origin/aipm-state`）。
5. 走到 deploy、在请求上批准发布之后，deploy-check 列出这个变更，deploy 作业执行 `aipm deploy ready` 和 `aipm deploy run`。
   发布成功后 `<主干>` 被快进到被发布的提交（`git log origin/<主干>`），请求自动显示为已合并。日志里有“主干 <主干> 已推到 origin”；
   如果是“主干没推上去”，看第 1 步第 4 条的分支保护。

要核对的权限问题（任何一条不对就改工作流里的 `permissions`，不要给更大的权限）：

- dispatch 作业能推 `aipm-state` 和 `chg/*`（`contents: write`）。
- bridge 作业能开、改请求（`pull-requests: write`）；日志里看不到 `GH_TOKEN` 和桥接私钥的内容。
- gate、ai-eval 作业没有写权限（`persist-credentials: false`）。
- 在 dispatch 作业里加一步 `env | sort`（试完删掉）：没有 `AIPM_BRIDGE_KEY`、`GH_TOKEN`、`DEPLOY_TOKEN`。

## 6. 健康探测放在自己的机器上

GitHub 的定时任务最短 5 分钟一次而且不准时，达不到“5 分钟内回滚”。在一台能连到线上服务、有回滚凭据的机器上：

```sh
git clone git@github.com:<owner>/<repo>.git /srv/aipm/<repo> && cd /srv/aipm/<repo>
aipm status                                     # 从 origin 建出状态分支
crontab -e
# * * * * * cd /srv/aipm/<repo> && aipm health check >> .aipm/health.log 2>&1
```

这台机器的 `aipm.yaml` 和主干上的一样（`state.remote: origin`）；建议 `remote.timeout_seconds` 设成 10。
核对远端连不上时照样回滚：把这台机器的 `origin` 临时改成一个连不上的地址（`git remote set-url origin git@github.invalid:x/y.git`），
制造一次发布引起的故障，看 `health.log`：回滚照常做了、`.aipm/state` 里有回滚的提交、输出里有“没推上去”、退出码是 5（服务不可用又没推上去；
服务可用、只是没推上去是 4，命令出错是 2，见 `02-engine.md` 25.6）；改回地址后下一次探测把记录推上去。
定时任务也加一行归档（例如每天一次 `aipm archive`，默认保留最近 35 天，第 25.5 节）。

配置了远端时，变更、信号、候选的编号先在远端占住（往 origin 推 `refs/aipm/ids/<编号>`，第 25.4 节）：这台机器的令牌要能推这类引用，
第一次配置时核对 `git ls-remote origin 'refs/aipm/ids/*'` 能看到新建的编号。

## 7. 两台机器

在另一台电脑上 `git clone` 这个仓库，`aipm status --change CHG-000N`：变更的工作区从 `origin/chg/CHG-000N` 建出来，可以接着做。
两台同时在同一个变更上提交，后推的那一台的下一条 `aipm` 命令会暂停这个变更（`aipm status` 里“交给人：远端”），两边的提交都在；
人看清之后合并或变基、自己推送（不要强推别人的提交），再 `aipm resume`。

## 已知的限制

- **dispatch 作业和 deploy 作业是同一个身份**（`GITHUB_TOKEN`，都是 `github-actions[bot]`）。上面第 1 步第 4 条如果把 “GitHub Actions” 加进主干规则的 bypass 列表，
  dispatch 作业也就能推主干；而 dispatch 作业里运行着 agent 写的代码（测试），`actions/checkout` 默认把令牌留在检出目录的 git 配置里，同一个用户的代码读得到。
  结果是 agent 写的代码有办法直接改主干，包括 `aipm.yaml` 里的审批人名单。要挡住它：给推主干单独建一把部署密钥（Deploy key，可写），私钥只放在 production 环境的
  Secrets 里，deploy 作业用它检出（`actions/checkout` 的 `ssh-key`），主干的规则只让这把部署密钥 bypass，不让 “GitHub Actions” bypass。**这个做法没有在真实的 GitHub 上验证过**，
  第一次配置时请核对：dispatch 作业里 `git push origin HEAD:<主干>` 应当被拒绝。
- bridge 作业在批准之前要在要批准的提交上重新运行闸门（包括测试，执行的是 agent 写的代码），这时桥接私钥在同一台机器的一个文件里。
  环境变量是白名单（检查命令拿不到 `AIPM_BRIDGE_KEY` 和 `GH_TOKEN`），但同一个用户的代码能读那个文件。**开启操作系统级的隔离并通过自检时已解决**
  （`02-engine.md` 第 26 节）：`AIPM_BRIDGE_KEY` 指向的文件在检查命令的规则里读不到。模板的 bridge 作业装 bubblewrap、运行 `aipm doctor isolation`；
  **没有在 GitHub 的运行器上验证过**：第一次配置时看日志里自检的逐项结果，`[没挡住 ✗]` 的项要先解决（bwrap 起不来时改用容器，`isolation.mechanism: wrapper`）。
- 上面第一条的推送令牌：`actions/checkout` 默认把令牌留在检出目录的 `.git/config` 里，git 要读这个文件，隔离挡不住（自检会报“检出目录的 .git/config
  里没有留推送凭据”没通过）。模板改成 `persist-credentials: false`，推送用的令牌经凭据助手从环境变量 `GIT_PUSH_TOKEN` 给（会话和检查命令拿不到；
  `aipm.yaml` 的 `forge.secret_env` 也列上它）。第一次配置时核对：引擎能推送状态分支，自检的这一项通过。
- 请求一个变更只开一个，每个阶段更新一次描述；变更结束后引擎不关请求、不删远端的 `chg/*` 分支（发布成功的请求会自动显示为已合并，取消的要人自己关）。
- 角色的分支 `wt/<变更>/<角色>` 不推：develop 期间换机器，各角色还没合并的提交只在原来那台机器上。
