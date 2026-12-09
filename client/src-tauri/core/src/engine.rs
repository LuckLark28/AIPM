//! 调用引擎：在项目目录里运行 `aipm <参数> --json`，返回解析好的 JSON，或者一个结构化的错误（退出码、标准错误）。
//!
//! 工作台不存业务数据，读写都通过 `aipm` 命令（docs/design/03-workbench.md 1.2）。这一批只读：命令层只放行白名单里的
//! 只读子命令和它们的选项，别的一律拒绝，写命令从界面上漏不过来。参数直接交给进程，不经过 shell。

use serde::Serialize;
use serde_json::Value;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

/// 引擎命令的环境变量：`AIPM_WORKBENCH_ENGINE="PYTHONPATH=/repo/src /repo/.venv/bin/python -m aipm"`。
/// 开头的 `名字=值` 是环境变量，其余按空白分开（不支持引号，路径里不能有空格）。
pub const ENGINE_ENV: &str = "AIPM_WORKBENCH_ENGINE";

/// 一次调用的时限。只读命令通常一秒内结束。
pub const TIMEOUT: Duration = Duration::from_secs(60);

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EngineCommand {
    pub program: String,
    pub args: Vec<String>,
    pub env: Vec<(String, String)>,
    /// 从哪里来的：环境变量，还是开发时默认的仓库里的引擎。
    pub source: &'static str,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct EngineError {
    /// not_allowed（不在白名单里）、bad_project、config、spawn、timeout、exit（退出码非 0）、bad_output（不是 JSON）
    pub kind: String,
    pub message: String,
    pub exit_code: Option<i32>,
    pub stderr: String,
}

impl EngineError {
    pub fn new(kind: &str, message: impl Into<String>) -> Self {
        EngineError {
            kind: kind.into(),
            message: message.into(),
            exit_code: None,
            stderr: String::new(),
        }
    }
}

impl EngineCommand {
    pub fn parse(spec: &str, source: &'static str) -> Result<Self, String> {
        let mut env = Vec::new();
        let mut words = spec.split_whitespace().peekable();
        while let Some(w) = words.peek() {
            match w.split_once('=') {
                Some((k, v))
                    if !k.is_empty()
                        && k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
                        && !k.starts_with(|c: char| c.is_ascii_digit()) =>
                {
                    env.push((k.to_string(), v.to_string()));
                    words.next();
                }
                _ => break,
            }
        }
        let program = words.next().ok_or_else(|| format!("{ENGINE_ENV} 里没有要运行的程序"))?.to_string();
        Ok(EngineCommand {
            program,
            args: words.map(String::from).collect(),
            env,
            source,
        })
    }

    /// 开发时默认用这个仓库里的引擎（打包进客户端是后面的事，设计 1.1）：
    /// `PYTHONPATH=<仓库>/src <仓库>/.venv/bin/python -m aipm`。仓库的位置在编译时由 client/src-tauri/core 往上三层得到。
    pub fn dev_default() -> Self {
        let repo = repo_root();
        EngineCommand {
            program: repo.join(".venv/bin/python").to_string_lossy().into_owned(),
            args: vec!["-m".into(), "aipm".into()],
            env: vec![("PYTHONPATH".into(), repo.join("src").to_string_lossy().into_owned())],
            source: "default",
        }
    }

    /// 环境变量设了就用它，否则用开发时的默认值。
    pub fn resolve() -> Result<Self, String> {
        match std::env::var(ENGINE_ENV) {
            Ok(s) if !s.trim().is_empty() => Self::parse(&s, "env"),
            _ => Ok(Self::dev_default()),
        }
    }

    pub fn describe(&self) -> String {
        let mut parts: Vec<String> = self.env.iter().map(|(k, v)| format!("{k}={v}")).collect();
        parts.push(self.program.clone());
        parts.extend(self.args.iter().cloned());
        parts.join(" ")
    }
}

fn repo_root() -> PathBuf {
    let manifest = Path::new(env!("CARGO_MANIFEST_DIR"));
    let root = manifest.join("../../..");
    root.canonicalize().unwrap_or(root)
}

// ---------- 白名单 ----------

