import { describe, expect, it } from "vitest";
import type { DoctorSigning, SigningIdentity } from "../engine/types";
import doctorJson from "../mock/fixtures/doctor-signing.json";
import { signingNotice } from "./signing";

const ok = { ...(doctorJson as unknown as DoctorSigning), enabled: true, ok: true, problem: null, key: "/h/.ssh/k", approvers: ["alice"] } as DoctorSigning;
const bad = (over: Partial<DoctorSigning>): DoctorSigning => ({ ...ok, ok: false, problem: "用不了", ...over });
const id = (over: Partial<SigningIdentity>): SigningIdentity => ({ registration: "added", name: "ada", key_path: "/h/.ssh/aipm_workbench_ed25519", generated: true, ...over });

describe("签名的提示", () => {
  it("可以用、没有新消息：不显示；还没看过、不要求签名的项目也不显示", () => {
    expect(signingNotice({ doctor: ok, identity: null, error: null })).toBeNull();
    expect(signingNotice({ doctor: ok, identity: id({ registration: "already" }), error: null })).toBeNull();
    expect(signingNotice({ doctor: null, identity: null, error: null })).toBeNull();
    expect(signingNotice({ doctor: bad({ enabled: false }), identity: null, error: null })).toBeNull();
  });

  it("自动准备好了：说明密钥在哪里、登记的名字、在设置里改", () => {
    const n = signingNotice({ doctor: ok, identity: id({}), error: null })!;
    expect(n.kind).toBe("done");
    expect(n.lines.join("")).toMatch(/aipm_workbench_ed25519.*名字 ada.*设置/);
    expect(signingNotice({ doctor: ok, identity: id({ generated: false }), error: null })!.lines[0]).not.toContain("生成");
  });

  it("项目有别的审批人：不自动加，给“把我加为审批人”和“选别的密钥”", () => {
    const n = signingNotice({ doctor: bad({ key: null }), identity: id({ registration: "needs_you", name: null, key_path: null, generated: false }), error: null })!;
    expect(n.kind).toBe("needs_you");
    expect(n.buttons.map((b) => b.id)).toEqual(["join", "settings"]);
    expect(n.lines[0]).toContain("alice");
  });

  it("准备没做成可以重试；密钥用不了去设置", () => {
    const f = signingNotice({ doctor: bad({ approvers: [] }), identity: null, error: "只有公钥，没有私钥" })!;
    expect(f.buttons[0].id).toBe("retry");
    expect(f.lines).toContain("只有公钥，没有私钥");
    const u = signingNotice({ doctor: bad({}), identity: id({ registration: "already" }), error: null })!;
    expect([u.kind, u.buttons.map((b) => b.id)]).toEqual(["unusable", ["settings"]]);
  });
});
