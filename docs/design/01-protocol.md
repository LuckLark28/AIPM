# 协议层设计

协议层定义仓库里有哪些文件、它们的格式、以及它们之间必须满足的规则。引擎层只是这些规则的执行者。

## 1. 仓库布局

```
aipm.yaml                    # 项目配置：路径、角色权限、阈值
lanes.yaml                   # 通道定义和升级规则
contracts/                   # 系统当前的契约（累积的事实）
  api.openapi.yaml
  schema.sql
  ui-manifest.yaml
changes/
  CHG-0001/
    intent.md
    spec.md
    tech-plan.md
    trace.yaml               # 追溯链
    status.yaml              # 运行状态，只由引擎写
    change-requests/
      CR-001.yaml
signals/                     # 监控报告、反馈、工单的原始记录
candidates/                  # intent 候选池
evals/                       # AI 配置回归任务集
```

契约放在仓库根目录而不是变更目录里：契约是整个系统累积的事实，每个变更在自己的分支上修改它，git diff 就是这次变更对契约的改动。

每个变更对应一个分支 `chg/CHG-0001`。

## 2. 标识符

| 对象 | 格式 | 定义位置 |
|---|---|---|
| 变更 | `CHG-0001` | 目录名 |
| 成功标准 | `SC-1` | `intent.md` |
| 验收标准 | `AC-1` | `spec.md` |
| 任务 | `T-01` | `tech-plan.md` |
| 测试 | `TS-01` | `tech-plan.md` |
| 监控项 | `M-1` | `trace.yaml` |
| 变更请求 | `CR-001` | `change-requests/` |

变更内部用短 ID，跨变更引用时加前缀，如 `CHG-0001:AC-3`。

在 Markdown 里，每个带 ID 的条目用三级标题声明，如 `### SC-1 首周留存`。引擎靠这个标题提取 ID，和 `trace.yaml` 对账。

## 3. 阶段、产物和闸门

| 阶段 | 产物 | 机器闸门（全部通过才能出阶段） | 人工闸门 |
|---|---|---|---|
| plan | `intent.md`，`trace.yaml` 的 `success_criteria` | 四个必答问题都有内容；每条 SC 要么有可度量指标，要么标注 `measurable: false` 并说明原因；“假设”和“待定问题”两节存在 | 按通道 |
| design | `spec.md`，`trace.yaml` 的 `acceptance_criteria` | 每条 SC 至少被一条 AC 覆盖；每条 AC 可判定（有前置条件、操作、预期结果）；待定问题已清空 | 按通道 |
| architect | `tech-plan.md`，`contracts/` 的改动，`trace.yaml` 的 `tasks`、`tests`、`monitors` | 追溯链完整（见第 5 节）；契约文件语法合法；任务的文件范围互不重叠；审查 agent 无未解决的阻断意见；已声明是否新增外部依赖 | critical 固定需要；feature 按条件触发（见 7.0） |
| develop | 代码、测试 | 全部任务完成；全部测试通过；没有未关闭的 CR；每个提交都在任务声明的文件范围内 | 无 |
| deploy | 上线版本 | 回归测试通过；实现与契约一致；通道校验通过；AI 配置有变化时回归通过率达标 | 生产发布确认 |
| maintain | 信号、候选 | 无（持续运行） | 批量审批候选 |

## 4. 状态机

`status.yaml` 记录 `stage`（当前阶段）和 `state`（阶段内状态）。

| state | 含义 |
|---|---|
| `in_progress` | agent 正在工作 |
| `awaiting_approval` | 机器闸门已过，等人审批 |
| `blocked` | 被 CR 或熔断阻塞，等人处理 |
| `done` | 变更已上线并进入监控 |
| `cancelled` | 变更被放弃 |

转移规则：

```
in_progress ──机器闸门通过──┬─ 本阶段有人工闸门 → awaiting_approval ─批准→ 下一阶段 in_progress
                           │                                      └驳回→ 本阶段 in_progress
                           └─ 没有人工闸门 → 下一阶段 in_progress

in_progress ──L3/L4 的 CR 被提出，或熔断触发──→ blocked
blocked ──CR 被裁决──→ 回到 CR 指定的阶段 in_progress
deploy 完成 ──→ done
```

**审批绑定文件内容**。每条审批记录保存被审批文件的 sha256。文件在审批后被改动，且没有对应的已批准 CR，闸门就判失败。这样“先批准再偷改”在机制上不成立。

`status.yaml` 只由引擎写。agent 和人都不直接编辑它。

## 5. 追溯链

`trace.yaml` 是整个系统的核心数据。它在三个阶段被逐步填充：

| 阶段 | 填充的部分 |
|---|---|
| plan | `success_criteria` |
| design | `acceptance_criteria` |
| architect | `tasks`、`tests`、`monitors` |