#[derive(Debug, Clone, Copy)]
enum Opt {
    /// 不带值的开关，例如 --all
    Flag(&'static str),
    /// 带一个编号的选项，例如 --change CHG-0001
    Id(&'static str),
}

struct Rule {
    path: &'static [&'static str],
    opts: &'static [Opt],
}

/// 这一批界面用到的只读命令。都是设计里写明只读、不产生状态提交的（03-workbench.md 第 8、9 节）。
/// 加命令之前先确认它在引擎里是只读的；写命令要等到界面的写操作那一批，并单独核对。
const READ_ONLY: &[Rule] = &[
    Rule {
        path: &["inbox"],
        opts: &[],
    },
    Rule {
        path: &["status"],
        opts: &[Opt::Flag("--all"), Opt::Id("--change")],
    },
    Rule {
        path: &["history"],
        opts: &[Opt::Id("--change")],
    },
    Rule {
        path: &["draft", "list"],
        opts: &[],
    },
];

/// 编号：大写字母开头，一个连字符，后面是数字（CHG-0001、D-0001、CAND-0001）。
fn is_id(s: &str) -> bool {
    match s.split_once('-') {
        Some((prefix, num)) => {
            (1..=8).contains(&prefix.len())
                && prefix.chars().all(|c| c.is_ascii_uppercase())
                && (1..=8).contains(&num.len())
                && num.chars().all(|c| c.is_ascii_digit())
        }
        None => false,
    }
}

/// 核对参数：必须是白名单里的一条只读命令，选项只能是这条命令允许的，每个最多一次。
/// 返回要交给引擎的完整参数（末尾加上 --json）。
pub fn check_args(args: &[String]) -> Result<Vec<String>, EngineError> {
    let refuse = |why: String| Err(EngineError::new("not_allowed", why));
    let shown = args.join(" ");
    let rule = READ_ONLY
        .iter()
        .filter(|r| args.len() >= r.path.len() && r.path.iter().zip(args).all(|(a, b)| a == b))
        .max_by_key(|r| r.path.len());
    let Some(rule) = rule else {
        return refuse(format!("工作台这一批只能运行只读命令，aipm {shown} 不在允许的范围里"));
    };
    let mut out: Vec<String> = rule.path.iter().map(|s| s.to_string()).collect();
    let mut seen: Vec<&str> = Vec::new();
    let mut rest = args[rule.path.len()..].iter();
    while let Some(arg) = rest.next() {
        let Some(opt) = rule
            .opts
            .iter()
            .find(|o| matches!(o, Opt::Flag(n) | Opt::Id(n) if *n == arg.as_str()))
        else {
            return refuse(format!(
                "aipm {} 不接受参数 {arg}（工作台只放行白名单里的选项）",
                rule.path.join(" ")
            ));
        };
        let (Opt::Flag(name) | Opt::Id(name)) = *opt;
        if seen.contains(&name) {
            return refuse(format!("参数 {name} 重复了"));
        }
        seen.push(name);
        out.push(name.to_string());
        if let Opt::Id(_) = opt {
            match rest.next() {
                Some(v) if is_id(v) => out.push(v.clone()),
                Some(v) => return refuse(format!("{name} 后面要跟一个编号（例如 CHG-0001），不是 {v}")),
                None => return refuse(format!("{name} 后面缺编号")),
            }
        }
    }
    out.push("--json".into());
    Ok(out)
}

// ---------- 运行 ----------

/// 项目目录必须是存在的绝对路径。
pub fn check_project(project: &str) -> Result<PathBuf, EngineError> {
    let p = Path::new(project);
    if !p.is_absolute() {
        return Err(EngineError::new("bad_project", format!("项目路径要是绝对路径：{project}")));
    }
    if !p.is_dir() {
        return Err(EngineError::new("bad_project", format!("找不到项目目录：{project}")));
    }
    Ok(p.to_path_buf())
}

fn tail(s: &str, max: usize) -> String {
    let s = s.trim();
    if s.len() <= max {
        return s.to_string();
    }
    let mut start = s.len() - max;
    while !s.is_char_boundary(start) {
        start += 1;
    }
    format!("…{}", &s[start..])
}

/// 运行一条（已核对的）只读命令。
pub fn run(cmd: &EngineCommand, project: &Path, args: &[String], timeout: Duration) -> Result<Value, EngineError> {
    let full = check_args(args)?;
    let mut c = Command::new(&cmd.program);
    c.args(&cmd.args)
        .args(&full)
        .current_dir(project)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // 引擎靠 AIPM_ 开头的环境变量区分角色会话、状态目录等；客户端是人，不能把这些带进去
    for (k, _) in std::env::vars_os() {
        if k.to_string_lossy().starts_with("AIPM_") {
            c.env_remove(&k);
        }
    }
    for (k, v) in &cmd.env {
        c.env(k, v);
    }
    let mut child = c.spawn().map_err(|e| {
        EngineError::new(
            "spawn",
            format!("启动不了引擎（{}）：{e}。用环境变量 {ENGINE_ENV} 指定引擎命令", cmd.describe()),
        )
    })?;
    let mut out = child.stdout.take().expect("stdout");
    let mut err = child.stderr.take().expect("stderr");
    let out_t = thread::spawn(move || {
        let mut b = Vec::new();
        let _ = out.read_to_end(&mut b);
        b
    });
    let err_t = thread::spawn(move || {
        let mut b = Vec::new();
        let _ = err.read_to_end(&mut b);
        b
    });
    let started = Instant::now();
    let status = loop {
        match child.try_wait() {
            Ok(Some(s)) => break s,
            Ok(None) if started.elapsed() > timeout => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(EngineError::new(
                    "timeout",
                    format!("aipm {} 超过 {} 秒没有结束，已停止", full.join(" "), timeout.as_secs()),
                ));
            }
            Ok(None) => thread::sleep(Duration::from_millis(20)),
            Err(e) => return Err(EngineError::new("spawn", format!("等待引擎结束时出错：{e}"))),
        }
    };
    let stdout = String::from_utf8_lossy(&out_t.join().unwrap_or_default()).into_owned();
    let stderr = String::from_utf8_lossy(&err_t.join().unwrap_or_default()).into_owned();
    if !status.success() {
        return Err(EngineError {
            kind: "exit".into(),
            message: format!(
                "aipm {} 失败（退出码 {}）",
                full.join(" "),
                status.code().map_or("?".into(), |c| c.to_string())
            ),
            exit_code: status.code(),
            stderr: tail(&stderr, 4000),
        });
    }
    serde_json::from_str(&stdout).map_err(|e| EngineError {
        kind: "bad_output".into(),
        message: format!("aipm {} 的输出不是 JSON：{e}", full.join(" ")),
        exit_code: status.code(),
        stderr: tail(&format!("{}\n{}", tail(&stdout, 1000), stderr), 4000),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn allows_the_read_only_commands() {
        assert_eq!(check_args(&s(&["inbox"])).unwrap(), s(&["inbox", "--json"]));
        assert_eq!(check_args(&s(&["status", "--all"])).unwrap(), s(&["status", "--all", "--json"]));
        assert_eq!(
            check_args(&s(&["status", "--change", "CHG-0001"])).unwrap(),
            s(&["status", "--change", "CHG-0001", "--json"])
        );
        assert_eq!(
            check_args(&s(&["history", "--change", "CHG-0012"])).unwrap(),
            s(&["history", "--change", "CHG-0012", "--json"])
        );
        assert_eq!(check_args(&s(&["draft", "list"])).unwrap(), s(&["draft", "list", "--json"]));
    }

    #[test]
    fn refuses_write_commands() {
        for args in [
            vec!["approve", "--change", "CHG-0001"],
            vec!["reject", "--change", "CHG-0001", "--reason", "x"],
            vec!["answer", "Q-1", "--change", "CHG-0001", "--text", "x"],
            vec!["draft", "new", "--title", "x"],
            vec!["draft", "discard", "D-0001"],
            vec!["draft"],
            vec!["new", "--title", "x"],
            vec!["dispatch"],
            vec!["deploy", "run"],
            vec!["config", "set", "x", "y"],
            vec!["init"],
            vec!["suspend", "--change", "CHG-0001", "--reason", "x"],
            vec!["candidate", "approve", "CAND-0001"],
            vec!["discuss", "CHG-0001"],
            vec![],
        ] {
            let e = check_args(&s(&args)).unwrap_err();
            assert_eq!(e.kind, "not_allowed", "{args:?}");
        }
    }

    #[test]
    fn refuses_unknown_or_malformed_options() {
        for args in [
            vec!["inbox", "--at", "2026-01-01T00:00:00Z"],
            vec!["inbox", "--json"],
            vec!["status", "--all", "--all"],
            vec!["status", "--change"],
            vec!["status", "--change", "--all"],
            vec!["status", "--change", "chg-1"],
            vec!["status", "--change", "CHG-0001;rm"],
            vec!["status", "--change", "../CHG-1"],
            vec!["status", "--change=CHG-0001"],
            vec!["status", "--chang", "CHG-0001"],
            vec!["status", "CHG-0001"],
            vec!["history", " --change", "CHG-0001"],
            vec!["history", "--all"],
            vec!["draft", "list", "--all"],
            vec!["Inbox"],
        ] {
            let e = check_args(&s(&args)).unwrap_err();
            assert_eq!(e.kind, "not_allowed", "{args:?}");
        }
    }

    #[test]
    fn ids() {
        for ok in ["CHG-0001", "D-1", "CAND-0001", "SIG-12345678"] {
            assert!(is_id(ok), "{ok}");
        }
        for bad in [
            "",
            "CHG",
            "CHG-",
            "-1",
            "chg-1",
            "CHG-1a",
            "CHG-1-2",
            "CHG_1",
            "ABCDEFGHI-1",
            "CHG-123456789",
            "CHG-０１",
        ] {
            assert!(!is_id(bad), "{bad}");
        }
    }

    #[test]
    fn parses_engine_command() {
        let c = EngineCommand::parse("PYTHONPATH=/r/src FOO=1 /r/.venv/bin/python -m aipm", "env").unwrap();
        assert_eq!(c.program, "/r/.venv/bin/python");
        assert_eq!(c.args, s(&["-m", "aipm"]));
        assert_eq!(c.env, vec![("PYTHONPATH".into(), "/r/src".into()), ("FOO".into(), "1".into())]);
        assert_eq!(c.describe(), "PYTHONPATH=/r/src FOO=1 /r/.venv/bin/python -m aipm");
        let c = EngineCommand::parse("  aipm  ", "env").unwrap();
        assert_eq!((c.program.as_str(), c.args.len(), c.env.len()), ("aipm", 0, 0));
        assert!(EngineCommand::parse("A=1 B=2", "env").is_err());
        assert!(EngineCommand::parse("", "env").is_err());
        // 不是 名字=值 的形式时当成程序：=x、1A=x
        assert_eq!(EngineCommand::parse("=x aipm", "env").unwrap().program, "=x");
    }

    #[test]
    fn dev_default_points_at_repo_engine() {
        let c = EngineCommand::dev_default();
        assert!(c.program.ends_with(".venv/bin/python"), "{}", c.program);
        assert_eq!(c.args, s(&["-m", "aipm"]));
        assert!(c.env[0].1.ends_with("/src"));
        assert!(Path::new(&c.env[0].1).join("aipm").is_dir(), "仓库里的引擎源码：{}", c.env[0].1);
    }

    // 用 /bin/sh 扮演引擎：参数原样传进去，--json 加在最后，不经过 shell 展开，AIPM_ 开头的环境变量不带进去
    fn fake(script: &str) -> EngineCommand {
        EngineCommand {
            program: "/bin/sh".into(),
            args: s(&["-c", script, "sh"]),
            env: vec![("FAKE_ENV".into(), "yes".into())],
            source: "test",
        }
    }

    #[test]
    fn runs_and_parses_json() {
        let dir = crate::testdir::TempDir::new();
        let cmd = fake(r#"printf '{"argv":"%s","env":"%s","role":"%s","cwd":"%s"}' "$*" "$FAKE_ENV" "${AIPM_ROLE:-none}" "$(pwd -P)""#);
        std::env::set_var("AIPM_ROLE", "dev");
        let v = run(&cmd, dir.path(), &s(&["status", "--change", "CHG-0001"]), TIMEOUT).unwrap();
        std::env::remove_var("AIPM_ROLE");
        assert_eq!(v["argv"], "status --change CHG-0001 --json");
        assert_eq!(v["env"], "yes");
        assert_eq!(v["role"], "none");
        assert_eq!(v["cwd"], dir.path().canonicalize().unwrap().to_string_lossy().as_ref());
    }

    #[test]
    fn refused_args_never_start_the_engine() {
        let dir = crate::testdir::TempDir::new();
        let marker = dir.path().join("ran");
        let cmd = fake(&format!("touch {}", marker.display()));
        let e = run(&cmd, dir.path(), &s(&["approve"]), TIMEOUT).unwrap_err();
        assert_eq!(e.kind, "not_allowed");
        assert!(!marker.exists());
    }

    #[test]
    fn reports_exit_code_and_stderr() {
        let dir = crate::testdir::TempDir::new();
        let e = run(
            &fake("echo '错误：变更 CHG-9 不存在。' >&2; exit 2"),
            dir.path(),
            &s(&["inbox"]),
            TIMEOUT,
        )
        .unwrap_err();
        assert_eq!(e.kind, "exit");
        assert_eq!(e.exit_code, Some(2));
        assert_eq!(e.stderr, "错误：变更 CHG-9 不存在。");
    }

    #[test]
    fn reports_non_json_output() {
        let dir = crate::testdir::TempDir::new();
        let e = run(&fake("echo not json"), dir.path(), &s(&["inbox"]), TIMEOUT).unwrap_err();
        assert_eq!(e.kind, "bad_output");
        assert!(e.stderr.contains("not json"));
    }

    #[test]
    fn times_out() {
        let dir = crate::testdir::TempDir::new();
        let e = run(&fake("sleep 5"), dir.path(), &s(&["inbox"]), Duration::from_millis(200)).unwrap_err();
        assert_eq!(e.kind, "timeout");
    }

    #[test]
    fn missing_program_is_a_spawn_error() {
        let dir = crate::testdir::TempDir::new();
        let cmd = EngineCommand {
            program: "/nonexistent/python".into(),
            args: vec![],
            env: vec![],
            source: "test",
        };
        assert_eq!(run(&cmd, dir.path(), &s(&["inbox"]), TIMEOUT).unwrap_err().kind, "spawn");
    }

    #[test]
    fn project_must_be_an_existing_absolute_dir() {
        assert_eq!(check_project("relative/path").unwrap_err().kind, "bad_project");
        assert_eq!(check_project("/nonexistent/aipm-project").unwrap_err().kind, "bad_project");
        let dir = crate::testdir::TempDir::new();
        assert!(check_project(&dir.path().to_string_lossy()).is_ok());
    }

    // 仓库里真实的引擎：不是项目的目录里运行，退出码非 0，标准错误里是引擎的原话
    #[test]
    fn real_engine_outside_a_project() {
        let dir = crate::testdir::TempDir::new();
        let e = run(&EngineCommand::dev_default(), dir.path(), &s(&["inbox"]), TIMEOUT).unwrap_err();
        assert_eq!(e.kind, "exit", "{e:?}");
        assert!(e.stderr.contains("错误"), "{e:?}");
    }

    // 在一个真实的项目上跑全部白名单命令：WORKBENCH_TEST_PROJECT=<项目目录> cargo test -- --ignored
    // （示例项目用 client/scripts/make_fixtures.py 建）
    #[test]
    #[ignore]
    fn real_engine_on_a_project() {
        let project = std::env::var("WORKBENCH_TEST_PROJECT").expect("设置 WORKBENCH_TEST_PROJECT");
        let dir = check_project(&project).unwrap();
        let cmd = EngineCommand::dev_default();
        let inbox = run(&cmd, &dir, &s(&["inbox"]), TIMEOUT).unwrap();
        assert!(inbox["items"].is_array() && inbox["dispatcher"].is_object());
        let status = run(&cmd, &dir, &s(&["status", "--all"]), TIMEOUT).unwrap();
        let first = status["changes"][0]["change_id"].as_str().unwrap().to_string();
        assert_eq!(
            run(&cmd, &dir, &s(&["status", "--change", &first]), TIMEOUT).unwrap()["changes"][0]["change_id"],
            first.as_str()
        );
        assert!(run(&cmd, &dir, &s(&["history", "--change", &first]), TIMEOUT).unwrap()["events"].is_array());
        assert!(run(&cmd, &dir, &s(&["draft", "list"]), TIMEOUT).unwrap()["drafts"].is_array());
        let e = run(&cmd, &dir, &s(&["history", "--change", "CHG-9999"]), TIMEOUT).unwrap_err();
        assert_eq!((e.kind.as_str(), e.exit_code), ("exit", Some(2)), "{e:?}");
    }

    #[test]
    fn tail_keeps_char_boundaries() {
        assert_eq!(tail("  abc  ", 10), "abc");
        let t = tail("错误错误错误", 4);
        assert!(t.starts_with('…'));
    }
}
