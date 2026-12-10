# 阶段流转图

本文用图说明一个变更从创建到上线的全部流转路径。规则的文字说明在 [01-protocol.md](01-protocol.md)，命令和闸门清单在 [02-engine.md](02-engine.md)。

图用 Mermaid 编写，在支持 Mermaid 的 Markdown 查看器（如 GitHub、VS Code 预览）中会渲染成图。

图例：圆角框是阶段，菱形是判定，实线是正常前进，虚线是退回或暂停。

## 1. 总览：六个阶段和循环

```mermaid
flowchart LR
    IN["入口<br/>人提需求 / 用户反馈 / 工单 / 事故复盘"] --> PLAN
    CAND["intent 候选池"] -->|"人批量审批"| PLAN

    PLAN(["plan<br/>intent.md"]) -->|"机器闸门 P + 人审批"| DESIGN
    DESIGN(["design<br/>spec.md"]) -->|"机器闸门 D + 人审批"| ARCH
    ARCH(["architect<br/>tech-plan.md + 契约"]) -->|"机器闸门 A + 条件审批"| DEV
    DEV(["develop<br/>代码和测试"]) -->|"机器闸门 V"| DEPLOY
    DEPLOY(["deploy<br/>上线版本"]) -->|"机器闸门 R + 人确认发布"| MAINTAIN
    MAINTAIN(["maintain<br/>监控线上指标"]) -->|"未达成功标准 / 趋势恶化"| CAND
    MAINTAIN -.->|"突破事故阈值"| HOTFIX["回滚脚本<br/>或 hotfix 通道"]

    DEV -.->|"变更请求 L3"| DESIGN
    DEV -.->|"变更请求 L4"| PLAN
    DEV -.->|"熔断后人工退回"| ARCH
```

每个阶段的出口都还要过三项通用闸门：`G0` 文件结构合法、`G1` 已批准的文档未被改动、`G2` 变更符合当前通道的规则。

## 2. 四条通道各走哪些阶段

```mermaid
flowchart LR
    subgraph HOTFIX["hotfix：线上故障，回滚解决不了"]
        direction LR
        H1(["develop"]) --> H2(["deploy"])
    end
    subgraph MINOR["minor：不改变产品行为"]
        direction LR
        M1(["plan<br/>简版 intent"]) --> M2(["architect"]) --> M3(["develop"]) --> M4(["deploy"])
    end
    subgraph FEATURE["feature：改变用户可见行为"]
        direction LR
        F1(["plan"]) --> F2(["design"]) --> F3(["architect"]) --> F4(["develop"]) --> F5(["deploy"]) --> F6(["maintain"])
    end
    subgraph CRITICAL["critical：认证、支付、数据迁移、合规"]
        direction LR
        C1(["plan"]) --> C2(["design"]) --> C3(["architect"]) --> C4(["develop"]) --> C5(["deploy"]) --> C6(["maintain"])
    end
```

人工闸门的位置：

| 通道 | plan | design | architect | deploy |
|---|---|---|---|---|
| hotfix | 无此阶段 | 无此阶段 | 无此阶段 | 人确认 |
| minor | 人审批（简版 intent） | 无此阶段 | 自动（靠独立审查和闸门）；新增外部依赖、任务数超过阈值时人审批 | 人确认 |
| feature | 人审批 | 人审批 | 按条件触发 | 人确认 |
| critical | 人审批 | 人审批 | 人审批 | 人确认 |

## 3. 一个阶段的出口：状态怎么变

所有阶段共用这一套状态。`aipm submit` 是唯一的出阶段入口。

