// “＋ 新建需求”（docs/design/03-workbench.md 3.1）：引擎这时不建变更，只建一份草稿（aipm draft new），然后和 AI 聊。
// 两种来源：直接描述需求（作为第一条消息发给 AI），或者上传一份已有的需求文档（AI 整理成 intent.md 的格式）。
// 通道先按 feature 放模板（minor 是简版），AI 聊完会给建议，交给引擎时还能改（3.4）。
import { useEffect, useRef, useState } from "react";
import { engineSays, type EngineApi } from "../engine/api";
import type { RequirementFile } from "../engine/types";
import type { ScopeState } from "../hooks/useActions";
import { DRAFT_LANES, draftArgv, LANE_NOTES, type DraftLane } from "../model/actions";
import { uploadMessage } from "../model/discussion";

export interface NewDraft {
  args: string[];
  /** 建好之后发给 AI 的第一条消息 */
  first: string;
}

interface Props {
  engine: EngineApi;
  scope: ScopeState;
  onCreate: (d: NewDraft) => void;
  onCancel: () => void;
}

export default function NewDraftDialog({ engine, scope, onCreate, onCancel }: Props) {
  const [title, setTitle] = useState("");
  const [source, setSource] = useState<"describe" | "upload">("describe");
  const [words, setWords] = useState("");
  const [file, setFile] = useState<RequirementFile | null>(null);
  const [pickError, setPickError] = useState<string | null>(null);
  const [lane, setLane] = useState<DraftLane>("feature");
  const first = useRef<HTMLInputElement | null>(null);
  const busy = scope.running != null;

  const cancel = useRef(onCancel);
  cancel.current = onCancel;
  useEffect(() => {
    first.current?.focus();
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && cancel.current();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  async function pick() {
    setPickError(null);
    try {
      const f = await engine.pickRequirementFile();
      if (f) {
        setFile(f);
        if (!title.trim()) setTitle(f.name.replace(/\.(md|markdown|txt)$/i, "").replace(/（.*）$/, ""));
      }
    } catch (e) {
      setPickError(engineSays(e));
    }
  }

  const args = draftArgv.create(title, lane);
  const firstMessage = source === "upload" ? (file ? uploadMessage(file.name, file.text, words) : null) : words.trim() || null;
  const ok = args && firstMessage && !busy;

  return (
    <div className="overlay" onMouseDown={(e) => e.target === e.currentTarget && !busy && onCancel()}>
      <div className="dialog wide" role="dialog" aria-modal="true" aria-labelledby="new-draft-title">
        <h2 id="new-draft-title">新建需求</h2>
        <p className="small muted">先建一份草稿，和 AI 把需求聊清楚；这时还不建变更、不占变更号。聊完在草稿页“创建并批准”交给引擎。</p>
        <label className="field">
          <span className="small">标题（一行）</span>
          <input ref={first} className="text-input" type="text" value={title} maxLength={200} placeholder="比如：导出词频统计为 CSV" onChange={(e) => setTitle(e.target.value)} />
        </label>
        <fieldset className="choices">
          <legend className="small">需求从哪里来</legend>
          <label className={source === "describe" ? "choice on" : "choice"}>
            <input type="radio" name="draft-source" checked={source === "describe"} onChange={() => setSource("describe")} />
            直接描述，和 AI 多轮讨论
          </label>
          <label className={source === "upload" ? "choice on" : "choice"}>
            <input type="radio" name="draft-source" checked={source === "upload"} onChange={() => setSource("upload")} />
            上传一份已经讨论过的需求文档，AI 整理成需求文档的格式
          </label>
        </fieldset>
        {source === "upload" && (
          <div className="draft-source">
            <button className="btn" onClick={() => void pick()}>
              {file ? "换一份" : "选文件……"}
            </button>
            <span className="small muted" style={{ alignSelf: "center" }}>
              {file ? `${file.name}（${file.text.length.toLocaleString("en-US")} 字）` : "Markdown 或纯文本，256 KB 以内"}
            </span>
          </div>
        )}
        {pickError && <p className="small check-bad">{pickError}</p>}
        <label className="field">
          <span className="small">{source === "upload" ? "补充说明（可以不写）" : "说说你想要什么"}</span>
          <textarea
            rows={source === "upload" ? 2 : 5}
            value={words}
            placeholder={source === "upload" ? "比如：第 3 节的范围先不做" : "谁遇到了什么问题，希望变成什么样。说不清的地方 AI 会问你"}
            onChange={(e) => setWords(e.target.value)}
          />
        </label>
        <fieldset className="choices">
          <legend className="small">先按哪条通道放模板（AI 聊完会给建议，交给引擎时还能改）</legend>
          {DRAFT_LANES.map((l) => (
            <label key={l} className={lane === l ? "choice on" : "choice"}>
              <input type="radio" name="draft-lane" checked={lane === l} onChange={() => setLane(l)} />
              {LANE_NOTES[l]}
            </label>
          ))}
        </fieldset>
        {scope.result && scope.result.tone !== "ok" && (
          <div className={`result ${scope.result.tone}`} role="status">
            <div>
              <p>{scope.result.text}</p>
              {scope.result.lines.map((l, i) => (
                <p key={i} className="small">
                  {l}
                </p>
              ))}
            </div>
          </div>
        )}
        <div className="dialog-actions">
          <button className="btn" onClick={onCancel} disabled={busy}>
            取消
          </button>
          <button className="btn primary" disabled={!ok} onClick={() => args && firstMessage && onCreate({ args, first: firstMessage })}>
            {busy ? "正在新建草稿……" : "新建草稿，开始和 AI 聊"}
          </button>
        </div>
      </div>
    </div>
  );
}
