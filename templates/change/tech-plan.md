---
change_id: CHG-0000
spec_sha256: ""          # 起草时所依据的 spec.md 的哈希，由引擎填写
---

# Tech Plan：<标题>

<!-- 本文档由 architect agent 起草，是 dev、test、e2e 三个 agent 的唯一共同依据。
     三者互相看不到对方的产出，所以这里写不清楚的地方，三者一定对不上。
     标题和字段行末尾以 @ 开头的注释是引擎认小节和字段用的标识（docs/design/02-engine.md 第 24 节）：保留原样，不要删、不要改、不要挪到别处。 -->

## 1. 方案概述 <!-- @overview -->

<!-- 用几句话说明整体做法，以及考虑过但没选的方案和原因。 -->

## 2. 契约改动 <!-- @contract-changes -->

<!-- 具体内容在 contracts/ 的 diff 里，这里只做摘要和兼容性说明。 -->

| 文件 | 改动摘要 | 是否向后兼容 |
|---|---|---|
| `contracts/api.openapi.yaml` |  |  |
| `contracts/schema.sql` |  |  |
| `contracts/ui-manifest.yaml` |  |  |

<!-- 没有就写“无”。新增的每一项写明名称和用途。这一项会决定方案是否需要人工审批。 -->

- 新增外部依赖或服务 <!-- @new-dependencies -->：

## 3. 数据迁移与回滚 <!-- @migration-rollback -->

<!-- 契约有不向后兼容的改动，或通道为 critical 时必填。灰度步骤仅 critical 必填。 -->

- 迁移步骤 <!-- @migration-steps -->：
- 回滚步骤 <!-- @rollback-steps -->：
- 回滚后数据是否有损：
- 灰度步骤 <!-- @staged-rollout -->：

## 4. 任务 <!-- @tasks -->

<!-- 每个任务一个三级标题，与 trace.yaml 的 tasks 一一对应。
     可并行的任务，文件范围不能重叠。 -->

### T-01 <名称>

- 执行角色：dev
- 覆盖验收标准：AC-1
- 文件范围：`src/orders/**`
- 依赖：无
- 做什么：
- 完成的定义：

### T-02 <名称>

- 执行角色：test
- 覆盖验收标准：AC-1
- 文件范围：`tests/unit/orders/**`
- 依赖：无
- 做什么：
- 完成的定义：

### T-03 <名称>

- 执行角色：e2e
- 覆盖验收标准：AC-1
- 文件范围：`tests/e2e/orders/**`
- 依赖：无
- 做什么：
- 完成的定义：

## 5. 测试设计 <!-- @test-design -->

<!-- 每个测试一个三级标题，与 trace.yaml 的 tests 一一对应。
     写清输入和预期，写到 test agent 不看实现也能写出来的程度。 -->

### TS-01 <名称>

- 类型：unit
- 验证验收标准：AC-1
- 所属任务：T-02
- 输入：
- 预期：

### TS-02 <名称>

- 类型：e2e
- 验证验收标准：AC-1
- 所属任务：T-03
- 步骤（使用 ui-manifest 中的 testid）：
- 预期：

## 6. 监控 <!-- @monitoring -->

<!-- 每条可度量的 SC 至少一个监控项，与 trace.yaml 的 monitors 一一对应。
     如果需要新增埋点，埋点本身要作为任务列在第 4 节。 -->

| 监控项 | 对应成功标准 | 指标来源 | 目标 | 事故阈值 |
|---|---|---|---|---|
| M-1 | SC-1 |  |  |  |

## 7. 风险 <!-- @risks -->

| 风险 | 可能性 | 影响 | 应对 |
|---|---|---|---|
|  |  |  |  |

<!-- 审查的意见和结论不写在这里：reviewer 用 aipm review comment / resolve / done 提交，architect 用 aipm review request / respond，
     由引擎记录（aipm review show 查看）。审查之后方案、契约或追溯链再改，要重新审查才能出 architect 阶段。 -->
