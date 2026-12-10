//! 调度器的定时任务（docs/design/03-workbench.md 1.1、第 2 节最后一步、第 7 节“调度器是否在运行”）。
//!
//! 引擎的调度靠定时任务每分钟运行一次 `aipm dispatch`（02-engine.md 第 11 节；锁在 `.aipm/locks/dispatch.lock`，上一次还没跑完时
//! 这一次立即退出）。客户端不常驻，接入项目时由客户端装好这个定时任务，之后查它装没装、启用没有。
//!
//! 现在只做 macOS：一个用户级的 LaunchAgent（`~/Library/LaunchAgents/<label>.plist`），用 `launchctl bootstrap gui/<uid>` 加载。
//! 引擎还没有打包进客户端，定时任务运行启动脚本 `aipm`（SHIM_DIR），脚本运行客户端现在用的同一条引擎命令
//! （`AIPM_WORKBENCH_ENGINE` 或开发时仓库里的引擎），去掉 `AIPM_` 开头的环境变量：调度器不以人的身份做事，拿不到人的签名密钥。
//! 脚本运行引擎之前从钥匙串读 Claude 登录令牌（keychain.rs），所以令牌不用写进 plist。
//!
//! plist 的内容、标签、“装没装、启用没有”的判断都是纯函数，有测试；真正运行 launchctl 的部分很薄，程序的位置可以换（测试用假的）。

use crate::engine::EngineCommand;
use crate::keychain;
use serde::Serialize;
use std::path::{Path, PathBuf};
use std::process::Command;

/// 每分钟一次（设计 1.1：“和健康探测一样”）。
pub const INTERVAL_SECS: u32 = 60;
pub const LABEL_PREFIX: &str = "dev.aipm.workbench.dispatch.";
/// launchd 给的 PATH 只有 /usr/bin:/bin:/usr/sbin:/sbin。git 在里面；Homebrew 的位置加上，Agent 启动命令最好写完整路径
pub const DEFAULT_PATH: &str = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
/// AI 会话在 Bash 里直接运行 `aipm submit` 等命令，hook 也按 PATH 上的 aipm 找引擎（agents.guard_command）。引擎还没打包、
/// 不在 PATH 上时，定时任务的 PATH 里放一个启动脚本 `aipm`，运行和客户端同一条引擎命令（和 scripts/run_drill.py 的做法一样）。
/// 引擎的隔离会放开 hook 用的那个 aipm（isolation.engine_files），所以放在家目录下哪里都行。
pub const SHIM_DIR: &str = "Library/Application Support/AIPM Workbench/bin";

/// 单引号包起来给 sh 用。
fn sh_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}

/// 启动脚本的内容：`名字=值 exec <引擎命令> "$@"`。不带 AIPM_ 开头的环境变量（调度器和会话都拿不到人的签名密钥）。
/// macOS 上运行引擎之前，环境里没有 CLAUDE_CODE_OAUTH_TOKEN 时从钥匙串读 Claude 登录令牌（keychain.rs），读不到就照常运行。
pub fn shim_script(cmd: &EngineCommand) -> String {
    shim_text(cmd, keychain::supported().then_some(keychain::SECURITY))
}

/// security 是钥匙串命令的位置（None：不读钥匙串，别的系统上）。在 AI 会话里（AIPM_ROLE，引擎给每个会话都设）也不读：
/// 会话和它的 hook 也用这个脚本运行引擎，那里要不要有令牌由 aipm.yaml 的 agents.env 决定，脚本不去补。
fn shim_text(cmd: &EngineCommand, security: Option<&str>) -> String {
    let token_step = match security {
        None => String::new(),
        Some(program) => format!(
            concat!(
                "# Claude 登录令牌在钥匙串里（服务 {service}、账号 {account}），不在这个文件里：环境里没有 {env}、又不在 AI 会话里时\n",
                "# 读出来交给引擎；没存、读不了就照常运行。会话拿不拿得到它，由 aipm.yaml 的 agents.env 决定\n",
                "if [ -z \"${{{env}:-}}\" ] && [ -z \"${{AIPM_ROLE:-}}\" ]; then\n",
                "  {env}=$({program} find-generic-password -s {service_q} -a {account_q} -w 2>/dev/null </dev/null) || {env}=\n",
                "  if [ -n \"${env}\" ]; then export {env}; else unset {env}; fi\n",
                "fi\n",
            ),
            env = keychain::TOKEN_ENV,
            service = keychain::SERVICE,
            account = keychain::ACCOUNT,
            program = sh_quote(program),
            service_q = sh_quote(keychain::SERVICE),
            account_q = sh_quote(keychain::ACCOUNT),
        ),
    };
    let cmd = cmd.clone().for_files();
    let mut line = String::new();
    for (k, v) in &cmd.env {
        // 引擎命令里写了 PATH 的：脚本自己所在的目录仍然放在最前面，不然引擎启动的 AI 会话找不到 aipm
        let own = if k == "PATH" { "\"${0%/*}\":" } else { "" };
        line.push_str(&format!("{k}={own}{} ", sh_quote(v)));
    }
    line.push_str("exec ");
    for a in std::iter::once(&cmd.program).chain(cmd.args.iter()) {
        line.push_str(&sh_quote(a));
        line.push(' ');
    }
    format!("#!/bin/sh\n# AIPM 工作台写的：定时任务和 AI 会话用它运行引擎。重新安装定时任务时会重写\n{token_step}{line}\"$@\"\n")
}

