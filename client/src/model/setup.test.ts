import { describe, expect, it } from "vitest";
import connectCheck from "../mock/fixtures/connect-init-check.json";
import connectConfig from "../mock/fixtures/connect-config-get.json";
import connectSigning from "../mock/fixtures/connect-doctor-signing.json";
import connectIsolation from "../mock/fixtures/connect-doctor-isolation.json";
import textkitConfig from "../mock/fixtures/config-get.json";
import textkitSigning from "../mock/fixtures/doctor-signing.json";
import type { ConfigGet, DoctorIsolation, DoctorSigning, InitCheck } from "../engine/types";
import type { ActOutcome } from "../engine/types";
import { resultView } from "./actions";
import {
  claudeTokenArgv,
  claudeTokenView,
  looksLikeToken,
  mutationView,
  suggestTestReport,
  approverWithKey,
  canText,
  configMissing,
  configStep,
  envStep,
  folderView,
  gitLine,
  isApproverName,
  isolationArgv,
  isolationView,
  isolationLine,
  parseCan,
  pendingView,
  RELEASE_LINE,
  scheduleTone,
  setupArgv,
  shortKey,
  signingLine,
  trunkNote,
} from "./setup";

const check = connectCheck as unknown as InitCheck;
const cfg = connectConfig as unknown as ConfigGet;
const PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBx7Gm4cJ0d0lJ2bW1G9b2q1wQ9Yt3c2Vv9zqC2k3Qa me@laptop";

// 参数的写法要和命令层的白名单（src-tauri/core/src/engine.rs 的 READ_ONLY、WRITE）一致：那边的测试用的是同样的几种
describe("接入和设置的参数", () => {
  it("只读的和写的", () => {
    expect(setupArgv.initCheck()).toEqual(["init", "--check"]);
    expect(setupArgv.init()).toEqual(["init"]);
    expect(setupArgv.configGet()).toEqual(["config", "get"]);
    expect(setupArgv.doctorSigning()).toEqual(["doctor", "signing"]);
    expect(setupArgv.doctorIsolation()).toEqual(["doctor", "isolation"]);
    expect(setupArgv.configSet("commands.test", "  pytest -q ")).toEqual(["config", "set", "commands.test", "pytest -q"]);
    expect(setupArgv.configSet("base_branch", "  ")).toBeNull();
    expect(setupArgv.approverAdd(" me ", PUB, ["all"])).toEqual(["config", "approver", "add", "--name", "me", "--public-key", PUB, "--can", "all"]);
    expect(setupArgv.approverUpdate("oncall", { can: ["deploy", "rollback"] })).toEqual(["config", "approver", "update", "--name", "oncall", "--can", "deploy,rollback"]);
    expect(setupArgv.approverUpdate("me", { publicKey: PUB })).toEqual(["config", "approver", "update", "--name", "me", "--public-key", PUB]);
    expect(setupArgv.approverUpdate("me", { publicKey: PUB, can: ["all"] })).toHaveLength(9);
    expect(setupArgv.approverUpdate("me", {})).toBeNull();
    expect(setupArgv.approverRemove("bob")).toEqual(["config", "approver", "remove", "--name", "bob"]);
  });

  it("名字、权限、公钥的写法", () => {
    expect(isApproverName("alice")).toBe(true);
    expect(isApproverName("a.b@c-d_e")).toBe(true);
    expect(isApproverName("-alice")).toBe(false);
    expect(isApproverName("alice bob")).toBe(false);
    expect(isApproverName("张三")).toBe(false);
    expect(parseCan("deploy, rollback、approve:deploy deploy")).toEqual(["deploy", "rollback", "approve:deploy"]);
    expect(canText(["all"])).toBe("全部");
    expect(canText(undefined)).toBe("全部");
    expect(canText(["deploy", "rollback", "approve:deploy", "x"])).toBe("发布、回滚、批准发布、x");
    expect(shortKey(PUB)).toBe("ssh-ed25519 …k3Qa");
    const list = [{ name: "me", key: PUB.replace(" me@laptop", " other-comment"), can: ["all"] }];
    expect(approverWithKey(list, PUB)?.name).toBe("me");
    expect(approverWithKey(list, "ssh-ed25519 AAAAother")).toBeUndefined();
    expect(approverWithKey(list, null)).toBeUndefined();
  });
});

