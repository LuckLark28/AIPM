//! 准备签名身份：让一个人在一台电脑上接入项目之后马上就能批准、回答，不用自己生成密钥、登记审批人。
//!
//! - 工作台有一把自己的密钥，所有项目共用：`~/.ssh/aipm_workbench_ed25519`（没有口令）。必须放在 ~/.ssh：引擎的隔离默认挡住
//!   这个目录（isolation.DEFAULT_SECRETS）；定时任务里没有 AIPM_SIGNING_KEY，放在别处的密钥引擎不知道要挡。
//! - 人已经选了密钥（环境变量 AIPM_SIGNING_KEY、引擎命令里写的、设置里选的）就用那一把，不生成。
//! - 只在项目一个审批人都没有时自动登记；已经有审批人、这把密钥不在里面时不登记，等人点“把我加为审批人”（join）。
//! - 已有的文件从不覆盖、不修改；私钥只看在不在，不打开。设置里只存路径。
//!
//! 自动的只有准备。签名只在人点了某个操作、运行那条写命令时发生；定时任务、它的 plist、启动脚本和 AI 会话都拿不到密钥和它的路径
//! （engine::for_files、引擎的 agents.NOT_FOR_SESSIONS）。

use crate::engine::{self, is_approver_name, EngineCommand, EngineError};
use crate::{keys, settings};
use serde::Serialize;
use serde_json::Value;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

/// 工作台自己的密钥的文件名（在 ~/.ssh 里）。
pub const KEY_FILE: &str = "aipm_workbench_ed25519";
const KEYGEN: &str = "/usr/bin/ssh-keygen";
const LOCK_FILE: &str = "signing.lock";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Registration {
    /// 这次登记的
    Added,
    /// 早就登记过
    Already,
    /// 项目已经有审批人，这把密钥不在里面：等人决定
    NeedsYou,
    /// 项目没有启用签名（approvals.signing: off），不用准备
    Off,
}

/// 准备的结果，给界面说清楚做了什么。
#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Identity {
    pub registration: Registration,
    /// 登记的名字
    pub name: Option<String>,
    /// 签名用的密钥（路径）。NeedsYou 时可能还没有
    pub key_path: Option<String>,
    /// 这次新生成的
    pub generated: bool,
}

/// 在哪里准备。测试换成临时目录，不碰真的 ~/.ssh。
pub struct Places<'a> {
    pub home: &'a Path,
    /// 客户端的配置目录（settings.json）
    pub config: &'a Path,
    /// 启动客户端的环境里的 AIPM_SIGNING_KEY
    pub env_key: Option<&'a str>,
}

fn err(message: impl Into<String>) -> EngineError {
    EngineError::new("identity", message)
}

fn present(p: &Path) -> bool {
    p.symlink_metadata().is_ok() // 断了的符号链接也算在：不能往它指的地方写
}

/// 工作台自己的密钥：有就用，没有就生成。返回（私钥的路径，是不是刚生成的）。调用方拿着锁。
fn workbench_key(home: &Path) -> Result<(PathBuf, bool), EngineError> {
    let dir = home.join(".ssh");
    let key = dir.join(KEY_FILE);
    let public = dir.join(format!("{KEY_FILE}.pub"));
    match (present(&key), present(&public)) {
        (true, true) => return Ok((key, false)),
        (true, false) => {
            return Err(err(format!(
                "{} 在，旁边的 {KEY_FILE}.pub 不在。没有动它：把公钥放回来（ssh-keygen -y 可以从私钥得到），或者把这个文件移走再重试",
                key.display()
            )))
        }
        (false, true) => {
            return Err(err(format!("{} 在，对应的私钥 {KEY_FILE} 不在。没有动它：把私钥放回来，或者把这个文件移走再重试", public.display())))
        }
        (false, false) => {}
    }
    if !dir.exists() {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().mode(0o700).create(&dir).map_err(|e| err(format!("建不了 {}：{e}", dir.display())))?;
    }
    // 标准输入是空的：文件在这之间冒出来时，ssh-keygen 问要不要覆盖，读不到回答就退出，不会覆盖
    let out = Command::new(KEYGEN)
        .args(["-q", "-t", "ed25519", "-N", "", "-C", "AIPM Workbench", "-f"])
        .arg(&key)
        .stdin(Stdio::null())
        .output()
        .map_err(|e| err(format!("运行不了 {KEYGEN}：{e}")))?;
    if !out.status.success() || !key.is_file() || !public.is_file() {
        let said = format!("{}{}", String::from_utf8_lossy(&out.stderr), String::from_utf8_lossy(&out.stdout));
        return Err(err(format!("没有生成签名密钥 {}：{}", key.display(), engine::tail(&said, 500))));
    }
    Ok((key, true))
}