pub fn supported() -> bool {
    cfg!(target_os = "macos")
}

fn fnv1a(bytes: &[u8]) -> u64 {
    bytes.iter().fold(0xcbf29ce484222325u64, |h, b| (h ^ u64::from(*b)).wrapping_mul(0x100000001b3))
}

/// 每个项目一个标签：目录名（只留小写字母、数字、连字符）加上完整路径的哈希，同名的两个目录不会撞。
pub fn label(project: &Path) -> String {
    let name = project.file_name().map(|n| n.to_string_lossy().to_lowercase()).unwrap_or_default();
    let mut slug: String = name.chars().map(|c| if c.is_ascii_alphanumeric() { c } else { '-' }).collect();
    slug = slug.split('-').filter(|p| !p.is_empty()).collect::<Vec<_>>().join("-");
    slug.truncate(32);
    let slug = if slug.is_empty() { "project".to_string() } else { slug.trim_end_matches('-').to_string() };
    let h = fnv1a(project.to_string_lossy().as_bytes());
    format!("{LABEL_PREFIX}{slug}-{:08x}", (h >> 32) as u32 ^ h as u32)
}

/// 要装的定时任务：装之前原样给人看。
#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Plan {
    pub label: String,
    pub project: String,
    pub plist_path: String,
    pub log_path: String,
    pub program_arguments: Vec<String>,
    pub env: Vec<(String, String)>,
    pub interval_secs: u32,
    /// 给人看的命令：cd <项目> && <启动脚本> dispatch（启动脚本运行的引擎命令在 shim 里）
    pub command_text: String,
    /// 定时任务读不到项目目录的可能（macOS 的隐私保护），装之前提醒
    pub note: Option<String>,
    pub plist: String,
    /// 放在 PATH 最前面的启动脚本 aipm（见 SHIM_DIR）和它的内容
    pub shim_path: String,
    pub shim: String,
}

fn xml(s: &str) -> String {
    s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;").replace('"', "&quot;").replace('\'', "&apos;")
}

pub fn plan(cmd: &EngineCommand, project: &Path, home: &Path) -> Plan {
    let cmd = cmd.clone().for_files();
    let label = label(project);
    let shim_dir = home.join(SHIM_DIR);
    let mut env = cmd.env.clone();
    match env.iter_mut().find(|(k, _)| k == "PATH") {
        Some((_, v)) => *v = format!("{}:{v}", shim_dir.display()),
        None => env.push(("PATH".into(), format!("{}:{DEFAULT_PATH}", shim_dir.display()))),
    }
    if !env.iter().any(|(k, _)| k == "LANG") {
        env.push(("LANG".into(), "en_US.UTF-8".into()));
    }
    // 经过启动脚本运行引擎：脚本从钥匙串读 Claude 登录令牌，放进引擎进程的环境变量（令牌不能写进 plist）
    let shim_path = shim_dir.join("aipm").to_string_lossy().into_owned();
    let program_arguments = vec![shim_path.clone(), "dispatch".to_string()];
    let plist_path = home.join("Library/LaunchAgents").join(format!("{label}.plist"));
    let log_path = home.join("Library/Logs/AIPM").join(format!("{label}.log"));
    let command_text = format!("cd {} && {} dispatch", sh_quote(&project.to_string_lossy()), sh_quote(&shim_path));
    let mut p = Plan {
        label,
        project: project.to_string_lossy().into_owned(),
        plist_path: plist_path.to_string_lossy().into_owned(),
        log_path: log_path.to_string_lossy().into_owned(),
        program_arguments,
        env,
        interval_secs: INTERVAL_SECS,
        command_text,
        note: privacy_note(project, home),
        plist: String::new(),
        shim_path,
        shim: shim_script(&cmd),
    };
    p.plist = plist(&p);
    p
}

pub fn plist(p: &Plan) -> String {
    let mut out = String::from(concat!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n",
        "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n",
        "<plist version=\"1.0\">\n<dict>\n"
    ));
    let kv = |out: &mut String, k: &str, v: &str| out.push_str(&format!("  <key>{k}</key>\n  <string>{}</string>\n", xml(v)));
    out.push_str("  <!-- AIPM 工作台装的调度器定时任务：每分钟在项目里运行一次 aipm dispatch。在工作台的设置里移除 -->\n");
    kv(&mut out, "Label", &p.label);
    out.push_str("  <key>ProgramArguments</key>\n  <array>\n");
    for a in &p.program_arguments {
        out.push_str(&format!("    <string>{}</string>\n", xml(a)));
    }
    out.push_str("  </array>\n");
    kv(&mut out, "WorkingDirectory", &p.project);
    out.push_str("  <key>EnvironmentVariables</key>\n  <dict>\n");
    for (k, v) in &p.env {
        out.push_str(&format!("    <key>{}</key>\n    <string>{}</string>\n", xml(k), xml(v)));
    }
    out.push_str("  </dict>\n");
    out.push_str(&format!("  <key>StartInterval</key>\n  <integer>{}</integer>\n", p.interval_secs));
    out.push_str("  <key>RunAtLoad</key>\n  <true/>\n");
    kv(&mut out, "StandardOutPath", &p.log_path);
    kv(&mut out, "StandardErrorPath", &p.log_path);
    out.push_str("</dict>\n</plist>\n");
    out
}

