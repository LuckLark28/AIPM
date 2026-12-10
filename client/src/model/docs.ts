// 文档在仓库里的位置：都来自 aipm status --json 的 docs（每个阶段的文件名、文档目录），客户端不自己推断。
// 文档目录是 null 的（例如取消了的变更：工作区收掉了，文档只在变更分支上）读不到文件。
import type { ChangeStatus } from "../engine/types";

/** 这个阶段的文档文件名（一个阶段一份）；没有文档的阶段（开发、上线观察）是 null。 */
export function docName(c: ChangeStatus, stage: string): string | null {
  return c.docs?.files?.[stage]?.[0] ?? null;
}

export function hasDoc(c: ChangeStatus, stage: string): boolean {
  return docName(c, stage) != null;
}

/** 文档在项目里的相对路径；文档目录不在本机的文件里时 null。 */
export function docPath(c: ChangeStatus, stage: string): string | null {
  const name = docName(c, stage);
  const dir = c.docs?.dir;
  return name && dir ? `${dir}/${name}` : null;
}

/** 引擎给出的绝对路径（草稿的 dir）换成项目里的相对路径；不在项目里时返回 null。 */
export function relativeToProject(project: string, absolute: string): string | null {
  const root = project.endsWith("/") ? project : `${project}/`;
  return absolute.startsWith(root) ? absolute.slice(root.length) : null;
}

export function draftDocPath(project: string, draftDir: string): string | null {
  const rel = relativeToProject(project, draftDir);
  return rel ? `${rel}/intent.md` : null;
}
