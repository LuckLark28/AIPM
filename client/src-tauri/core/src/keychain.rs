//! Claude 登录令牌（`claude setup-token` 得到的长期令牌）存在哪里：登录钥匙串里的一个“通用密码”，服务 “AIPM Workbench”、
//! 账号 “claude-oauth-token”。
//!
//! macOS 上 AI 会话在引擎的隔离里刷新不了钥匙串里的 Claude 登录（docs/design/isolation.md “会话在隔离里起不来时”），要给运行引擎的
//! 进程一个不用刷新的令牌：环境变量 `CLAUDE_CODE_OAUTH_TOKEN`，并在 `aipm.yaml` 的 `agents.env` 里列出这个名字。
//! 令牌不写进任何文件（aipm.yaml 会提交进仓库；plist、启动脚本、settings.json、日志里都没有它），只在钥匙串里；用的时候：
//! - 定时任务：启动脚本 `aipm`（schedule::shim_script）运行引擎之前从钥匙串读，放进引擎进程的环境变量；
//! - 讨论：命令层读出来，只放进那一个 `aipm discuss` 进程的环境变量（discuss::Discussion::start）。
//!
//! 用系统自带的 /usr/bin/security，不引入依赖：
//! - 存：`security -i`，从标准输入读一行 `add-generic-password -U -s "AIPM Workbench" -a "claude-oauth-token" -w "<令牌>"`。
//!   令牌不在命令行参数里（`ps` 看不到），`security -i` 不用 readline、没有历史文件。存完再读一次核对。
//! - 有没有：`security find-generic-password -s … -a …`，不带 -w，只查属性，不取出令牌。
//! - 读：同一条命令加 `-w`，令牌在标准输出里，只在内存里用。
//! - 删：`security delete-generic-password -s … -a …`。
//! 找不到时 security 的退出码是 44（errSecItemNotFound）。出错时的说明里把令牌换成“…”。
//!
//! 程序的位置可以换（测试用一个假的 security，和 schedule.rs 的假 launchctl 一样）；真的钥匙串测试里不碰。

use crate::engine::EngineCommand;
use serde::Serialize;
use std::io::{Read, Write};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

pub const SERVICE: &str = "AIPM Workbench";
pub const ACCOUNT: &str = "claude-oauth-token";
/// 引擎的会话从哪个环境变量拿令牌（Claude Code 读它；aipm.yaml 的 agents.env 要列出这个名字）。
pub const TOKEN_ENV: &str = "CLAUDE_CODE_OAUTH_TOKEN";
pub const SECURITY: &str = "/usr/bin/security";
/// 钥匙串要人点“允许”时会弹框，给人一点时间；平时几十毫秒。
const TIMEOUT: Duration = Duration::from_secs(60);
const NOT_FOUND: i32 = 44;

pub fn supported() -> bool {
    cfg!(target_os = "macos")
}

/// 界面上要的：能不能用钥匙串、存了没有、启动工作台的环境里是不是已经有这个变量（有的话讨论直接用它）。
#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct TokenStatus {
    pub supported: bool,
    pub stored: bool,
    pub in_env: bool,
    /// 查不了时的原因（不含令牌）
    pub problem: Option<String>,
}

/// 启动工作台的环境里有没有这个变量（空的不算）。
pub fn in_env() -> bool {
    std::env::var(TOKEN_ENV).map(|v| !v.trim().is_empty()).unwrap_or(false)
}

