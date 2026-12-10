// 项目级的事项（没有所属的需求：项目级的问题、提醒、事故）。问题在这里回答（aipm answer SIG-…），提醒和误报在这里忽略（aipm signal dismiss）。
import { useState } from "react";
import type { InboxItem } from "../engine/types";
import type { Actions } from "../hooks/useActions";
import { argv, dialogArgs, dialogFor, type ActionId, type DialogSpec } from "../model/actions";
import { buildItemCard } from "../model/card";
import ActionCard from "./ActionCard";
import Dialog from "./Dialog";
import { ResultBox } from "./setup/parts";

const NO_CHANGE = { change_id: "", stage: "", suspended: false } as never; // 这几个确认框不看需求

export default function ItemView({ item, itemKey, actions }: { item: InboxItem | null; itemKey: string; actions: Actions }) {
  const [dialog, setDialog] = useState<DialogSpec | null>(null);
  const scope = `item:${itemKey}`;
  if (!item)
    return (
      <>
        <div className="placeholder">这件事已经处理完了。</div>
        <ResultBox scope={actions.state(scope)} onDismiss={() => actions.dismiss(scope)} />
      </>
    );
  const card = buildItemCard(item);
  function onAction(id: ActionId, text?: string) {
    const qid = item?.detail?.question_id as string | undefined;
    if (id === "answer" && qid && text) void actions.run(scope, "发送回答", argv.answer(null, qid, text));
    else if (id === "dismiss") setDialog(dialogFor("dismiss", NO_CHANGE, { item }));
  }
  return (
    <>
      <header className="page-head">
        <h1>{item.title}</h1>
        <p className="small muted">项目级的事项，不属于哪个需求</p>
      </header>
      <ActionCard card={card} commands={item.commands} scope={actions.state(scope)} onAction={onAction} onDismiss={() => actions.dismiss(scope)} />
      {dialog && (
        <Dialog
          spec={dialog}
          toArgs={(text, choice) => dialogArgs(dialog, NO_CHANGE, text, choice, { signal: item.detail?.signal ?? null })}
          onCancel={() => setDialog(null)}
          onConfirm={(args) => {
            setDialog(null);
            void actions.run(scope, card.actions.find((a) => a.id === dialog.action)?.label ?? dialog.confirm, args);
          }}
        />
      )}
    </>
  );
}
