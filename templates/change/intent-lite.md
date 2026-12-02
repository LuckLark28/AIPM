---
change_id: CHG-0000
title: 一句话说明这个变更
origin: human            # human | metrics | feedback | ticket | incident | postmortem
origin_refs: []
---

# Intent（简版）：<标题>

<!-- 仅用于 minor 通道。与 tech-plan 一起在 architect 出口合并审批。
     标题和字段行末尾以 @ 开头的注释是引擎认小节和字段用的标识（docs/design/02-engine.md 第 24 节）：保留原样，不要删、不要改、不要挪到别处。 -->

## 1. 问题 <!-- @problem -->

<!-- 现在的行为是什么，应该是什么。 -->

## 2. 依据 <!-- @basis -->

<!-- 二选一：
  - 实现偏离了已有的验收标准：写出被违反的 AC，如 CHG-0012:AC-3
  - 不改变用户可见行为：说明属于哪类（文案、配置、重构、依赖升级） -->

## 3. 成功标准 <!-- @success-criteria -->

### SC-1 <名称>

- 表述 <!-- @statement -->：
- 是否可度量：否
- 原因：以被引用的验收标准对应的测试通过为准

## 4. 确认不触及 <!-- @lite-confirm -->

<!-- 以下任何一项不成立，变更会被自动升级到 feature 通道。 -->

- [ ] 不修改 `contracts/`
- [ ] 不新增验收标准
- [ ] 不涉及认证、支付、数据迁移、合规相关路径

## 5. AI 做的假设 <!-- @assumptions -->

| # | 假设 | 如果不成立会影响什么 |
|---|---|---|
| 1 |  |  |