describe("第 1 步：项目目录", () => {
  it("新仓库：已识别，主干是现在检出的分支，没提交的改动只提示", () => {
    expect(folderView(check)).toMatchObject({ tone: "ok", status: "已识别", repo: "Git 仓库，主干是 main", problems: [] });
    expect(folderView({ ...check, initialized: true }).status).toBe("已接入");
    const dirty = { ...check, notes: ["主检出里有 1 个文件的改动还没有提交。"] };
    expect(folderView(dirty).notes).toHaveLength(1);
  });

  it("不是 Git 仓库、没有提交：说明要做什么，不能接入", () => {
    const nogit: InitCheck = { ...check, ok: false, git: { ...check.git, repo: false, toplevel: null, branch: null, commits: false }, base_branch: null, problems: ["这个目录不是 Git 仓库。"] };
    expect(folderView(nogit)).toMatchObject({ tone: "danger", status: "还不能接入", repo: null, problems: ["这个目录不是 Git 仓库。"] });
    const empty: InitCheck = { ...check, ok: false, git: { ...check.git, commits: false }, problems: ["这个仓库还没有提交。"] };
    expect(folderView(empty).repo).toBeNull();
  });
});

describe("第 2 步、设置页：项目配置", () => {
  it("新接入的项目：aipm.yaml 还没提交到主干，整份都只在这台电脑上", () => {
    const p = pendingView(cfg)!;
    expect(p.title).toBe("项目配置还没提交到主干");
    expect(p.text).toContain(cfg.trunk_problem!);
    expect(configMissing(cfg)).toEqual(["启动 AI 的命令", "逐个用例的测试命令", "变异检查的决定"]);
    expect(configStep(cfg)).toEqual({ tone: "warn", text: "还差启动 AI 的命令、逐个用例的测试命令、变异检查的决定" });
    expect(configStep(null).tone).toBe("muted");
  });

  it("示例项目：都提交了；改了一项之后列出来，并写明主干上的旧值", () => {
    const t = textkitConfig as unknown as ConfigGet;
    expect(pendingView(t)).toBeNull();
    const changed: ConfigGet = {
      ...t,
      pending: ["commands.test"],
      items: { ...t.items, "commands.test": { ...t.items["commands.test"], value: "pytest -q", same: false } },
    };
    expect(pendingView(changed)?.title).toBe("有 1 项改动还没提交到主干");
    expect(trunkNote(changed.items["commands.test"])).toContain("主干上还是“PYTHONPATH=src");
    expect(trunkNote(t.items.base_branch)).toBeNull();
    expect(configMissing(t)).toEqual([]);
  });
});

describe("第 3 步：环境检查", () => {
  it("Git、签名、隔离、发布凭据", () => {
    expect(gitLine(check).tone).toBe("ok");
    expect(gitLine({ ...check, git: { ...check.git, available: false }, problems: ["没有找到 git 命令"] }).tone).toBe("danger");
    expect(gitLine(null).tone).toBe("muted");
    const ok = connectSigning as unknown as DoctorSigning;
    expect(signingLine(ok, { path: "~/.ssh/id_ed25519", source: "settings", stored: "~/.ssh/id_ed25519" })).toMatchObject({ tone: "ok", text: "签名可以用：登记的是 you（全部）" });
    const none = textkitSigning as unknown as DoctorSigning;
    expect(signingLine(none, { path: null, source: "none", stored: null }).text).toBe("还没选签名用的密钥");
    expect(signingLine(none, { path: "/k", source: "env", stored: null })).toMatchObject({ tone: "danger", text: "签名用不了" });
    expect(signingLine({ ...none, enabled: false }, { path: "/k", source: "env", stored: null }).tone).toBe("warn");
    const iso = isolationLine(connectIsolation as unknown as DoctorIsolation);
    expect(iso.tone).toBe("warn");
    expect(iso.lines).toHaveLength(2);
    expect(iso.lines[0]).toMatch(/^检查命令：没通过/);
    const passed = isolationLine({ configured: true, mode: "required", ok: true, claude_sandbox: [], results: [{ purpose: "session", at: "", ok: true, items: [], mechanism: "sandbox-exec", why: "" }] });
    expect(passed).toMatchObject({ tone: "ok", lines: ["AI 会话：通过（sandbox-exec）"] });
    expect(envStep([gitLine(null), signingLine(null, null), isolationLine(null)])).toEqual({ tone: "muted", text: "还没检查" });
    expect(envStep([gitLine(check), iso, RELEASE_LINE])).toEqual({ tone: "warn", text: "有 1 项要注意" });
    expect(envStep([gitLine(check), signingLine(ok, null), isolationLine(null), RELEASE_LINE])).toEqual({ tone: "muted", text: "有 1 项还没检查" });
    expect(envStep([gitLine(check), signingLine(ok, null), passed, RELEASE_LINE])).toEqual({ tone: "ok", text: "都通过了" });
  });
});