```mermaid
stateDiagram-v2
    [*] --> in_progress: 进入阶段
    in_progress --> in_progress: submit，机器闸门未通过
    in_progress --> awaiting_approval: submit，闸门通过且需要人审批
    in_progress --> next: submit，闸门通过且无需人审批
    awaiting_approval --> next: approve
    awaiting_approval --> in_progress: reject
    awaiting_approval --> signed_waiting: approve，唯一没通过的是“审查之后内容变了”（design、architect）
    signed_waiting --> next: 重新审查通过，引擎核对后按这次签名批准
    signed_waiting --> awaiting_approval: 审查不通过 / 内容又变 / 签名用不了 / 撤回签名（签名作废）
    signed_waiting --> in_progress: reject（撤回签名并退回）
    in_progress --> blocked: L3 或 L4 变更请求 / 熔断 / 修复次数两次用完
    blocked --> in_progress: 驳回变更请求 / resume
    in_progress --> blocked: suspend（人暂缓，awaiting_approval、awaiting_release、blocked 也能暂缓）
    blocked --> in_progress: 从暂缓 resume，回到暂缓之前的状态
    blocked --> earlier: 采纳变更请求 / regress
    in_progress --> cancelled: cancel
    blocked --> cancelled: cancel
    next: 下一阶段 in_progress，最后一个阶段之后为 done
    earlier: 更早的阶段 in_progress
    signed_waiting: awaiting_approval，已签名，等重新审查（只启动审查者，文档只读）
```

`signed_waiting` 不是一个新的状态：`status.yaml` 的 `state` 仍是 `awaiting_approval`，另记一条 `rereview`。这期间暂缓、暂停、退回、取消、改通道，签名都作废，按那个动作的规则流转。规则见 [02-engine.md](02-engine.md) 16.1。

## 4. architect 出口：技术方案要不要人审

```mermaid
flowchart TD
    S["aipm submit"] --> G{"机器闸门<br/>A1–A6 通过？"}
    G -->|"否"| FIX["留在 architect，修改后重新提交"]
    G -->|"是"| L{"通道"}
    L -->|"critical"| HUMAN["等待人审批"]
    L -->|"feature"| C{"命中任一条件？<br/>修改了契约<br/>有不向后兼容的改动<br/>新增外部依赖或服务<br/>任务数超过阈值<br/>判定不了"}
    C -->|"是"| HUMAN
    C -->|"否"| CLEAN{"上游文档和契约<br/>都已提交？"}
    L -->|"minor"| CLEAN
    HUMAN -->|"approve"| CLEAN
    HUMAN -.->|"reject"| FIX
    CLEAN -->|"否"| COMMIT["拒绝推进，列出未提交的文件"]
    CLEAN -->|"是"| DEV(["进入 develop<br/>记录这一轮的 baseline 提交<br/>（第一次进入时也记下起点）"])
```

## 5. develop 内部：三个角色并行

```mermaid
flowchart TD
    START["aipm develop start"] --> WT["为有任务的角色各建一个工作区<br/>起点都是 baseline"]
    WT --> DEVR["dev<br/>只能写任务范围内的实现"]
    WT --> TESTR["test<br/>只能写单元和集成测试<br/>工作区里没有本次的实现代码"]
    WT --> E2ER["e2e<br/>只能写页面测试<br/>只用契约里的 testid"]
    DEVR --> DONE["各自提交，提交信息带任务 ID<br/>aipm task done"]
    TESTR --> DONE
    E2ER --> DONE
    DONE --> ALL{"全部任务完成？"}
    ALL -->|"否"| WAIT["继续；被变更请求阻塞的任务挂起"]
    ALL -->|"是"| PRE{"合并前核对<br/>每个提交都在任务范围内<br/>上游文档未被改动<br/>工作区没有未提交内容"}
    PRE -->|"任何一个分支不过"| NOMERGE["一个都不合并"]
    PRE -->|"全部通过"| MERGE["aipm develop merge<br/>逐个合并进变更分支"]
    MERGE -->|"冲突"| ABORT["撤销当次合并<br/>任务划分有问题，回 architect 调整"]
    MERGE --> CHECK{"机器闸门 V1–V6"}
    CHECK -->|"测试失败"| ARB["见第 7 节：测试失败的处理"]
    CHECK -->|"通过"| DEPLOY(["进入 deploy"])
```

写入时的拦截和提交后的核对是两道防线：hook（`aipm guard write`）在写之前拦截并告诉 agent 正确的做法；合并前核对和 `V4`、`V5` 在提交之后按实际改动判定。

## 6. 变更请求：下游发现上游有问题

develop 阶段的 agent 对上游文档只读，唯一的出路是 `aipm cr new`。

