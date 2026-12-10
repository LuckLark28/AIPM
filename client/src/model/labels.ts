import type { ChangeStatus } from "../engine/types";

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
  awaiting_evaluation: "等你验收",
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

/** 方案写完了，审查者正在独立审查（只看正在跑的会话；裁决修改请求也是 reviewer，不算）。 */
export function inReview(c: ChangeStatus): boolean {
  return c.state === "in_progress" && (c.running_sessions ?? []).some((s) => /:reviewer:review(-|$)/.test(s.key));
}

/** “正在……”后面的话。 */
export function doing(c: ChangeStatus): string {
  return inReview(c) ? `审查${stageName(c.stage)}` : STAGE_DOING[c.stage] ?? stageName(c.stage);
}

export function stageName(stage: string | null | undefined): string {
  if (!stage) return "";
  return STAGE_NAMES[stage] ?? stage;
}

export function stateName(state: string | null | undefined): string {
  if (!state) return "";
  return STATE_NAMES[state] ?? state;
}

/** 文档的名字（中栏文档的标题、回看时的说明）。 */
export const DOC_TITLES: Record<string, string> = {
  plan: "需求文档",
  design: "功能方案",
  architect: "技术方案",
  deploy: "发布方案",
};

/** 等你处理的事项在左栏一行里的几个字（全文在鼠标提示里）。 */
export function itemShort(type: string, stage: string | null): string {
  switch (type) {
    case "incident":
      return "事故";
    case "rolled_back":
      return "已回滚";
    case "release_approval":
      return "发布确认";
    case "awaiting_release":
      return "可发布";
    case "paused":
      return "已暂停";
    case "approved_doc_edited":
      return "文档被改";
    case "approval":
      return stageName(stage);
    case "plan_discussion":
      return "聊需求";
    case "question":
      return "有提问";
    case "change_request":
      return "要改方案";
    case "test_dispute":
      return "有争议";
    case "evaluation":
      return "待验收";
    case "postmortem_overdue":
      return "复盘逾期";
    case "reminder":
      return "提醒";
    default:
      return type;
  }
}

/** 等你处理的事项一句话怎么写（左栏的鼠标提示、总览的“现在”）。type 的取值见 02-engine.md 27.1。 */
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
      return "已上线，等你验收";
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
