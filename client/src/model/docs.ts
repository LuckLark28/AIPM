// 文档在仓库里的位置。
//
// 引擎的输出没有给文档路径（缺口，见 client/README.md）。变更进行中，文档在它自己的工作区里
// （.aipm/worktrees/<变更>/change/changes/<变更>/，引擎和 AI 都在那里改）；变更结束、工作区收掉之后，在主检出的 changes/<变更>/ 下。
// 按这个顺序找，第一个存在的就是。
import { STAGE_DOCS } from "./labels";

export function docName(stage: string): string | null {
  return STAGE_DOCS[stage] ?? null;
}

export function docCandidates(changeId: string, stage: string): string[] {
  const name = docName(stage);
  if (!name) return [];
  return [`.aipm/worktrees/${changeId}/change/changes/${changeId}/${name}`, `changes/${changeId}/${name}`];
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