architect 阶段出口的完整性规则：

1. 每条 SC 至少被一条 AC 的 `satisfies` 引用。
2. 每条 AC 至少被一个 dev 任务的 `covers` 引用，且至少被一个测试的 `verifies` 引用。
3. 每条 `measurable: true` 的 SC 至少有一个监控项的 `measures` 指向它。
4. 每个任务、测试都至少关联一条 AC。没有关联的任务说明方案里有需求之外的东西，要么删掉，要么回 design 补 AC。
5. `intent.md`、`spec.md`、`tech-plan.md` 里的 ID 集合与 `trace.yaml` 完全一致。
6. 任务依赖无环。

第 3 条让循环闭合：intent 里定的成功标准，上线后一定有监控项在看它。

## 6. 契约

| 文件 | 内容 | 谁用 |
|---|---|---|
| `contracts/api.openapi.yaml` | 接口路径、参数、响应、错误码 | dev 照它实现，test 照它写接口测试 |
| `contracts/schema.sql` | 表、字段、索引、约束 | dev 照它写数据访问，迁移文件由工具从它生成 |
| `contracts/ui-manifest.yaml` | 页面、路由、可交互元素的 testid | dev 照它给元素打标，e2e 只用这些 testid 定位 |

规则：

- 契约只在 architect 阶段被修改。develop 阶段对所有 agent 只读。
- develop 阶段要改契约，走 L2 变更请求。
- CLAUDE.md 和 SKILL.md 写“怎么命名”的规则；契约写具体的名字。两者不混。
- 迁移文件不手写：由确定性工具对比 `schema.sql` 新旧版本生成。已有的迁移文件对所有 agent 只读。

## 7. 通道

通道在 `lanes.yaml` 里定义。四条通道按流程从轻到重排列：

| 通道 | 适用 | 经过的阶段 | 人工闸门 | 硬限制 |
|---|---|---|---|---|
| hotfix | 线上故障，且回滚解决不了 | develop → deploy | 生产发布 | 不改契约；不加迁移；必须带一个能复现故障的回归测试；改动规模有上限 |
| minor | 恢复 spec 已定义的行为、文案、配置、重构、依赖升级 | plan（简版）→ architect → develop → deploy | architect 出口 1 次，合并审 intent 和 plan；生产发布 | 不改契约；不新增验收标准 |
| feature | 改变用户可见行为 | 全部 | plan、design、生产发布；architect 按条件触发 | 无 |
| critical | 涉及认证、支付、数据迁移、合规 | 全部 | plan、design、architect、生产发布 | 必须有回滚方案；灰度发布 |

### 7.0 技术方案的条件审批

feature 通道的技术方案不是一律要人审，也不是一律不审。architect 阶段的机器闸门通过后，引擎逐条判定 `lanes.yaml` 里的 `conditional_gates`，命中任何一条就转为等待人工审批，并记录命中的原因；一条都没命中则自动进入 develop。

| 条件 | 判定依据 | 为什么要人看 |
|---|---|---|
| 修改了契约 | 相对主干分叉点，`contracts/` 下有文件改动（含未提交的） | 契约是三个 agent 的共同依据，也是对外的承诺 |
| 有不向后兼容的改动 | tech-plan“契约改动”表里有“否” | 涉及数据迁移和回滚 |
| 引入新的外部依赖或服务 | tech-plan 的“新增外部依赖或服务”不是“无” | 带来成本、安全和运维负担 |
| 方案规模较大 | 任务数超过阈值（起步值 8） | 规模大的方案更可能应该拆分 |

规则：

- 判定不了的情况按命中处理。例如不在 git 仓库里无法知道契约是否改动，或规则里写了引擎不认识的条件。
- 一条规则里写多个条件，表示要同时命中。
- 第一条依据实际改动，后两条依据方案里的声明。声明由两处核对：`A6` 要求必须填写依赖声明；`V6` 在 develop 阶段检查，声明“无新增依赖”时依赖清单文件不能被改动。
- 审批人应该是懂技术的负责人，不一定是提需求的人。审批时重点看：契约的改动、迁移和回滚方案、AI 做的假设、审查 agent 的意见。
- 这些条件是起步值。如果连续多个变更在 develop 阶段都没有出现 L2 及以上的变更请求，可以收窄条件；反之应当放宽到一律人审。

### 7.1 通道怎么定

1. 变更创建时，分流 agent 根据入口信息建议一条通道，写入 `status.yaml`。
2. 之后的每次提交，CI 根据实际 diff 套用 `lanes.yaml` 的升级规则。
3. **只升不降**。规则判定需要更重的通道时自动升级；降级只能由人手动操作并留下理由。
4. 升级后，变更回到新通道要求的最早一个未完成阶段，补齐文档和审批。

### 7.2 bug 怎么归类

