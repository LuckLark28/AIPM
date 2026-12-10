import { useEffect, useState } from "react";

export interface AsyncState<T> {
  value: T | null;
  error: unknown;
  loading: boolean;
}

/**
 * 依赖变了就重新取。同一个 key 下重新取时保留旧值（刷新时界面不闪）；key 变了（换了一个需求、换了回看的阶段）旧值不再显示。
 */
export function useAsync<T>(fn: () => Promise<T>, deps: unknown[], key = ""): AsyncState<T> {
  const [state, setState] = useState<AsyncState<T> & { key: string }>({ value: null, error: null, loading: true, key });
  useEffect(() => {
    let alive = true;
    setState((s) => ({ ...s, loading: true }));
    fn().then(
      (value) => alive && setState({ value, error: null, loading: false, key }),
      (error) => alive && setState((s) => ({ value: s.key === key ? s.value : null, error, loading: false, key })),
    );
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, key]);
  if (state.key !== key) return { value: null, error: null, loading: true };
  return state;
}