/// 核对粘贴来的令牌：去掉首尾空白（复制时常带上换行），一行，20–400 个字，只有字母、数字和 . _ -，不以 - 开头。
/// 说明里不写出令牌。
pub fn check_token(raw: &str) -> Result<String, String> {
    let t = raw.trim();
    if t.is_empty() {
        return Err("令牌是空的：在自己的终端里运行 claude setup-token，把它最后给出的那一串粘贴进来".into());
    }
    if t.lines().count() > 1 || t.contains(['\n', '\r']) {
        return Err("令牌应当是一行：粘贴进来的有好几行，只要最后那一串".into());
    }
    let n = t.chars().count();
    if !(20..=400).contains(&n) {
        return Err(format!("令牌的长度不对（{n} 个字，应当是 20 到 400 个）"));
    }
    if t.starts_with('-') || !t.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-')) {
        return Err("令牌里只应当有字母、数字和 . _ -：看看是不是带上了引号、空格或提示文字".into());
    }
    Ok(t.to_string())
}

/// `security -i` 从标准输入读的那一行（令牌已经核对过，引号里没有要转义的字符）。
fn save_line(token: &str) -> String {
    format!("add-generic-password -U -s \"{SERVICE}\" -a \"{ACCOUNT}\" -w \"{token}\"\n")
}

pub struct Keychain {
    pub program: PathBuf,
    pub timeout: Duration,
}

struct Output {
    code: i32,
    stdout: String,
    stderr: String,
}

impl Keychain {
    pub fn system() -> Self {
        Keychain { program: SECURITY.into(), timeout: TIMEOUT }
    }

    fn run(&self, args: &[&str], stdin: Option<&str>) -> Result<Output, String> {
        let mut child = Command::new(&self.program)
            .args(args)
            .stdin(if stdin.is_some() { Stdio::piped() } else { Stdio::null() })
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| format!("运行不了 {}：{e}", self.program.display()))?;
        if let Some(text) = stdin {
            let mut pipe = child.stdin.take().expect("stdin");
            let _ = pipe.write_all(text.as_bytes()); // 写不进去时下面的退出码说明问题
        }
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
                Ok(None) if started.elapsed() > self.timeout => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(format!("security 超过 {} 秒没有结束（钥匙串可能在等你点“允许”或解锁）", self.timeout.as_secs()));
                }
                Ok(None) => thread::sleep(Duration::from_millis(20)),
                Err(e) => return Err(format!("等 security 结束时出错：{e}")),
            }
        };
        Ok(Output {
            code: status.code().unwrap_or(-1),
            stdout: String::from_utf8_lossy(&out_t.join().unwrap_or_default()).into_owned(),
            stderr: String::from_utf8_lossy(&err_t.join().unwrap_or_default()).into_owned(),
        })
    }

    fn not_found(o: &Output) -> bool {
        o.code == NOT_FOUND || o.stderr.contains("could not be found")
    }

    fn failure(what: &str, o: &Output, secret: Option<&str>) -> String {
        let mut text = o.stderr.trim().to_string();
        if let Some(s) = secret.filter(|s| !s.is_empty()) {
            text = text.replace(s, "…");
        }
        let detail = if text.is_empty() { String::new() } else { format!("：{text}") };
        format!("{what}（security 退出码 {}）{detail}", o.code)
    }

    /// 存了没有。只查属性（不带 -w），不取出令牌。
    pub fn exists(&self) -> Result<bool, String> {
        let o = self.run(&["find-generic-password", "-s", SERVICE, "-a", ACCOUNT], None)?;
        match o.code {
            0 => Ok(true),
            _ if Self::not_found(&o) => Ok(false),
            _ => Err(Self::failure("查不了钥匙串里的 Claude 登录令牌", &o, None)),
        }
    }

    /// 读出令牌（给讨论的进程用）。没存时 None。
    pub fn read(&self) -> Result<Option<String>, String> {
        let o = self.run(&["find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"], None)?;
        if o.code != 0 {
            return if Self::not_found(&o) { Ok(None) } else { Err(Self::failure("读不了钥匙串里的 Claude 登录令牌", &o, None)) };
        }
        // 别处改成了不合规的值时不用它（说明里不写出来）
        check_token(o.stdout.trim_end_matches(['\r', '\n'])).map(Some).map_err(|_| "钥匙串里的 Claude 登录令牌不合规，重新存一次".to_string())
    }

    /// 存（已经有的换掉），再读一次核对。
    pub fn save(&self, raw: &str) -> Result<(), String> {
        let token = check_token(raw)?;
        let o = self.run(&["-i"], Some(&save_line(&token)))?;
        if o.code != 0 {
            return Err(Self::failure("存不进钥匙串", &o, Some(&token)));
        }
        match self.read() {
            Ok(Some(back)) if back == token => Ok(()),
            Ok(_) => Err("存进钥匙串之后核对不上：钥匙串里的不是刚存的这一个。没有存好，再试一次".into()),
            Err(e) => Err(format!("存进去了，但读不出来核对：{}", e.replace(&token, "…"))),
        }
    }

    /// 删掉。本来就没有也算做好了。
    pub fn delete(&self) -> Result<(), String> {
        let o = self.run(&["delete-generic-password", "-s", SERVICE, "-a", ACCOUNT], None)?;
        if o.code == 0 || Self::not_found(&o) {
            return Ok(());
        }
        Err(Self::failure("删不掉钥匙串里的 Claude 登录令牌", &o, None))
    }

    pub fn status(&self) -> TokenStatus {
        let (stored, problem) = match self.exists() {
            Ok(s) => (s, None),
            Err(e) => (false, Some(e)),
        };
        TokenStatus { supported: true, stored, in_env: in_env(), problem }
    }
}