/// 项目在“文稿”“桌面”“下载”或 iCloud 云盘里时，macOS 可能不让后台的定时任务读它（日志里是 Operation not permitted）。
pub fn privacy_note(project: &Path, home: &Path) -> Option<String> {
    let guarded = [("Documents", "文稿"), ("Desktop", "桌面"), ("Downloads", "下载"), ("Library/Mobile Documents", "iCloud 云盘")];
    let (_, name) = guarded.iter().find(|(d, _)| project.starts_with(home.join(d)))?;
    Some(format!(
        "项目在“{name}”里：macOS 可能不让后台的定时任务读这个目录（日志里会是 Operation not permitted）。\
         装好后看一眼日志；读不了的话，把项目放到别的目录，或在“系统设置 › 隐私与安全性 › 完全磁盘访问”里允许引擎用的程序。"
    ))
}

// ---------- 装没装、启用没有 ----------

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct Status {
    /// unsupported（这个系统还不支持）、not_installed、installed（装着、加载了、启用着、和现在要装的一样）、
    /// outdated（装着，但和现在的引擎命令不一样）、not_loaded（文件在，没有加载）、disabled（被停用了）
    pub state: &'static str,
    /// 装着而且启用着（第 7 节“调度器是否在运行”的第一个条件）
    pub active: bool,
    pub text: String,
    pub label: String,
    pub plist_path: String,
    pub log_path: String,
    pub interval_secs: u32,
    /// launchd 报的状态（running、not running……）和上一次的退出码
    pub job_state: Option<String>,
    pub last_exit: Option<String>,
    /// 定时任务读不到项目目录的可能（Plan 的 note）：装了却没跑起来时给人看
    pub note: Option<String>,
}

/// `launchctl print-disabled gui/<uid>` 的输出里这个标签是否被停用：`"label" => disabled`（新系统）或 `=> true`（旧系统）。
/// 没有列出来就是没被停用。
pub fn parse_disabled(output: &str, label: &str) -> bool {
    let quoted = format!("\"{label}\"");
    output
        .lines()
        .filter(|l| l.trim_start().starts_with(&quoted))
        .filter_map(|l| l.split("=>").nth(1))
        .any(|v| matches!(v.trim(), "disabled" | "true"))
}

/// `launchctl print gui/<uid>/<label>` 的输出里的 `state = ...` 和 `last exit code = ...`。
pub fn parse_print(output: &str) -> (Option<String>, Option<String>) {
    let field = |name: &str| {
        output.lines().find_map(|l| {
            let (k, v) = l.split_once('=')?;
            (k.trim() == name).then(|| v.trim().to_string())
        })
    };
    (field("state"), field("last exit code"))
}

pub fn decide(plan: &Plan, on_disk: Option<&str>, shim_on_disk: Option<&str>, loaded: bool, disabled: bool, print_output: &str) -> Status {
    let (job_state, last_exit) = if loaded { parse_print(print_output) } else { (None, None) };
    let (state, text) = match on_disk {
        None => ("not_installed", "还没装".to_string()),
        Some(_) if disabled => ("disabled", "装着，但被停用了：AI 不会自己往前走。重新安装会启用它".to_string()),
        Some(_) if !loaded => ("not_loaded", "文件在，但没有加载：AI 不会自己往前走。重新安装一次".to_string()),
        Some(text) if text != plan.plist || shim_on_disk != Some(plan.shim.as_str()) => ("outdated", "装着，但和现在的引擎命令不一样：重新安装一次".to_string()),
        Some(_) => ("installed", format!("已安装，每 {} 秒运行一次", plan.interval_secs).replace("每 60 秒", "每分钟")),
    };
    Status {
        state,
        active: matches!(state, "installed" | "outdated"),
        text,
        label: plan.label.clone(),
        plist_path: plan.plist_path.clone(),
        log_path: plan.log_path.clone(),
        interval_secs: plan.interval_secs,
        job_state,
        last_exit,
        note: plan.note.clone(),
    }
}

pub fn unsupported(plan: &Plan) -> Status {
    Status {
        state: "unsupported",
        active: false,
        text: "这个系统上还不能由工作台安装定时任务（现在只支持 macOS）。先自己用 cron 每分钟在项目里运行一次 aipm dispatch".into(),
        label: plan.label.clone(),
        plist_path: String::new(),
        log_path: String::new(),
        interval_secs: plan.interval_secs,
        job_state: None,
        last_exit: None,
        note: None,
    }
}

/// 写启动脚本（先写临时文件再改名），可执行。
pub fn write_shim(plan: &Plan) -> Result<(), String> {
    write_executable(Path::new(&plan.shim_path), &plan.shim)
}