describe("定时任务", () => {
  it("颜色", () => {
    const s = (state: string) => ({ state }) as never;
    expect(scheduleTone(s("installed"))).toBe("ok");
    expect(scheduleTone(s("outdated"))).toBe("warn");
    expect(scheduleTone(s("disabled"))).toBe("warn");
    expect(scheduleTone(s("not_installed"))).toBe("muted");
    expect(scheduleTone(null)).toBe("muted");
  });
});

describe("做完之后怎么说", () => {
  const out = (output: Record<string, unknown>, code = 0): ActOutcome => ({ exit_code: code, ok: code % 2 === 0, unpushed: false, output, stderr: "" });
  const NEXT = "把 aipm.yaml 的这处改动提交到主干";
  it("接入、改配置、审批人、隔离自检", () => {
    expect(resultView(["init"], out({ created: ["aipm.yaml"], notes: ["已建立状态分支"] }))).toEqual({ tone: "ok", text: "已接入", lines: ["建了 aipm.yaml", "已建立状态分支"] });
    expect(resultView(["init"], out({ created: [], notes: [] })).text).toBe("这个目录已经接入过，没有改动");
    expect(resultView(["config", "set", "commands.test", "pytest -q"], out({ changed: true, value: "pytest -q", next: NEXT }))).toEqual({ tone: "ok", text: "已改成 pytest -q", lines: [NEXT] });
    expect(resultView(["config", "set", "base_branch", "main"], out({ changed: false, value: "main", next: null })).text).toBe("已经是 main，没有改动");
    expect(resultView(setupArgv.approverAdd("me", PUB, ["all"]), out({ op: "add", approver: { name: "me" }, next: NEXT })).text).toBe("已登记审批人 me");
    expect(resultView(setupArgv.approverRemove("bob"), out({ op: "remove", approver: { name: "bob" } })).text).toBe("已删掉审批人 bob");
    expect(resultView(["doctor", "isolation"], out({ ok: false }, 1))).toMatchObject({ tone: "warn", text: "隔离自检没通过" });
  });
});

describe("Claude 登录令牌", () => {
  const cfg = (value: string[] | null | undefined, trunk: string[] = []): ConfigGet => {
    const c = structuredClone(textkitConfig) as unknown as ConfigGet;
    if (value === undefined) delete c.items["agents.env"];
    else c.items["agents.env"] = { what: "", value, trunk, same: JSON.stringify(value) === JSON.stringify(trunk) };
    return c;
  };
  const status = (s: object) => ({ supported: true, stored: false, in_env: false, problem: null, ...s });
  const schedule = (state: string) => ({ state }) as never;

  it("样例里有引擎给的 agents.env", () => {
    expect((textkitConfig as unknown as ConfigGet).items["agents.env"]?.value).toEqual([]);
    expect((connectConfig as unknown as ConfigGet).items["agents.env"]?.value).toEqual([]);
  });
  it("存了没有、列了没有、要不要重新安装定时任务", () => {
    const none = claudeTokenView(status({}), cfg([]), schedule("installed"));
    expect([none.stored.tone, none.stored.text]).toEqual(["warn", "没有"]);
    expect([none.env.tone, none.canAdd, none.canRemove, none.schedule]).toEqual(["warn", true, false, null]);
    const all = claudeTokenView(status({ stored: true }), cfg(["CLAUDE_CODE_OAUTH_TOKEN"]), schedule("outdated"));
    expect([all.stored.tone, all.stored.text]).toEqual(["ok", "已存在钥匙串"]);
    expect([all.env.tone, all.canAdd, all.canRemove]).toEqual(["ok", false, true]);
    expect(all.env.detail).toContain("主干上还是“（空）”");
    expect(all.schedule).toContain("重新安装");
  });
  it("前缀包括它、旧引擎、别的系统、环境里已经有", () => {
    expect(claudeTokenView(null, cfg(["CLAUDE_*"]), null)).toMatchObject({ canAdd: false, canRemove: false, env: { tone: "ok" }, stored: { tone: "muted" } });
    expect(claudeTokenView(null, cfg(undefined), null)).toMatchObject({ canAdd: false, env: { tone: "warn" } });
    expect(claudeTokenView(null, cfg(null), null).canAdd).toBe(true);
    expect(claudeTokenView(status({ supported: false, problem: "只有 macOS" }), cfg([]), null).stored).toMatchObject({ tone: "muted", detail: "只有 macOS" });
    expect(claudeTokenView(status({ in_env: true }), cfg([]), null).stored.detail).toContain("讨论用它");
  });
  it("像不像令牌", () => {
    expect(looksLikeToken("  sk-ant-oat01-Abc_DEF.123-xyz\n")).toBe(true);
    for (const bad of ["", "short", "a".repeat(401), "-sk-ant-oat01-abcdef123456", "sk-ant-oat01 abcdef123456", "sk-ant-oat01-abc\nabcdef123456"]) expect(looksLikeToken(bad)).toBe(false);
  });
  it("参数和做完之后怎么说", () => {
    expect(claudeTokenArgv.add()).toEqual(["config", "env", "add", "CLAUDE_CODE_OAUTH_TOKEN"]);
    const say = (args: string[], output: Record<string, unknown>) => resultView(args, { exit_code: 0, ok: true, unpushed: false, output, stderr: "" });
    expect(say(claudeTokenArgv.add(), { changed: true, name: "CLAUDE_CODE_OAUTH_TOKEN", next: "提交" })).toEqual({ tone: "ok", text: "已加进 agents.env：CLAUDE_CODE_OAUTH_TOKEN", lines: ["提交"] });
    expect(say(claudeTokenArgv.add(), { changed: false, covered_by: "CLAUDE_*" }).text).toContain("CLAUDE_* 已经包括它");
    expect(say(claudeTokenArgv.remove(), { changed: true, name: "CLAUDE_CODE_OAUTH_TOKEN" }).text).toContain("去掉");
  });
});