```mermaid
flowchart TD
    NEW["aipm cr new<br/>列出需要修改的文件"] --> LEVEL{"引擎按文件核定级别"}
    LEVEL -->|"测试文件"| DISPUTE["测试争议<br/>见第 7 节"]
    LEVEL -->|"tech-plan / trace"| L1["L1"]
    LEVEL -->|"契约"| L2["L2"]
    LEVEL -->|"spec"| L3["L3"]
    LEVEL -->|"intent"| L4["L4"]

    L2 --> COUNT{"L2 及以上累计<br/>超过阈值？"}
    L3 --> COUNT
    L4 --> COUNT
    COUNT -->|"是"| BREAKER["熔断：变更暂停<br/>人决定 regress / resume / cancel"]

    L1 --> R12{"裁决<br/>L1 和兼容的 L2：reviewer 或人<br/>破坏性的 L2：只能是人"}
    L2 --> R12
    R12 -->|"驳回"| RESTORE["被阻塞的任务恢复原状态"]
    R12 -->|"采纳"| EDIT["architect 修改上游文档并提交"]
    EDIT --> APPLY{"aipm cr apply<br/>实际改动没有越级？<br/>契约改动确实兼容？<br/>architect 闸门重新通过？"}
    APPLY -->|"否"| EDIT
    APPLY -->|"是"| SYNC["解除阻塞，需要重做的任务回到待办<br/>各工作区自动同步上游改动"]

    L3 --> PAUSE["变更暂停，所有 agent 停止写入"]
    L4 --> PAUSE
    PAUSE --> R34{"人裁决"}
    R34 -->|"驳回（写理由）"| RESTORE
    R34 -->|"采纳（写理由）"| SCOPE["引擎按追溯链算作废的范围<br/>改到的验收标准关联的任务、测试和依赖它们的任务<br/>算不清楚就全部作废"]
    SCOPE -->|"L3"| BACKD(["退回 design"])
    SCOPE -->|"L4"| BACKP(["退回 plan"])
    BACKD --> AGAIN["按正常流程修改并重新审批"]
    BACKP --> AGAIN
    AGAIN --> REDEV["回到 develop：变更请求自动标记为已落实<br/>对比批准前后的验收标准，变了的关联的任务、测试也作废<br/>其余保留原状态"]
```

## 7. 测试失败的处理和仲裁

```mermaid
flowchart TD
    FAIL["测试失败<br/>aipm test result ... fail"] --> TRY{"修复次数<br/>用完了？"}
    TRY -->|"否"| FIX["dev 修改实现<br/>不能改测试"]
    FIX --> FAIL
    TRY -->|"是，且仲裁已判过代码错"| HUMAN["变更暂停，转人工"]
    TRY -->|"是"| CR["dev 认为测试有错<br/>aipm cr new --target test<br/>必须引用 spec 或契约的条款"]
    CR --> AGAIN{"这个测试<br/>被争议过？"}
    AGAIN -->|"是"| HUMAN
    AGAIN -->|"否"| BRIEF["aipm cr brief<br/>准备仲裁材料：spec、契约、测试、变更请求<br/>不含实现代码"]
    BRIEF --> V{"arbiter 的结论"}
    V -->|"代码错"| RESET["修复次数重置一次<br/>退回 dev"]
    RESET --> FIX
    V -->|"测试错"| REOPEN["写测试的任务重新打开<br/>由 test 或 e2e 修改<br/>dev 的任务等它改完才解除"]
    V -->|"规格有歧义"| UP["转为 L1、L2 或 L3 的变更请求<br/>见第 6 节"]
    V -->|"判断不了"| HUMAN
```

## 8. 通道校验和升级

`aipm lane verify` 由 CI 在每次推送时运行，同样的判定也是每个阶段的闸门 `G2`。

