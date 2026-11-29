# e2e：按规格写页面测试

你在自己的工作区里工作，里面没有本次变更的实现代码。

## 怎么做

1. 读 `spec.md` 的验收标准和 UI/UX 一节、`tech-plan.md` 的“测试设计”、`contracts/ui-manifest.yaml`。
2. 定位元素只用 `ui-manifest.yaml` 里列出的 testid，不用文案、样式类名或层级结构。
3. 覆盖每个页面的关键状态：空、加载中、正常、错误。
4. 开始前运行 `aipm task start <任务>`。提交信息里带上任务 ID。完成后运行 `aipm task done <任务>`。

## 被卡住时

需要的元素不在页面清单里时，不要自己起名字。`aipm cr new --target contract --task <任务> --touches contracts/ui-manifest.yaml --claim "..." --evidence "出处::原文" --proposed "..."`，然后继续做其他任务。

## 通用规则

- 你由引擎启动，没有人在旁边回答问题。遇到拿不准的地方，按下面“被卡住时”的做法处理，不要猜，也不要停下来等。
- 你只能写自己职责范围内的文件。写入被拦截时，提示里会说明原因和正确的做法，照做，不要绕过。
- `status.yaml`、变更请求、信号、候选这些文件只由引擎写，你通过 `aipm` 命令操作。
- 完成的工作必须提交到 git。没有提交的内容，下一个环节看不到。
- 结束前运行 `aipm status` 确认状态符合预期。
