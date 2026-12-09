import { describe, expect, it } from "vitest";
import { docCandidates, draftDocPath, relativeToProject } from "./docs";
import { drafts, files } from "./fixtures";

describe("文档的位置", () => {
  it("先找变更的工作区，再找主检出", () => {
    expect(docCandidates("CHG-0002", "design")).toEqual([".aipm/worktrees/CHG-0002/change/changes/CHG-0002/spec.md", "changes/CHG-0002/spec.md"]);
    expect(docCandidates("CHG-0002", "develop")).toEqual([]);
  });

  it("示例项目里每个变更当前阶段的文档都找得到", () => {
    for (const [id, stage] of [["CHG-0001", "deploy"], ["CHG-0002", "design"], ["CHG-0005", "plan"]]) {
      expect(docCandidates(id, stage).some((p) => p in files), `${id} ${stage}`).toBe(true);
    }
  });

  it("草稿的绝对路径换成项目里的相对路径", () => {
    expect(draftDocPath("/demo/textkit", drafts[0].dir)).toBe(".aipm/drafts/D-0001/intent.md");
    expect(draftDocPath("/demo/textkit", drafts[0].dir)! in files).toBe(true);
    expect(relativeToProject("/demo/textkit", "/demo/textkit2/x")).toBeNull();
    expect(relativeToProject("/demo/textkit/", "/demo/textkit/x")).toBe("x");
  });
});
