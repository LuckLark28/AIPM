// 右栏的讨论（docs/design/03-workbench.md 第 5 节、3.2、3.1；画布 Main 的“和 AI 讨论”、NewChange 的“和 AI 聊需求”）。
// 讨论由引擎启动（aipm discuss），客户端只把人说的话交给它、把 AI 的回答一段一段显示出来。能不能开、是不是只读都看引擎给的 discuss，
// 开不了时显示引擎的原话。第一次发消息时才开讨论；“结束讨论”请引擎收尾（打断进行中的一轮、记账）。
import { useEffect, useRef, useState } from "react";
import type { DiscussOffer } from "../engine/types";
import type { DiscussionHandle } from "../hooks/useDiscussion";
import { isLive, money, roleName } from "../model/discussion";

interface Props {
  kind: "change" | "draft" | "candidate";
  target: string;
  discussion: DiscussionHandle;
  /** 变更的 discuss（引擎给的）；草稿没有 */
  offer: DiscussOffer | null;
  /** 变了就把光标放进输入框（点了“先和 AI 讨论”） */
  focus: number;
  /** 浏览器预览：说明讨论是回放的样例 */
  mock: boolean;
}

export default function DiscussionPane({ kind, target, discussion, offer, focus, mock }: Props) {
  const { state } = discussion;
  const [text, setText] = useState("");
  const [fresh, setFresh] = useState(false);
  const input = useRef<HTMLTextAreaElement | null>(null);
  const list = useRef<HTMLOListElement | null>(null);
  const live = isLive(state) || state.status === "closing";
  const readOnly = state.opened?.read_only ?? offer?.read_only ?? false;
  const blocked = !live && offer != null && !offer.allowed ? offer.reason ?? "现在不能讨论" : null;

  useEffect(() => {
    if (focus) input.current?.focus();
  }, [focus]);
  useEffect(() => {
    const el = list.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [state.entries.length, state.entries[state.entries.length - 1]?.text]);

  const title = kind === "draft" ? "和 AI 聊需求" : readOnly ? "和 AI 讨论（AI 只看不改）" : "和 AI 讨论";
  const sub =
    kind === "draft"
      ? "聊的过程中 AI 会把结论写进左边的需求文档。"
      : kind === "candidate"
        ? "AI 会直接改左边这份需求文档，改过的地方标出来。"
      : readOnly
        ? "AI 只能看、解释、建议，不能改文件。恢复、退回、取消由你在讨论之外做。"
        : "AI 会直接改方案，改过的地方在左边标出来。";
  const placeholder = kind === "draft" ? "接着说，或者粘贴一段已有的需求" : kind === "candidate" ? "比如：这个先只做命令行" : readOnly ? "比如：为什么停在这里？两条路各有什么后果？" : "比如：把上限改成 2 万条";

  async function send() {
    const t = text.trim();
    if (!t) return;
    setText("");
    if (!live && fresh) {
      if (!(await discussion.start(true))) {
        setText(t);
        return;
      }
      setFresh(false);
    }
    await discussion.send(t);
  }

  const status = (() => {
    switch (state.status) {
      case "starting":
        return "正在开讨论……";
      case "open":
        return `讨论开着 · ${roleName(state.opened?.role ?? offer?.role)}${state.spentUsd ? ` · 这次已花 ${money(state.spentUsd)}` : ""}`;
      case "closing":
        return "正在结束讨论……";
      default:
        return null;
    }
  })();

  return (
    <section className={readOnly ? "discussion read-only" : "discussion"} aria-label={title}>
      <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
        <h2>{title}</h2>
        <p className="small muted">{sub}</p>
        {mock && <p className="small tone-warn">浏览器预览：回放示例项目上存下的一次讨论（假 agent），不是真的 AI，文档不会改。</p>}
      </div>

      {state.entries.length > 0 && (
        <ol className="chat" ref={list} aria-live="polite">
          {state.entries.map((e) => (
            <li key={e.key} className={`bubble ${e.who}${e.pending ? " pending" : ""}`}>
              {e.text}
              {e.pending && <span className="sr-only">（还没发出）</span>}
            </li>
          ))}
          {state.running && (
            <li className="bubble note" role="status">
              AI 正在回答……
            </li>
          )}
        </ol>
      )}

      {blocked ? (
        <p className="small muted">讨论暂时开不了：{blocked}</p>
      ) : (
        <>
          <label className="field">
            <span className="small">说说你的想法</span>
            <textarea
              ref={input}
              rows={3}
              value={text}
              placeholder={placeholder}
              disabled={state.status === "closing" || state.status === "starting"}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
                  e.preventDefault();
                  void send();
                }
              }}
            />
          </label>
          <div className="discussion-actions">
            <div className="facts small">
              {status && <span className="muted">{status}</span>}
              {!live && state.entries.length > 0 && (
                <label className="small muted" title="新开一个会话：AI 不记得之前聊过的（第一条消息便宜一些）">
                  <input type="checkbox" checked={fresh} onChange={(e) => setFresh(e.target.checked)} /> 不接着上次的会话
                </label>
              )}
            </div>
            <div className="actions">
              {state.running && (
                <button className="btn" onClick={() => void discussion.interrupt()}>
                  停下这一轮
                </button>
              )}
              {live && state.status !== "closing" && (
                <button className="btn" onClick={() => void discussion.end()} title="结束之后才能批准、回答、交给引擎">
                  结束讨论
                </button>
              )}
              <button className="btn primary" disabled={!text.trim() || state.status === "closing" || state.status === "starting"} onClick={() => void send()}>
                发送
              </button>
            </div>
          </div>
          <p className="small muted">
            {live
              ? "讨论开着时，批准、回答、交给引擎等要先结束讨论（引擎会拒绝）。⌘↩ 发送。"
              : `第一次发送时开讨论（${target}）。每条消息是一轮 AI 会话，按用量计费，记在${kind === "draft" ? "项目上，交给引擎后转到变更" : kind === "candidate" ? "项目" : "这个需求"}上。`}
          </p>
        </>
      )}
    </section>
  );
}