/// 写一个客户端自己的可执行脚本（启动脚本 aipm、claude 的启动脚本）：先写临时文件再改名，权限 755。
pub fn write_executable(path: &Path, content: &str) -> Result<(), String> {
    use std::os::unix::fs::PermissionsExt;
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("建不了目录 {}：{e}", dir.display()))?;
    }
    let tmp = path.with_extension("tmp");
    std::fs::write(&tmp, content).map_err(|e| format!("写不了 {}：{e}", tmp.display()))?;
    std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o755)).map_err(|e| format!("改不了 {} 的权限：{e}", tmp.display()))?;
    std::fs::rename(&tmp, path).map_err(|e| format!("写不了 {}：{e}", path.display()))
}

/// 启动脚本所在的目录（家目录下的 SHIM_DIR）。
pub fn shim_dir(home: &Path) -> PathBuf {
    home.join(SHIM_DIR)
}

/// 客户端自己启动会开 AI 会话的引擎命令（讨论）之前：启动脚本 aipm 没有、或者和现在的引擎命令不一样时写好它，
/// 返回它所在的目录（放在引擎进程 PATH 的最前面，engine::EngineCommand::with_path_first）。和装定时任务时写的是同一个文件。
pub fn ensure_shim(cmd: &EngineCommand, home: &Path) -> Result<PathBuf, String> {
    let dir = shim_dir(home);
    let path = dir.join("aipm");
    let want = shim_script(cmd);
    if std::fs::read_to_string(&path).ok().as_deref() != Some(want.as_str()) {
        write_executable(&path, &want)?;
    }
    Ok(dir)
}

// ---------- 运行 launchctl ----------

pub struct Launchctl {
    pub program: PathBuf,
    pub uid: u32,
}

impl Launchctl {
    pub fn system() -> Result<Self, String> {
        let out = Command::new("/usr/bin/id").arg("-u").output().map_err(|e| format!("查不到当前用户：{e}"))?;
        let uid = String::from_utf8_lossy(&out.stdout).trim().parse().map_err(|_| "查不到当前用户的编号".to_string())?;
        Ok(Launchctl { program: "/bin/launchctl".into(), uid })
    }

    fn domain(&self) -> String {
        format!("gui/{}", self.uid)
    }

    fn target(&self, label: &str) -> String {
        format!("gui/{}/{label}", self.uid)
    }