```mermaid
flowchart TD
    V["aipm lane verify<br/>按相对主干的实际改动判定"] --> E{"命中升级规则？"}
    E -->|"否"| LIM{"违反当前通道的硬限制？"}
    LIM -->|"否"| OK["符合当前通道"]
    LIM -->|"是"| VIOL["G2 不通过<br/>修正改动，或由人改通道"]
    E -->|"是"| UP["--apply：升级到规则要求的通道<br/>只升不降"]
    UP --> WHERE{"回到哪个阶段"}
    WHERE -->|"从 hotfix 或 minor 升上来"| FIRST["新通道的第一个阶段<br/>intent 按完整模板重写"]
    WHERE -->|"升到 critical，方案没被人批准过"| ARCH["architect，补人工审批"]
    WHERE -->|"升到 critical，方案已被人批准过"| STAY["留在当前阶段"]
    FIRST --> RESET["任务重置，未关闭的变更请求关闭"]
    ARCH --> RESET
```

升级规则：

| 命中的情况 | 至少升到 |
|---|---|
| hotfix 的改动超出规模限制 | minor |
| 修改了契约 | feature |
| 新增了验收标准 | feature |
| 触及认证或支付相关代码 | critical |
| 数据模型有不向后兼容的改动 | critical |
| spec 的安全与合规一节有回答为“是”的项 | critical |

## 9. deploy：上线前的检查和发布

```mermaid
flowchart TD
    PLAN["releaser 编写发布方案<br/>发布命令、发布后检查、回滚命令"] --> S["aipm submit"]
    S --> R{"机器闸门<br/>R1 回归测试通过<br/>R2 实现与契约一致<br/>R3 AI 配置有变化时回归达标<br/>R4 critical：有灰度方案<br/>R5 发布方案完整，脚本已提交，回滚演练通过"}
    R -->|"否"| FIX["留在 deploy，修正后重新提交"]
    R -->|"是"| WAIT["等待人确认发布<br/>发布方案一并审批"]
    WAIT -.->|"reject"| FIX
    WAIT -->|"approve：记录被批准的提交"| RUN["aipm deploy run<br/>由 CI 或人执行，只有这里能拿到生产密钥<br/>命令取自被批准的那个提交"]
    RUN --> D{"发布和发布后检查<br/>都成功？"}
    D -->|"是"| NEXT{"通道有 maintain 阶段？"}
    NEXT -->|"feature / critical"| MAINTAIN(["进入 maintain"])
    NEXT -->|"hotfix / minor"| DONE(["done"])
    D -->|"否"| RB{"立即执行回滚命令<br/>成功？"}
    RB -->|"是"| PAUSED["变更暂停，等人决定"]
    RB -->|"否"| URGENT["记录事故信号<br/>自动建立紧急 hotfix<br/>运行 on_urgent 通知或启动 agent"]
    URGENT --> SCOPE(["architect 划定范围后<br/>进入 hotfix 的 develop"])
```

agent 不能批准发布，不能触发发布和回滚，也拿不到生产密钥。agent 的工作是编写发布方案和脚本，由人审批。

回滚命令在三种情况下被执行：发布或发布后检查失败、监控发现事故、人手动触发。三种情况下回滚失败的处理相同：自动建立紧急 hotfix。

## 10. maintain：监控、信号、候选池

