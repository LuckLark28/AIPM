//! 调用引擎：在项目目录里运行 `aipm <参数> --json`，返回解析好的 JSON，或者一个结构化的错误（退出码、标准错误）。
//!
//! 工作台不存业务数据，读写都通过 `aipm` 命令（docs/design/03-workbench.md 1.2）。命令层有两张白名单，别的一律拒绝：
//! - 只读（`READ_ONLY`，`run`）：子命令和它们的选项，选项顺序不限；
//! - 写（`WRITE`，`act`）：每条命令的参数写法是固定的几种（`Form`），顺序也固定；编号按种类核对格式，自由文字（理由、回答）
//!   只能出现在指定的选项后面，作为一个参数（`--reason=<文字>`）交给引擎，不会被当成选项。
//! 参数直接交给进程，不经过 shell。

use crate::keychain::TOKEN_ENV;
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

/// 只读命令的时限。只读命令通常一秒内结束。
pub const TIMEOUT: Duration = Duration::from_secs(60);

/// 写命令的时限。写命令本身不等 AI：批准后的重新审查由调度器另外启动审查者，命令只记下签名、请求审查就返回。
/// 但签名可能要等 ssh-agent 确认，所以比只读的长：5 分钟。超过了就停掉进程，引擎在下一次命令时补提交已经写下的状态（02-engine.md 25.6）。
/// 会重新运行闸门的另有更长的时限（GATE_TIMEOUT），发布和回滚没有时限（is_release）。
pub const WRITE_TIMEOUT: Duration = Duration::from_secs(300);

/// 引擎读签名密钥的环境变量。它是人的（不是角色会话的），从父进程继承的 AIPM_ 变量里只保留它。
pub const SIGNING_KEY_ENV: &str = "AIPM_SIGNING_KEY";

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
    /// not_allowed（不在白名单里）、bad_project、missing_project（项目目录确实不存在）、config、spawn、timeout、exit（退出码表示出错）、bad_output（不是 JSON）
    pub kind: String,
    pub message: String,
    pub exit_code: Option<i32>,
    pub stderr: String,
}

impl EngineError {
    /// 引擎的原话：标准错误里从第一个“错误：”开始的那一段；没有时用整段标准错误，再没有用说明（界面的 engineSays 一样）。
    pub fn says(&self) -> String {
        let err = self.stderr.trim();
        match err.find("错误：") {
            _ if self.kind != "exit" || err.is_empty() => format!("{}\n{err}", self.message).trim().to_string(),
            Some(at) => err[at + "错误：".len()..].to_string(),
            None => err.to_string(),
        }
    }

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

    /// 给人看的引擎命令（设置页、启动不了时的说明）。Claude 登录令牌的值不写出来。
    pub fn describe(&self) -> String {
        let shown = |k: &str, v: &str| if k == TOKEN_ENV { "…".to_string() } else { v.to_string() };
        let mut parts: Vec<String> = self.env.iter().map(|(k, v)| format!("{k}={}", shown(k, v))).collect();
        parts.push(self.program.clone());
        parts.extend(self.args.iter().cloned());
        parts.join(" ")
    }
}

/// 写命令签名用哪把密钥（引擎从环境变量 AIPM_SIGNING_KEY 读）。只是私钥文件的路径（或 ssh-agent 里的密钥对应的公钥文件），
/// 客户端不读私钥的内容。优先：启动客户端的环境里的 AIPM_SIGNING_KEY；AIPM_WORKBENCH_ENGINE 开头写的；设置里选的。
#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct SigningKey {
    pub path: Option<String>,
    /// env（环境变量）、engine（AIPM_WORKBENCH_ENGINE 里写的）、settings（设置里选的）、none
    pub source: &'static str,
}

pub fn signing_key(env: Option<&str>, cmd: &EngineCommand, stored: Option<&str>) -> SigningKey {
    let given = |v: Option<&str>| v.map(str::trim).filter(|v| !v.is_empty()).map(String::from);
    if let Some(p) = given(env) {
        return SigningKey { path: Some(p), source: "env" };
    }
    if let Some(p) = given(cmd.env.iter().find(|(k, _)| k == SIGNING_KEY_ENV).map(|(_, v)| v.as_str())) {
        return SigningKey { path: Some(p), source: "engine" };
    }
    match given(stored) {
        Some(p) => SigningKey { path: Some(p), source: "settings" },
        None => SigningKey { path: None, source: "none" },
    }
}

impl EngineCommand {
    /// 设置里选的密钥：环境变量和引擎命令里都没有时，作为 AIPM_SIGNING_KEY 交给引擎。
    pub fn with_signing_key(mut self, env: Option<&str>, stored: Option<&str>) -> Self {
        let key = signing_key(env, &self, stored);
        if key.source == "settings" {
            self.env.push((SIGNING_KEY_ENV.into(), key.path.unwrap_or_default()));
        }
        self
    }

    /// 引擎进程的 PATH 最前面放上这个目录（启动脚本 aipm 在那里，schedule::SHIM_DIR）：引擎启动的 AI 会话在 Bash 里运行 aipm、
    /// hook 按 PATH 找 aipm，和定时任务一样找得到（第四批：讨论由客户端启动）。引擎命令里写了 PATH 时加在它前面，
    /// 否则加在继承来的 PATH 前面（从 Finder 打开的应用 PATH 很短，再补上 schedule::DEFAULT_PATH）。
    pub fn with_path_first(mut self, dir: &Path, inherited: Option<&str>) -> Self {
        let first = dir.to_string_lossy().into_owned();
        match self.env.iter_mut().find(|(k, _)| k == "PATH") {
            Some((_, v)) => {
                if v.split(':').next() != Some(first.as_str()) {
                    *v = format!("{first}:{v}");
                }
            }
            None => {
                let mut parts: Vec<String> = vec![first.clone()];
                let base = inherited.filter(|p| !p.trim().is_empty()).unwrap_or(crate::schedule::DEFAULT_PATH);
                for p in base.split(':').chain(crate::schedule::DEFAULT_PATH.split(':')) {
                    if !p.is_empty() && !parts.iter().any(|x| x == p) {
                        parts.push(p.to_string());
                    }
                }
                self.env.push(("PATH".into(), parts.join(":")));
            }
        }
        self
    }

    /// 写进文件用的（plist、启动脚本）：再去掉 Claude 登录令牌。有人把它写在 AIPM_WORKBENCH_ENGINE 开头时，也不能落到文件里。
    pub fn for_files(self) -> Self {
        let mut cmd = self.without_aipm_env();
        cmd.env.retain(|(k, _)| k != TOKEN_ENV);
        cmd
    }

