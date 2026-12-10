// 要你在几条路里选一条的事（暂停、已回滚、测试争议）：办法、会怎样、按钮排成一行一行。“会怎样”就是确认框里的那几句，点了照样先出确认框。
// 修改请求、AI 的提问也在内容里写明选了之后会怎样。
import type { ChangeStatus } from "../engine/types";
import { dialogFor, VERDICTS, type ActionId } from "./actions";
import type { CardAction, CardModel } from "./card";

export interface OptionRow {
  name: string;
  after: string;
  /** 按钮；null 时按钮在操作栏里，这里只说明 */
  action: CardAction | null;
}

export interface CardOptions {
  title: string;
  rows: OptionRow[];
}

const NAMES: Partial<Record<ActionId, string>> = { regress: "退回到更早的阶段", resume: "让 AI 接着做", "retry-release": "再发布一次" };

export function cardOptions(card: CardModel, c: ChangeStatus): CardOptions | null {
  const item = card.item;
  const after = (id: ActionId) => dialogFor(id, c, { item, crTarget: item?.detail?.target ?? null })?.lines.join("") ?? "";
  switch (card.kind) {
    case "paused":
    case "rolled_back":
      return {
        title: "你可以这样处理",
        rows: [
          ...card.actions.map((a) => ({ name: NAMES[a.id] ?? a.label, after: after(a.id), action: a })),
          { name: "不做了", after: after("cancel"), action: { id: "cancel", label: "废弃…", primary: false, disabled: null } },
        ],
      };
    case "test_dispute":
      return {
        title: "你来裁决",
        rows: card.actions.map((a) => ({ name: a.label, after: VERDICTS[a.id as keyof typeof VERDICTS].after(String(item?.detail?.disputed_test ?? "这个测试")), action: { ...a, label: a.label } })),
      };
    case "change_request":
      return { title: "你决定之后", rows: [...card.actions].reverse().map((a) => ({ name: a.label, after: after(a.id), action: null })) };
    case "question": {
      const a = card.actions.find((x) => x.id === "needs-plan-change");
      return a
        ? { title: "如果其实是方案要改", rows: [{ name: "让 AI 提修改请求", after: "你的回答会让做出来的东西和方案不一样时，用这个。方案改了，测试和审查才会按新的来。", action: a }] }
        : null;
    }
    default:
      return null;
  }
}

/** 按钮已经排在内容里的，操作栏不再重复。 */
export function barActions(card: CardModel, options: CardOptions | null): CardAction[] {
  const placed = new Set(options?.rows.flatMap((r) => (r.action ? [r.action.id] : [])));
  return card.actions.filter((a) => !placed.has(a.id));
}
