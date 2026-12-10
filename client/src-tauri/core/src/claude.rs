//! 启动 AI 会话的命令（aipm.yaml 的 agents.command）：接入项目和设置页给出一条现成的 Claude Code 命令，人不用自己拼。
//!
//! 先找 claude 在哪里：
//! 1. PATH 上的 `claude`，和几个常见的安装位置（`~/.local/bin`、`~/.claude/local`、Homebrew）。从 Finder 打开的应用 PATH 很短，
//!    所以那几个位置单独看。找到了就在命令里写它的完整路径（这些位置是安装器维护的固定路径，升级时不变）。
//! 2. 都没有时用 Claude 桌面应用自带的那一份：
//!    `~/Library/Application Support/Claude/claude-code/<版本>/<哈希>/claude.app/Contents/MacOS/claude`。
//!    这个路径带版本号，应用一更新旧目录就可能没了，写进 aipm.yaml 会失效。所以客户端写一个自己的启动脚本
//!    `~/Library/Application Support/AIPM Workbench/bin/aipm-claude`（和定时任务用的启动脚本 aipm 放在一起），
//!    每次运行时现找版本号最大、可执行的那一份，命令里写这个脚本的路径。脚本不叫 `claude`：它所在的目录在引擎进程 PATH 的最前面，
//!    叫 claude 会把人自己装的 claude 挡住。
//!
//! 命令照 templates/config/aipm.yaml 的 agents.command 那段注释的写法，和 scripts/run_real_change.py 的 agent_command 一样
//! （那是在真实会话里跑通过的），写成一行。找 claude、脚本的内容、命令都是纯函数，有测试。

use crate::schedule::SHIM_DIR;
use serde::Serialize;
use std::path::{Path, PathBuf};

/// 客户端写的 claude 启动脚本的名字（在 SHIM_DIR 里）。
pub const LAUNCHER: &str = "aipm-claude";
/// Claude 桌面应用自带的 Claude Code 在家目录下的位置。
pub const BUNDLED_DIR: &str = "Library/Application Support/Claude/claude-code";
/// 会话能用的工具（模板里的 --tools、--allowedTools）。
pub const TOOLS: [&str; 6] = ["Bash", "Read", "Edit", "Write", "Glob", "Grep"];
/// 单次会话的花费上限（美元），和模板里的例子一样。
pub const BUDGET_USD: &str = "2";

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct ClaudeInfo {
    /// path（PATH 上或常见的安装位置）、bundled（Claude 桌面应用自带的）、none（没找到）
    pub found: &'static str,
    /// 找到的那个可执行文件
    pub executable: Option<String>,
    /// 桌面应用自带的那一份的版本（目录名）
    pub version: Option<String>,
    /// 命令里写的程序：PATH 上找到的就是它；桌面应用自带的写启动脚本的路径
    pub program: Option<String>,
    /// 启动脚本的位置和内容（只有 bundled 时用得上）
    pub launcher_path: String,
    pub launcher: String,
    /// 启动脚本已经写好，内容和现在要写的一样
    pub launcher_ready: bool,
    /// 推荐的 agents.command；没找到 claude 时 null
    pub command: Option<String>,
    /// 得到登录令牌的命令，粘贴到终端里就能运行：写完整路径（claude 常常不在 PATH 上）。没找到时写 claude（人自己装在别处、配了命令的）
    pub setup_token: String,
    /// 给人看的说明
    pub note: String,
}

fn is_executable(p: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(p).map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0).unwrap_or(false)
}

/// PATH 上的 claude，再看几个常见的安装位置。
pub fn find_installed(path_env: Option<&str>, home: &Path) -> Option<PathBuf> {
    let from_path = path_env.unwrap_or("").split(':').filter(|d| !d.is_empty()).map(|d| Path::new(d).join("claude"));
    let usual = [
        home.join(".local/bin/claude"),
        home.join(".claude/local/claude"),
        PathBuf::from("/opt/homebrew/bin/claude"),
        PathBuf::from("/usr/local/bin/claude"),
    ];
    // 客户端自己的目录（启动脚本在那里）不算：那里没有 claude，有也是别人放的
    let ours = home.join(SHIM_DIR);
    from_path.chain(usual).find(|p| !p.starts_with(&ours) && is_executable(p))
}

/// 版本号按数字比较（2.1.337 > 2.1.99）；不是数字的段排在后面。
fn version_key(v: &str) -> Vec<u64> {
    v.split('.').map(|p| p.parse().unwrap_or(0)).collect()
}

