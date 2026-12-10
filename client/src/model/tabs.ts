// 标签页：每个打开的需求一个，可以关。active 是 null 时看的是总览（总览固定在左栏最上面，不占标签）。只是界面状态，不存到磁盘。

/** 做完或停下的需求：一个标签页，里面分三组 */
export type ArchiveGroup = "live" | "suspended" | "cancelled";

export type TabRef =
  | { kind: "change"; id: string }
  | { kind: "draft"; id: string }
  | { kind: "candidates" }
  | { kind: "candidate"; id: string }
  | { kind: "archive"; group: ArchiveGroup }
  | { kind: "history"; id: string }
  | { kind: "settings" }
  | { kind: "item"; key: string };

export interface Tab {
  key: string;
  ref: TabRef;
  /** 正在回看的阶段（点进度条上做完的阶段）；null 是当前阶段。 */
  reviewStage: string | null;
}

export interface TabsState {
  tabs: Tab[];
  active: string | null;
}

export const EMPTY_TABS: TabsState = { tabs: [], active: null };

export function tabKey(ref: TabRef): string {
  switch (ref.kind) {
    case "change":
      return `change:${ref.id}`;
    case "draft":
      return `draft:${ref.id}`;
    case "candidates":
      return "candidates";
    case "candidate":
      return `candidate:${ref.id}`;
    case "archive":
      return "archive";
    case "history":
      return `history:${ref.id}`;
    case "settings":
      return "settings";
    case "item":
      return `item:${ref.key}`;
  }
}

/** 打开：已经开着就切过去（保留它的回看状态；列表页换到点的那一组），没开就加在最后。 */
export function openTab(state: TabsState, ref: TabRef): TabsState {
  const key = tabKey(ref);
  if (state.tabs.some((t) => t.key === key)) return { tabs: ref.kind === "archive" ? state.tabs.map((t) => (t.key === key ? { ...t, ref } : t)) : state.tabs, active: key };
  return { tabs: [...state.tabs, { key, ref, reviewStage: null }], active: key };
}

/** 关掉：关的是当前页时切到右边那一页，没有就左边那一页。 */
export function closeTab(state: TabsState, key: string): TabsState {
  const i = state.tabs.findIndex((t) => t.key === key);
  if (i < 0) return state;
  const tabs = state.tabs.filter((t) => t.key !== key);
  if (state.active !== key) return { tabs, active: state.active };
  const next = tabs[i] ?? tabs[i - 1] ?? null;
  return { tabs, active: next ? next.key : null };
}

export function activateTab(state: TabsState, key: string): TabsState {
  return state.tabs.some((t) => t.key === key) ? { ...state, active: key } : state;
}

/** 拖动排序：移到第 to 个位置（从 0 数，按移走之后的顺序）；当前页和回看的阶段不变。 */
export function moveTab(state: TabsState, key: string, to: number): TabsState {
  const from = state.tabs.findIndex((t) => t.key === key);
  const target = Math.max(0, Math.min(to, state.tabs.length - 1));
  if (from < 0 || from === target) return state;
  const tabs = state.tabs.filter((t) => t.key !== key);
  tabs.splice(target, 0, state.tabs[from]);
  return { ...state, tabs };
}

/** 标签在标签栏里的左右边 */
export interface Span {
  left: number;
  right: number;
}

/** 第 from 个标签横着拖了 dx：实际移动多少（不超出第一个和最后一个标签），松手落在第几个。边缘过了旁边标签的中线就换位。 */
export function dragTo(spans: Span[], from: number, dx: number): { dx: number; to: number } {
  const me = spans[from];
  const moved = Math.max(spans[0].left - me.left, Math.min(dx, spans[spans.length - 1].right - me.right));
  const middle = (s: Span) => (s.left + s.right) / 2;
  let to = from;
  while (to < spans.length - 1 && me.right + moved > middle(spans[to + 1])) to++;
  while (to > 0 && me.left + moved < middle(spans[to - 1])) to--;
  return { dx: moved, to };
}

/** 去总览；开着的标签都留着。 */
export function showOverview(state: TabsState): TabsState {
  return { ...state, active: null };
}

export function setReview(state: TabsState, key: string, stage: string | null): TabsState {
  return { ...state, tabs: state.tabs.map((t) => (t.key === key ? { ...t, reviewStage: stage } : t)) };
}

export function activeTab(state: TabsState): Tab | null {
  return state.tabs.find((t) => t.key === state.active) ?? null;
}
