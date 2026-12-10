//! 接入项目时自动做的那一串（docs/design/03-workbench.md 第 2 节）：人只选目录、给一次 Claude 登录令牌，别的都在这里。
//!
//! `init --check` → 令牌 → `aipm init` → 签名身份 → 启动 AI 的命令 → 令牌的名字 → 隔离 → `onboard start` → 定时任务。
//!
//! - 要不要做只看引擎：还没接入的，或者没初始化过而且配置有空着的（onboard show 的 needed），从头做一遍；已经交给调度器
//!   （queued）的只看定时任务。别的（以前配好的、做完了的、停下来的）什么都不动。所以中途关掉，下次打开从没做完的地方接着做。
//! - 只填空着的项。隔离的 replace_claude_sandbox 在模板里写着 false，分不出是不是人写的，所以每个项目只设一次，记在客户端自己的
//!   connect.json 里；定时任务也只自动装一次，之后没了就是人移除的（在设置里移除也记一笔），不装回去。重新 `aipm init` 时重新记。
//! - 已经装好的定时任务不重装：install 会先 bootout，杀掉正在运行的调度。
//! - 先 onboard start 再装定时任务：它装上就马上调度一次，第一次就开始初始化。改 aipm.yaml 的步骤都在这之前，不和调度器同时写。
//! - 签名身份没准备成不挡住初始化：主窗口另有提示，能重试。
//!
//! 两处同时触发时一个接一个地做（锁）。碰本机的东西（家目录、配置目录、launchctl、令牌状态、PATH）都从 Places 来，测试换成假的。

use crate::engine::{self, EngineCommand, EngineError};
use crate::schedule::{self, Launchctl};
use crate::{claude, identity, keychain, settings};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::Path;

const LOCK_FILE: &str = "connect.lock";
const FILE: &str = "connect.json";

pub struct Places<'a> {
    pub home: &'a Path,
    /// 客户端的配置目录
    pub config: &'a Path,
    /// 启动客户端的环境里的 AIPM_SIGNING_KEY、PATH
    pub env_key: Option<&'a str>,
    pub path_env: Option<&'a str>,
    /// 有没有 Claude 登录令牌（keychain::available）。要用到时才问
    pub has_token: &'a dyn Fn() -> bool,
    /// None：这个系统上还不能装定时任务
    pub launchctl: Option<&'a Launchctl>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum At {
    /// 这个目录接入不了
    Folder,
    /// 找不到 claude，也没有人填过启动命令
    Claude,
    /// 没有 Claude 登录令牌
    Token,
    /// 某条 aipm 命令没做成
    Config,
    /// 定时任务没有在运行
    Schedule,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Stop {
    pub at: At,
    pub problem: String,
    /// 选的目录不对时，该选的那个（仓库的根目录，或者外面的那个 AIPM 项目）
    pub use_instead: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Outcome {
    /// 可以进主窗口了（已经接入）
    pub ready: bool,
    /// 停在哪里、为什么。None：没有要自动做的，或者都做好了，剩下的由调度器做
    pub stop: Option<Stop>,
}

fn stopped(ready: bool, at: At, problem: impl Into<String>) -> Outcome {
    Outcome { ready, stop: Some(Stop { at, problem: problem.into(), use_instead: None }) }
}

/// 每个项目（规范路径）只自动做一次的事，做过没有。
#[derive(Debug, Clone, Copy, Default, Serialize, Deserialize)]
struct Once {
    #[serde(default)]
    isolation: bool,
    #[serde(default)]
    schedule: bool,
}

fn once(config: &Path) -> BTreeMap<String, Once> {
    std::fs::read_to_string(config.join(FILE)).ok().and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_default()
}

/// 调用方拿着锁。
fn record(config: &Path, project: &Path, change: impl FnOnce(&mut Once)) -> Result<(), EngineError> {
    let mut all = once(config);
    change(all.entry(project.to_string_lossy().into_owned()).or_default());
    let tmp = config.join(format!("{FILE}.tmp"));
    std::fs::write(&tmp, serde_json::to_string_pretty(&all).unwrap_or_default())
        .and_then(|()| std::fs::rename(&tmp, config.join(FILE)))
        .map_err(|e| EngineError::new("config", format!("写不了客户端自己的记录 {FILE}：{e}")))
}

/// 自动改 aipm.yaml 的都先拿这一把锁（主窗口里准备签名身份的也是）：看是不是空着和写是几条命令，中间不让另一处插进来。
pub fn lock(config: &Path) -> Result<std::fs::File, EngineError> {
    settings::lock(config, LOCK_FILE).map_err(|e| EngineError::new("config", e))
}

/// 人在设置里移除了定时任务：以后不自动装回去。
pub fn schedule_removed(config: &Path, project: &Path) -> Result<(), EngineError> {
    let _lock = lock(config)?;
    record(config, project, |o| o.schedule = true)
}

fn args(a: &[&str]) -> Vec<String> {
    a.iter().map(|s| s.to_string()).collect()
}

struct Run<'a> {
    cmd: &'a EngineCommand,
    project: &'a Path,
    at: &'a Places<'a>,
}