/// 审批人的名字从 git 的 user.name 来，改成引擎认的写法（signing.NAME）：空白换成 -，去掉别的字符。
/// 一个能用的字符都没有时（例如中文名）用邮箱 @ 前面的部分，再没有用系统的用户名。
pub fn approver_name(candidates: &[Option<String>]) -> String {
    for c in candidates.iter().flatten() {
        let words: Vec<String> = c
            .split_whitespace()
            .map(|w| w.chars().filter(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-')).collect::<String>())
            .filter(|w| !w.is_empty())
            .collect();
        let name: String = words.join("-").trim_matches(|c: char| !c.is_ascii_alphanumeric()).chars().take(40).collect();
        if is_approver_name(&name) {
            return name;
        }
    }
    "owner".into()
}

fn git_config(project: &Path, key: &str) -> Option<String> {
    let out = Command::new("git").args(["config", "--get", key]).current_dir(project).stdin(Stdio::null()).output().ok()?;
    let v = String::from_utf8_lossy(&out.stdout).trim().to_string();
    (out.status.success() && !v.is_empty()).then_some(v)
}

/// 公钥的类型和内容（不比注释）。
fn core_of(key: &str) -> Vec<&str> {
    key.split_whitespace().take(2).collect()
}

fn approvers(cmd: &EngineCommand, project: &Path) -> Result<Vec<(String, String)>, EngineError> {
    let cfg = engine::run(cmd, project, &["config".into(), "get".into()], engine::TIMEOUT)?;
    let value = &cfg["items"]["approvals.approvers"]["value"];
    let text = |v: &Value| v.as_str().unwrap_or("").to_string();
    match value {
        Value::Null => Ok(vec![]),
        Value::Array(list) => Ok(list.iter().map(|a| (text(&a["name"]), text(&a["key"]))).collect()),
        _ => Err(err("aipm.yaml 的 approvals.approvers 不是一个列表：先改对它")),
    }
}

/// 准备签名身份。做过了再做一次没有影响；两处同时触发时一个接一个地做（锁），后一个看到已经做好。
/// 哪一步没做成就停在那里、说清楚，再运行一次接着做。
/// cmd 是没有带上设置里的密钥的引擎命令。join：人点了“把我加为审批人”，项目已经有别的审批人也登记。
pub fn prepare(cmd: &EngineCommand, project: &Path, at: &Places, join: bool) -> Result<Identity, EngineError> {
    std::fs::create_dir_all(at.config).map_err(|e| err(format!("建不了客户端的配置目录：{e}")))?;
    let lock = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(at.config.join(LOCK_FILE))
        .and_then(|f| f.lock().map(|_| f))
        .map_err(|e| err(format!("等不到准备签名密钥的锁：{e}")))?;
    let result = prepare_locked(cmd, project, at, join);
    drop(lock);
    result
}

fn prepare_locked(cmd: &EngineCommand, project: &Path, at: &Places, join: bool) -> Result<Identity, EngineError> {
    let doctor = engine::run(cmd, project, &["doctor".into(), "signing".into()], engine::TIMEOUT)?;
    if doctor["enabled"] == Value::Bool(false) {
        return Ok(Identity { registration: Registration::Off, name: None, key_path: None, generated: false });
    }
    let mut stored = settings::load(at.config);
    let chosen = engine::signing_key(at.env_key, cmd, stored.signing_key.as_deref());
    let registered = approvers(cmd, project)?;
    if registered.is_empty() || join || chosen.path.is_some() {
        // 下面要用到密钥
    } else {
        return Ok(Identity { registration: Registration::NeedsYou, name: None, key_path: None, generated: false });
    }

    let (path, generated) = match &chosen.path {
        // 环境变量里直接放着私钥的内容（不是路径）：不能出现在错误里，也没有旁边的公钥可以登记
        Some(p) if p.contains('\n') || p.starts_with("-----") => {
            return Err(err("AIPM_SIGNING_KEY 里是密钥的内容，不是文件的路径：工作台找不到它的公钥。把它改成私钥文件的路径"))
        }
        Some(p) => (p.clone(), false),
        None => {
            let (key, new) = workbench_key(at.home)?;
            (key.to_string_lossy().into_owned(), new)
        }
    };
    let info = keys::inspect(&path, Some(at.home)).map_err(err)?;
    if chosen.path.is_none() {
        stored.signing_key = Some(info.key_path.clone());
        settings::save(at.config, &stored).map_err(|e| err(format!("密钥在 {}，但没有存进客户端的设置：{e}", info.key_path)))?;
    }
    let done = |registration, name| Identity { registration, name, key_path: Some(info.key_path.clone()), generated };

    if let Some((name, _)) = registered.iter().find(|(_, k)| core_of(k) == core_of(&info.public_key)) {
        return Ok(done(Registration::Already, Some(name.clone())));
    }
    if !registered.is_empty() && !join {
        return Ok(done(Registration::NeedsYou, None));
    }
    let email = git_config(project, "user.email").and_then(|e| e.split('@').next().map(String::from));
    let base = approver_name(&[git_config(project, "user.name"), email, std::env::var("USER").ok()]);
    let taken = |n: &str| registered.iter().any(|(r, _)| r == n);
    let name = std::iter::once(base.clone()).chain((2..).map(|i| format!("{base}-{i}"))).find(|n| !taken(n)).unwrap_or(base);
    let args: Vec<String> = ["config", "approver", "add", "--name", &name, "--public-key", &info.public_key, "--can", "all"].map(String::from).into();
    engine::act(cmd, project, &args, engine::WRITE_TIMEOUT)?;
    Ok(done(Registration::Added, Some(name)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testdir::TempDir;

    fn git(dir: &Path, args: &[&str]) {
        let out = Command::new("git").args(args).current_dir(dir).output().unwrap();
        assert!(out.status.success(), "{args:?} {}", String::from_utf8_lossy(&out.stderr));
    }

    /// 一个刚接入的项目（真的引擎），加上临时的家目录和配置目录。
    struct Setup {
        _tmp: TempDir,
        home: PathBuf,
        config: PathBuf,
        project: PathBuf,
        cmd: EngineCommand,
    }

    impl Setup {
        fn new() -> Self {
            let tmp = TempDir::new();
            let root = tmp.path().canonicalize().unwrap();
            let (home, config, project) = (root.join("home"), root.join("config"), root.join("project"));
            for d in [&home, &project] {
                std::fs::create_dir_all(d).unwrap();
            }
            git(&project, &["init", "-q", "-b", "main"]);
            git(&project, &["config", "user.name", "Ada Lovelace"]);
            git(&project, &["config", "user.email", "ada@example.com"]);
            git(&project, &["commit", "-q", "--allow-empty", "-m", "start"]);
            let mut cmd = EngineCommand::dev_default();
            cmd.env.push(("HOME".into(), home.to_string_lossy().into_owned()));
            engine::act(&cmd, &project, &["init".to_string()], engine::WRITE_TIMEOUT).unwrap();
            Setup { _tmp: tmp, home, config, project, cmd }
        }

        fn prepare(&self, env: Option<&str>, join: bool) -> Result<Identity, EngineError> {
            prepare(&self.cmd, &self.project, &Places { home: &self.home, config: &self.config, env_key: env }, join)
        }

        fn key(&self) -> PathBuf {
            self.home.join(".ssh").join(KEY_FILE)
        }

        fn doctor(&self) -> Value {
            let stored = settings::load(&self.config).signing_key;
            let cmd = self.cmd.clone().with_signing_key(None, stored.as_deref());
            engine::run(&cmd, &self.project, &["doctor".into(), "signing".into()], engine::TIMEOUT).unwrap()
        }
    }

    fn mode(p: &Path) -> u32 {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(p).unwrap().permissions().mode() & 0o777
    }

    #[test]
    fn makes_a_key_registers_it_and_signing_works() {
        let s = Setup::new();
        let first = s.prepare(None, false).unwrap();
        assert_eq!((first.registration, first.name.as_deref(), first.generated), (Registration::Added, Some("Ada-Lovelace"), true));
        assert_eq!((mode(&s.home.join(".ssh")), mode(&s.key())), (0o700, 0o600));
        assert!(std::fs::read_to_string(s.home.join(".ssh").join(format!("{KEY_FILE}.pub"))).unwrap().trim().ends_with("AIPM Workbench"));
        // 设置里只有路径
        let text = std::fs::read_to_string(s.config.join(settings::FILE)).unwrap();
        assert!(text.contains(KEY_FILE) && !text.contains("PRIVATE") && !text.contains("ssh-ed25519"));
        let d = s.doctor();
        assert_eq!((&d["ok"], &d["name"]), (&Value::Bool(true), &Value::from("Ada-Lovelace")), "{d}");
        // 再来一次：什么都不变
        let before = (std::fs::metadata(s.key()).unwrap().modified().unwrap(), std::fs::read_to_string(s.project.join("aipm.yaml")).unwrap());
        let again = s.prepare(None, false).unwrap();
        assert_eq!((again.registration, again.generated), (Registration::Already, false));
        assert_eq!(before, (std::fs::metadata(s.key()).unwrap().modified().unwrap(), std::fs::read_to_string(s.project.join("aipm.yaml")).unwrap()));
        // 给定时任务和启动脚本的命令里没有它
        let files = s.cmd.clone().with_signing_key(None, Some(&s.key().to_string_lossy())).for_files();
        assert!(!files.describe().contains(KEY_FILE));
    }

    #[test]
    fn two_triggers_at_once_make_one_key_and_one_approver() {
        let s = Setup::new();
        let results: Vec<Identity> = std::thread::scope(|t| {
            let hs: Vec<_> = (0..3).map(|_| t.spawn(|| s.prepare(None, false).unwrap())).collect();
            hs.into_iter().map(|h| h.join().unwrap()).collect()
        });
        assert_eq!(results.iter().filter(|r| r.generated).count(), 1);
        assert_eq!(results.iter().filter(|r| r.registration == Registration::Added).count(), 1);
        assert_eq!(approvers(&s.cmd, &s.project).unwrap().len(), 1);
    }

    #[test]
    fn does_not_join_a_project_that_already_has_approvers_until_asked() {
        let s = Setup::new();
        let other = s.home.join("other");
        assert!(Command::new(KEYGEN).args(["-q", "-t", "ed25519", "-N", "", "-C", "x", "-f"]).arg(&other).status().unwrap().success());
        let public = std::fs::read_to_string(s.home.join("other.pub")).unwrap();
        let add = ["config", "approver", "add", "--name", "Ada-Lovelace", "--public-key", public.trim(), "--can", "all"].map(String::from);
        engine::act(&s.cmd, &s.project, &add, engine::WRITE_TIMEOUT).unwrap();

        let r = s.prepare(None, false).unwrap();
        assert_eq!((r.registration, r.key_path), (Registration::NeedsYou, None));
        assert!(!s.home.join(".ssh").exists() && !s.config.join(settings::FILE).exists()); // 人没点之前连密钥都不生成
        // 人选了已经登记的那一把：认出来，不生成、不登记
        let r = s.prepare(Some(&other.to_string_lossy()), false).unwrap();
        assert_eq!((r.registration, r.name.as_deref()), (Registration::Already, Some("Ada-Lovelace")));
        assert!(!s.home.join(".ssh").exists());
        // 点了“把我加为审批人”：名字被占了就换一个
        let r = s.prepare(None, true).unwrap();
        assert_eq!((r.registration, r.name.as_deref(), r.generated), (Registration::Added, Some("Ada-Lovelace-2"), true));
        assert_eq!(s.doctor()["name"], "Ada-Lovelace-2");
    }

    #[test]
    fn uses_the_key_the_person_chose_and_never_prints_key_contents() {
        let s = Setup::new();
        let mine = s.home.join("mine");
        assert!(Command::new(KEYGEN).args(["-q", "-t", "ed25519", "-N", "", "-C", "me", "-f"]).arg(&mine).status().unwrap().success());
        settings::save(&s.config, &settings::Settings { signing_key: Some(mine.to_string_lossy().into_owned()) }).unwrap();
        let r = s.prepare(None, false).unwrap();
        assert_eq!((r.registration, r.generated, r.key_path.as_deref()), (Registration::Added, false, Some(&*mine.to_string_lossy())));
        assert!(!s.home.join(".ssh").exists());
        let e = s.prepare(Some("-----BEGIN OPENSSH PRIVATE KEY-----\nsecret"), false).unwrap_err();
        assert!(!format!("{e:?}").contains("secret"));
    }

    #[test]
    fn half_a_pair_or_a_failed_keygen_stops_without_touching_anything_and_can_be_retried() {
        let s = Setup::new();
        let ssh = s.home.join(".ssh");
        std::fs::create_dir(&ssh).unwrap();
        for half in [KEY_FILE.to_string(), format!("{KEY_FILE}.pub")] {
            std::fs::write(ssh.join(&half), "mine").unwrap();
            let e = s.prepare(None, false).unwrap_err();
            assert!(e.message.contains("没有动它"), "{}", e.message);
            assert_eq!(std::fs::read_to_string(ssh.join(&half)).unwrap(), "mine");
            std::fs::remove_file(ssh.join(&half)).unwrap();
        }
        assert!(approvers(&s.cmd, &s.project).unwrap().is_empty() && !s.config.join(settings::FILE).exists());
        // ~/.ssh 写不了：说明原因；改好之后再来一次就成
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&ssh, std::fs::Permissions::from_mode(0o500)).unwrap();
        assert!(s.prepare(None, false).unwrap_err().message.contains("没有生成签名密钥"));
        std::fs::set_permissions(&ssh, std::fs::Permissions::from_mode(0o700)).unwrap();
        // 上一次停在生成之后、登记之前：接着用那一对
        workbench_key(&s.home).unwrap();
        let r = s.prepare(None, false).unwrap();
        assert_eq!((r.registration, r.generated), (Registration::Added, false));
    }

    /// 一个人、一台电脑，从接入到处理待办，全部经过客户端的命令层（和界面发的参数一样）；调度器照定时任务的写法运行（启动脚本、PATH，
    /// 没有签名密钥），AI 是照剧本做的假 agent。只有两处代替：讨论写需求文档（client/scripts/e2e_seed.py）、隔离改成 warn（这里套不了系统沙箱时照样能跑）。
    /// E2E_KEEP=<不存在的目录> 时项目留在那里。aipm.yaml 从头到尾没有提交到主干：工作台不替人提交。
    /// cargo test -- --ignored --nocapture one_person_from_connect
    #[test]
    #[ignore]
    fn one_person_from_connect_to_handling_todos() {
        let tmp = TempDir::new();
        let root = std::env::var("E2E_KEEP").map(PathBuf::from).unwrap_or_else(|_| tmp.path().to_path_buf());
        std::fs::create_dir_all(root.join("home")).unwrap();
        std::fs::create_dir_all(root.join("project")).unwrap();
        let root = root.canonicalize().unwrap();
        let (home, config, project) = (root.join("home"), root.join("config"), root.join("project"));
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).ancestors().nth(3).unwrap().to_path_buf();
        let python = EngineCommand::dev_default().program;
        let seed = |args: &[&str]| {
            let out = Command::new(&python).arg(repo.join("client/scripts/e2e_seed.py")).args(args).output().unwrap();
            assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        seed(&["project", &project.to_string_lossy()]);

        let mut plain = EngineCommand::dev_default();
        plain.env.push(("HOME".into(), home.to_string_lossy().into_owned()));
        let venv = Path::new(&python).parent().unwrap().to_string_lossy().into_owned(); // 示例的发布后检查用 PATH 上的 python3 跑 pytest
        plain.env.push(("PATH".into(), format!("{venv}:/usr/bin:/bin:/usr/sbin:/sbin")));
        let act = |args: &[&str]| {
            // 和 src/lib.rs 的 engine_act 一样：每次从设置里读密钥的路径
            let cmd = plain.clone().with_signing_key(None, settings::load(&config).signing_key.as_deref());
            let args: Vec<String> = args.iter().map(|a| a.to_string()).collect();
            let out = engine::act(&cmd, &project, &args, engine::write_timeout(&args)).unwrap_or_else(|e| panic!("{args:?}: {} {}", e.message, e.stderr));
            println!("act {args:?}\n  exit {} {}", out.exit_code, out.output);
            out
        };
        let read = |args: &[&str]| engine::run(&plain, &project, &args.iter().map(|a| a.to_string()).collect::<Vec<_>>(), engine::TIMEOUT).unwrap();

        // 接入
        assert!(read(&["init", "--check"])["ok"].as_bool().unwrap());
        assert!(act(&["init"]).ok);
        let me = prepare(&plain, &project, &Places { home: &home, config: &config, env_key: None }, false).unwrap();
        assert_eq!((me.registration, me.generated), (Registration::Added, true));
        let agent = format!("'{python}' '{}' --fake-agent", repo.join("scripts/run_scenario.py").display());
        assert!(act(&["config", "set", "agents.command", &agent]).ok);
        assert!(act(&["config", "set", "commands.test", &format!("PYTHONPATH=src '{python}' -m pytest -q -p no:cacheprovider tests")]).ok);
        assert!(act(&["config", "set", "commands.test_report", &format!("PYTHONPATH=src '{python}' -m pytest -q --junitxml={{report}} {{tests}}")]).ok);
        assert!(act(&["config", "set", "test_evidence.mutation", "off"]).ok);
        assert!(act(&["config", "set", "isolation.mode", "warn"]).ok);

        // 新建需求 → 草稿 → 创建并批准
        let title = seed(&["title"]);
        let d = act(&["draft", "new", "--title", &title, "--lane", "feature"]);
        let draft = d.output["draft"]["id"].as_str().unwrap().to_string();
        seed(&["draft", read(&["draft", "show", &draft])["dir"].as_str().unwrap()]);
        let out = act(&["new", "--draft", &draft]);
        assert!(out.ok, "{:?}", out.output);
        let change = out.output["change_id"].as_str().unwrap().to_string();

        // 定时任务：照 plist 的写法运行，直到有事等人
        let plan = crate::schedule::plan(&plain, &project, &home);
        crate::schedule::write_shim(&plan).unwrap();
        assert!(!plan.plist.contains(KEY_FILE) && !plan.shim.contains(KEY_FILE) && !plan.plist.contains("AIPM_SIGNING_KEY"));
        let dispatch = || {
            let out = Command::new(&plan.program_arguments[0])
                .args(&plan.program_arguments[1..])
                .current_dir(&project)
                .env_clear()
                .envs(plan.env.iter().cloned())
                .env("HOME", &home)
                .output()
                .unwrap();
            println!("dispatch exit {:?}\n{}{}", out.status.code(), engine::tail(&String::from_utf8_lossy(&out.stdout), 1500), engine::tail(&String::from_utf8_lossy(&out.stderr), 1500));
        };
        let mut handled = vec![];
        for _ in 0..40 {
            let inbox = read(&["inbox"]);
            let Some(item) = inbox["items"].as_array().unwrap().iter().find(|i| i["change_id"] == change.as_str()).cloned() else {
                let s = read(&["status", "--change", &change]);
                println!("status {} {}", s["changes"][0]["stage"], s["changes"][0]["state"]);
                if s["changes"][0]["stage"] == "maintain" {
                    break;
                }
                dispatch();
                continue;
            };
            let kind = item["type"].as_str().unwrap().to_string();
            println!("todo {kind}: {} {}", item["title"], item["text"]);
            handled.push(kind.clone());
            match kind.as_str() {
                "approval" => {
                    for q in read(&["open-question", "list", "--change", &change])["questions"].as_array().unwrap() {
                        if q["answered"] == Value::Bool(false) {
                            act(&["open-question", "resolve", q["id"].as_str().unwrap(), "--change", &change, "--text", "按建议来"]);
                        }
                    }
                    let out = act(&["approve", "--change", &change]);
                    assert!(out.ok, "{}", out.output);
                }
                "release_approval" => assert!(act(&["approve", "--change", &change]).ok),
                "awaiting_release" => assert!(act(&["deploy", "run", "--change", &change]).ok),
                _ => break,
            }
        }
        println!("handled {handled:?}");
        // 需求在 new --draft 时批准了；之后每一件都处理得了，一直到发布成功
        assert_eq!(handled, ["approval", "release_approval", "awaiting_release"]);
        assert!(read(&["deploy", "show", "--change", &change])["live"].is_object());
        assert!(read(&["config", "get"])["trunk_problem"].is_string()); // aipm.yaml 一直没提交到主干
    }

    #[test]
    fn names_follow_the_engines_rule() {
        let n = |v: &[Option<&str>]| approver_name(&v.iter().map(|x| x.map(String::from)).collect::<Vec<_>>());
        assert_eq!(n(&[Some("Ada Lovelace")]), "Ada-Lovelace");
        assert_eq!(n(&[Some("  O'Neil, J. "), None]), "ONeil-J");
        assert_eq!(n(&[Some("王勇刚"), Some("wyg"), Some("root")]), "wyg");
        assert_eq!(n(&[Some("-_-"), None, Some("me")]), "me");
        assert_eq!(n(&[None, Some("")]), "owner");
        assert!(is_approver_name(&n(&[Some(&"x y".repeat(60))])));
    }
}
