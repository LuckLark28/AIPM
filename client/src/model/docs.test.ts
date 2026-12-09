import { describe, expect, it } from "vitest";
import { docName, docPath, draftDocPath, relativeToProject } from "./docs";
import { change, drafts, files } from "./fixtures";

describe("文档的位置（status --json 的 docs）", () => {
  it("文件名和目录都来自引擎", () => {
    expect(docName(change("CHG-0002"), "design")).toBe("spec.md");
    expect(docPath(change("CHG-0002"), "design")).toBe(".aipm/worktrees/CHG-0002/change/changes/CHG-0002/spec.md");
    expect(docName(change("CHG-0002"), "develop")).toBeNull();
    // 已经结束的变更：工作区收掉了，在主检出里
    expect(docPath(change("CHG-0001"), "deploy")).toBe("changes/CHG-0001/deploy-plan.yaml");
    // 取消了的变更：文档只在变更分支上，读不到文件
    expect(docName(change("CHG-0007"), "plan")).toBe("intent.md");
    expect(docPath(change("CHG-0007"), "plan")).toBeNull();
  });

  it("示例项目里每个变更当前阶段的文档都找得到", () => {
    for (const [id, stage] of [["CHG-0001", "deploy"], ["CHG-0002", "design"], ["CHG-0005", "plan"]]) {
      expect(docPath(change(id), stage)! in files, `${id} ${stage}`).toBe(true);
    }
  });

  it("旧版引擎没有 docs 时什么都不读", () => {
    const { docs: _, ...old } = change("CHG-0002");
    expect(docPath(old, "design")).toBeNull();
  });

  it("草稿的绝对路径换成项目里的相对路径", () => {
    expect(draftDocPath("/demo/textkit", drafts[0].dir)).toBe(".aipm/drafts/D-0001/intent.md");
    expect(draftDocPath("/demo/textkit", drafts[0].dir)! in files).toBe(true);
    expect(relativeToProject("/demo/textkit", "/demo/textkit2/x")).toBeNull();
    expect(relativeToProject("/demo/textkit/", "/demo/textkit/x")).toBe("x");
  });
});