impl Run<'_> {
    fn read(&self, a: &[&str]) -> Result<Value, EngineError> {
        engine::run(self.cmd, self.project, &args(a), engine::TIMEOUT)
    }

    fn act(&self, a: &[&str]) -> Result<(), EngineError> {
        let out = engine::act(self.cmd, self.project, &args(a), engine::WRITE_TIMEOUT)?;
        if out.ok { Ok(()) } else { Err(EngineError::new("config", format!("aipm {} 没有做成：{}", a.join(" "), out.stderr))) }
    }

    /// aipm.yaml 里空着的：启动 AI 的命令、令牌的名字、隔离。
    fn fill(&self, cfg: &Value, info: &claude::ClaudeInfo, token: bool) -> Result<(), EngineError> {
        let value = |k: &str| &cfg["items"][k]["value"];
        if let (true, Some(command)) = (blank(cfg), &info.command) {
            claude::prepare(info).map_err(|e| EngineError::new("config", e))?;
            self.act(&["config", "set", "agents.command", command])?;
        }
        let listed = value("agents.env").as_array().is_some_and(|l| l.iter().any(|n| n == keychain::TOKEN_ENV));
        if token && !listed {
            self.act(&["config", "env", "add", keychain::TOKEN_ENV])?; // 已经由 CLAUDE_* 这样的前缀包括时引擎不改
        }
        if !self.once().isolation {
            if value("isolation.mode").is_null() {
                self.act(&["config", "set", "isolation.mode", "required"])?; // 模板里就是 required；写着 warn 的是人写的
            }
            if value("isolation.session.replace_claude_sandbox") != &Value::Bool(true) {
                self.act(&["config", "set", "isolation.session.replace_claude_sandbox", "true"])?;
            }
            record(self.at.config, self.project, |o| o.isolation = true)?;
        }
        Ok(())
    }

    fn once(&self) -> Once {
        once(self.at.config).get(&*self.project.to_string_lossy()).copied().unwrap_or_default()
    }

    /// 定时任务没装过就装。返回没有在运行的原因。
    fn schedule(&self) -> Result<(), String> {
        let plan = schedule::plan(self.cmd, self.project, self.at.home);
        let Some(launchctl) = self.at.launchctl else { return Err(schedule::unsupported(&plan).text) };
        let mut status = launchctl.query(&plan)?;
        // not_loaded：上一次装到一半（写了文件、没加载上）
        if matches!(status.state, "not_installed" | "not_loaded") && !self.once().schedule {
            status = launchctl.install(&plan)?;
        }
        if !status.active {
            let why = if status.state == "not_installed" { "以前装过，后来移除了。要 AI 干活就在设置里装回来" } else { &*status.text };
            return Err(format!("定时任务：{why}"));
        }
        schedule::ensure_shim(self.cmd, self.at.home)?; // 装着但启动脚本旧了：只重写脚本，不碰加载着的任务
        record(self.at.config, self.project, |o| o.schedule = true).map_err(|e| e.message)
    }
}