/// 桌面应用自带的各个版本，新的在前：（版本，可执行文件）。
pub fn bundled(base: &Path) -> Vec<(String, PathBuf)> {
    let Ok(entries) = std::fs::read_dir(base) else { return vec![] };
    let mut out: Vec<(String, PathBuf)> = Vec::new();
    for e in entries.flatten() {
        let version = e.file_name().to_string_lossy().into_owned();
        if !version.chars().next().is_some_and(|c| c.is_ascii_digit()) || !version.chars().all(|c| c.is_ascii_digit() || c == '.') {
            continue;
        }
        let Ok(hashes) = std::fs::read_dir(e.path()) else { continue };
        let mut found: Vec<PathBuf> = hashes
            .flatten()
            .map(|h| h.path().join("claude.app/Contents/MacOS/claude"))
            .filter(|p| is_executable(p))
            .collect();
        found.sort();
        if let Some(exe) = found.into_iter().next() {
            out.push((version, exe));
        }
    }
    out.sort_by(|a, b| version_key(&b.0).cmp(&version_key(&a.0)));
    out
}

/// 单引号包起来给 sh 用。
fn sh_quote(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}

/// 命令里的一个词：有特殊字符才加引号。
fn sh_word(s: &str) -> String {
    let plain = s.chars().all(|c| c.is_ascii_alphanumeric() || "/._-+".contains(c));
    if plain { s.to_string() } else { sh_quote(s) }
}

fn setup_token(executable: &str) -> String {
    format!("{} setup-token", sh_word(executable))
}

/// “在终端里运行”打开的脚本（在 SHIM_DIR 里）：内容固定，只有 claude 的位置是找到的。写好，返回它的位置。
pub fn write_terminal_script(info: &ClaudeInfo, home: &Path) -> Result<PathBuf, String> {
    let path = home.join(SHIM_DIR).join("claude-setup-token.command");
    let text = format!("#!/bin/sh\n# AIPM 工作台写的：得到 Claude 登录令牌\n{}\necho\necho '把上面给出的令牌复制下来，粘贴回 AIPM 工作台。'\n", info.setup_token);
    crate::schedule::write_executable(&path, &text)?;
    Ok(path)
}

