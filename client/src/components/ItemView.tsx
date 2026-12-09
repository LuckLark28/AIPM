// 项目级的事项（没有所属的需求：项目级的问题、提醒、逾期的复盘等）。
import type { InboxItem } from "../engine/types";
import { buildItemCard } from "../model/card";
import ActionCard from "./ActionCard";

export default function ItemView({ item }: { item: InboxItem | null }) {
  if (!item) return <div className="placeholder">这件事已经处理完了。</div>;
  return (
    <>
      <header className="page-head">
        <h1>{item.title}</h1>
        <p className="small muted">项目级的事项，不属于哪个需求</p>
      </header>
      <ActionCard card={buildItemCard(item)} commands={item.commands} />
    </>
  );
}