| 情况 | 通道 |
|---|---|
| 线上故障正在发生 | 先回滚；回滚无效才走 hotfix |
| 实现偏离了已有的 AC | minor，intent 里引用被违反的 AC |
| AC 本身是错的或缺失 | feature，因为这是在改产品行为 |

### 7.3 hotfix 的事后义务

hotfix 上线后，引擎自动起草一份复盘 intent 进入候选池，内容包括根因、临时修复做了什么、是否需要正式修复。超过 `aipm.yaml` 里的时限（起步值 48 小时）没有被人处理，该项目不能再开新的 hotfix。

## 8. 变更请求（CR）

### 8.1 基本规则

develop 阶段的 agent 对 `intent.md`、`spec.md`、`tech-plan.md`、`contracts/`、`trace.yaml` 全部只读。它们向上游唯一能做的写操作是在 `change-requests/` 下新建一个 CR 文件。

CR 必须包含：谁提的、阻塞了哪些任务、要改哪一层、主张是什么、证据（引用具体条款）、建议怎么改。

### 8.2 级别

级别由 CR 的 `target` 字段决定，`target` 由引擎根据建议改动涉及的文件核对，agent 不能自报低级别。

| target | 级别 | 谁裁决 | 人工审批 | 被采纳后的影响 |
|---|---|---|---|---|
| `test` | 争议 | 仲裁 agent | 不需要，除非升级 | 见第 9 节 |
| `tech-plan` | L1 | architect agent 修改，审查 agent 复核 | 不需要 | 被阻塞的任务重置 |
| `contract` | L2 | architect agent 修改，审查 agent 复核 | 向后兼容不需要；破坏性变更需要 | 引用该契约条目的任务和测试全部重置 |
| `spec` | L3 | 人 | 需要 | 变更回到 design；受影响 AC 关联的任务和测试作废 |
| `intent` | L4 | 人 | 需要 | 变更回到 plan |

“向后兼容”的判定是确定性的：只新增可选字段、新增接口、新增可空列算兼容；删除、改名、改类型、加必填都算破坏性。

### 8.3 生命周期

```
open → under_review → accepted → applied
                    └→ rejected
```

- `open`：已提出，阻塞的任务挂起，无关任务继续。
- `accepted`：裁决方同意修改。
- `applied`：上游文档已改完并重新通过了该阶段的机器闸门。这时被阻塞的任务才解除。
- `rejected`：必须写理由。提出方的任务恢复，按原文档继续。

### 8.4 熔断

一个变更累计的 L2 及以上 CR 超过阈值（起步值 3 个），变更进入 `blocked`，整体退回 architect 阶段重做 tech-plan。频繁改契约说明方案本身有问题，逐个打补丁只会越改越乱。

## 9. 测试失败的仲裁

1. 测试失败，dev agent 修复，只能改实现代码。同一个测试最多尝试 N 次（起步值 3）。
2. 次数用完，或 dev agent 认为测试本身有错，提一个 `target: test` 的 CR。证据必须引用 spec 或契约的具体条款。
3. 仲裁 agent 在全新上下文里裁决。它能看到的只有：spec、契约、被争议的测试、CR。它看不到实现代码，这样它只能对照规格判断，不会替现有实现找理由。
4. 裁决结果：

| 裁决 | 后续 |
|---|---|
| 代码错 | 退回 dev agent，重试次数重置一次；再用完就转人工 |
| 测试错 | 交给写这个测试的 agent 修改。dev agent 始终不改测试 |
| 规格有歧义 | 仲裁 agent 把 CR 改写为 L1/L2/L3 中对应的级别，按第 8 节处理 |

5. 同一个测试被争议第二次，或仲裁 agent 给不出裁决，转人工。

## 10. 人工审批的内容

`intent.md` 和 `spec.md` 的模板里有两个必填小节：

- **AI 做的假设**：用户没明说、AI 自己补上的决定。每条写明假设内容和如果假设不成立会影响什么。
- **待定问题**：AI 判断必须由人回答的问题。

审批时人只需要逐条确认假设、回答待定问题。待定问题没清空，机器闸门不放行。

## 11. 信号和候选

```
signals/   原始输入，按来源分：监控报告、用户反馈、客服工单、事故记录
candidates/ 由信号整理出的 intent 草稿
```

- 监控报告由确定性脚本生成，内容是 `trace.yaml` 里每个监控项的当前值和目标值的对比。
- 突破 SLO 阈值的信号是事故，不进候选池，直接触发回滚或 hotfix。
- 其余信号由 AI 整理成候选：先和已有候选、进行中的变更去重，能合并的合并，然后按影响面排序。
- 每个候选都记录它来自哪些信号。
- 人定期批量处理候选池：批准的转成一个新变更进入 plan，否决的写明理由，避免同样的候选再次生成。