/// 启动 AI 的命令空着。
fn blank(cfg: &Value) -> bool {
    cfg["items"]["agents.command"]["value"].as_str().unwrap_or("").trim().is_empty()
}

/// 把能自动做的都做了（见文件开头）。做过了再做一次没有影响。cmd 是没有带上设置里的密钥的引擎命令。
/// skip_token：没有令牌也先接入、进主窗口（人要去设置里填启动命令），这时不开始初始化。
pub fn connect(cmd: &EngineCommand, project: &Path, at: &Places, skip_token: bool) -> Result<Outcome, EngineError> {
    let project = &project.canonicalize().unwrap_or_else(|_| project.to_path_buf()); // 定时任务的标签按规范路径
    let _lock = lock(at.config)?;
    let run = Run { cmd, project, at };
    let check = run.read(&["init", "--check"])?;
    let initialized = check["initialized"] == Value::Bool(true);
    steps(&run, &check, initialized, skip_token).or_else(|e| {
        // init 之后哪一步没做成都进得了主窗口，在那里说明和重试
        Ok(stopped(initialized || project.join("aipm.yaml").is_file(), At::Config, e.says()))
    })
}

fn steps(run: &Run, check: &Value, initialized: bool, skip_token: bool) -> Result<Outcome, EngineError> {
    let at = run.at;
    let mut waiting = None; // 还不能开始初始化的原因
    let state = if initialized { run.read(&["onboard", "show"])? } else { Value::Null };
    if !initialized || (state["state"] == "none" && state["needed"] == Value::Bool(true)) {
        let problems: Vec<&str> = check["problems"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
        if !problems.is_empty() {
            let mut out = stopped(initialized, At::Folder, problems.join("\n"));
            let root = check["root"].as_str();
            let better = check["inside_project"].as_str().or(check["git"]["toplevel"].as_str()).filter(|p| Some(*p) != root);
            out.stop.iter_mut().for_each(|s| s.use_instead = better.map(String::from));
            return Ok(out);
        }
        let mut cfg = if initialized { run.read(&["config", "get"])? } else { Value::Null };
        let info = claude::info(at.path_env, at.home);
        let token = (at.has_token)();
        if blank(&cfg) && info.command.is_none() {
            waiting = Some(stopped(true, At::Claude, info.note.clone()));
        } else if !token {
            waiting = Some(stopped(true, At::Token, "还没有 Claude 登录令牌"));
        }
        if let (false, false, Some(stop)) = (token, skip_token, &waiting) {
            return Ok(Outcome { ready: false, ..stop.clone() }); // 什么都还没动
        }
        if !initialized {
            record(at.config, run.project, |o| *o = Once::default())?; // 同一个位置以前的项目的记录不算
        }
        run.act(&["init"])?; // 只补没有的：上一次停在一半的也补齐
        if !initialized {
            cfg = run.read(&["config", "get"])?;
        }
        let _ = identity::prepare(run.cmd, run.project, &identity::Places { home: at.home, config: at.config, env_key: at.env_key }, false);
        run.fill(&cfg, &info, token)?;
        if waiting.is_none() {
            run.act(&["onboard", "start"])?;
        }
    } else if state["state"] != "queued" {
        return Ok(Outcome { ready: true, stop: None });
    }
    let scheduled = run.schedule();
    Ok(waiting.unwrap_or_else(|| match scheduled {
        Ok(()) => Outcome { ready: true, stop: None },
        Err(why) => stopped(true, At::Schedule, why),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testdir::TempDir;
    use std::path::PathBuf;
    use std::process::Command;

    /// 一个还没接入的仓库（真的引擎），加上临时的家目录、配置目录和假的 launchctl。
    struct Setup {
        _tmp: TempDir,
        home: PathBuf,
        config: PathBuf,
        project: PathBuf,
        fake: PathBuf,
        launchctl: Launchctl,
        cmd: EngineCommand,
    }

    fn git(dir: &Path, a: &[&str]) {
        let out = Command::new("git").args(a).current_dir(dir).output().unwrap();
        assert!(out.status.success(), "{a:?} {}", String::from_utf8_lossy(&out.stderr));
    }

    impl Setup {
        fn new() -> Self {
            let tmp = TempDir::new();
            let root = tmp.path().canonicalize().unwrap();
            let [home, config, project, fake] = ["home", "config", "project", "fake"].map(|d| root.join(d));
            for d in [&home, &project, &fake] {
                std::fs::create_dir_all(d).unwrap();
            }
            git(&project, &["init", "-q", "-b", "main"]);
            git(&project, &["config", "user.name", "Ada Lovelace"]);
            git(&project, &["config", "user.email", "ada@example.com"]);
            git(&project, &["commit", "-q", "--allow-empty", "-m", "start"]);
            let mut cmd = EngineCommand::dev_default();
            cmd.env.push(("HOME".into(), home.to_string_lossy().into_owned()));
            let launchctl = schedule::tests::fake_launchctl(&fake);
            let s = Setup { _tmp: tmp, home, config, project, fake, launchctl, cmd };
            schedule::write_executable(&s.claude(), "#!/bin/sh\n").unwrap();
            s
        }

        fn claude(&self) -> PathBuf {
            self.home.join(".local/bin/claude")
        }

        fn run(&self, token: bool, skip: bool, launchctl: Option<&Launchctl>) -> Outcome {
            let at = Places { home: &self.home, config: &self.config, env_key: None, path_env: Some("/nonexistent"), has_token: &|| token, launchctl };
            connect(&self.cmd, &self.project, &at, skip).unwrap()
        }

        fn open(&self) -> Outcome {
            self.run(true, false, Some(&self.launchctl))
        }

        fn read(&self, a: &[&str]) -> Value {
            engine::run(&self.cmd, &self.project, &args(a), engine::TIMEOUT).unwrap()
        }

        fn act(&self, a: &[&str]) {
            assert!(engine::act(&self.cmd, &self.project, &args(a), engine::WRITE_TIMEOUT).unwrap().ok, "{a:?}");
        }

        fn value(&self, key: &str) -> Value {
            self.read(&["config", "get"])["items"][key]["value"].clone()
        }

        fn state(&self) -> String {
            self.read(&["onboard", "show"])["state"].as_str().unwrap().into()
        }

        /// 初始化已经到了某个状态（不真的启动会话）
        fn set_state(&self, state: &str) {
            std::fs::create_dir_all(self.project.join(".aipm/onboard")).unwrap();
            std::fs::write(self.project.join(".aipm/onboard/state.json"), format!("{{\"state\": \"{state}\", \"id\": \"x\"}}")).unwrap();
        }

        fn calls(&self, verb: &str) -> usize {
            let text = std::fs::read_to_string(self.fake.join("calls")).unwrap_or_default();
            text.lines().filter(|l| l.split(' ').next() == Some(verb)).count()
        }

        fn plan(&self) -> schedule::Plan {
            schedule::plan(&self.cmd, &self.project, &self.home)
        }

        /// 项目、家目录、配置目录里每个文件的内容（状态分支的 .git 除外）
        fn files(&self) -> Vec<(PathBuf, Vec<u8>)> {
            fn walk(d: &Path, out: &mut Vec<(PathBuf, Vec<u8>)>) {
                for e in std::fs::read_dir(d).into_iter().flatten().flatten() {
                    let p = e.path();
                    if p.is_dir() && p.file_name().unwrap() != ".git" {
                        walk(&p, out);
                    } else if p.is_file() {
                        out.push((p.clone(), std::fs::read(&p).unwrap()));
                    }
                }
            }
            let mut out = vec![];
            [&self.project, &self.home, &self.config].into_iter().for_each(|d| walk(d, &mut out));
            out.sort();
            out
        }
    }

    const DONE: Outcome = Outcome { ready: true, stop: None };

    fn at(o: &Outcome) -> (bool, Option<At>) {
        (o.ready, o.stop.as_ref().map(|s| s.at))
    }

    #[test]
    fn a_new_project_needs_nothing_but_the_folder_and_a_second_run_changes_nothing() {
        let s = Setup::new();
        assert_eq!(s.open(), DONE);
        let cfg = s.read(&["config", "get"]);
        let value = |k: &str| cfg["items"][k]["value"].clone();
        assert!(value("agents.command").as_str().unwrap().contains(&format!(" {} -p ", s.claude().display())));
        assert_eq!(value("agents.env"), serde_json::json!(["CLAUDE_CODE_OAUTH_TOKEN"]));
        assert_eq!((value("isolation.mode"), value("isolation.session.replace_claude_sandbox")), (Value::from("required"), Value::Bool(true)));
        assert_eq!(value("test_evidence.mutation"), "required"); // 放不放弃由人决定
        assert_eq!(value("approvals.approvers")[0]["name"], "Ada-Lovelace");
        assert_eq!((s.state().as_str(), s.calls("bootstrap")), ("queued", 1));
        // 定时任务和启动脚本里没有签名密钥的路径
        let plan = s.plan();
        for f in [&plan.plist_path, &plan.shim_path] {
            assert!(!std::fs::read_to_string(f).unwrap().contains(identity::KEY_FILE));
        }
        // 再打开：什么都不变，装着的定时任务不重装
        let before = s.files();
        assert_eq!((s.open(), s.files() == before), (DONE, true));
        assert_eq!((s.calls("bootout"), s.calls("bootstrap")), (1, 1));
    }

    #[test]
    fn without_a_token_nothing_is_touched_until_the_person_gives_one_or_goes_to_settings() {
        let s = Setup::new();
        let before = s.files();
        let ask = |token, skip| s.run(token, skip, Some(&s.launchctl));
        assert_eq!(at(&ask(false, false)), (false, Some(At::Token)));
        std::fs::remove_file(s.claude()).unwrap();
        assert_eq!(at(&ask(false, false)), (false, Some(At::Claude)));
        schedule::write_executable(&s.claude(), "#!/bin/sh\n").unwrap();
        std::fs::remove_file(s.config.join(LOCK_FILE)).unwrap();
        assert!(s.files() == before);
        // 先进主窗口：都准备好，只是不开始初始化；给了令牌接着做
        assert_eq!(at(&ask(false, true)), (true, Some(At::Token)));
        assert_eq!((s.state().as_str(), s.value("agents.env")), ("none", serde_json::json!([])));
        assert_eq!(at(&ask(false, false)), (false, Some(At::Token))); // 从项目选择重新打开：还是先要令牌
        assert_eq!((ask(true, true), s.state().as_str()), (DONE, "queued"));
        assert_eq!(s.value("agents.env"), serde_json::json!(["CLAUDE_CODE_OAUTH_TOKEN"]));
    }

    #[test]
    fn projects_set_up_before_and_finished_ones_are_left_alone() {
        let s = Setup::new();
        s.act(&["init"]);
        for (k, v) in [("agents.command", "my-agent"), ("commands.test", "make test"), ("commands.test_report", "make report")] {
            s.act(&["config", "set", k, v]);
        }
        std::fs::create_dir_all(&s.config).unwrap();
        std::fs::write(s.config.join(LOCK_FILE), "").unwrap();
        let before = s.files();
        assert_eq!((s.run(false, false, Some(&s.launchctl)), s.files() == before), (DONE, true)); // 没有令牌也不问
        for state in ["done", "blocked"] {
            s.set_state(state);
            let before = s.files();
            assert_eq!((s.open(), s.files() == before), (DONE, true), "{state}");
        }
        assert!(!s.fake.join("calls").exists()); // 连 launchctl 都没问
    }

    #[test]
    fn fills_only_what_is_empty() {
        let s = Setup::new();
        s.act(&["init"]);
        s.act(&["config", "set", "agents.command", "my-agent --x"]);
        s.act(&["config", "set", "isolation.mode", "warn"]);
        assert_eq!((s.open(), s.state().as_str()), (DONE, "queued")); // 接入到一半的接着做
        assert_eq!((s.value("agents.command"), s.value("isolation.mode")), (Value::from("my-agent --x"), Value::from("warn")));
        // aipm.yaml 没有 isolation 这一节的：补上
        let s = Setup::new();
        s.act(&["init"]);
        let file = s.project.join("aipm.yaml");
        let text = std::fs::read_to_string(&file).unwrap();
        let from = text.find("\nisolation:\n").unwrap() + 1;
        let end = text[from..].lines().skip(1).scan(from + "isolation:\n".len(), |p, l| (l.is_empty() || l.starts_with([' ', '#'])).then(|| { *p += l.len() + 1; *p })).last().unwrap();
        std::fs::write(&file, format!("{}{}", &text[..from], &text[end..])).unwrap();
        assert!(s.value("isolation.mode").is_null());
        assert_eq!((s.open(), s.value("isolation.mode")), (DONE, Value::from("required")));
        assert_eq!(s.value("isolation.session.replace_claude_sandbox"), true);
    }

    #[test]
    fn without_claude_everything_else_is_done_and_it_goes_on_once_the_command_is_there() {
        let s = Setup::new();
        std::fs::remove_file(s.claude()).unwrap();
        let o = s.open();
        assert_eq!(at(&o), (true, Some(At::Claude)));
        assert!(o.stop.unwrap().problem.contains("没有找到 claude"));
        assert_eq!((s.state().as_str(), s.calls("bootstrap"), s.value("agents.command")), ("none", 1, Value::from("")));
        // 人在设置里改了隔离、填了启动命令：接着做，隔离不改回去
        s.act(&["config", "set", "isolation.mode", "warn"]);
        s.act(&["config", "set", "isolation.session.replace_claude_sandbox", "false"]);
        s.act(&["config", "set", "agents.command", "/opt/mine/claude -p"]);
        assert_eq!((s.open(), s.state().as_str(), s.calls("bootstrap")), (DONE, "queued", 1));
        assert_eq!((s.value("isolation.mode"), s.value("isolation.session.replace_claude_sandbox")), (Value::from("warn"), Value::Bool(false)));
        assert_eq!(s.value("agents.command"), "/opt/mine/claude -p");
        // 或者装上了 claude，重新找
        let s = Setup::new();
        std::fs::remove_file(s.claude()).unwrap();
        s.open();
        schedule::write_executable(&s.claude(), "#!/bin/sh\n").unwrap();
        assert_eq!((s.open(), s.state().as_str()), (DONE, "queued"));
    }

    #[test]
    fn a_failed_install_is_reported_and_retried_but_a_removed_schedule_stays_removed() {
        let s = Setup::new();
        std::fs::write(s.fake.join("fail"), "").unwrap();
        let o = s.open();
        assert_eq!(at(&o), (true, Some(At::Schedule)));
        assert!(o.stop.unwrap().problem.contains("Input/output error"));
        assert_eq!(s.state(), "queued"); // 已经记下要做：下次打开只补定时任务
        std::fs::remove_file(s.fake.join("fail")).unwrap();
        assert_eq!((s.open(), s.calls("bootstrap")), (DONE, 2));
        // 装上之后没了：是人移除的。重新了解项目（又是 queued）也不装回去，说明原因
        s.launchctl.remove(&s.plan()).unwrap();
        assert_eq!((at(&s.open()), s.calls("bootstrap")), ((true, Some(At::Schedule)), 2));
        s.set_state("done");
        assert_eq!((s.open(), s.calls("bootstrap")), (DONE, 2));
        // 以前的客户端装的（这里没有记录），人在设置里移除：一样
        let s = Setup::new();
        s.act(&["init"]);
        schedule_removed(&s.config, &s.project).unwrap();
        s.set_state("queued");
        assert_eq!((at(&s.open()), s.calls("bootstrap")), ((true, Some(At::Schedule)), 0));
    }

    #[test]
    fn an_installed_schedule_is_never_reinstalled_and_unsupported_systems_are_told() {
        let s = Setup::new();
        // 装着，但启动脚本是旧的：只重写脚本
        s.launchctl.install(&s.plan()).unwrap();
        std::fs::write(s.plan().shim_path, "#!/bin/sh\nold\n").unwrap();
        assert_eq!((s.open(), s.calls("bootout"), s.calls("bootstrap")), (DONE, 1, 1));
        assert_eq!(s.launchctl.query(&s.plan()).unwrap().state, "installed");
        // 被停用的不自动启用
        let s = Setup::new();
        s.launchctl.install(&s.plan()).unwrap();
        std::fs::write(s.fake.join("disabled"), format!("\t\"{}\" => disabled\n", s.plan().label)).unwrap();
        assert_eq!((at(&s.open()), s.calls("bootstrap")), ((true, Some(At::Schedule)), 1));
        let s = Setup::new();
        let o = s.run(true, false, None);
        assert_eq!((at(&o), s.state().as_str()), ((true, Some(At::Schedule)), "queued"));
        assert!(o.stop.unwrap().problem.contains("cron"));
    }

    #[test]
    fn two_triggers_at_once_do_it_once() {
        let s = Setup::new();
        let all: Vec<Outcome> = std::thread::scope(|t| {
            let hs: Vec<_> = (0..3).map(|_| t.spawn(|| s.open())).collect();
            hs.into_iter().map(|h| h.join().unwrap()).collect()
        });
        assert!(all.iter().all(|o| *o == DONE), "{all:?}");
        assert_eq!((s.calls("bootstrap"), s.value("approvals.approvers").as_array().unwrap().len()), (1, 1));
    }

    #[test]
    fn other_approvers_do_not_stop_it_and_nobody_is_added() {
        let s = Setup::new();
        s.act(&["init"]);
        let key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINPG3G7zTY468CF99ZzW8/G3/22s376b27j3H/Xh1wkO bob@laptop";
        s.act(&["config", "approver", "add", "--name", "bob", "--public-key", key, "--can", "all"]);
        assert_eq!((s.open(), s.state().as_str()), (DONE, "queued"));
        assert_eq!(s.value("approvals.approvers").as_array().unwrap().len(), 1);
        assert!(!s.home.join(".ssh").exists());
        // 签名密钥没准备成（只有一半）：一样不挡
        let s = Setup::new();
        std::fs::create_dir(s.home.join(".ssh")).unwrap();
        std::fs::write(s.home.join(".ssh").join(identity::KEY_FILE), "mine").unwrap();
        assert_eq!((s.open(), s.state().as_str()), (DONE, "queued"));
    }

    #[test]
    fn a_folder_that_cannot_be_connected_is_explained_and_left_alone() {
        let mut s = Setup::new();
        let root = s.project.clone();
        std::fs::create_dir_all(root.join("src")).unwrap();
        s.project = root.join("src");
        let o = s.open();
        assert_eq!(at(&o), (false, Some(At::Folder)));
        assert_eq!(o.stop.unwrap().use_instead.as_deref(), Some(&*root.to_string_lossy()));
        s.project = s.home.join("plain");
        std::fs::create_dir_all(&s.project).unwrap();
        let stop = s.open().stop.unwrap();
        assert!(stop.problem.contains("不是 Git 仓库") && stop.use_instead.is_none());
        assert!(!root.join("aipm.yaml").exists() && !s.project.join("aipm.yaml").exists() && !s.fake.join("calls").exists());
    }

    #[test]
    fn a_command_that_fails_says_why_and_can_be_retried() {
        let s = Setup::new();
        s.act(&["init"]);
        let file = s.project.join("aipm.yaml");
        let good = std::fs::read_to_string(&file).unwrap();
        std::fs::write(&file, good.replace("  command: \"\"\n", "  command: |\n\n")).unwrap();
        assert_ne!(std::fs::read_to_string(&file).unwrap(), good);
        let o = s.open();
        assert_eq!((at(&o), s.state().as_str(), s.calls("bootstrap")), ((true, Some(At::Config)), "none", 0));
        assert!(o.stop.unwrap().problem.contains("手工改"));
        std::fs::write(&file, good).unwrap();
        assert_eq!(s.open(), DONE);
    }
}
