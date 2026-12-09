// 项目级的事项（没有所属的需求：项目级的问题、提醒、逾期的复盘等）。项目级的问题可以在这里回答（aipm answer SIG-…）。
import type { InboxItem } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import { argv, type ActionId } from "../model/actions";
import { buildItemCard } from "../model/card";
import ActionCard from "./ActionCard";

export default function ItemView({ item, actions }: { item: InboxItem | null; actions: Actions }) {
  if (!item) return <div className="placeholder">这件事已经处理完了。</div>;
  const card = buildItemCard(item);
  const scope = `item:${item.key}`;
  function onAction(id: ActionId, text?: string) {
    const qid = item?.detail?.question_id as string | undefined;
    if (id === "answer" && qid && text) void actions.run(scope, "发送回答", argv.answer(null, qid, text));
  }
  return (
    <>
      <header className="page-head">
        <h1>{item.title}</h1>
        <p className="small muted">项目级的事项，不属于哪个需求</p>
      </header>
      <ActionCard card={card} commands={item.commands} scope={actions.state(scope)} onAction={onAction} onDismiss={() => actions.dismiss(scope)} />
    </>
  );
}