    /// 给定时任务用的：去掉 AIPM_ 开头的变量。定时任务运行的调度器不以人的身份做事，不能拿到人的签名密钥。
    pub fn without_aipm_env(mut self) -> Self {
        self.env.retain(|(k, _)| !k.starts_with("AIPM_"));
        self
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
    /// 带一个编号的选项，编号的前缀固定，例如 --change CHG-0001 的 CHG
    Id(&'static str, &'static str),
    /// 带一个取值的选项，取值只能是列出的几个，例如 --kind spec
    Choice(&'static str, &'static [&'static str]),
}

impl Opt {
    fn name(&self) -> &'static str {
        match *self {
            Opt::Flag(n) | Opt::Id(n, _) | Opt::Choice(n, _) => n,
        }
    }
}

struct Rule {
    path: &'static [&'static str],
    /// 子命令后面紧跟的一个编号（`draft show D-0001` 的 D），前缀固定；None 是没有
    positional: Option<&'static str>,
    opts: &'static [Opt],
    /// 退出码 1 也是回答（引擎的 EXIT_NO：做完了，结果是否定的，原因在输出的 JSON 里），例如“这个目录还不能接入”“签名用不了”
    no_is_answer: bool,
}

const CHG_OPT: Opt = Opt::Id("--change", "CHG");

/// 界面用到的只读命令。都是设计里写明只读、不产生状态提交的（03-workbench.md 第 8、9 节）。
/// 加命令之前先确认它在引擎里是只读的；写命令放在下面的 WRITE 里。
const READ_ONLY: &[Rule] = &[
    Rule {
        path: &["inbox"],
        positional: None,
        opts: &[],
        no_is_answer: false,
    },
    Rule {
        path: &["status"],
        positional: None,
        opts: &[Opt::Flag("--all"), CHG_OPT],
        no_is_answer: false,
    },
    Rule {
        path: &["history"],
        positional: None,
        opts: &[CHG_OPT],
        no_is_answer: false,
    },
    // 总览的系统健康（第 6 节）：流程指标、会话和费用、可用率和事故。三条都只读记录再汇总（metrics.gather、agents.stats、health.report）；
    // health check（会判定事故、自动回滚）不在这里
    Rule {
        path: &["metrics"],
        positional: None,
        opts: &[],
        no_is_answer: false,
    },
    Rule {
        path: &["stats"],
        positional: None,
        opts: &[],
        no_is_answer: false,
    },
    Rule {
        path: &["health", "report"],
        positional: None,
        opts: &[],
        no_is_answer: false,
    },
    Rule {
        path: &["draft", "list"],
        positional: None,
        opts: &[],
        no_is_answer: false,
    },
    // 等审批的需求文档、功能方案里的待定问题（9.9）
    Rule {
        path: &["open-question", "list"],
        positional: None,
        opts: &[CHG_OPT, Opt::Id("--candidate", "CAND"), Opt::Id("--draft", "D")],
        no_is_answer: false,
    },
    // 独立审查的结论和意见（第 8 节）：重新审查没通过时看审查意见（9.4）
    Rule {
        path: &["review", "show"],
        positional: None,
        opts: &[CHG_OPT, Opt::Choice("--kind", &["spec", "plan"])],
        no_is_answer: false,
    },
    // 接入项目（03-workbench.md 第 2 节）：这个目录能不能接入、主干是哪个。只看不改（引擎的 init_check）；aipm init 本身在 WRITE 里
    Rule {
        path: &["init", "--check"],
        positional: None,
        opts: &[],
        no_is_answer: true,
    },
    // 设置页和接入项目的项目配置（9.12）：文件里的值、主干上的值、还没提交到主干的
    Rule {
        path: &["config", "get"],
        positional: None,
        opts: &[],
        no_is_answer: false,
    },
    // 签名密钥能不能用、登记的是谁（第 7 节“签名密钥用不了”）。签一份不记录的内容，不写审计日志、流转记录和状态
    Rule {
        path: &["doctor", "signing"],
        positional: None,
        opts: &[],
        no_is_answer: true,
    },
    // 项目初始化做到哪一步、结果（9.15；引擎的 cmd_onboard_show，只读）
    Rule {
        path: &["onboard", "show"],
        positional: None,
        opts: &[],
        no_is_answer: false,
    },
    // 草稿（03-workbench.md 3.1、9.6；第四批）：内容、P1–P3 等核对结果、讨论开没开、已花的钱。只读（引擎的 draft show）
    Rule {
        path: &["draft", "show"],
        positional: Some("D"),
        opts: &[],
        no_is_answer: false,
    },
    // 按另一个通道核对草稿（交给引擎前改通道时看能不能交）。只读；不能交时退出码 1，输出照样是 JSON
    Rule {
        path: &["draft", "check"],
        positional: Some("D"),
        opts: &[Opt::Choice("--lane", &["minor", "feature", "critical"])],
        no_is_answer: true,
    },
    // ----- 第五批：处理每一种待办（03-workbench.md 3.6、3.7、3.9、第 4 节） -----
    // 一条新需求建议：来源、需求文档和它的闸门、待定问题（cmd_candidate_show，只读）
    Rule {
        path: &["candidate", "show"],
        positional: Some("CAND"),
        opts: &[],
        no_is_answer: false,
    },
    // 发布审核单：要发布的提交、那个提交里的发布方案、现在算不算在线上（cmd_deploy_show，只读；不运行闸门、不作废确认）
    Rule {
        path: &["deploy", "show"],
        positional: None,
        opts: &[CHG_OPT],
        no_is_answer: false,
    },
    // 成功标准的结论和等人评估的（cmd_outcome_show，只读）
    Rule {
        path: &["outcome", "show"],
        positional: None,
        opts: &[CHG_OPT],
        no_is_answer: false,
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
    check_read(args).map(|(full, _)| full)
}

/// 核对只读命令，连同它对上的那一条（看退出码 1 算不算回答）。
fn check_read(args: &[String]) -> Result<(Vec<String>, &'static Rule), EngineError> {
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
    if let Some(prefix) = rule.positional {
        match rest.next() {
            Some(v) if is_prefixed_id(v, prefix) => out.push(v.clone()),
            Some(v) => return refuse(format!("aipm {} 后面要跟一个 {prefix}- 开头的编号，不是 {v}", rule.path.join(" "))),
            None => return refuse(format!("aipm {} 后面缺 {prefix}- 开头的编号", rule.path.join(" "))),
        }
    }
    while let Some(arg) = rest.next() {
        let Some(opt) = rule.opts.iter().find(|o| o.name() == arg.as_str()) else {
            return refuse(format!(
                "aipm {} 不接受参数 {arg}（工作台只放行白名单里的选项）",
                rule.path.join(" ")
            ));
        };
        let name = opt.name();
        if seen.contains(&name) {
            return refuse(format!("参数 {name} 重复了"));
        }
        seen.push(name);
        out.push(name.to_string());
        match *opt {
            Opt::Flag(_) => {}
            Opt::Id(_, prefix) => match rest.next() {
                Some(v) if is_prefixed_id(v, prefix) => out.push(v.clone()),
                Some(v) => return refuse(format!("{name} 后面要跟一个编号（例如 {prefix}-0001），不是 {v}")),
                None => return refuse(format!("{name} 后面缺编号")),
            },
            Opt::Choice(_, values) => match rest.next() {
                Some(v) if values.contains(&v.as_str()) => out.push(v.clone()),
                Some(v) => return refuse(format!("{name} 只能是 {}，不是 {v}", values.join("、"))),
                None => return refuse(format!("{name} 后面缺取值")),
            },
        }
    }
    out.push("--json".into());
    Ok((out, rule))
}

// ---------- 写命令的白名单 ----------

/// 写命令的一个参数位置。
#[derive(Debug, Clone, Copy)]
enum Slot {
    /// 固定的词：子命令、选项名、不带值的开关
    Word(&'static str),
    /// 一个编号，前缀固定（CHG-0001 的 CHG）
    Id(&'static str),
    /// 需求文档里待定问题的编号：`intent.md:3f2a9c1b`（文档名、冒号、8 位十六进制，见引擎的 questions.question_id）
    QuestionRef,
    /// 取值只能是列出的几个
    Choice(&'static [&'static str]),
    /// 一个整数，在这个范围里（含两端）
    Number(u32, u32),
    /// 选项名后面跟一段自由文字（理由、回答）。界面传两个参数（`--reason`、文字），交给引擎时合成一个 `--reason=<文字>`：
    /// 文字以 - 开头也不会被当成选项，也不会被拆开
    Text(&'static str),
    /// 分支名（主干分支）：git 引用名里安全的那些字符，不以 - 开头
    Branch,
    /// 一行命令（Agent 启动命令、测试命令），作为 `config set` 的位置参数：一行、不空、不以 - 开头（不会被当成选项）
    Line,
    /// `--name <审批人的名字>`：字母、数字和 . _ @ -，字母或数字开头（引擎的 signing.NAME）
    Name,
    /// `--public-key <公钥那一行>`，合成一个 `--public-key=<公钥>`。只收公钥本身，不收文件路径（引擎不会替客户端去读别的文件）
    PublicKey,
    /// `--can <权限>`，逗号隔开，合成一个 `--can=<权限>`：all、引擎的动作，或 <动作>:<阶段>
    Can,
    /// 一个或多个编号，前缀固定，不重复（candidate approve CAND-0001 CAND-0002）
    Ids(&'static str),
    /// 选项名后面跟一段自由文字，可以重复，也可以没有（`--cite <条款> --cite <条款>`），每一个合成 `--cite=<文字>`
    Texts(&'static str),
    /// `--title <标题>`：一行的自由文字（草稿的标题），合成一个 `--title=<标题>`
    Title,
}

/// 一条写命令的一种写法：参数按顺序一个一个对上 slots，不多不少。
struct Form {
    slots: &'static [Slot],
}

const CHANGE: Slot = Slot::Id("CHG");
const REASON: Slot = Slot::Text("--reason");

/// 界面的写操作（第二批）用到的命令，每种写法单列。都是人的操作，引擎会要签名（`AIPM_SIGNING_KEY`），
/// 能不能做（状态、讨论开着、暂缓中……）由引擎判断，客户端显示引擎的原话。
const WRITE: &[Form] = &[
    // 批准前的自动检查（第 8 节、3.2）。会在当前内容上运行闸门（develop 阶段会跑测试），所以不放在只读里
    Form { slots: &[Slot::Word("check"), Slot::Word("--change"), CHANGE] },
    // 批准、退回修改（3.2）
    Form { slots: &[Slot::Word("approve"), Slot::Word("--change"), CHANGE] },
    // 撤回已签名、在等重新审查的批准（9.4）
    Form { slots: &[Slot::Word("approve"), Slot::Word("--withdraw"), Slot::Word("--change"), CHANGE, REASON] },
    Form { slots: &[Slot::Word("reject"), Slot::Word("--change"), CHANGE, REASON] },
    // 回答待定问题（9.9）：写答案，或选第几个候选答案
    Form {
        slots: &[
            Slot::Word("open-question"),
            Slot::Word("resolve"),
            Slot::QuestionRef,
            Slot::Word("--change"),
            CHANGE,
            Slot::Text("--text"),
        ],
    },
    Form {
        slots: &[
            Slot::Word("open-question"),
            Slot::Word("resolve"),
            Slot::QuestionRef,
            Slot::Word("--change"),
            CHANGE,
            Slot::Word("--option"),
            Slot::Number(1, 99),
        ],
    },
    // 回答角色上报的问题（第 4 节）：变更里的 Q-n，项目级的问题是那条信号
    // --allow-write：同时允许负责的角色写这几个文件；哪些能放开由引擎核对（只有方案分出去的具体文件）
    Form { slots: &[Slot::Word("answer"), Slot::Id("Q"), Slot::Word("--change"), CHANGE, Slot::Text("--text"), Slot::Texts("--allow-write")] },
    Form { slots: &[Slot::Word("answer"), Slot::Id("SIG"), Slot::Text("--text")] },
    // 裁决修改请求（9.13）：不指定作废范围，用引擎按追溯链算的
    Form {
        slots: &[
            Slot::Word("cr"),
            Slot::Word("resolve"),
            Slot::Id("CR"),
            Slot::Word("--change"),
            CHANGE,
            Slot::Choice(&["--accept", "--reject"]),
            REASON,
        ],
    },
    // 更多操作：暂缓、恢复、退回、废弃（3.8）
    Form { slots: &[Slot::Word("suspend"), Slot::Word("--change"), CHANGE, REASON] },
    Form { slots: &[Slot::Word("resume"), Slot::Word("--change"), CHANGE, REASON] },
    Form {
        slots: &[
            Slot::Word("regress"),
            Slot::Word("--change"),
            CHANGE,
            Slot::Word("--to"),
            Slot::Choice(&["plan", "design", "architect"]),
            REASON,
        ],
    },
    Form { slots: &[Slot::Word("cancel"), Slot::Word("--change"), CHANGE, REASON] },
    // ----- 第三批：接入项目和设置（03-workbench.md 第 2 节、9.12）。都只改主检出里的文件，不签名 -----
    // 接入：放模板、建状态分支、把主干设成现在检出的分支（引擎的 cmd_init）。先用只读的 init --check 看过能不能接入
    Form { slots: &[Slot::Word("init")] },
    // 项目配置的四项（02-engine.md 27.4）：只改 aipm.yaml 的那一行，不提交
    Form { slots: &[Slot::Word("config"), Slot::Word("set"), Slot::Word("base_branch"), Slot::Branch] },
    Form { slots: &[Slot::Word("config"), Slot::Word("set"), Slot::Word("agents.command"), Slot::Line] },
    Form { slots: &[Slot::Word("config"), Slot::Word("set"), Slot::Word("commands.test"), Slot::Line] },
    // 没有这两项，新增函数的需求都停在开发的闸门 V7（端到端检查里碰到的）
    Form { slots: &[Slot::Word("config"), Slot::Word("set"), Slot::Word("commands.test_report"), Slot::Line] },
    Form { slots: &[Slot::Word("config"), Slot::Word("set"), Slot::Word("test_evidence.mutation"), Slot::Choice(&["required", "off"])] },
    Form {
        slots: &[Slot::Word("config"), Slot::Word("approver"), Slot::Word("add"), Slot::Name, Slot::PublicKey, Slot::Can],
    },
    Form { slots: &[Slot::Word("config"), Slot::Word("approver"), Slot::Word("update"), Slot::Name, Slot::PublicKey] },
    // 改名（工作台自动登记的名字可以改）：新名字的写法、签过没有由引擎判断
    Form { slots: &[Slot::Word("config"), Slot::Word("approver"), Slot::Word("rename"), Slot::Name, Slot::Text("--to")] },
    Form { slots: &[Slot::Word("config"), Slot::Word("approver"), Slot::Word("update"), Slot::Name, Slot::Can] },
    Form {
        slots: &[Slot::Word("config"), Slot::Word("approver"), Slot::Word("update"), Slot::Name, Slot::PublicKey, Slot::Can],
    },
    Form { slots: &[Slot::Word("config"), Slot::Word("approver"), Slot::Word("remove"), Slot::Name] },
    // 隔离自检（第 7 节、2 节的环境检查）：真的在隔离里试一遍，结果写进 .aipm/isolation/selftest.json，所以不放在只读里
    Form { slots: &[Slot::Word("doctor"), Slot::Word("isolation")] },
    // 记下要做项目初始化，由调度器来做（9.15）。不签名；--again 是人点了“重新了解项目”
    Form { slots: &[Slot::Word("onboard"), Slot::Word("start")] },
    Form { slots: &[Slot::Word("onboard"), Slot::Word("start"), Slot::Word("--again")] },
    // ----- 第四批：新建需求和草稿（3.1、9.6）、隔离的两个开关 -----
    // 新建草稿：放这个通道的模板（minor 是简版）。不签名，只在本机的 .aipm/drafts/ 下建目录
    Form { slots: &[Slot::Word("draft"), Slot::Word("new"), Slot::Title, Slot::Word("--lane"), LANE] },
    Form { slots: &[Slot::Word("draft"), Slot::Word("new"), Slot::Title, Slot::Word("--lane"), LANE, REASON] },
    // 丢弃草稿：删掉它的目录（讨论开着时引擎拒绝）
    Form { slots: &[Slot::Word("draft"), Slot::Word("discard"), Slot::Id("D")] },
    // 交给引擎：一次签名建变更、提交、批准需求（9.6）。通道用草稿里的建议，或者人另选一个（要写理由）
    Form { slots: &[Slot::Word("new"), Slot::Word("--draft"), Slot::Id("D")] },
    Form { slots: &[Slot::Word("new"), Slot::Word("--draft"), Slot::Id("D"), Slot::Word("--lane"), LANE, REASON] },
    // 隔离的两个开关（02-engine.md 第 26 节）：只改 aipm.yaml 的那一行，不提交
    Form {
        slots: &[Slot::Word("config"), Slot::Word("set"), Slot::Word("isolation.mode"), Slot::Choice(&["required", "warn"])],
    },
    Form {
        slots: &[
            Slot::Word("config"),
            Slot::Word("set"),
            Slot::Word("isolation.session.replace_claude_sandbox"),
            Slot::Choice(&["true", "false"]),
        ],
    },
    // 会话还能拿到的环境变量里加上 Claude 登录令牌的名字（只是名字；值在钥匙串里，keychain.rs）。别的名字由人自己在终端里加
    Form { slots: &[Slot::Word("config"), Slot::Word("env"), Slot::Word("add"), Slot::Choice(&[TOKEN_ENV])] },
    Form { slots: &[Slot::Word("config"), Slot::Word("env"), Slot::Word("remove"), Slot::Choice(&[TOKEN_ENV])] },
    // ----- 第五批：处理每一种待办 -----
    // 提交当前阶段（不签名）。只用在退回到需求、和 AI 讨论完之后的“提交并批准”：先 submit，过了闸门再 approve（3.2）
    Form { slots: &[Slot::Word("submit"), Slot::Word("--change"), CHANGE] },
    // 执行发布、回滚（3.6）：在生产上运行项目的命令。界面上各有自己的确认框；运行方式见 is_release
    Form { slots: &[Slot::Word("deploy"), Slot::Word("run"), Slot::Word("--change"), CHANGE] },
    Form { slots: &[Slot::Word("rollback"), Slot::Word("run"), Slot::Word("--change"), CHANGE, REASON] },
    // 裁决测试争议（第 4 节）。方案没写清楚时要说退回哪份方案
    Form {
        slots: &[
            Slot::Word("cr"), Slot::Word("arbitrate"), Slot::Id("CR"), Slot::Word("--change"), CHANGE, Slot::Word("--verdict"),
            Slot::Choice(&["code_wrong", "test_wrong"]), Slot::Texts("--cite"), Slot::Text("--reasoning"),
        ],
    },
    Form {
        slots: &[
            Slot::Word("cr"), Slot::Word("arbitrate"), Slot::Id("CR"), Slot::Word("--change"), CHANGE, Slot::Word("--verdict"), Slot::Word("spec_ambiguous"), Slot::Word("--retarget"),
            Slot::Choice(&["tech-plan", "contract", "spec"]), Slot::Texts("--cite"), Slot::Text("--reasoning"),
        ],
    },
    // 评估一条成功标准（3.7）
    Form {
        slots: &[
            Slot::Word("outcome"), Slot::Word("set"), Slot::Id("SC"), Slot::Choice(&["met", "not_met"]), Slot::Word("--change"), CHANGE, Slot::Text("--note"),
        ],
    },
    // 新需求建议（3.9）：批准（一条或几条，各自签名；改通道要写理由）、否决、合并（留下的在前，并进来的在后）
    Form { slots: &[Slot::Word("candidate"), Slot::Word("approve"), Slot::Ids("CAND")] },
    Form { slots: &[Slot::Word("candidate"), Slot::Word("approve"), Slot::Id("CAND"), Slot::Word("--lane"), LANE, REASON] },
    Form { slots: &[Slot::Word("candidate"), Slot::Word("reject"), Slot::Id("CAND"), REASON] },
    Form { slots: &[Slot::Word("candidate"), Slot::Word("merge"), Slot::Id("CAND"), Slot::Id("CAND")] },
    Form {
        slots: &[Slot::Word("open-question"), Slot::Word("resolve"), Slot::QuestionRef, Slot::Word("--candidate"), Slot::Id("CAND"), Slot::Text("--text")],
    },
    Form {
        slots: &[
            Slot::Word("open-question"), Slot::Word("resolve"), Slot::QuestionRef, Slot::Word("--candidate"), Slot::Id("CAND"), Slot::Word("--option"),
            Slot::Number(1, 99),
        ],
    },
    // 草稿里的待定问题（9.6）：不签名，讨论开着、AI 没在跑时也能答
    Form { slots: &[Slot::Word("open-question"), Slot::Word("resolve"), Slot::QuestionRef, Slot::Word("--draft"), Slot::Id("D"), Slot::Text("--text")] },
    Form {
        slots: &[
            Slot::Word("open-question"), Slot::Word("resolve"), Slot::QuestionRef, Slot::Word("--draft"), Slot::Id("D"), Slot::Word("--option"),
            Slot::Number(1, 99),
        ],
    },
    // 忽略一条提醒或事故（第 4 节）：要写理由，事故和复盘的引擎会要签名
    Form { slots: &[Slot::Word("signal"), Slot::Word("dismiss"), Slot::Id("SIG"), REASON] },
];

/// 在生产上运行命令的两条：发布、回滚。停掉引擎不会停掉它已经启动的发布命令（引擎让命令自成一个进程组），只会让引擎来不及
/// 记下结果、来不及在失败时回滚。所以客户端从不停掉它们：没有时限，由引擎自己管（release.py 的 STEP_TIMEOUT：发布、发布后检查、
/// 回滚各最多 1 小时，超时由引擎结束命令、按失败处理）；而且和客户端脱开（run_detached）。
pub fn is_release(args: &[String]) -> bool {
    matches!(args, [a, b, ..] if (a == "deploy" || a == "rollback") && b == "run")
}

/// 会在当前内容上重新运行闸门的写命令的时限。发布前的检查要跑全部测试和回滚演练，引擎给它们各 30 分钟
/// （commands.test_timeout_seconds 的默认值、回滚演练的上限），5 分钟会让这些命令永远做不完。
pub const GATE_TIMEOUT: Duration = Duration::from_secs(90 * 60);

/// 一条写命令的时限（发布和回滚没有，见 is_release）。
pub fn write_timeout(args: &[String]) -> Duration {
    match args.first().map(String::as_str) {
        Some("check" | "approve" | "submit" | "resume" | "new") => GATE_TIMEOUT,
        Some("candidate") if args.get(1).is_some_and(|a| a == "approve") => GATE_TIMEOUT,
        _ => WRITE_TIMEOUT,
    }
}

/// 从需求文档开始的通道（草稿只能是这几种；hotfix 不从新建需求来，3.4）。
const LANE: Slot = Slot::Choice(&["minor", "feature", "critical"]);

/// 引擎认得的公钥类型（configedit.KEY_TYPES）。
const KEY_TYPES: &[&str] = &[
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
];

/// 审批人能做的事（引擎的 signing.ACTIONS）和阶段。桥接（bridge）不在里面：工作台不登记桥接密钥。
const ACTIONS: &[&str] = &[
    "approve", "reject", "deploy", "rollback", "resume", "regress", "cancel", "lane", "outcome", "candidate", "signal", "cr", "task",
    "hotfix", "review", "answer", "open-question", "suspend",
];
const STAGES: &[&str] = &["plan", "design", "architect", "develop", "deploy", "maintain"];

pub fn is_branch(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 200
        && s.starts_with(|c: char| c.is_ascii_alphanumeric())
        && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-' | '/'))
        && !s.contains("..")
        && !s.contains("//")
        && !s.contains("/.")
        && !s.ends_with('/')
        && !s.ends_with('.')
        && !s.ends_with(".lock")
}

pub fn is_approver_name(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 64
        && s.starts_with(|c: char| c.is_ascii_alphanumeric())
        && s.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '@' | '-'))
}

/// 一行 OpenSSH 公钥：类型、base64、可选的注释。只核对写法，引擎还会解开核对类型。
pub fn is_public_key(s: &str) -> bool {
    if s.len() > 16384 || s.chars().any(|c| c.is_control()) {
        return false;
    }
    let mut parts = s.splitn(3, ' ');
    let (Some(kind), Some(body)) = (parts.next(), parts.next()) else {
        return false;
    };
    let body_ok = body.len() >= 16
        && body.trim_end_matches('=').chars().all(|c| c.is_ascii_alphanumeric() || c == '+' || c == '/')
        && body.len() - body.trim_end_matches('=').len() <= 2;
    KEY_TYPES.contains(&kind) && body_ok && parts.next().is_none_or(|c| c.len() <= 200)
}

pub fn is_can(s: &str) -> bool {
    let tokens: Vec<&str> = s.split(',').collect();
    !tokens.is_empty()
        && tokens.len() <= 24
        && tokens.iter().enumerate().all(|(i, t)| {
            let ok = *t == "all"
                || ACTIONS.contains(t)
                || t.split_once(':').is_some_and(|(a, st)| ACTIONS.contains(&a) && STAGES.contains(&st));
            ok && !tokens[..i].contains(t)
        })
}

/// 一行命令：去掉两头空白后不空、不太长、没有控制字符（也就没有换行）、不以 - 开头。
fn check_line(text: &str) -> Result<String, String> {
    let t = text.trim();
    if t.is_empty() {
        return Err("命令不能是空的（要清空直接改 aipm.yaml）".into());
    }
    if t.chars().count() > 1000 {
        return Err("命令太长了（最多 1000 个字）".into());
    }
    if t.chars().any(|c| c.is_control()) {
        return Err("命令要写成一行，不能有换行和控制字符".into());
    }
    if t.starts_with('-') {
        return Err(format!("命令不能以 - 开头：{t}"));
    }
    Ok(t.to_string())
}

/// 草稿的标题：一行，不空，最多 200 个字，没有控制字符。
fn check_title(text: &str) -> Result<String, String> {
    let t = text.trim();
    if t.is_empty() {
        return Err("标题不能是空的".into());
    }
    if t.chars().count() > 200 {
        return Err("标题太长了（最多 200 个字）".into());
    }
    if t.chars().any(|c| c.is_control()) {
        return Err("标题要写成一行，不能有换行和控制字符".into());
    }
    Ok(t.to_string())
}

/// 自由文字最长多少个字符。引擎自己也截断（回答 4000 字）。
pub const MAX_TEXT: usize = 4000;

/// 可以重复的位置最多几个。
const MAX_REPEAT: usize = 50;

pub(crate) fn is_prefixed_id(s: &str, prefix: &str) -> bool {
    is_id(s) && s.split_once('-').map(|(p, _)| p) == Some(prefix)
}

fn is_question_ref(s: &str) -> bool {
    let Some((doc, hash)) = s.rsplit_once(':') else {
        return false;
    };
    let Some(stem) = doc.strip_suffix(".md") else {
        return false;
    };
    !stem.is_empty()
        && stem.len() <= 40
        && stem.starts_with(|c: char| c.is_ascii_lowercase())
        && stem.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_')
        && hash.len() == 8
        && hash.chars().all(|c| matches!(c, '0'..='9' | 'a'..='f'))
}

/// 自由文字：去掉两头的空白后不能是空的，不能太长，不能有换行、制表符以外的控制字符。
pub(crate) fn check_text(name: &str, text: &str) -> Result<String, String> {
    let t = text.trim();
    if t.is_empty() {
        return Err(format!("{name} 不能是空的"));
    }
    if t.chars().count() > MAX_TEXT {
        return Err(format!("{name} 太长了（最多 {MAX_TEXT} 个字）"));
    }
    if t.chars().any(|c| c.is_control() && c != '\n' && c != '\t' && c != '\r') {
        return Err(format!("{name} 里有控制字符"));
    }
    Ok(t.to_string())
}

fn shape(form: &Form) -> String {
    form.slots
        .iter()
        .map(|s| match *s {
            Slot::Word(w) => w.to_string(),
            Slot::Id(p) => format!("<{p}-编号>"),
            Slot::QuestionRef => "<文档:编号>".into(),
            Slot::Choice(v) => v.join("|"),
            Slot::Number(a, b) => format!("<{a}–{b}>"),
            Slot::Text(n) => format!("{n} <文字>"),
            Slot::Branch => "<分支>".into(),
            Slot::Line => "<一行命令>".into(),
            Slot::Name => "--name <名字>".into(),
            Slot::PublicKey => "--public-key <公钥>".into(),
            Slot::Can => "--can <权限>".into(),
            Slot::Ids(p) => format!("<{p}-编号>…"),
            Slot::Texts(n) => format!("[{n} <文字>]…"),
            Slot::Title => "--title <标题>".into(),
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// 按一种写法核对；对上了返回交给引擎的参数（不含 --json）。
fn match_form(form: &Form, args: &[String]) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    let mut i = 0;
    for slot in form.slots {
        if let Slot::Texts(name) = *slot {
            let mut n = 0;
            while args.get(i).is_some_and(|a| a == name) {
                let Some(text) = args.get(i + 1) else {
                    return Err(format!("{name} 后面缺文字"));
                };
                out.push(format!("{name}={}", check_text(name, text)?));
                i += 2;
                n += 1;
            }
            if n > MAX_REPEAT {
                return Err(format!("{name} 太多了（最多 {MAX_REPEAT} 个）"));
            }
            continue;
        }
        let Some(arg) = args.get(i) else {
            return Err("参数不够".into());
        };
        match *slot {
            Slot::Word(w) if arg == w => out.push(arg.clone()),
            Slot::Word(w) => return Err(format!("这里应该是 {w}，不是 {arg}")),
            Slot::Id(p) if is_prefixed_id(arg, p) => out.push(arg.clone()),
            Slot::Id(p) => return Err(format!("{arg} 不是 {p}- 开头的编号")),
            Slot::QuestionRef if is_question_ref(arg) => out.push(arg.clone()),
            Slot::QuestionRef => return Err(format!("{arg} 不是待定问题的编号（例如 spec.md:3f2a9c1b）")),
            Slot::Choice(v) if v.contains(&arg.as_str()) => out.push(arg.clone()),
            Slot::Choice(v) => return Err(format!("这里只能是 {}，不是 {arg}", v.join("、"))),
            Slot::Number(a, b) => match arg.parse::<u32>() {
                Ok(n) if (a..=b).contains(&n) && n.to_string() == *arg => out.push(arg.clone()),
                _ => return Err(format!("这里要一个 {a} 到 {b} 的整数，不是 {arg}")),
            },
            Slot::Text(name) => {
                if arg != name {
                    return Err(format!("这里应该是 {name}，不是 {arg}"));
                }
                i += 1;
                let Some(text) = args.get(i) else {
                    return Err(format!("{name} 后面缺文字"));
                };
                out.push(format!("{name}={}", check_text(name, text)?));
            }
            Slot::Title => {
                if arg != "--title" {
                    return Err(format!("这里应该是 --title，不是 {arg}"));
                }
                i += 1;
                let Some(text) = args.get(i) else {
                    return Err("--title 后面缺标题".into());
                };
                out.push(format!("--title={}", check_title(text)?));
            }
            Slot::Ids(p) => {
                let ids: Vec<&String> = args[i..].iter().take_while(|a| is_prefixed_id(a, p)).collect();
                if ids.is_empty() {
                    return Err(format!("{arg} 不是 {p}- 开头的编号"));
                }
                if ids.len() > MAX_REPEAT || ids.iter().enumerate().any(|(n, a)| ids[..n].contains(a)) {
                    return Err(format!("{p}- 编号重复了，或者超过 {MAX_REPEAT} 个"));
                }
                out.extend(ids.iter().map(|a| a.to_string()));
                i += ids.len() - 1;
            }
            Slot::Texts(_) => unreachable!("上面处理过了"),
            Slot::Branch if is_branch(arg) => out.push(arg.clone()),
            Slot::Branch => return Err(format!("{arg} 不是分支名")),
            Slot::Line => out.push(check_line(arg)?),
            Slot::Name | Slot::PublicKey | Slot::Can => {
                let (opt, ok, what): (&str, fn(&str) -> bool, &str) = match *slot {
                    Slot::Name => ("--name", is_approver_name, "审批人的名字（字母、数字和 . _ @ -）"),
                    Slot::PublicKey => ("--public-key", is_public_key, "一行 SSH 公钥（ssh-ed25519 AAAA… 注释）"),
                    _ => ("--can", is_can, "权限（all、approve、deploy……，或 approve:design，逗号隔开）"),
                };
                if arg != opt {
                    return Err(format!("这里应该是 {opt}，不是 {arg}"));
                }
                i += 1;
                match args.get(i) {
                    Some(v) if ok(v.trim()) => out.push(format!("{opt}={}", v.trim())),
                    Some(_) => return Err(format!("{opt} 后面要是{what}")),
                    None => return Err(format!("{opt} 后面缺取值")),
                }
            }
        }
        i += 1;
    }
    if i != args.len() {
        return Err(format!("多了参数 {}", args[i..].join(" ")));
    }
    Ok(out)
}

/// 核对写命令的参数：必须是 WRITE 里某一种写法，逐个对上。返回要交给引擎的完整参数（末尾加上 --json）。
pub fn check_write_args(args: &[String]) -> Result<Vec<String>, EngineError> {
    let refuse = |why: String| Err(EngineError::new("not_allowed", why));
    let mut why: Vec<String> = Vec::new();
    for form in WRITE {
        match match_form(form, args) {
            Ok(mut out) => {
                out.push("--json".into());
                return Ok(out);
            }
            Err(e) => {
                // 只把子命令对得上的写法列进说明里
                let words = form.slots.iter().take_while(|s| matches!(s, Slot::Word(_))).count().min(2);
                let lead = form.slots[..words].iter().zip(args).all(|(s, a)| matches!(s, Slot::Word(w) if w == a));
                if words > 0 && args.len() >= words && lead {
                    why.push(format!("aipm {}（{e}）", shape(form)));
                }
            }
        }
    }
    let shown: Vec<&str> = args.iter().take(2).map(|s| s.as_str()).collect();
    if why.is_empty() {
        return refuse(format!("工作台不能运行 aipm {}：不在写命令的白名单里", shown.join(" ")));
    }
    refuse(format!("aipm {} 的参数不对，工作台只放行这几种写法：\n{}", shown.join(" "), why.join("\n")))
}

// ---------- 运行 ----------

/// 项目目录必须是存在的绝对路径。
pub fn check_project(project: &str) -> Result<PathBuf, EngineError> {
    let p = Path::new(project);
    if !p.is_absolute() {
        return Err(EngineError::new("bad_project", format!("项目路径要是绝对路径：{project}")));
    }
    // 只有系统明确说不存在才算找不到；没有权限、不是目录是别的原因
    match std::fs::metadata(p) {
        Ok(m) if m.is_dir() => {}
        Ok(_) => return Err(EngineError::new("bad_project", format!("不是目录：{project}"))),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Err(EngineError::new("missing_project", format!("找不到项目目录：{project}")))
        }
        Err(e) => return Err(EngineError::new("bad_project", format!("读不了项目目录 {project}：{e}"))),
    }
    Ok(p.to_path_buf())
}

pub(crate) fn tail(s: &str, max: usize) -> String {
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

struct Finished {
    status: std::process::ExitStatus,
    stdout: String,
    stderr: String,
}

/// 启动引擎、等它结束（超时就停掉），收集输出。full 是已经核对过的参数。
/// 启动引擎的进程（还没 spawn）：程序、参数、工作目录、环境变量。不经过 shell。
pub(crate) fn engine_process(cmd: &EngineCommand, project: &Path, full: &[String]) -> Command {
    let mut c = Command::new(&cmd.program);
    c.args(&cmd.args).args(full).current_dir(project);
    // 引擎靠 AIPM_ 开头的环境变量区分角色会话、状态目录等；客户端是人，不能把这些带进去。签名密钥是人的，留着
    for (k, _) in std::env::vars_os() {
        let name = k.to_string_lossy();
        if name.starts_with("AIPM_") && name != SIGNING_KEY_ENV {
            c.env_remove(&k);
        }
    }
    for (k, v) in &cmd.env {
        c.env(k, v);
    }
    c
}

pub(crate) fn spawn_error(cmd: &EngineCommand, e: std::io::Error) -> EngineError {
    EngineError::new("spawn", format!("启动不了引擎（{}）：{e}。用环境变量 {ENGINE_ENV} 指定引擎命令", cmd.describe()))
}

fn spawn_and_wait(cmd: &EngineCommand, project: &Path, full: &[String], timeout: Duration) -> Result<Finished, EngineError> {
    let mut c = engine_process(cmd, project, full);
    c.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut child = c.spawn().map_err(|e| spawn_error(cmd, e))?;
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
    Ok(Finished {
        status,
        stdout: String::from_utf8_lossy(&out_t.join().unwrap_or_default()).into_owned(),
        stderr: String::from_utf8_lossy(&err_t.join().unwrap_or_default()).into_owned(),
    })
}

/// 运行发布、回滚：和客户端脱开，等它自己结束，没有时限。
/// - 自成一个进程组：在终端里按 Ctrl+C 停掉客户端时，信号到不了引擎；
/// - 输出写进文件，不用管道：客户端退出后引擎照样写得出去，不会因为管道断了而中途出错。文件建好就从目录里删掉（只留打开的句柄），
///   客户端中途退出也不留下东西；
/// - 客户端退出时不结束它：引擎接着做完、记下结果，重新打开时从 aipm status 看到。
fn run_detached(cmd: &EngineCommand, project: &Path, full: &[String]) -> Result<Finished, EngineError> {
    use std::os::unix::process::CommandExt;
    let io = |e: std::io::Error| EngineError::new("spawn", format!("准备不了引擎的输出文件，没有启动：{e}"));
    let (mut out, mut err) = (scratch_file().map_err(io)?, scratch_file().map_err(io)?);
    let mut c = engine_process(cmd, project, full);
    c.stdin(Stdio::null()).stdout(out.try_clone().map_err(io)?).stderr(err.try_clone().map_err(io)?).process_group(0);
    let mut child = c.spawn().map_err(|e| spawn_error(cmd, e))?;
    let status = child.wait().map_err(|e| EngineError::new("spawn", format!("等待引擎结束时出错：{e}。看 aipm status 里的结果")))?;
    Ok(Finished { status, stdout: read_back(&mut out), stderr: read_back(&mut err) })
}

/// 临时目录里一个新文件，只有自己能读写，打开之后就从目录里删掉。
fn scratch_file() -> std::io::Result<std::fs::File> {
    use std::os::unix::fs::OpenOptionsExt;
    use std::sync::atomic::{AtomicU32, Ordering};
    static N: AtomicU32 = AtomicU32::new(0);
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
    let path = std::env::temp_dir().join(format!("aipm-workbench-{}-{}-{nanos}", std::process::id(), N.fetch_add(1, Ordering::SeqCst)));
    let f = std::fs::OpenOptions::new().read(true).write(true).create_new(true).mode(0o600).open(&path)?;
    std::fs::remove_file(&path)?;
    Ok(f)
}

fn read_back(f: &mut std::fs::File) -> String {
    use std::io::Seek;
    let mut b = Vec::new();
    let _ = f.seek(std::io::SeekFrom::Start(0)).and_then(|_| f.read_to_end(&mut b));
    String::from_utf8_lossy(&b).into_owned()
}

fn exit_error(full: &[String], f: &Finished) -> EngineError {
    EngineError {
        kind: "exit".into(),
        message: format!(
            "aipm {} 失败（退出码 {}）",
            full.join(" "),
            f.status.code().map_or("?".into(), |c| c.to_string())
        ),
        exit_code: f.status.code(),
        stderr: tail(&f.stderr, 4000),
    }
}

fn parse_output(full: &[String], f: &Finished) -> Result<Value, EngineError> {
    serde_json::from_str(&f.stdout).map_err(|e| EngineError {
        kind: "bad_output".into(),
        message: format!("aipm {} 的输出不是 JSON：{e}", full.join(" ")),
        exit_code: f.status.code(),
        stderr: tail(&format!("{}\n{}", tail(&f.stdout, 1000), f.stderr), 4000),
    })
}

/// 运行一条（已核对的）只读命令。
/// 有几条只读命令的退出码 1 是否定的回答（rule.no_is_answer），输出照样是 JSON，交回去。
pub fn run(cmd: &EngineCommand, project: &Path, args: &[String], timeout: Duration) -> Result<Value, EngineError> {
    let (full, rule) = check_read(args)?;
    let f = spawn_and_wait(cmd, project, &full, timeout)?;
    let answered = f.status.success() || (rule.no_is_answer && f.status.code() == Some(1));
    if !answered {
        return Err(exit_error(&full, &f));
    }
    parse_output(&full, &f)
}

/// 写命令的结果。引擎的退出码（cli.py 的 EXIT_*）：0 做完了；1 做完了、结果是否定的（例如闸门不通过、没有批准）；
/// 2 出错、没做完（原话在标准错误里，作为 EngineError 返回）；4、5 是 0、1 加上“在本地提交了、没推到远端”。
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct ActOutcome {
    pub exit_code: i32,
    /// 做完了（0、4）。false 是结果否定（1、5），output 里有原因
    pub ok: bool,
    /// 状态在本地提交了、没推到远端（4、5），之后的命令会补推
    pub unpushed: bool,
    pub output: Value,
    /// 引擎在标准错误里的提醒（例如没推上去的原因、签名没启用的警告）
    pub stderr: String,
}

/// 运行一条写命令：先按 WRITE 核对参数，不在白名单里的不启动引擎。发布和回滚不看 timeout（is_release）。
pub fn act(cmd: &EngineCommand, project: &Path, args: &[String], timeout: Duration) -> Result<ActOutcome, EngineError> {
    let full = check_write_args(args)?;
    let f = if is_release(args) { run_detached(cmd, project, &full)? } else { spawn_and_wait(cmd, project, &full, timeout)? };
    let code = f.status.code();
    match code {
        Some(c @ (0 | 1 | 4 | 5)) => Ok(ActOutcome {
            exit_code: c,
            ok: c & 1 == 0,
            unpushed: c & 4 != 0,
            output: parse_output(&full, &f)?,
            stderr: tail(&f.stderr, 4000),
        }),
        // 做了一半（aipm new --draft：变更建了，提交、提交需求阶段或批准没做完，02-engine.md 28.3）：退出码 2，但输出里有
        // partial、停在哪一步和接下来的命令。按结果否定交回去，界面显示引擎说的下一步
        Some(c @ 2) => match partial_output(&f) {
            Some(output) => Ok(ActOutcome { exit_code: c, ok: false, unpushed: false, output, stderr: tail(&f.stderr, 4000) }),
            None => Err(exit_error(&full, &f)),
        },
        _ => Err(exit_error(&full, &f)),
    }
}

/// 退出码 2 时标准输出是不是“做了一半”的 JSON：有 `"partial": true`，或者 results 里有一项是
/// （aipm candidate approve 一次批准几条，哪一条做了一半写在那一条里）。
fn partial_output(f: &Finished) -> Option<Value> {
    let v: Value = serde_json::from_str(f.stdout.trim()).ok()?;
    let half = |x: &Value| x.get("partial") == Some(&Value::Bool(true));
    let found = half(&v) || v.get("results").and_then(Value::as_array).is_some_and(|r| r.iter().any(half));
    found.then_some(v)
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
        assert_eq!(check_args(&s(&["metrics"])).unwrap(), s(&["metrics", "--json"]));
        assert_eq!(check_args(&s(&["stats"])).unwrap(), s(&["stats", "--json"]));
        assert_eq!(check_args(&s(&["health", "report"])).unwrap(), s(&["health", "report", "--json"]));
        assert_eq!(check_args(&s(&["draft", "list"])).unwrap(), s(&["draft", "list", "--json"]));
        assert_eq!(check_args(&s(&["draft", "show", "D-0001"])).unwrap(), s(&["draft", "show", "D-0001", "--json"]));
        assert_eq!(check_args(&s(&["draft", "check", "D-0012"])).unwrap(), s(&["draft", "check", "D-0012", "--json"]));
        assert_eq!(
            check_args(&s(&["draft", "check", "D-0012", "--lane", "critical"])).unwrap(),
            s(&["draft", "check", "D-0012", "--lane", "critical", "--json"])
        );
        for bad in [
            vec!["draft", "show"],
            vec!["draft", "show", "CHG-0001"],
            vec!["draft", "show", "D-0001", "D-0002"],
            vec!["draft", "show", "--json", "D-0001"],
            vec!["draft", "show", "../D-0001"],
            vec!["draft", "check", "D-0001", "--lane", "hotfix"],
            vec!["draft", "check", "D-0001", "--lane"],
            vec!["draft", "check", "--lane", "minor", "D-0001"],
        ] {
            assert_eq!(check_args(&s(&bad)).unwrap_err().kind, "not_allowed", "{bad:?}");
        }
    }

    #[test]
    fn allows_the_draft_and_isolation_commands() {
        assert_eq!(
            w(&["draft", "new", "--title", " 导出词频 \"CSV\" $(x) ", "--lane", "feature"]),
            s(&["draft", "new", "--title=导出词频 \"CSV\" $(x)", "--lane", "feature", "--json"])
        );
        assert_eq!(
            w(&["draft", "new", "--title", "t", "--lane", "minor", "--reason", "只加一个函数"]),
            s(&["draft", "new", "--title=t", "--lane", "minor", "--reason=只加一个函数", "--json"])
        );
        assert_eq!(w(&["draft", "discard", "D-0003"]), s(&["draft", "discard", "D-0003", "--json"]));
        assert_eq!(w(&["new", "--draft", "D-0003"]), s(&["new", "--draft", "D-0003", "--json"]));
        assert_eq!(
            w(&["new", "--draft", "D-0003", "--lane", "critical", "--reason", "涉及支付"]),
            s(&["new", "--draft", "D-0003", "--lane", "critical", "--reason=涉及支付", "--json"])
        );
        assert_eq!(w(&["config", "set", "isolation.mode", "warn"]), s(&["config", "set", "isolation.mode", "warn", "--json"]));
        assert_eq!(
            w(&["config", "set", "isolation.session.replace_claude_sandbox", "true"]),
            s(&["config", "set", "isolation.session.replace_claude_sandbox", "true", "--json"])
        );
        for bad in [
            vec!["draft", "new", "--title", "", "--lane", "feature"],
            vec!["draft", "new", "--title", "a\nb", "--lane", "feature"],
            vec!["draft", "new", "--title", "t"],
            vec!["draft", "new", "--title", "t", "--lane", "hotfix"],
            vec!["draft", "new", "--lane", "feature", "--title", "t"],
            vec!["draft", "new", "--title", "t", "--lane", "feature", "--by", "x"],
            vec!["draft", "new", "--title", "t", "--lane", "feature", "--reason", ""],
            vec!["draft", "discard", "CHG-0001"],
            vec!["draft", "discard", "D-0001", "--by", "x"],
            vec!["new", "--draft", "D-0001", "--lane", "minor"],
            vec!["new", "--draft", "D-0001", "--comment", "x"],
            vec!["new", "--title", "x", "--lane", "minor"],
            vec!["new", "--draft", "CAND-0001"],
            vec!["config", "set", "isolation.mode", "off"],
            vec!["config", "set", "isolation.session.replace_claude_sandbox", "yes"],
            vec!["config", "set", "isolation.session", "x"],
        ] {
            assert_eq!(check_write_args(&s(&bad)).unwrap_err().kind, "not_allowed", "{bad:?}");
        }
        let long = "字".repeat(201);
        assert!(check_write_args(&s(&["draft", "new", "--title", &long, "--lane", "feature"])).is_err());
    }

    #[test]
    fn allows_only_the_claude_token_name_in_agents_env() {
        for op in ["add", "remove"] {
            assert_eq!(w(&["config", "env", op, "CLAUDE_CODE_OAUTH_TOKEN"]), s(&["config", "env", op, "CLAUDE_CODE_OAUTH_TOKEN", "--json"]));
        }
        for bad in [
            vec!["config", "env"],
            vec!["config", "env", "add"],
            vec!["config", "env", "list", "CLAUDE_CODE_OAUTH_TOKEN"],
            vec!["config", "env", "add", "AIPM_SIGNING_KEY"],
            vec!["config", "env", "add", "GH_TOKEN"],
            vec!["config", "env", "add", "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-x"],
            vec!["config", "env", "add", "CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN"],
            vec!["config", "env", "add", "--help"],
        ] {
            assert_eq!(check_write_args(&s(&bad)).unwrap_err().kind, "not_allowed", "{bad:?}");
            assert_eq!(check_args(&s(&bad)).unwrap_err().kind, "not_allowed", "{bad:?}");
        }
    }

    #[test]
    fn the_claude_token_is_never_shown_or_written_to_files() {
        let c = EngineCommand::parse("CLAUDE_CODE_OAUTH_TOKEN=sk-ant-secret A=1 /no/such/engine -m aipm", "env").unwrap();
        assert_eq!(c.describe(), "CLAUDE_CODE_OAUTH_TOKEN=… A=1 /no/such/engine -m aipm");
        let dir = crate::testdir::TempDir::new();
        let e = run(&c, dir.path(), &s(&["config", "get"]), TIMEOUT).unwrap_err();
        assert!(e.kind == "spawn" && !e.message.contains("sk-ant-secret"), "{}", e.message);
        assert_eq!(c.clone().for_files().env, vec![("A".to_string(), "1".to_string())]);
        let p = crate::schedule::plan(&c, Path::new("/p"), Path::new("/h"));
        assert!(!format!("{p:?}").contains("sk-ant-secret"));
    }

    #[test]
    fn path_first_puts_the_launcher_directory_in_front() {
        let dir = Path::new("/h/Library/Application Support/AIPM Workbench/bin");
        let c = EngineCommand::parse("/py -m aipm", "env").unwrap().with_path_first(dir, Some("/usr/bin:/opt/x"));
        let path = &c.env.iter().find(|(k, _)| k == "PATH").unwrap().1;
        assert!(path.starts_with("/h/Library/Application Support/AIPM Workbench/bin:/usr/bin:/opt/x:"), "{path}");
        assert_eq!(path.split(':').filter(|p| *p == "/usr/bin").count(), 1);
        let c = EngineCommand::parse("PATH=/a:/b /py -m aipm", "env").unwrap().with_path_first(dir, Some("/usr/bin"));
        let c = c.with_path_first(dir, None);
        assert_eq!(c.env, vec![("PATH".to_string(), format!("{}:/a:/b", dir.display()))]);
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
            vec!["health"],
            vec!["health", "check"],
            vec!["monitor", "run"],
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
            vec!["metrics", "--since", "2026-01-01"],
            vec!["health", "report", "check"],
            vec!["draft", "list", "--all"],
            vec!["Inbox"],
        ] {
            let e = check_args(&s(&args)).unwrap_err();
            assert_eq!(e.kind, "not_allowed", "{args:?}");
        }
    }

    #[test]
    fn allows_the_new_read_only_commands() {
        assert_eq!(
            check_args(&s(&["open-question", "list", "--change", "CHG-0002"])).unwrap(),
            s(&["open-question", "list", "--change", "CHG-0002", "--json"])
        );
        assert_eq!(
            check_args(&s(&["review", "show", "--kind", "spec", "--change", "CHG-0002"])).unwrap(),
            s(&["review", "show", "--kind", "spec", "--change", "CHG-0002", "--json"])
        );
        for args in [
            vec!["review", "show", "--kind", "code", "--change", "CHG-0002"],
            vec!["review", "show", "--kind"],
            vec!["review", "done", "--change", "CHG-0002"],
            vec!["open-question", "resolve", "spec.md:3f2a9c1b", "--change", "CHG-0002", "--text", "x"],
            vec!["open-question", "list", "--candidate", "CHG-0001"],
            vec!["open-question", "list", "--change", "CAND-0001"],
        ] {
            assert_eq!(check_args(&s(&args)).unwrap_err().kind, "not_allowed", "{args:?}");
        }
    }

    #[test]
    fn draft_questions_can_be_listed_and_answered() {
        check_args(&s(&["open-question", "list", "--draft", "D-0001"])).unwrap();
        w(&["open-question", "resolve", "intent.md:3f2a9c1b", "--draft", "D-0001", "--option", "1"]);
        w(&["open-question", "resolve", "intent.md:3f2a9c1b", "--draft", "D-0001", "--text", "只接受文件名"]);
        for args in [
            vec!["open-question", "resolve", "intent.md:3f2a9c1b", "--draft", "CHG-0001", "--option", "1"],
            vec!["open-question", "resolve", "intent.md:3f2a9c1b", "--draft", "D-0001", "--option", "0"],
            vec!["open-question", "resolve", "intent.md:3f2a9c1b", "--draft", "D-0001"],
        ] {
            assert_eq!(check_write_args(&s(&args)).unwrap_err().kind, "not_allowed", "{args:?}");
        }
    }

    fn w(args: &[&str]) -> Vec<String> {
        check_write_args(&s(args)).unwrap_or_else(|e| panic!("{args:?}: {}", e.message))
    }

    #[test]
    fn allows_each_write_form_and_joins_free_text_into_one_argument() {
        assert_eq!(w(&["check", "--change", "CHG-0002"]), s(&["check", "--change", "CHG-0002", "--json"]));
        assert_eq!(w(&["approve", "--change", "CHG-0002"]), s(&["approve", "--change", "CHG-0002", "--json"]));
        assert_eq!(
            w(&["approve", "--withdraw", "--change", "CHG-0002", "--reason", "还要再聊"]),
            s(&["approve", "--withdraw", "--change", "CHG-0002", "--reason=还要再聊", "--json"])
        );
        assert_eq!(
            w(&["reject", "--change", "CHG-0002", "--reason", "  AC-1 写清楚  "]),
            s(&["reject", "--change", "CHG-0002", "--reason=AC-1 写清楚", "--json"])
        );
        assert_eq!(
            w(&["open-question", "resolve", "spec.md:3f2a9c1b", "--change", "CHG-0002", "--text", "1 万条"]),
            s(&["open-question", "resolve", "spec.md:3f2a9c1b", "--change", "CHG-0002", "--text=1 万条", "--json"])
        );
        assert_eq!(
            w(&["open-question", "resolve", "intent.md:00ff00aa", "--change", "CHG-0002", "--option", "2"]),
            s(&["open-question", "resolve", "intent.md:00ff00aa", "--change", "CHG-0002", "--option", "2", "--json"])
        );
        assert_eq!(
            w(&["answer", "Q-1", "--change", "CHG-0003", "--text", "允许", "--allow-write", "setup.py"]),
            s(&["answer", "Q-1", "--change", "CHG-0003", "--text=允许", "--allow-write=setup.py", "--json"])
        );
        assert_eq!(
            w(&["answer", "Q-1", "--change", "CHG-0003", "--text", "用第一个办法"]),
            s(&["answer", "Q-1", "--change", "CHG-0003", "--text=用第一个办法", "--json"])
        );
        assert_eq!(w(&["answer", "SIG-0002", "--text", "好"]), s(&["answer", "SIG-0002", "--text=好", "--json"]));
        assert_eq!(
            w(&["cr", "resolve", "CR-001", "--change", "CHG-0003", "--accept", "--reason", "同意"]),
            s(&["cr", "resolve", "CR-001", "--change", "CHG-0003", "--accept", "--reason=同意", "--json"])
        );
        assert_eq!(
            w(&["cr", "resolve", "CR-001", "--change", "CHG-0003", "--reject", "--reason", "不同意"])[5],
            "--reject"
        );
        for cmd in ["suspend", "resume", "cancel"] {
            assert_eq!(
                w(&[cmd, "--change", "CHG-0006", "--reason", "x"]),
                s(&[cmd, "--change", "CHG-0006", "--reason=x", "--json"])
            );
        }
        assert_eq!(
            w(&["regress", "--change", "CHG-0003", "--to", "design", "--reason", "x"]),
            s(&["regress", "--change", "CHG-0003", "--to", "design", "--reason=x", "--json"])
        );
    }

    #[test]
    fn free_text_cannot_become_an_option() {
        // 以 - 开头、像选项的文字：合成 --reason=... 一个参数，引擎（argparse）不会把它当成选项
        assert_eq!(
            w(&["reject", "--change", "CHG-0002", "--reason", "--key /tmp/k"]),
            s(&["reject", "--change", "CHG-0002", "--reason=--key /tmp/k", "--json"])
        );
        assert_eq!(w(&["cancel", "--change", "CHG-0002", "--reason", "a\nb"])[3], "--reason=a\nb");
        for text in ["", "   ", "a\u{0}b", "a\u{1b}[31mb"] {
            let e = check_write_args(&s(&["cancel", "--change", "CHG-0002", "--reason", text])).unwrap_err();
            assert_eq!(e.kind, "not_allowed", "{text:?}");
        }
        let long = "字".repeat(MAX_TEXT + 1);
        assert!(check_write_args(&s(&["cancel", "--change", "CHG-0002", "--reason", &long])).is_err());
        assert!(check_write_args(&s(&["cancel", "--change", "CHG-0002", "--reason", &"字".repeat(MAX_TEXT)])).is_ok());
    }

    #[test]
    fn refuses_other_write_shapes() {
        for args in [
            // 不在白名单里的写命令
            vec!["new", "--title", "x"],
            vec!["discuss", "CHG-0001"],
            vec!["deploy", "ready", "--change", "CHG-0001"],
            vec!["lane", "set", "minor", "--change", "CHG-0001", "--reason", "x"],
            vec!["config", "set", "approvals.approvers", "x"],
            vec!["dispatch"],
            vec!["inbox"],
            vec![],
            // 多了、少了、换了顺序、自由选项
            vec!["approve", "--change", "CHG-0001", "--key", "/tmp/k"],
            vec!["approve", "--change", "CHG-0001", "--by", "alice"],
            vec!["approve", "--change", "CHG-0001", "--comment", "x"],
            vec!["approve", "--change", "CHG-0001", "--json"],
            vec!["approve"],
            vec!["approve", "--change"],
            vec!["approve", "--withdraw", "--change", "CHG-0001"],
            vec!["reject", "--reason", "x", "--change", "CHG-0001"],
            vec!["reject", "--change", "CHG-0001", "--reason"],
            vec!["reject", "--change", "CHG-0001", "--reason=x"],
            vec!["suspend", "--change", "CHG-0001", "--reason", "x", "--reason", "y"],
            vec!["cancel", "--change", "CHG-0001"],
            // 编号的种类和格式
            vec!["approve", "--change", "CAND-0001"],
            vec!["approve", "--change", "chg-0001"],
            vec!["approve", "--change", "CHG-0001;rm"],
            vec!["answer", "CHG-0001", "--change", "CHG-0003", "--text", "x"],
            vec!["answer", "SIG-0002", "--change", "CHG-0003", "--text", "x"],
            vec!["answer", "Q-1", "--text", "x"],
            vec!["cr", "resolve", "CR-001", "--change", "CHG-0003", "--reason", "x"],
            vec!["cr", "resolve", "CR-001", "--change", "CHG-0003", "--accept", "--reason", "x", "--redo-task", "T-01"],
            vec!["cr", "resolve", "Q-1", "--change", "CHG-0003", "--accept", "--reason", "x"],
            vec!["regress", "--change", "CHG-0003", "--to", "develop", "--reason", "x"],
            vec!["regress", "--change", "CHG-0003", "--reason", "x"],
            vec!["open-question", "resolve", "spec.md:3F2A9C1B", "--change", "CHG-0002", "--text", "x"],
            vec!["open-question", "resolve", "spec.md:3f2a9c1", "--change", "CHG-0002", "--text", "x"],
            vec!["open-question", "resolve", "../x.md:3f2a9c1b", "--change", "CHG-0002", "--text", "x"],
            vec!["open-question", "resolve", "spec.txt:3f2a9c1b", "--change", "CHG-0002", "--text", "x"],
            vec!["open-question", "resolve", "spec.md:3f2a9c1b", "--change", "CHG-0002", "--option", "0"],
            vec!["open-question", "resolve", "spec.md:3f2a9c1b", "--change", "CHG-0002", "--option", "02"],
            vec!["open-question", "resolve", "spec.md:3f2a9c1b", "--change", "CHG-0002", "--option", "100"],
            vec!["open-question", "resolve", "spec.md:3f2a9c1b", "--candidate", "CHG-0001", "--text", "x"],
            vec!["open-question", "resolve", "spec.md:3f2a9c1b", "--change", "CHG-0002", "--text", "x", "--option", "1"],
        ] {
            let e = check_write_args(&s(&args)).unwrap_err();
            assert_eq!(e.kind, "not_allowed", "{args:?}");
        }
        // 子命令对得上时，说明里列出允许的写法
        let e = check_write_args(&s(&["regress", "--change", "CHG-0003", "--to", "develop", "--reason", "x"])).unwrap_err();
        assert!(e.message.contains("aipm regress --change <CHG-编号> --to plan|design|architect --reason <文字>"), "{}", e.message);
    }

    #[test]
    fn allows_the_commands_that_handle_each_inbox_item() {
        let r = |a: &[&str]| check_args(&s(a)).unwrap();
        assert_eq!(r(&["candidate", "show", "CAND-0001"]), s(&["candidate", "show", "CAND-0001", "--json"]));
        assert_eq!(r(&["deploy", "show", "--change", "CHG-0001"]), s(&["deploy", "show", "--change", "CHG-0001", "--json"]));
        assert_eq!(r(&["outcome", "show", "--change", "CHG-0001"]), s(&["outcome", "show", "--change", "CHG-0001", "--json"]));
        assert_eq!(
            r(&["open-question", "list", "--candidate", "CAND-0001"]),
            s(&["open-question", "list", "--candidate", "CAND-0001", "--json"])
        );
        assert_eq!(w(&["submit", "--change", "CHG-0001"]), s(&["submit", "--change", "CHG-0001", "--json"]));
        assert_eq!(w(&["deploy", "run", "--change", "CHG-0001"]), s(&["deploy", "run", "--change", "CHG-0001", "--json"]));
        assert_eq!(
            w(&["rollback", "run", "--change", "CHG-0001", "--reason", "--x"]),
            s(&["rollback", "run", "--change", "CHG-0001", "--reason=--x", "--json"])
        );
        assert_eq!(
            w(&["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "test_wrong", "--cite", "spec.md#AC-1", "--cite", "-b", "--reasoning", "x"]),
            s(&["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "test_wrong", "--cite=spec.md#AC-1", "--cite=-b", "--reasoning=x", "--json"])
        );
        assert_eq!(
            w(&["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "spec_ambiguous", "--retarget", "spec", "--reasoning", "x"]),
            s(&["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "spec_ambiguous", "--retarget", "spec", "--reasoning=x", "--json"])
        );
        assert_eq!(
            w(&["outcome", "set", "SC-2", "not_met", "--change", "CHG-0001", "--note", "差 2 个百分点"]),
            s(&["outcome", "set", "SC-2", "not_met", "--change", "CHG-0001", "--note=差 2 个百分点", "--json"])
        );
        assert_eq!(
            w(&["candidate", "approve", "CAND-0001", "CAND-0003"]),
            s(&["candidate", "approve", "CAND-0001", "CAND-0003", "--json"])
        );
        assert_eq!(
            w(&["candidate", "approve", "CAND-0001", "--lane", "minor", "--reason", "小改动"]),
            s(&["candidate", "approve", "CAND-0001", "--lane", "minor", "--reason=小改动", "--json"])
        );
        assert_eq!(w(&["candidate", "reject", "CAND-0001", "--reason", "不做"])[3], "--reason=不做");
        assert_eq!(w(&["candidate", "merge", "CAND-0001", "CAND-0002"]), s(&["candidate", "merge", "CAND-0001", "CAND-0002", "--json"]));
        assert_eq!(
            w(&["open-question", "resolve", "intent.md:3f2a9c1b", "--candidate", "CAND-0001", "--text", "1 万条"])[5],
            "--text=1 万条"
        );
        assert_eq!(w(&["open-question", "resolve", "intent.md:3f2a9c1b", "--candidate", "CAND-0001", "--option", "1"])[6], "1");
        assert_eq!(w(&["signal", "dismiss", "SIG-0004", "--reason", "处理过了"]), s(&["signal", "dismiss", "SIG-0004", "--reason=处理过了", "--json"]));
    }

    #[test]
    fn refuses_other_shapes_of_those_commands() {
        for args in [
            vec!["deploy", "run"],
            vec!["deploy", "run", "--change"],
            vec!["deploy", "run", "--change", "CHG-0001", "--by", "alice"],
            vec!["deploy", "run", "--change", "CHG-0001", "--key", "/tmp/k"],
            vec!["deploy", "run", "--change", "CHG-0001", "CHG-0002"],
            vec!["rollback", "run", "--change", "CHG-0001"],
            vec!["rollback", "run", "--change", "CHG-0001", "--reason", " "],
            vec!["submit"],
            vec!["submit", "--change", "CAND-0001"],
            vec!["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "undecided", "--reasoning", "x"],
            vec!["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "code_wrong"],
            vec!["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "code_wrong", "--cite", "--reasoning", "x"],
            vec!["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "spec_ambiguous", "--reasoning", "x"],
            vec!["cr", "arbitrate", "CR-001", "--change", "CHG-0003", "--verdict", "code_wrong", "--retarget", "spec", "--reasoning", "x"],
            vec!["outcome", "set", "SC-2", "maybe", "--change", "CHG-0001", "--note", "x"],
            vec!["outcome", "set", "SC-2", "met", "--change", "CHG-0001"],
            vec!["outcome", "set", "AC-2", "met", "--change", "CHG-0001", "--note", "x"],
            vec!["candidate", "approve"],
            vec!["candidate", "approve", "CHG-0001"],
            vec!["candidate", "approve", "CAND-0001", "CAND-0001"],
            vec!["candidate", "approve", "CAND-0001", "CHG-0001"],
            vec!["candidate", "approve", "CAND-0001", "CAND-0002", "--lane", "minor", "--reason", "x"],
            vec!["candidate", "approve", "CAND-0001", "--lane", "hotfix", "--reason", "x"],
            vec!["candidate", "approve", "CAND-0001", "--lane", "minor"],
            vec!["candidate", "reject", "CAND-0001"],
            vec!["candidate", "reject", "CAND-0001", "CAND-0002", "--reason", "x"],
            vec!["candidate", "merge", "CAND-0001"],
            vec!["candidate", "merge", "CAND-0001", "CHG-0001"],
            vec!["candidate", "new", "--title", "x"],
            vec!["signal", "dismiss", "SIG-0001"],
            vec!["signal", "dismiss", "Q-1", "--reason", "x"],
            vec!["signal", "ingest", "--type", "incident"],
        ] {
            assert_eq!(check_write_args(&s(&args)).unwrap_err().kind, "not_allowed", "{args:?}");
            assert_eq!(check_args(&s(&args)).unwrap_err().kind, "not_allowed", "{args:?}");
        }
        for args in [
            vec!["candidate", "show"],
            vec!["candidate", "show", "CHG-0001"],
            vec!["deploy", "show", "--change", "CAND-0001"],
            vec!["deploy", "ready", "--change", "CHG-0001"],
            vec!["outcome", "show", "--all"],
        ] {
            assert_eq!(check_args(&s(&args)).unwrap_err().kind, "not_allowed", "{args:?}");
        }
        let many: Vec<String> = (1..=MAX_REPEAT + 1).map(|n| format!("CAND-{n:04}")).collect();
        assert!(check_write_args(&[s(&["candidate", "approve"]), many].concat()).is_err());
    }

    #[test]
    fn time_limits_by_command() {
        assert_eq!(write_timeout(&s(&["approve", "--change", "CHG-0001"])), GATE_TIMEOUT);
        assert_eq!(write_timeout(&s(&["candidate", "approve", "CAND-0001"])), GATE_TIMEOUT);
        assert_eq!(write_timeout(&s(&["candidate", "reject", "CAND-0001", "--reason", "x"])), WRITE_TIMEOUT);
        assert_eq!(write_timeout(&s(&["suspend", "--change", "CHG-0001", "--reason", "x"])), WRITE_TIMEOUT);
        assert!(is_release(&s(&["deploy", "run", "--change", "CHG-0001"])) && is_release(&s(&["rollback", "run"])));
        assert!(!is_release(&s(&["deploy", "show"])) && !is_release(&s(&["deploy"])) && !is_release(&s(&["approve", "run"])));
    }

    #[test]
    fn releases_are_never_stopped_by_the_client_and_run_in_their_own_process_group() {
        let dir = crate::testdir::TempDir::new();
        // kill -0 -$$：有没有以自己的进程号为组号的进程组，也就是自己是不是组长
        let script = r#"sleep 0.6; if kill -0 -- -$$ 2>/dev/null; then g=true; else g=false; fi; printf '{"deployed":true,"leader":%s}' $g; echo 提醒 >&2"#;
        let out = act(&fake(script), dir.path(), &s(&["deploy", "run", "--change", "CHG-0001"]), Duration::from_millis(50)).unwrap();
        assert_eq!((out.ok, out.stderr.as_str()), (true, "提醒"));
        assert_eq!(out.output["deployed"], true);
        assert_eq!(out.output["leader"], true);
        let out = act(&fake(r#"echo '{"deployed":false,"notes":["发布失败"]}'; exit 1"#), dir.path(), &s(&["deploy", "run", "--change", "CHG-0001"]), TIMEOUT).unwrap();
        assert_eq!((out.ok, &out.output["notes"][0]), (false, &Value::from("发布失败")));
        let e = act(&fake("echo '错误：正在发布' >&2; exit 2"), dir.path(), &s(&["rollback", "run", "--change", "CHG-0001", "--reason", "x"]), TIMEOUT).unwrap_err();
        assert_eq!((e.kind.as_str(), e.stderr.as_str()), ("exit", "错误：正在发布"));
    }

    #[test]
    fn a_half_done_candidate_approval_keeps_its_output() {
        let dir = crate::testdir::TempDir::new();
        let args = s(&["candidate", "approve", "CAND-0001", "CAND-0002"]);
        let half = r#"echo '{"results":[{"candidate":"CAND-0001","ok":true},{"candidate":"CAND-0002","ok":false,"partial":true,"change_id":"CHG-0009"}]}'; exit 2"#;
        let out = act(&fake(half), dir.path(), &args, TIMEOUT).unwrap();
        assert_eq!((out.ok, &out.output["results"][1]["change_id"]), (false, &Value::from("CHG-0009")));
        assert_eq!(act(&fake(r#"echo '{"results":[{"ok":false}]}'; exit 2"#), dir.path(), &args, TIMEOUT).unwrap_err().kind, "exit");
    }

    const PUB: &str = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBx7Gm4cJ0d0lJ2bW1G9b2q1wQ9Yt3c2Vv9zqC2k3Qa me@laptop";

    #[test]
    fn allows_the_connect_and_settings_commands() {
        assert_eq!(check_args(&s(&["init", "--check"])).unwrap(), s(&["init", "--check", "--json"]));
        assert_eq!(check_args(&s(&["config", "get"])).unwrap(), s(&["config", "get", "--json"]));
        assert_eq!(check_args(&s(&["doctor", "signing"])).unwrap(), s(&["doctor", "signing", "--json"]));
        assert_eq!(w(&["init"]), s(&["init", "--json"]));
        assert_eq!(w(&["doctor", "isolation"]), s(&["doctor", "isolation", "--json"]));
        assert_eq!(
            w(&["config", "set", "base_branch", "release/2026-12"]),
            s(&["config", "set", "base_branch", "release/2026-12", "--json"])
        );
        // 一行命令：作为一个位置参数，空格、引号、$() 原样交给引擎（不经过 shell）
        assert_eq!(
            w(&["config", "set", "commands.test_report", "pytest --junitxml={report} {tests}"]),
            s(&["config", "set", "commands.test_report", "pytest --junitxml={report} {tests}", "--json"])
        );
        assert_eq!(w(&["config", "set", "test_evidence.mutation", "off"])[3], "off");
        assert_eq!(
            w(&["config", "set", "commands.test", "  pytest -q --junitxml=$(x) 'a b'  "]),
            s(&["config", "set", "commands.test", "pytest -q --junitxml=$(x) 'a b'", "--json"])
        );
        assert_eq!(
            w(&["config", "set", "agents.command", "/Applications/Claude.app/Contents/MacOS/claude"])[3],
            "/Applications/Claude.app/Contents/MacOS/claude"
        );
        assert_eq!(
            w(&["config", "approver", "add", "--name", "alice", "--public-key", PUB, "--can", "all"]),
            s(&["config", "approver", "add", "--name=alice", &format!("--public-key={PUB}"), "--can=all", "--json"])
        );
        assert_eq!(
            w(&["config", "approver", "update", "--name", "oncall", "--can", "deploy,rollback,approve:deploy"]),
            s(&["config", "approver", "update", "--name=oncall", "--can=deploy,rollback,approve:deploy", "--json"])
        );
        assert_eq!(w(&["config", "approver", "rename", "--name", "alice", "--to", "ada"])[3..5], s(&["--name=alice", "--to=ada"]));
        assert_eq!(w(&["config", "approver", "update", "--name", "alice", "--public-key", PUB])[4], format!("--public-key={PUB}"));
        assert_eq!(w(&["config", "approver", "update", "--name", "a.b@c-d", "--public-key", PUB, "--can", "all"]).len(), 7);
        assert_eq!(w(&["config", "approver", "remove", "--name", "bob"]), s(&["config", "approver", "remove", "--name=bob", "--json"]));
    }

    #[test]
    fn refuses_other_connect_and_settings_shapes() {
        let key_file = "/Users/me/.ssh/id_ed25519.pub";
        let private = "-----BEGIN OPENSSH PRIVATE KEY-----";
        let two_lines = format!("{PUB}\n{PUB}");
        for args in [
            // 只读的入口只放行 init --check，不放行 init 本身；config 只读 get
            vec!["init"],
            vec!["init", "--check", "--force"],
            vec!["config", "get", "agents.command"],
            vec!["config", "set", "base_branch", "main"],
            vec!["doctor", "isolation"],
            vec!["doctor", "signing", "--key", "/tmp/k"],
        ] {
            assert_eq!(check_args(&s(&args)).unwrap_err().kind, "not_allowed", "{args:?}");
        }
        for args in [
            vec!["init", "--check"],
            vec!["init", "--force"],
            vec!["config", "get"],
            vec!["doctor", "signing"],
            vec!["doctor", "isolation", "--purpose", "check"],
            // 键只能是这三个，审批人走 approver
            vec!["config", "set", "approvals.signing", "off"],
            vec!["config", "set", "state.remote", "origin"],
            vec!["config", "set", "base_branch"],
            vec!["config", "set", "base_branch", "main", "extra"],
            // 分支名
            vec!["config", "set", "base_branch", "-main"],
            vec!["config", "set", "base_branch", "a..b"],
            vec!["config", "set", "base_branch", "a b"],
            vec!["config", "set", "base_branch", "main.lock"],
            vec!["config", "set", "base_branch", "feat/"],
            vec!["config", "set", "base_branch", "a;rm -rf x"],
            vec!["config", "set", "base_branch", ""],
            // 一行命令
            vec!["config", "set", "commands.test", ""],
            vec!["config", "set", "commands.mutation", "x"],
            vec!["config", "set", "test_evidence.mutation", "maybe"],
            vec!["config", "set", "commands.test", "   "],
            vec!["config", "set", "commands.test", "make test\nrm -rf /"],
            vec!["config", "set", "commands.test", "--help"],
            vec!["config", "set", "agents.command", "claude\u{1b}[31m"],
            // 审批人
            vec!["config", "approver", "add", "--name", "alice", "--public-key", PUB],
            vec!["config", "approver", "add", "--name", "alice", "--public-key", key_file, "--can", "all"],
            vec!["config", "approver", "add", "--name", "alice", "--public-key", private, "--can", "all"],
            vec!["config", "approver", "add", "--name", "alice", "--public-key", &two_lines, "--can", "all"],
            vec!["config", "approver", "add", "--name", "alice bob", "--public-key", PUB, "--can", "all"],
            vec!["config", "approver", "add", "--name", "-alice", "--public-key", PUB, "--can", "all"],
            vec!["config", "approver", "add", "--name", "alice", "--public-key", PUB, "--can", "bridge"],
            vec!["config", "approver", "add", "--name", "alice", "--public-key", PUB, "--can", "all,all"],
            vec!["config", "approver", "add", "--name", "alice", "--public-key", PUB, "--can", "approve:prod"],
            vec!["config", "approver", "add", "--name", "alice", "--public-key", PUB, "--can", ""],
            vec!["config", "approver", "add", "--name", "alice", "--public-key", PUB, "--can", "all", "--forge", "alice-gh"],
            vec!["config", "approver", "add", "--public-key", PUB, "--name", "alice", "--can", "all"],
            vec!["config", "approver", "update", "--name", "alice"],
            vec!["config", "approver", "rename", "--name", "alice"],
            vec!["config", "approver", "update", "--name", "alice", "--no-forge"],
            vec!["config", "approver", "update", "--name", "alice", "--can", "all", "--public-key", PUB],
            vec!["config", "approver", "remove", "--name", "alice", "--can", "all"],
            vec!["config", "approver", "remove"],
        ] {
            assert_eq!(check_write_args(&s(&args)).unwrap_err().kind, "not_allowed", "{args:?}");
        }
        assert!(!is_public_key(&format!("{PUB} {}", "x".repeat(300))));
        assert!(!is_public_key("ssh-ed25519 short"));
        assert!(!is_public_key("ssh-dss AAAAB3NzaC1kc3MAAACBAP1xyzxyzxyz"));
        assert!(!is_public_key("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBx7Gm4c==="));
        assert!(is_public_key("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBx7Gm4cJ0d0lJ2bW1G9b2q1wQ9Yt3c2Vv9zqC2k3Qa"));
        let e = check_write_args(&s(&["config", "set", "base_branch", "a..b"])).unwrap_err();
        assert!(e.message.contains("aipm config set base_branch <分支>"), "{}", e.message);
    }

    #[test]
    fn allows_only_the_onboard_commands_the_workbench_uses() {
        assert_eq!(check_args(&s(&["onboard", "show"])).unwrap(), s(&["onboard", "show", "--json"]));
        assert_eq!(w(&["onboard", "start"]), s(&["onboard", "start", "--json"]));
        assert_eq!(w(&["onboard", "start", "--again"]), s(&["onboard", "start", "--again", "--json"]));
        for bad in [vec!["onboard"], vec!["onboard", "start"], vec!["onboard", "start", "--again"], vec!["onboard", "show", "--again"]] {
            assert_eq!(check_args(&s(&bad)).unwrap_err().kind, "not_allowed", "{bad:?}");
        }
        for bad in [vec!["onboard"], vec!["onboard", "show"], vec!["onboard", "start", "--again", "--again"], vec!["onboard", "start", "x"]] {
            assert_eq!(check_write_args(&s(&bad)).unwrap_err().kind, "not_allowed", "{bad:?}");
        }
    }

    #[test]
    fn some_read_commands_answer_no_with_exit_code_1() {
        let dir = crate::testdir::TempDir::new();
        let no = fake(r#"echo '{"ok":false,"problems":["这个目录不是 Git 仓库"]}'; exit 1"#);
        let v = run(&no, dir.path(), &s(&["init", "--check"]), TIMEOUT).unwrap();
        assert_eq!(v["ok"], false);
        assert_eq!(run(&no, dir.path(), &s(&["doctor", "signing"]), TIMEOUT).unwrap()["ok"], false);
        // 别的只读命令退出码 1 仍是出错；退出码 2 一律是出错
        assert_eq!(run(&no, dir.path(), &s(&["config", "get"]), TIMEOUT).unwrap_err().kind, "exit");
        let err = fake("echo '错误：找不到 aipm.yaml' >&2; exit 2");
        assert_eq!(run(&err, dir.path(), &s(&["doctor", "signing"]), TIMEOUT).unwrap_err().exit_code, Some(2));
    }

    #[test]
    fn read_and_write_lists_do_not_overlap() {
        // 写命令走不了只读的入口，只读命令走不了写的入口
        assert_eq!(check_args(&s(&["approve", "--change", "CHG-0001"])).unwrap_err().kind, "not_allowed");
        assert_eq!(check_args(&s(&["check", "--change", "CHG-0001"])).unwrap_err().kind, "not_allowed");
        assert_eq!(check_write_args(&s(&["status", "--all"])).unwrap_err().kind, "not_allowed");
        assert_eq!(check_write_args(&s(&["open-question", "list", "--change", "CHG-0001"])).unwrap_err().kind, "not_allowed");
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
    fn signing_key_prefers_the_environment_then_the_engine_command_then_settings() {
        let plain = EngineCommand::parse("/r/python -m aipm", "env").unwrap();
        let with = EngineCommand::parse("AIPM_SIGNING_KEY=/k/engine /r/python -m aipm", "env").unwrap();
        assert_eq!(signing_key(Some("/k/env"), &with, Some("/k/set")), SigningKey { path: Some("/k/env".into()), source: "env" });
        assert_eq!(signing_key(Some("  "), &with, Some("/k/set")).source, "engine");
        assert_eq!(signing_key(None, &plain, Some("/k/set")), SigningKey { path: Some("/k/set".into()), source: "settings" });
        assert_eq!(signing_key(None, &plain, Some("")).source, "none");
        assert_eq!(signing_key(None, &plain, None), SigningKey { path: None, source: "none" });
        // 只有用设置里的那把时才加进引擎的环境变量；环境变量里的本来就会传下去
        let c = plain.clone().with_signing_key(None, Some("/k/set"));
        assert_eq!(c.env, vec![(SIGNING_KEY_ENV.to_string(), "/k/set".to_string())]);
        assert!(plain.clone().with_signing_key(Some("/k/env"), Some("/k/set")).env.is_empty());
        assert_eq!(with.clone().with_signing_key(None, Some("/k/set")).env.len(), 1);
        // 定时任务不带人的密钥
        assert!(with.without_aipm_env().env.is_empty());
    }

    #[test]
    fn stored_signing_key_reaches_the_engine() {
        let dir = crate::testdir::TempDir::new();
        let cmd = fake(r#"printf '{"key":"%s"}' "${AIPM_SIGNING_KEY:-none}""#).with_signing_key(None, Some("/keys/picked"));
        let v = run(&cmd, dir.path(), &s(&["doctor", "signing"]), TIMEOUT).unwrap();
        assert_eq!(v["key"], "/keys/picked");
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
    fn act_passes_text_as_one_argument_and_keeps_only_the_signing_key() {
        let dir = crate::testdir::TempDir::new();
        // 每个参数一行，看清楚是怎么分的
        let cmd = fake(r#"printf '{"argv":"'; for a in "$@"; do printf '[%s]' "$a"; done; printf '","key":"%s","role":"%s"}' "${AIPM_SIGNING_KEY:-none}" "${AIPM_ROLE:-none}""#);
        std::env::set_var("AIPM_ROLE", "dev");
        std::env::set_var(SIGNING_KEY_ENV, "/keys/me");
        let out = act(&cmd, dir.path(), &s(&["reject", "--change", "CHG-0002", "--reason", "a b; $(rm -rf x) -- c"]), TIMEOUT);
        std::env::remove_var("AIPM_ROLE");
        std::env::remove_var(SIGNING_KEY_ENV);
        let out = out.unwrap();
        assert_eq!(out.output["argv"], "[reject][--change][CHG-0002][--reason=a b; $(rm -rf x) -- c][--json]");
        assert_eq!(out.output["key"], "/keys/me");
        assert_eq!(out.output["role"], "none");
        assert_eq!((out.exit_code, out.ok, out.unpushed), (0, true, false));
    }

    #[test]
    fn act_reports_negative_results_with_their_output() {
        let dir = crate::testdir::TempDir::new();
        let args = s(&["approve", "--change", "CHG-0002"]);
        let out = act(&fake(r#"echo '{"passed":false,"checks":[{"id":"D2","status":"fail"}]}'; exit 1"#), dir.path(), &args, TIMEOUT).unwrap();
        assert_eq!((out.exit_code, out.ok, out.unpushed), (1, false, false));
        assert_eq!(out.output["checks"][0]["id"], "D2");
        let out = act(&fake(r#"echo '{"change_id":"CHG-0002"}'; echo '错误：没推上去' >&2; exit 4"#), dir.path(), &args, TIMEOUT).unwrap();
        assert_eq!((out.exit_code, out.ok, out.unpushed), (4, true, true));
        assert_eq!(out.stderr, "错误：没推上去");
        let e = act(&fake("echo '错误：CHG-0002 当前状态是 in_progress，没有等待审批的内容。' >&2; exit 2"), dir.path(), &args, TIMEOUT).unwrap_err();
        assert_eq!((e.kind.as_str(), e.exit_code), ("exit", Some(2)));
        assert!(e.stderr.contains("没有等待审批的内容"));
        assert_eq!(act(&fake("echo nope; exit 0"), dir.path(), &args, TIMEOUT).unwrap_err().kind, "bad_output");
        // aipm new --draft 做了一半：退出码 2，输出里写着停在哪一步、接下来做什么
        let half = s(&["new", "--draft", "D-0001"]);
        let out = act(&fake(r#"echo '{"ok":false,"partial":true,"change_id":"CHG-0009","failed_step":"approve","next":"aipm approve --change CHG-0009"}'; echo '错误：x' >&2; exit 2"#), dir.path(), &half, TIMEOUT).unwrap();
        assert_eq!((out.exit_code, out.ok), (2, false));
        assert_eq!(out.output["change_id"], "CHG-0009");
        let e = act(&fake(r#"echo '{"ok":false}'; exit 2"#), dir.path(), &half, TIMEOUT).unwrap_err();
        assert_eq!(e.kind, "exit");
        assert_eq!(act(&fake("sleep 5"), dir.path(), &args, Duration::from_millis(200)).unwrap_err().kind, "timeout");
    }

    #[test]
    fn refused_write_args_never_start_the_engine() {
        let dir = crate::testdir::TempDir::new();
        let marker = dir.path().join("ran");
        let cmd = fake(&format!("touch {}", marker.display()));
        let e = act(&cmd, dir.path(), &s(&["approve", "--change", "CHG-0001", "--key", "/tmp/k"]), TIMEOUT).unwrap_err();
        assert_eq!(e.kind, "not_allowed");
        assert!(act(&cmd, dir.path(), &s(&["inbox"]), TIMEOUT).is_err());
        assert!(!marker.exists());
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
        assert_eq!(check_project("/nonexistent/aipm-project").unwrap_err().kind, "missing_project");
        assert_eq!(check_project(concat!(env!("CARGO_MANIFEST_DIR"), "/Cargo.toml")).unwrap_err().kind, "bad_project");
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
        assert!(run(&cmd, &dir, &s(&["metrics"]), TIMEOUT).unwrap()["missing"].is_object());
        assert!(run(&cmd, &dir, &s(&["stats"]), TIMEOUT).unwrap()["by_change"].is_array());
        assert!(run(&cmd, &dir, &s(&["health", "report"]), TIMEOUT).unwrap()["incidents"].is_array());
        let e = run(&cmd, &dir, &s(&["history", "--change", "CHG-9999"]), TIMEOUT).unwrap_err();
        assert_eq!((e.kind.as_str(), e.exit_code), ("exit", Some(2)), "{e:?}");
    }

    // 在一个真实的项目上照工作台的写法运行命令：每行一条参数（JSON 数组，和前端 model/*.ts 拼出来的一样）。
    // 只读白名单里的走 run（输出照样打印），别的走 act。WORKBENCH_SIGNING_KEY 设了时照“设置里选的密钥”交给引擎。
    // WORKBENCH_TEST_PROJECT=<项目> WORKBENCH_ACT_SCRIPT=<文件> AIPM_SIGNING_KEY=<密钥> cargo test -- --ignored --nocapture act_script
    #[test]
    #[ignore]
    fn act_script_on_a_project() {
        let project = std::env::var("WORKBENCH_TEST_PROJECT").expect("设置 WORKBENCH_TEST_PROJECT");
        let script = std::env::var("WORKBENCH_ACT_SCRIPT").expect("设置 WORKBENCH_ACT_SCRIPT");
        let dir = check_project(&project).unwrap();
        let stored = std::env::var("WORKBENCH_SIGNING_KEY").ok();
        let cmd = EngineCommand::dev_default().with_signing_key(std::env::var(SIGNING_KEY_ENV).ok().as_deref(), stored.as_deref());
        for line in std::fs::read_to_string(script).unwrap().lines().filter(|l| !l.trim().is_empty() && !l.starts_with('#')) {
            let args: Vec<String> = serde_json::from_str(line).unwrap();
            let started = std::time::Instant::now();
            if check_args(&args).is_ok() {
                match run(&cmd, &dir, &args, TIMEOUT) {
                    Ok(v) => println!("== {args:?} (read, {:.1}s)\n   output {v}", started.elapsed().as_secs_f32()),
                    Err(e) => println!("== {args:?} (read) failed: {} {:?}\n   {}\n   stderr {}", e.kind, e.exit_code, e.message, e.stderr),
                }
                continue;
            }
            match act(&cmd, &dir, &args, write_timeout(&args)) {
                Ok(o) => println!(
                    "== {args:?}\n   exit {} ok {} unpushed {} ({:.1}s)\n   output {}\n   stderr {}",
                    o.exit_code,
                    o.ok,
                    o.unpushed,
                    started.elapsed().as_secs_f32(),
                    o.output,
                    o.stderr
                ),
                Err(e) => println!("== {args:?}\n   refused/failed ({:.1}s): {} {:?}\n   {}\n   stderr {}", started.elapsed().as_secs_f32(), e.kind, e.exit_code, e.message, e.stderr),
            }
        }
    }

    #[test]
    fn tail_keeps_char_boundaries() {
        assert_eq!(tail("  abc  ", 10), "abc");
        let t = tail("错误错误错误", 4);
        assert!(t.starts_with('…'));
    }
}