describe("隔离的两个开关（第四批）", () => {
  const item = <T,>(value: T) => ({ what: "", value, trunk: value, same: true });
  const cfg = (mode: string | null, replace: boolean | null) =>
    ({ ...(textkitConfig as unknown as ConfigGet), items: { ...(textkitConfig as unknown as ConfigGet).items, "isolation.mode": item(mode), "isolation.session.replace_claude_sandbox": item(replace) } }) as ConfigGet;

  it("推荐（生产）：required，由引擎的隔离代替 Claude Code 的沙箱", () => {
    expect(isolationView(cfg("required", true))).toMatchObject({ recommended: true, toRecommended: [] });
    // 新接入的项目：模板里 mode 是 required、replace 是 false
    expect(isolationView(cfg("required", false)).toRecommended).toEqual([isolationArgv.replace(true)]);
    // 没有 isolation 这一节（旧项目）：两样都要写
    const none = isolationView(cfg(null, null));
    expect(none.configured).toBe(false);
    expect(none.mode.text).toContain("没有隔离");
    expect(none.toRecommended).toEqual([
      ["config", "set", "isolation.mode", "required"],
      ["config", "set", "isolation.session.replace_claude_sandbox", "true"],
    ]);
    expect(isolationView(cfg("warn", true)).mode.tone).toBe("warn");
  });

  it("旧版引擎没有这两项", () => {
    const old = textkitConfig as unknown as ConfigGet;
    const items = { ...old.items } as Record<string, unknown>;
    delete items["isolation.mode"];
    delete items["isolation.session.replace_claude_sandbox"];
    expect(isolationView({ ...old, items } as ConfigGet).supported).toBe(false);
  });
});

describe("测试证据：没配好的话需求会停在 V7", () => {
  it("按 pytest 的测试命令给出逐个用例的写法，别的不猜", () => {
    expect(suggestTestReport("PYTHONPATH=src python3 -m pytest -q tests")).toBe("PYTHONPATH=src python3 -m pytest -q --junitxml={report} {tests}");
    expect(suggestTestReport("make deps && pytest")).toBeNull();
    expect(suggestTestReport("npm test")).toBeNull();
    expect(suggestTestReport(null)).toBeNull();
  });

  it("变异检查：有命令、没有命令、放弃了、旧版引擎", () => {
    const w = (command: string | null, value: string | boolean): ConfigGet =>
      ({ ...cfg, items: { ...cfg.items, "commands.mutation": { ...cfg.items["commands.test"], value: command }, "test_evidence.mutation": { ...cfg.items["commands.test"], value } } }) as ConfigGet;
    expect(mutationView(w("python mutate.py", "required"))).toMatchObject({ blocks: false });
    expect(mutationView(w(null, "required"))).toMatchObject({ blocks: true, value: "required" });
    expect(mutationView(w(null, "off"))).toMatchObject({ blocks: false, value: "off" });
    expect(mutationView(w(null, false))).toMatchObject({ blocks: false, value: "off" }); // YAML 的 off
    const old = { ...cfg, items: { ...cfg.items, "test_evidence.mutation": undefined } } as ConfigGet;
    expect(mutationView(old)).toBeNull();
  });
});