/// 引擎命令里写着令牌（定时任务的启动脚本运行同一条命令，也带着它）。
fn in_command(cmd: &EngineCommand) -> bool {
    cmd.env.iter().any(|(k, v)| k == TOKEN_ENV && !v.trim().is_empty())
}

/// 接入时要不要请人粘贴令牌：只看定时任务拿得到的，也就是引擎命令里写着的和钥匙串里的。工作台自己的环境里有不算：定时任务由
/// launchd 启动，没有那个环境。这个系统用不了钥匙串（None）时不请。查不了钥匙串算没有，令牌页上说明原因。
pub fn available(cmd: &EngineCommand, keychain: Option<&Keychain>) -> bool {
    in_command(cmd) || keychain.is_none_or(|k| k.exists().unwrap_or(false))
}

/// 讨论的进程要另外带上的令牌：工作台自己的环境里、引擎命令里都没有时，从钥匙串读。没存、读不了时 None，讨论照常开
/// （令牌还没到期的登录照样能用；真的登录不了，引擎会说会话没有启动起来）。
pub fn for_discussion(env_has_it: bool, cmd: &EngineCommand, keychain: &Keychain) -> Option<String> {
    if env_has_it || in_command(cmd) {
        return None;
    }
    keychain.read().ok().flatten()
}

/// 这个系统上用不了钥匙串时的状态。
pub fn unsupported() -> TokenStatus {
    TokenStatus {
        supported: false,
        stored: false,
        in_env: in_env(),
        problem: Some("只有 macOS 上工作台能把令牌存进钥匙串。别的系统上把 CLAUDE_CODE_OAUTH_TOKEN 放进运行调度器的环境".into()),
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::path::Path;

    /// 假的 security：参数记进 calls（一行一次），`-i` 时把标准输入记进 stdin、取出 -w 后面的值存进 item；
    /// find 按 item 在不在回答（没有时像真的一样退出 44），带 -w 时打印它；delete 删掉 item。
    /// fail 文件里写了退出码时，存、读、删都以它失败，标准错误里带上令牌（核对说明里会去掉）。
    pub(crate) fn fake_security(dir: &Path) -> PathBuf {
        let script = dir.join("security");
        let body = format!(
            r#"#!/bin/sh
D='{d}'
echo "$*" >> "$D/calls"
not_found() {{ echo 'security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.' >&2; exit 44; }}
if [ -f "$D/fail" ]; then
  [ "$1" = "-i" ] && line=$(cat)
  echo "security: something went wrong $line" >&2
  exit "$(cat "$D/fail")"
fi
case "$1" in
  -i)
    line=$(cat); printf '%s\n' "$line" >> "$D/stdin"
    case "$line" in add-generic-password*) ;; *) exit 1 ;; esac
    printf '%s' "$line" | sed -e 's/.* -w "//' -e 's/"$//' > "$D/item" ;;
  find-generic-password)
    [ -f "$D/item" ] || not_found
    for a in "$@"; do [ "$a" = -w ] && {{ cat "$D/item"; echo; exit 0; }}; done
    echo 'keychain: "/Users/me/Library/Keychains/login.keychain-db"' ;;
  delete-generic-password) [ -f "$D/item" ] || not_found; rm -f "$D/item"; echo 'password has been deleted.' ;;
  *) exit 2 ;;