    fn run(&self, args: &[String]) -> Result<(i32, String, String), String> {
        let out = Command::new(&self.program).args(args).output().map_err(|e| format!("运行 launchctl 失败：{e}"))?;
        Ok((
            out.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&out.stdout).into_owned(),
            String::from_utf8_lossy(&out.stderr).into_owned(),
        ))
    }

    /// 装：写 plist（先写临时文件再改名），卸掉旧的那一次加载，启用，加载。
    pub fn install_steps(&self, plan: &Plan) -> Vec<Vec<String>> {
        vec![
            vec!["bootout".into(), self.target(&plan.label)],
            vec!["enable".into(), self.target(&plan.label)],
            vec!["bootstrap".into(), self.domain(), plan.plist_path.clone()],
        ]
    }

    pub fn query(&self, plan: &Plan) -> Result<Status, String> {
        let on_disk = std::fs::read_to_string(&plan.plist_path).ok();
        let shim = std::fs::read_to_string(&plan.shim_path).ok();
        let (code, print, _) = self.run(&["print".into(), self.target(&plan.label)])?;
        let (_, disabled, _) = self.run(&["print-disabled".into(), self.domain()])?;
        Ok(decide(plan, on_disk.as_deref(), shim.as_deref(), code == 0, parse_disabled(&disabled, &plan.label), &print))
    }

    pub fn install(&self, plan: &Plan) -> Result<Status, String> {
        let plist = Path::new(&plan.plist_path);
        let log = Path::new(&plan.log_path);
        for dir in [plist.parent(), log.parent()].into_iter().flatten() {
            std::fs::create_dir_all(dir).map_err(|e| format!("建不了目录 {}：{e}", dir.display()))?;
        }
        write_shim(plan)?;
        let tmp = plist.with_extension("plist.tmp");
        std::fs::write(&tmp, &plan.plist).map_err(|e| format!("写不了 {}：{e}", tmp.display()))?;
        std::fs::rename(&tmp, plist).map_err(|e| format!("写不了 {}：{e}", plist.display()))?;
        for (i, step) in self.install_steps(plan).iter().enumerate() {
            let (code, out, err) = self.run(step)?;
            // 第一步卸掉旧的：本来没加载时 launchctl 报错，不算失败
            if code != 0 && i > 0 {
                return Err(format!("launchctl {} 失败（退出码 {code}）：{}", step.join(" "), format!("{err}{out}").trim()));
            }
        }
        self.query(plan)
    }

    /// 移除：卸掉加载（启动脚本留着：别的项目的定时任务也用它）、删掉 plist。日志留着（人可能还要看）。
    pub fn remove(&self, plan: &Plan) -> Result<Status, String> {
        let _ = self.run(&["bootout".into(), self.target(&plan.label)])?;
        match std::fs::remove_file(&plan.plist_path) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(format!("删不了 {}：{e}", plan.plist_path)),
        }
        self.query(plan)
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    fn engine() -> EngineCommand {
        EngineCommand::parse("PYTHONPATH=/r/src AIPM_SIGNING_KEY=/k/me /r/.venv/bin/python -m aipm", "env").unwrap()
    }

    #[test]
    fn labels_are_stable_and_distinct() {
        let a = label(Path::new("/Users/me/code/Shop Admin"));
        assert_eq!(a, label(Path::new("/Users/me/code/Shop Admin")));
        assert!(a.starts_with("dev.aipm.workbench.dispatch.shop-admin-"), "{a}");
        assert_eq!(a.len(), LABEL_PREFIX.len() + "shop-admin-".len() + 8);
        assert_ne!(a, label(Path::new("/Users/me/other/Shop Admin")));
        assert!(label(Path::new("/Users/me/商城")).starts_with("dev.aipm.workbench.dispatch.project-"));
        assert!(label(Path::new("/")).starts_with(LABEL_PREFIX));
        assert!(a.chars().all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-'));
    }

    #[test]
    fn plist_runs_dispatch_in_the_project_every_minute_without_the_signing_key() {
        let p = plan(&engine(), Path::new("/Users/me/code/a&b"), Path::new("/Users/me"));
        let shim = "/Users/me/Library/Application Support/AIPM Workbench/bin/aipm";
        assert_eq!(p.program_arguments, [shim, "dispatch"]);
        assert_eq!(p.plist_path, format!("/Users/me/Library/LaunchAgents/{}.plist", p.label));
        assert_eq!(p.log_path, format!("/Users/me/Library/Logs/AIPM/{}.log", p.label));
        assert!(p.env.contains(&("PYTHONPATH".into(), "/r/src".into())));
        let shim_dir = "/Users/me/Library/Application Support/AIPM Workbench/bin";
        assert!(p.env.iter().any(|(k, v)| k == "PATH" && *v == format!("{shim_dir}:{DEFAULT_PATH}")));
        assert_eq!(p.shim_path, format!("{shim_dir}/aipm"));
        assert!(p.shim.starts_with("#!/bin/sh\n") && p.shim.ends_with("\nPYTHONPATH='/r/src' exec '/r/.venv/bin/python' '-m' 'aipm' \"$@\"\n"), "{}", p.shim);
        assert!(!p.shim.contains("/k/me") && !p.shim.contains("AIPM_SIGNING_KEY"));
        assert!(!p.env.iter().any(|(k, _)| k.starts_with("AIPM_")));
        assert!(!p.plist.contains("AIPM_SIGNING_KEY") && !p.plist.contains("/k/me"));
        assert!(!p.command_text.contains("/k/me"));
        assert_eq!(p.command_text, format!("cd '/Users/me/code/a&b' && '{shim}' dispatch"));
        let x = &p.plist;
        assert!(x.starts_with("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<!DOCTYPE plist"));
        assert!(x.contains(&format!("<key>Label</key>\n  <string>{}</string>", p.label)));
        assert!(x.contains(&format!("<array>\n    <string>{shim}</string>\n    <string>dispatch</string>\n  </array>")));
        assert!(x.contains("<key>WorkingDirectory</key>\n  <string>/Users/me/code/a&amp;b</string>"));
        assert!(x.contains("<key>StartInterval</key>\n  <integer>60</integer>"));
        assert!(x.contains("<key>RunAtLoad</key>\n  <true/>"));
        assert_eq!(x.matches(&format!("<string>{}</string>", p.log_path)).count(), 2);
        assert!(x.ends_with("</dict>\n</plist>\n"));
        // 引擎命令里写了 PATH 的就用它的
        let mine = EngineCommand::parse("PATH=/x/bin aipm", "env").unwrap();
        let q = plan(&mine, Path::new("/p"), Path::new("/h"));
        assert_eq!(q.env.iter().filter(|(k, _)| k == "PATH").count(), 1);
        assert!(q.env.contains(&("PATH".into(), "/h/Library/Application Support/AIPM Workbench/bin:/x/bin".into())));
        assert_eq!(q.program_arguments, ["/h/Library/Application Support/AIPM Workbench/bin/aipm", "dispatch"]);
    }

    #[test]
    fn shim_runs_the_engine_command_without_the_signing_key() {
        let home = std::env::temp_dir().join(format!("aipm-shim-{}", std::process::id()));
        let cmd = EngineCommand::parse("GREETING=hi AIPM_SIGNING_KEY=/k/me /usr/bin/env", "env").unwrap();
        let p = plan(&cmd, Path::new("/p"), &home);
        // 运行的是不读钥匙串的那一份（测试不碰真的钥匙串；读钥匙串的一步见下一条测试）
        let script = home.join("aipm-plain");
        write_executable(&script, &shim_text(&cmd, None)).unwrap();
        let out = Command::new(&script).env_remove("AIPM_SIGNING_KEY").output().unwrap();
        let text = String::from_utf8_lossy(&out.stdout).to_string();
        assert!(out.status.success(), "{text}");
        // 引擎命令里的环境变量带上了，人的签名密钥没有
        assert!(text.lines().any(|l| l == "GREETING=hi"), "{text}");
        assert!(!text.contains("/k/me"), "{text}");
        // 装着而 shim 不一样（或者没有）：要重新安装
        assert_eq!(decide(&p, Some(&p.plist), None, true, false, "").state, "outdated");
        assert_eq!(decide(&p, Some(&p.plist), Some("#!/bin/sh\nold\n"), true, false, "").state, "outdated");
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn shim_reads_the_claude_token_from_the_keychain_only_when_it_is_missing() {
        let dir = crate::testdir::TempDir::new();
        // 假的 security（位置里有空格）：记下参数；item 在时打印它，不在时像真的一样退出 44
        let sec_dir = dir.path().join("with space");
        std::fs::create_dir_all(&sec_dir).unwrap();
        let security = crate::keychain::tests::fake_security(&sec_dir);
        let calls = || std::fs::read_to_string(sec_dir.join("calls")).unwrap_or_default();
        // 引擎由 env 扮演：打印自己的环境变量
        let cmd = EngineCommand::parse("X=1 /usr/bin/env", "env").unwrap();
        let script = dir.path().join("aipm");
        let text = shim_text(&cmd, Some(&security.to_string_lossy()));
        write_executable(&script, &text).unwrap();
        let run = |env: &[(&str, &str)]| {
            let mut c = Command::new(&script);
            c.env_remove(keychain::TOKEN_ENV).env_remove("AIPM_ROLE").envs(env.iter().copied());
            let out = c.output().unwrap();
            assert!(out.status.success());
            assert!(out.stderr.is_empty(), "{}", String::from_utf8_lossy(&out.stderr));
            let text = String::from_utf8_lossy(&out.stdout).into_owned();
            assert!(text.lines().any(|l| l == "X=1"), "{text}");
            text.lines().find_map(|l| l.strip_prefix("CLAUDE_CODE_OAUTH_TOKEN=").map(String::from))
        };
        // 没存（security 失败）：照常运行，环境里没有这个变量；设成空的也一样
        assert_eq!(run(&[]), None);
        assert_eq!(run(&[("CLAUDE_CODE_OAUTH_TOKEN", "")]), None);
        assert_eq!(calls(), "find-generic-password -s AIPM Workbench -a claude-oauth-token -w\n".repeat(2));
        // 存了：读出来交给引擎
        std::fs::write(sec_dir.join("item"), "sk-ant-oat01-from-keychain").unwrap();
        assert_eq!(run(&[]).as_deref(), Some("sk-ant-oat01-from-keychain"));
        // 环境里已经有的、在 AI 会话里（hook 也用这个脚本）的：不碰钥匙串
        let before = calls();
        assert_eq!(run(&[("CLAUDE_CODE_OAUTH_TOKEN", "from-env")]).as_deref(), Some("from-env"));
        assert_eq!(run(&[("AIPM_ROLE", "dev")]), None);
        assert_eq!(calls(), before);
        // 脚本里没有令牌；别的系统上没有这一步
        assert!(!text.contains("sk-ant"));
        assert!(!shim_text(&cmd, None).contains("find-generic-password"));
        assert_eq!(shim_script(&cmd).contains("/usr/bin/security"), cfg!(target_os = "macos"));
    }

    /// 引擎命令里写了 PATH：脚本所在的目录仍然在最前面，引擎启动的 AI 会话找得到 aipm（端到端检查里碰到的）。
    #[test]
    fn the_shim_stays_first_on_a_path_given_with_the_engine_command() {
        let dir = std::env::temp_dir().join(format!("aipm shim path-{}", std::process::id()));
        let cmd = EngineCommand { program: "/bin/sh".into(), args: vec!["-c".into(), "printf %s \"$PATH\"".into()], env: vec![("PATH".into(), "/x y:/usr/bin:/bin".into())], source: "test" };
        let path = dir.join("aipm");
        write_executable(&path, &shim_text(&cmd, None)).unwrap();
        let out = std::process::Command::new(&path).output().unwrap();
        assert_eq!(String::from_utf8_lossy(&out.stdout), format!("{}:/x y:/usr/bin:/bin", dir.display()));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// hook 经过启动脚本运行引擎（agents.guard_command）：钥匙串读不了时，标准输入里的 JSON、参数和退出码照样原样传到。
    #[test]
    fn hooks_still_work_through_the_shim_when_the_keychain_fails() {
        use std::io::Write;
        let dir = crate::testdir::TempDir::new();
        let security = dir.path().join("security");
        // 失败之前把标准输入读完：脚本不把 hook 的输入交给它
        write_executable(&security, "#!/bin/sh\ncat\necho denied >&2\nexit 1\n").unwrap();
        let engine = dir.path().join("engine");
        write_executable(&engine, "#!/bin/sh\necho \"$*|$(cat)\"\nexit 2\n").unwrap();
        let cmd = EngineCommand::parse(&engine.to_string_lossy(), "env").unwrap();
        let script = dir.path().join("aipm");
        write_executable(&script, &shim_text(&cmd, Some(&security.to_string_lossy()))).unwrap();
        for role in [None, Some("dev")] {
            let mut c = Command::new(&script);
            c.args(["guard", "bash"]).env_remove(keychain::TOKEN_ENV).env_remove("AIPM_ROLE");
            if let Some(r) = role {
                c.env("AIPM_ROLE", r);
            }
            let piped = std::process::Stdio::piped;
            let mut child = c.stdin(piped()).stdout(piped()).stderr(piped()).spawn().unwrap();
            child.stdin.take().unwrap().write_all(b"{\"tool\":1}").unwrap();
            let out = child.wait_with_output().unwrap();
            assert_eq!((out.status.code(), String::from_utf8_lossy(&out.stdout).as_ref()), (Some(2), "guard bash|{\"tool\":1}\n"));
            assert!(out.stderr.is_empty());
        }
    }

    #[test]
    fn a_shim_from_before_the_keychain_step_needs_a_reinstall() {
        let p = plan(&engine(), Path::new("/p"), Path::new("/h"));
        let old_shim = shim_text(&engine(), None);
        assert_eq!(decide(&p, Some(&p.plist), Some(&p.shim), true, false, "").state, "installed");
        if cfg!(target_os = "macos") {
            assert_eq!(decide(&p, Some(&p.plist), Some(&old_shim), true, false, "").state, "outdated");
        }
        // 旧的 plist 直接运行引擎，不经过脚本：也要重新安装
        let old_plist = p.plist.replace(&p.program_arguments[0], "/r/.venv/bin/python");
        assert_eq!(decide(&p, Some(&old_plist), Some(&p.shim), true, false, "").state, "outdated");
    }

    #[test]
    fn shim_quotes_values() {
        let cmd = EngineCommand::parse("A=x'y /bin/echo", "env").unwrap();
        let home = std::env::temp_dir().join(format!("aipm-shim-q-{}", std::process::id()));
        let p = plan(&cmd, Path::new("/p"), &home);
        let script = home.join("a b/aipm");
        write_executable(&script, &shim_text(&cmd, None)).unwrap();
        let out = Command::new("/bin/sh").arg("-c").arg(format!("{} 'one two' three", sh_quote(&script.to_string_lossy()))).output().unwrap();
        assert_eq!(String::from_utf8_lossy(&out.stdout), "one two three\n");
        assert!(p.shim.contains("A='x'\\''y' exec '/bin/echo' \"$@\""), "{}", p.shim);
        let _ = std::fs::remove_dir_all(&home);
    }

    #[test]
    fn plist_is_well_formed() {
        // 用系统自带的 plutil 核对（只在 macOS 上有）
        let p = plan(&engine(), Path::new("/Users/me/code/<x> \"q\" 'y'"), Path::new("/Users/me"));
        let dir = crate::testdir::TempDir::new();
        let f = dir.path().join("t.plist");
        std::fs::write(&f, &p.plist).unwrap();
        if let Ok(out) = Command::new("/usr/bin/plutil").arg("-lint").arg(&f).output() {
            assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stdout));
            let json = Command::new("/usr/bin/plutil").args(["-convert", "json", "-o", "-"]).arg(&f).output().unwrap();
            let v: serde_json::Value = serde_json::from_slice(&json.stdout).unwrap();
            assert_eq!(v["WorkingDirectory"], "/Users/me/code/<x> \"q\" 'y'");
            assert_eq!(v["StartInterval"], 60);
            assert_eq!(v["ProgramArguments"][1], "dispatch");
            assert_eq!(v["EnvironmentVariables"]["PYTHONPATH"], "/r/src");
        }
    }

    #[test]
    fn warns_about_protected_folders() {
        let home = Path::new("/Users/me");
        assert!(privacy_note(Path::new("/Users/me/Documents/shop"), home).unwrap().contains("文稿"));
        assert!(privacy_note(Path::new("/Users/me/Desktop/x"), home).unwrap().contains("桌面"));
        assert!(privacy_note(Path::new("/Users/me/code/shop"), home).is_none());
        assert!(privacy_note(Path::new("/Users/me/DocumentsX/shop"), home).is_none());
    }

    #[test]
    fn reads_launchctl_output() {
        let out = "disabled services = {\n\t\"com.apple.x\" => enabled\n\t\"dev.aipm.workbench.dispatch.a-1\" => disabled\n}\n";
        assert!(parse_disabled(out, "dev.aipm.workbench.dispatch.a-1"));
        assert!(!parse_disabled(out, "com.apple.x"));
        assert!(!parse_disabled(out, "dev.aipm.workbench.dispatch.a"));
        assert!(parse_disabled("\t\"old\" => true\n", "old"));
        assert!(!parse_disabled("\t\"old\" => false\n", "old"));
        let print = "gui/501/x = {\n\tactive count = 0\n\tstate = not running\n\truns = 3\n\tlast exit code = 0\n}\n";
        assert_eq!(parse_print(print), (Some("not running".into()), Some("0".into())));
        assert_eq!(parse_print("\tlast exit code = (never exited)\n").1.as_deref(), Some("(never exited)"));
        assert_eq!(parse_print(""), (None, None));
    }

    #[test]
    fn decides_installed_and_enabled() {
        let p = plan(&engine(), Path::new("/p"), Path::new("/h"));
        let s = decide(&p, None, None, false, false, "");
        assert_eq!((s.state, s.active, s.text.as_str()), ("not_installed", false, "还没装"));
        let s = decide(&p, Some(&p.plist), Some(&p.shim), true, false, "\tstate = running\n");
        assert_eq!((s.state, s.active), ("installed", true));
        assert_eq!(s.text, "已安装，每分钟运行一次");
        assert_eq!(s.job_state.as_deref(), Some("running"));
        assert_eq!(decide(&p, Some(&p.plist), Some(&p.shim), true, true, "").state, "disabled");
        assert!(!decide(&p, Some(&p.plist), Some(&p.shim), true, true, "").active);
        assert_eq!(decide(&p, Some(&p.plist), Some(&p.shim), false, false, "").state, "not_loaded");
        let s = decide(&p, Some("<old/>"), Some(&p.shim), true, false, "");
        assert_eq!((s.state, s.active), ("outdated", true));
        assert_eq!(unsupported(&p).state, "unsupported");
    }

    /// 假的 launchctl：把参数记下来；bootstrap 之后 print 成功（有 fail 文件时 bootstrap 失败），bootout 之后失败；print-disabled 读一个文件。
    pub(crate) fn fake_launchctl(dir: &Path) -> Launchctl {
        let script = dir.join("launchctl");
        let body = format!(
            "#!/bin/sh\nD='{d}'\necho \"$*\" >> \"$D/calls\"\ncase \"$1\" in\n  bootstrap) [ -f \"$D/fail\" ] && {{ echo 'Bootstrap failed: 5: Input/output error' >&2; exit 5; }}; touch \"$D/loaded\" ;;\n  bootout) [ -f \"$D/loaded\" ] || {{ echo 'Boot-out failed: 3: No such process' >&2; exit 3; }}; rm -f \"$D/loaded\" ;;\n  print) [ -f \"$D/loaded\" ] || exit 113; printf '\\tstate = not running\\n\\tlast exit code = 0\\n' ;;\n  print-disabled) cat \"$D/disabled\" 2>/dev/null ;;\nesac\nexit 0\n",
            d = dir.display()
        );
        std::fs::write(&script, body).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
        Launchctl { program: script, uid: 501 }
    }

    #[test]
    fn installs_checks_and_removes_with_a_fake_launchctl() {
        let dir = crate::testdir::TempDir::new();
        let home = dir.path().join("home");
        let lc = fake_launchctl(dir.path());
        let p = plan(&engine(), Path::new("/Users/me/code/shop"), &home);
        assert_eq!(lc.query(&p).unwrap().state, "not_installed");
        let s = lc.install(&p).unwrap();
        assert_eq!((s.state, s.active), ("installed", true), "{s:?}");
        assert_eq!(std::fs::read_to_string(&p.plist_path).unwrap(), p.plist);
        assert!(Path::new(&p.log_path).parent().unwrap().is_dir());
        let calls = std::fs::read_to_string(dir.path().join("calls")).unwrap();
        let target = format!("gui/501/{}", p.label);
        assert!(calls.starts_with(&format!("print {target}\nprint-disabled gui/501\nbootout {target}\nenable {target}\nbootstrap gui/501 {}\n", p.plist_path)), "{calls}");
        // 被停用了
        std::fs::write(dir.path().join("disabled"), format!("\t\"{}\" => disabled\n", p.label)).unwrap();
        assert_eq!(lc.query(&p).unwrap().state, "disabled");
        std::fs::remove_file(dir.path().join("disabled")).unwrap();
        // 再装一次（重新安装）：旧的先卸掉
        assert_eq!(lc.install(&p).unwrap().state, "installed");
        let s = lc.remove(&p).unwrap();
        assert_eq!(s.state, "not_installed");
        assert!(!Path::new(&p.plist_path).exists());
        // 没装的时候移除也不出错
        assert_eq!(lc.remove(&p).unwrap().state, "not_installed");
    }

    #[test]
    fn install_reports_launchctl_errors() {
        let dir = crate::testdir::TempDir::new();
        let script = dir.path().join("launchctl");
        std::fs::write(&script, "#!/bin/sh\n[ \"$1\" = bootstrap ] && { echo 'Bootstrap failed: 5: Input/output error' >&2; exit 5; }\nexit 0\n").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
        let lc = Launchctl { program: script, uid: 501 };
        let p = plan(&engine(), Path::new("/p"), &dir.path().join("home"));
        let e = lc.install(&p).unwrap_err();
        assert!(e.contains("bootstrap") && e.contains("Input/output error"), "{e}");
    }

    #[test]
    fn ensure_shim_writes_the_launcher_once_and_rewrites_it_when_the_engine_changes() {
        let home = crate::testdir::TempDir::new();
        let cmd = EngineCommand::parse("PYTHONPATH=/repo/src AIPM_SIGNING_KEY=/k /repo/.venv/bin/python -m aipm", "env").unwrap();
        let dir = ensure_shim(&cmd, home.path()).unwrap();
        assert_eq!(dir, home.path().join(SHIM_DIR));
        let text = std::fs::read_to_string(dir.join("aipm")).unwrap();
        assert_eq!(text, shim_script(&cmd));
        assert!(!text.contains("AIPM_SIGNING_KEY"), "会话拿不到人的签名密钥");
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(std::fs::metadata(dir.join("aipm")).unwrap().permissions().mode() & 0o777, 0o755);
        let other = EngineCommand::parse("/other/python -m aipm", "env").unwrap();
        ensure_shim(&other, home.path()).unwrap();
        assert!(std::fs::read_to_string(dir.join("aipm")).unwrap().contains("/other/python"));
    }
}
