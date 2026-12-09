// 界面上的用词（docs/design/03-workbench.md 第 12 节：比设计文档更口语）。只是名字的翻译，不含规则。

export const STAGE_NAMES: Record<string, string> = {
  plan: "需求",
  design: "功能方案",
  architect: "技术方案",
  develop: "开发",
  deploy: "发布",
  maintain: "上线观察",
};

export const STATE_NAMES: Record<string, string> = {
  in_progress: "AI 在做",
  awaiting_approval: "等你批准",
  awaiting_release: "等你执行发布",
  awaiting_evaluation: "等你评估",
  blocked: "暂停",
  done: "已完成",
  cancelled: "已废弃",
};

/** AI 在做的时候怎么说（“AI 正在写功能方案”）。 */
export const STAGE_DOING: Record<string, string> = {
  plan: "写需求文档",
  design: "写功能方案",
  architect: "写技术方案",
  develop: "开发",
  deploy: "准备发布",
  maintain: "观察线上数据",
};

export function stageName(stage: string | null | undefined): string {
  if (!stage) return "";
  return STAGE_NAMES[stage] ?? stage;
}

export function stateName(state: string | null | undefined): string {
  if (!state) return "";
  return STATE_NAMES[state] ?? state;
}

/**
 * 每个阶段的文档文件名。
 *
 * 引擎的输出里没有“这个阶段的文档是哪个文件”（缺口，见 client/README.md）：status 的 approvals 只给出已批准阶段的 artifact，
 * 没批准过的阶段（AI 正在写、还没走到人工闸门的）没有。这里沿用引擎里 gates.STAGE_ARTIFACTS 的对应关系，
 * 等引擎在 status --json 里给出文档路径之后换掉。
 */
export const STAGE_DOCS: Record<string, string> = {
  plan: "intent.md",
  design: "spec.md",
  architect: "tech-plan.md",
  deploy: "deploy-plan.yaml",
};

/** 文档的名字（中栏文档的标题、回看时的说明）。 */
export const DOC_TITLES: Record<string, string> = {
  plan: "需求文档",
  design: "功能方案",
  architect: "技术方案",
  deploy: "发布方案",
};

/** 等你处理的事项在左栏的第二行怎么写。type 的取值见 02-engine.md 27.1。 */
export function itemSubtitle(type: string, stage: string | null): string {
  switch (type) {
    case "incident":
      return "事故";
    case "rolled_back":
      return "已回滚，等你决定";
    case "release_approval":
      return "发布等你确认";
    case "awaiting_release":
      return "等你执行发布";
    case "paused":
      return "暂停了，等你决定";
    case "approved_doc_edited":
      return "已批准的文档被改了";
    case "approval":
      return `${stageName(stage)}等你批准`;
    case "plan_discussion":
      return "需求等你和 AI 聊";
    case "question":
      return "AI 有问题问你";
    case "change_request":
      return "修改请求等你裁决";
    case "test_dispute":
      return "测试争议等你裁决";
    case "evaluation":
      return "上线评估等你记录";
    case "postmortem_overdue":
      return "复盘逾期";
    case "candidate":
      return "新需求建议";
    case "reminder":
      return "提醒";
    default:
      return type;
  }
}

/** 卡片上这一步的按钮（这一批都不可点）。最后一个是主按钮。 */
export function itemActions(type: string): string[] {
  switch (type) {
    case "approval":
      return ["退回修改", "批准"];
    case "release_approval":
      return ["退回修改", "批准发布"];
    case "awaiting_release":
      return ["撤回确认", "执行发布"];
    case "paused":
    case "rolled_back":
      return ["退回", "恢复"];
    case "approved_doc_edited":
      return ["退回", "恢复"];
    case "plan_discussion":
      return ["提交并批准"];
    case "question":
      return ["这需要改方案", "发送回答"];
    case "change_request":
      return ["不同意", "同意"];
    case "test_dispute":
      return ["给出裁决"];
    case "evaluation":
      return ["记录评估"];
    case "candidate":
    case "postmortem_overdue":
      return ["否决", "合并", "批准"];
    case "reminder":
      return ["忽略"];
    default:
      return [];
  }
}

export const NEXT_BATCH = "下一批实现";