```mermaid
flowchart TD
    CRON["aipm monitor run，或调度器顺带检查<br/>定时运行，确定性脚本"] --> Q["按 trace.yaml 的监控项取数"]
    Q --> ERR{"取到数了？"}
    ERR -->|"否"| NOVERDICT["报告取数失败<br/>不下结论，等下一次"]
    ERR -->|"是"| SLO{"突破事故阈值？"}
    SLO -->|"是"| INC["事故信号<br/>同一事故持续期间只记一次"]
    INC --> RB{"执行发布方案里的回滚命令<br/>成功？"}
    RB -->|"是"| PAUSED["变更暂停，等人决定"]
    RB -->|"否"| HOTFIX(["自动建立紧急 hotfix<br/>发布后自动起草复盘候选"])
    SLO -->|"否"| WIN{"观察期结束？"}
    WIN -->|"否"| REPORT["更新监控报告"]
    WIN -->|"是"| OUT["监控给出可度量标准的结论"]
    OUT --> SUBJ{"有不可度量的标准？"}
    SUBJ -->|"否"| CLOSE(["变更关闭"])
    SUBJ -->|"是"| EVAL["等待人评估<br/>列出判断方式、评估人、评估时间"]
    EVAL -->|"aipm outcome set，全部有结论"| CLOSE
    EVAL -.->|"超过时限"| REMIND["提醒信号，只发一次"]
    OUT --> UNMET{"有未达成的？<br/>监控判定或人判定"}
    UNMET -->|"是"| MSIG["指标信号"]

    EXT["用户反馈 / 客服工单<br/>aipm signal ingest"] --> POOL
    MSIG --> POOL["未处理的信号"]
    HOTFIX --> CANDS
    POOL --> TRIAGE["triager 整理<br/>去重、合并、注明被否决过的相似候选"]
    TRIAGE --> CANDS["候选池<br/>按固定公式算出的优先级排序"]
    CANDS --> DRAFT["planner 在候选旁边起草需求文档<br/>aipm candidate draft，P1–P3 通过才存下"]
    DRAFT --> QA["人回答文档里的待定问题<br/>aipm open-question resolve --candidate"]
    QA --> H{"人批量处理"}
    H -->|"批准：一次签名"| NEWCHG(["建变更、放文档、提交、批准需求<br/>进入 design（minor 进入 architect）"])
    H -->|"否决，必须写理由"| REJ["理由留给下一次整理参考"]
```

hotfix 的复盘候选带有时限。超过时限没有被人批准或否决，就不能再开新的 hotfix。复盘的需求文档由引擎放一份初稿，planner 补全。

批准的是候选连同它的需求文档，所以变更建出来时需求已经批准，不再为它启动 planner。几条一起批准时各自独立，一条不行不影响别的。被合并的候选的文档丢掉，留下的那条按合并后的来源重写；否决时还没起草好的不再起草。人自己提的需求也可以先在本机的草稿（`aipm draft`）里写好，用 `aipm new --draft` 同样一次签名建变更、批准需求。规则见 [02-engine.md](02-engine.md) 第 28 节。

## 11. 调度器：流程怎么自己往前走

`aipm dispatch` 由定时任务或 CI 反复调用。每次调用做下面这一轮。

```mermaid
flowchart TD
    CRON["定时任务或 CI<br/>aipm dispatch"] --> READ["读仓库状态<br/>按固定的对应关系判定该做什么"]
    READ --> KIND{"这件事由谁做？"}
    KIND -->|"等人审批、评估、裁决<br/>或已暂停"| WAIT["不启动，列在“等待”里"]
    KIND -->|"已签名、等重新审查"| REV["只启动审查者；有结论后<br/>引擎核对，生效或作废签名"]
    KIND -->|"建工作区、合并并提交"| ENGINE["引擎自己做<br/>确定性动作，不需要 agent"]
    KIND -->|"写文档、写代码、审查、仲裁、整理信号"| LOCK{"同一件事<br/>已有会话在跑？"}
    LOCK -->|"是"| SKIP["跳过"]
    LOCK -->|"否"| RUN["启动无头会话<br/>设置角色、变更、工作目录<br/>提示词 = 角色提示词 + 这一次的任务"]
    RUN --> END{"会话结束"}
    END -->|"正常结束且仓库有变化"| OK["计数清零<br/>下一次调用继续推进"]
    END -->|"没有变化、失败或超时"| COUNT{"连续无进展<br/>达到上限？"}
    COUNT -->|"否"| RETRY["下一次调用再试"]
    COUNT -->|"是"| STOP["变更转为暂停<br/>生成提醒信号<br/>等人看日志后 aipm resume"]
    ENGINE --> OK
```

各状态对应启动哪个角色，见 [02-engine.md](02-engine.md) 第 11.1 节。

## 12. 实现状态

| 部分 | 状态 |
|---|---|
| 第 1–9 节的流转 | 已实现 |
| CI 配置 | 有模板（`templates/ci/github-actions.yml`），没有在真实 CI 里运行过 |
| 第 10 节 maintain | 已实现。指标来源的取数命令由项目提供 |
| 第 11 节调度器 | 已实现。启动参数和 hook 行为待接上真实的 Claude Code 后验证 |
