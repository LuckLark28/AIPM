// 测试用：真实引擎在示例项目上的输出（src/mock/fixtures，client/scripts/make_fixtures.py 生成）
import inboxJson from "../mock/fixtures/inbox.json";
import statusJson from "../mock/fixtures/status-all.json";
import draftsJson from "../mock/fixtures/draft-list.json";
import filesJson from "../mock/fixtures/files.json";
import history2 from "../mock/fixtures/history-CHG-0002.json";
import history1 from "../mock/fixtures/history-CHG-0001.json";
import check2 from "../mock/fixtures/check-CHG-0002.json";
import questions2 from "../mock/fixtures/open-questions-CHG-0002.json";
import sheet1 from "../mock/fixtures/deploy-show-CHG-0001.json";
import type { ChangeStatus, CheckOutput, Draft, History, Inbox, OpenQuestionList, ReleaseSheet } from "../engine/types";

export const inbox = inboxJson as unknown as Inbox;
export const changes = (statusJson as unknown as { changes: ChangeStatus[] }).changes;
export const drafts = (draftsJson as unknown as { drafts: Draft[] }).drafts;
export const files = filesJson as Record<string, string>;
export const historyOf: Record<string, History> = {
  "CHG-0001": history1 as unknown as History,
  "CHG-0002": history2 as unknown as History,
};
export const change = (id: string) => changes.find((c) => c.change_id === id)!;
export const checkOf: Record<string, CheckOutput> = { "CHG-0002": check2 as unknown as CheckOutput };
export const openQuestionsOf: Record<string, OpenQuestionList> = { "CHG-0002": questions2 as unknown as OpenQuestionList };
/** 已经上线的 CHG-0001 的发布审核单 */
export const liveSheet = sheet1 as unknown as ReleaseSheet;