/// 启动脚本：每次运行时在 base 下找版本号最大、可执行的那一份 claude，把参数原样交给它。
pub fn launcher_script(base: &Path) -> String {
    format!(
        r#"#!/bin/sh
# AIPM 工作台写的：运行 Claude 桌面应用自带的 Claude Code（版本号最大的那一份）。
# 桌面应用更新后版本目录会变，所以 aipm.yaml 的 agents.command 写这个脚本，不写带版本号的路径。在工作台的设置里可以重写它
base={base}
for v in $(ls -1 "$base" 2>/dev/null | grep -E '^[0-9]+(\.[0-9]+)*$' | sort -t. -k1,1nr -k2,2nr -k3,3nr -k4,4nr); do
  for exe in "$base/$v"/*/claude.app/Contents/MacOS/claude; do
    if [ -x "$exe" ]; then exec "$exe" "$@"; fi
  done
done
echo "aipm-claude：在 $base 下找不到 Claude 桌面应用自带的 claude。装上 Claude 桌面应用，或者在 aipm.yaml 的 agents.command 里写 claude 的完整路径" >&2
exit 127
"#,
        base = sh_quote(&base.to_string_lossy())
    )
}

/// 推荐的 agents.command（一行）。和模板里的注释、scripts/run_real_change.py 的 agent_command 一样：
/// hook 由引擎用 --settings 指定，--setting-sources user 不加载工作区里的设置，只有六个工具，Bash 每一条都由 hook 判定，
/// stream-json 让引擎记下费用和缓存，后台会话的缓存保留 5 分钟（讨论由引擎换成 1 小时），每次会话最多花 2 美元。
pub fn agent_command(program: &str) -> String {
    let quoted = sh_word(program);
    [
        "CLAUDE_CODE_PROMPT_CACHE_TTL=5m",
        &quoted,
        "-p",
        "\"$(cat \"$AIPM_PROMPT_FILE\")\"",
        "--model",
        "\"$AIPM_MODEL\"",
        "--effort",
        "\"$AIPM_EFFORT\"",
        "--settings",
        "\"$AIPM_CLAUDE_SETTINGS\"",
        "--setting-sources",
        "user",
        "--tools",
        &TOOLS.join(","),
        "--permission-mode",
        "acceptEdits",
        "--allowedTools",
        &TOOLS.join(" "),
        "--output-format",
        "stream-json",
        "--verbose",
        "--exclude-dynamic-system-prompt-sections",
        "--disable-slash-commands",
        "--strict-mcp-config",
        "--max-budget-usd",
        BUDGET_USD,
        "$AIPM_SESSION_ARGS",
    ]
    .join(" ")
}

/// 找 claude、给出推荐的命令。path_env 是客户端自己的 PATH。
pub fn info(path_env: Option<&str>, home: &Path) -> ClaudeInfo {
    let launcher_path = home.join(SHIM_DIR).join(LAUNCHER);
    let base = home.join(BUNDLED_DIR);
    let launcher = launcher_script(&base);
    let launcher_ready = std::fs::read_to_string(&launcher_path).ok().as_deref() == Some(launcher.as_str()) && is_executable(&launcher_path);
    let lp = launcher_path.to_string_lossy().into_owned();
    if let Some(exe) = find_installed(path_env, home) {
        let e = exe.to_string_lossy().into_owned();
        return ClaudeInfo {
            found: "path",
            executable: Some(e.clone()),
            version: None,
            program: Some(e.clone()),
            launcher_path: lp,
            launcher,
            launcher_ready,
            command: Some(agent_command(&e)),
            setup_token: setup_token(&e),
            note: format!("用装在 {e} 的 claude。"),
        };
    }
    if let Some((version, exe)) = bundled(&base).into_iter().next() {
        return ClaudeInfo {
            found: "bundled",
            setup_token: setup_token(&exe.to_string_lossy()),
            executable: Some(exe.to_string_lossy().into_owned()),
            version: Some(version.clone()),
            program: Some(lp.clone()),
            launcher_path: lp.clone(),
            launcher,
            launcher_ready,
            command: Some(agent_command(&lp)),
            note: format!(
                "PATH 上没有 claude，用 Claude 桌面应用自带的（现在是 {version}）。它的路径带版本号、应用更新后会变，\
                 所以命令里写工作台的启动脚本 {lp}：每次运行时现找版本号最大的那一份。"
            ),
        };
    }
    ClaudeInfo {
        found: "none",
        executable: None,
        version: None,
        program: None,
        launcher_path: lp,
        launcher,
        launcher_ready,
        command: None,
        setup_token: setup_token("claude"),
        note: "没有找到 claude：PATH 上、~/.local/bin、Homebrew 和 Claude 桌面应用里都没有。装好 Claude Code 后再来，或者自己写命令。".into(),
    }
}

/// 用推荐的命令之前：桌面应用自带的那种要先写好启动脚本。
pub fn prepare(info: &ClaudeInfo) -> Result<(), String> {
    if info.found == "bundled" && !info.launcher_ready {
        crate::schedule::write_executable(Path::new(&info.launcher_path), &info.launcher)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn exe(p: &Path) {
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(p, "#!/bin/sh\necho \"$0 $*\"\n").unwrap();
        std::fs::set_permissions(p, std::fs::Permissions::from_mode(0o755)).unwrap();
    }

    fn app(home: &Path, version: &str, hash: &str) -> PathBuf {
        let p = home.join(BUNDLED_DIR).join(version).join(hash).join("claude.app/Contents/MacOS/claude");
        exe(&p);
        p
    }

    #[test]
    fn prefers_claude_on_path_then_the_usual_places() {
        let home = crate::testdir::TempDir::new();
        let bin = home.path().join("bin");
        app(home.path(), "2.1.337", "56ff900bf913");
        exe(&bin.join("claude"));
        let i = info(Some(&format!("/nonexistent:{}", bin.display())), home.path());
        assert_eq!(i.found, "path");
        assert_eq!(i.executable.as_deref(), Some(bin.join("claude").to_str().unwrap()));
        assert!(i.command.unwrap().contains(&format!(" {} -p ", bin.join("claude").display())));
        // 不在 PATH 上，但在 ~/.local/bin
        exe(&home.path().join(".local/bin/claude"));
        assert_eq!(info(Some("/usr/bin"), home.path()).executable.unwrap(), home.path().join(".local/bin/claude").to_string_lossy());
    }

    #[test]
    fn our_own_directory_on_path_is_not_claude() {
        let home = crate::testdir::TempDir::new();
        let ours = home.path().join(SHIM_DIR);
        exe(&ours.join("claude"));
        assert_eq!(find_installed(Some(&ours.to_string_lossy()), home.path()), None);
    }

    #[test]
    fn bundled_copy_goes_through_the_launcher_and_picks_the_newest_version() {
        let home = crate::testdir::TempDir::new();
        app(home.path(), "2.1.99", "aaa");
        let newest = app(home.path(), "2.1.337", "56ff900bf913");
        app(home.path(), "2.1.335", "bbb");
        std::fs::create_dir_all(home.path().join(BUNDLED_DIR).join("2.1.400/empty")).unwrap(); // 没有可执行文件的不算
        std::fs::create_dir_all(home.path().join(BUNDLED_DIR).join("latest")).unwrap();
        let i = info(Some("/nonexistent"), home.path());
        assert_eq!(i.found, "bundled");
        assert_eq!(i.version.as_deref(), Some("2.1.337"));
        assert_eq!(i.executable.as_deref(), Some(newest.to_str().unwrap()));
        let launcher = home.path().join(SHIM_DIR).join(LAUNCHER);
        assert_eq!(i.program.as_deref(), Some(launcher.to_str().unwrap()));
        let cmd = i.command.clone().unwrap();
        assert!(cmd.contains(&format!("'{}'", launcher.display())), "路径里有空格，要加引号：{cmd}");
        assert!(!i.launcher_ready);
        prepare(&i).unwrap();
        let again = info(Some("/nonexistent"), home.path());
        assert!(again.launcher_ready);
        // 脚本在运行时现找最新的：装上更新的版本后，不用重写命令
        let newer = app(home.path(), "2.1.340", "ccc");
        let out = std::process::Command::new(&launcher).args(["--version", "a b"]).output().unwrap();
        assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
        assert_eq!(String::from_utf8_lossy(&out.stdout).trim(), format!("{} --version a b", newer.display()));
    }

    #[test]
    fn setup_token_is_a_command_that_runs_as_shown() {
        let home = crate::testdir::TempDir::new();
        assert_eq!(info(Some("/nonexistent"), home.path()).setup_token, "claude setup-token");
        let newest = app(home.path(), "2.1.337", "56ff900bf913"); // 路径里有空格
        let i = info(Some("/nonexistent"), home.path());
        assert_eq!(i.setup_token, format!("'{}' setup-token", newest.display()));
        let script = write_terminal_script(&i, home.path()).unwrap();
        assert!(script.starts_with(home.path().join(SHIM_DIR)) && script.extension().unwrap() == "command");
        let out = std::process::Command::new(&script).output().unwrap();
        assert!(String::from_utf8_lossy(&out.stdout).starts_with(&format!("{} setup-token\n", newest.display())));
        let plain = home.path().join(".local/bin/claude");
        exe(&plain);
        assert_eq!(info(Some("/nonexistent"), home.path()).setup_token, format!("{} setup-token", plain.display()));
    }

    #[test]
    fn launcher_says_so_when_the_app_is_gone() {
        let home = crate::testdir::TempDir::new();
        let path = home.path().join("aipm-claude");
        crate::schedule::write_executable(&path, &launcher_script(&home.path().join(BUNDLED_DIR))).unwrap();
        let out = std::process::Command::new(&path).output().unwrap();
        assert_eq!(out.status.code(), Some(127));
        assert!(String::from_utf8_lossy(&out.stderr).contains("找不到"));
    }

    #[test]
    fn nothing_found() {
        let home = crate::testdir::TempDir::new();
        let i = info(Some("/nonexistent"), home.path());
        assert_eq!((i.found, i.command.is_none()), ("none", true));
        assert!(prepare(&i).is_ok());
    }

    #[test]
    fn command_follows_the_template_on_one_line() {
        let cmd = agent_command("/opt/claude");
        assert_eq!(
            cmd,
            "CLAUDE_CODE_PROMPT_CACHE_TTL=5m /opt/claude -p \"$(cat \"$AIPM_PROMPT_FILE\")\" --model \"$AIPM_MODEL\" --effort \"$AIPM_EFFORT\" \
             --settings \"$AIPM_CLAUDE_SETTINGS\" --setting-sources user --tools Bash,Read,Edit,Write,Glob,Grep --permission-mode acceptEdits \
             --allowedTools Bash Read Edit Write Glob Grep --output-format stream-json --verbose --exclude-dynamic-system-prompt-sections \
             --disable-slash-commands --strict-mcp-config --max-budget-usd 2 $AIPM_SESSION_ARGS"
        );
        assert!(!cmd.contains('\n') && cmd.chars().count() < 1000 && !cmd.starts_with('-'));
        // 引擎的讨论要求命令带 hook 的设置文件（discuss.hooked）
        assert!(cmd.contains("AIPM_CLAUDE_SETTINGS"));
        assert!(agent_command("/a b/c'd").contains("'/a b/c'\\''d'"));
    }
}
