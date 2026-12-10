// 窗口的样子和快捷键按系统走：macOS 用融合式标题栏（tauri.conf.json 的 titleBarStyle，只对 macOS 生效），别的系统用系统自己的标题栏。
export const isMac = /Mac/.test(navigator.platform);

/** 红绿灯压在左栏顶部，要给它让位。浏览器里加 ?titlebar=mac 可以看让位之后的样子（没有真的红绿灯）。 */
export const fusedTitleBar =
  (isMac && "__TAURI_INTERNALS__" in window) || new URLSearchParams(window.location.search).get("titlebar") === "mac";

/** 提示里的快捷键：key("N") 是 ⌘N 或 Ctrl+N。 */
export function key(k: string, alt = false): string {
  return isMac ? `${alt ? "⌥" : ""}⌘${k}` : `Ctrl+${alt ? "Alt+" : ""}${k}`;
}