esac
"#,
            d = dir.display()
        );
        std::fs::write(&script, body).unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&script, std::fs::Permissions::from_mode(0o755)).unwrap();
        script
    }

    fn fake(dir: &Path) -> Keychain {
        Keychain { program: fake_security(dir), timeout: Duration::from_secs(30) } // macOS 第一次运行新写的脚本要查一下，同时跑很多测试时会慢
    }

    const TOKEN: &str = "sk-ant-oat01-Abc_DEF.123-xyz";

    #[test]
    fn token_shape() {
        assert_eq!(check_token(&format!("  {TOKEN}\n")).unwrap(), TOKEN);
        assert_eq!(check_token(&"a".repeat(400)).unwrap().len(), 400);
        for bad in ["", "   ", "short", &"a".repeat(401), "sk-ant-oat01-abc def-123456", "\"sk-ant-oat01-abcdef123456\"", "-sk-ant-oat01-abcdef123456", "sk-ant-oat01-abc\nsecond-line-123456", "令牌令牌令牌令牌令牌令牌令牌令牌令牌令牌令牌"] {
            let e = check_token(bad).unwrap_err();
            assert!(bad.trim().len() < 8 || !e.contains(bad.trim()), "{e}");
        }
    }

    #[test]
    fn saves_through_standard_input_reads_and_deletes_with_a_fake_security() {
        let dir = crate::testdir::TempDir::new();
        let k = fake(dir.path());
        assert!(!k.exists().unwrap());
        assert_eq!(k.read().unwrap(), None);
        k.save(&format!("{TOKEN}\n")).unwrap();
        let calls = std::fs::read_to_string(dir.path().join("calls")).unwrap();
        // 令牌不在任何一次的命令行参数里；存的那一次参数只有 -i
        assert!(!calls.contains(TOKEN), "{calls}");
        assert!(calls.lines().any(|l| l == "-i"), "{calls}");
        assert_eq!(
            std::fs::read_to_string(dir.path().join("stdin")).unwrap(),
            format!("add-generic-password -U -s \"AIPM Workbench\" -a \"claude-oauth-token\" -w \"{TOKEN}\"\n")
        );
        assert!(k.exists().unwrap());
        assert_eq!(k.read().unwrap().as_deref(), Some(TOKEN));
        // 有没有：不带 -w
        std::fs::write(dir.path().join("calls"), "").unwrap();
        assert!(k.status().stored);
        assert_eq!(std::fs::read_to_string(dir.path().join("calls")).unwrap(), "find-generic-password -s AIPM Workbench -a claude-oauth-token\n");
        // 换一个
        let other = "sk-ant-oat01-Second.Token_99";
        k.save(other).unwrap();
        assert_eq!(k.read().unwrap().as_deref(), Some(other));
        k.delete().unwrap();
        assert!(!k.exists().unwrap());
        k.delete().unwrap(); // 本来就没有也不算错
    }

    #[test]
    fn errors_never_contain_the_token() {
        let dir = crate::testdir::TempDir::new();
        let k = fake(dir.path());
        std::fs::write(dir.path().join("fail"), "36").unwrap();
        let e = k.save(TOKEN).unwrap_err();
        assert!(e.contains("36") && e.contains("something went wrong") && !e.contains(TOKEN), "{e}");
        assert!(k.exists().unwrap_err().contains("36"));
        assert!(k.read().unwrap_err().contains("36"));
        assert!(k.delete().unwrap_err().contains("36"));
        let s = k.status();
        assert!(!s.stored && s.problem.unwrap().contains("36"));
        // 存进去的和读出来的不一样：算没存好
        std::fs::remove_file(dir.path().join("fail")).unwrap();
        let odd = Keychain { program: dir.path().join("odd"), timeout: Duration::from_secs(30) };
        std::fs::write(&odd.program, "#!/bin/sh\n[ \"$1\" = -i ] && { cat >/dev/null; exit 0; }\necho sk-ant-oat01-something-else\n").unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&odd.program, std::fs::Permissions::from_mode(0o755)).unwrap();
        let e = odd.save(TOKEN).unwrap_err();
        assert!(e.contains("核对不上") && !e.contains(TOKEN), "{e}");
    }

    #[test]
    fn a_discussion_takes_the_token_from_the_keychain_only_when_nothing_else_gives_it() {
        let dir = crate::testdir::TempDir::new();
        let k = fake(dir.path());
        let plain = EngineCommand::parse("/r/python -m aipm", "env").unwrap();
        let with = EngineCommand::parse("CLAUDE_CODE_OAUTH_TOKEN=given /r/python -m aipm", "env").unwrap();
        assert_eq!(for_discussion(false, &plain, &k), None); // 没存
        k.save(TOKEN).unwrap();
        assert_eq!(for_discussion(false, &plain, &k).as_deref(), Some(TOKEN));
        std::fs::write(dir.path().join("calls"), "").unwrap();
        assert_eq!(for_discussion(true, &plain, &k), None);
        assert_eq!(for_discussion(false, &with, &k), None);
        assert_eq!(std::fs::read_to_string(dir.path().join("calls")).unwrap(), ""); // 没有碰钥匙串
        std::fs::write(dir.path().join("fail"), "36").unwrap();
        assert_eq!(for_discussion(false, &plain, &k), None); // 读不了：照常开
    }

    #[test]
    fn asks_for_a_token_only_when_there_is_none_and_the_keychain_works_here() {
        let dir = crate::testdir::TempDir::new();
        let k = fake(dir.path());
        let plain = EngineCommand::parse("/r/python -m aipm", "env").unwrap();
        let with = EngineCommand::parse("CLAUDE_CODE_OAUTH_TOKEN=given /r/python -m aipm", "env").unwrap();
        assert!(!available(&plain, Some(&k)));
        assert!(available(&with, Some(&k)) && available(&plain, None));
        k.save(TOKEN).unwrap();
        assert!(available(&plain, Some(&k)));
        std::fs::write(dir.path().join("fail"), "36").unwrap();
        assert!(!available(&plain, Some(&k)));
    }

    #[test]
    fn a_stuck_security_is_stopped() {
        let dir = crate::testdir::TempDir::new();
        let program = dir.path().join("slow");
        std::fs::write(&program, "#!/bin/sh\nexec sleep 30\n").unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&program, std::fs::Permissions::from_mode(0o755)).unwrap();
        let k = Keychain { program, timeout: Duration::from_millis(300) };
        assert!(k.read().unwrap_err().contains("没有结束"));
    }

    #[test]
    fn a_stored_value_that_is_not_a_token_is_refused() {
        let dir = crate::testdir::TempDir::new();
        let k = fake(dir.path());
        std::fs::write(dir.path().join("item"), "not a token at all!").unwrap();
        let e = k.read().unwrap_err();
        assert!(e.contains("不合规") && !e.contains("not a token"), "{e}");
    }
}
