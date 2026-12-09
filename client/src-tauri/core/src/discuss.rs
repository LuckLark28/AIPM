//! 讨论会话（docs/design/03-workbench.md 第 5 节、9.3；协议见 02-engine.md 30.3）：客户端运行 `aipm discuss <变更|草稿>`，
//! 一直开着这个进程，标准输入一行一个 JSON（人说的话、打断、结束），标准输出一行一个 JSON（打开了、收到、AI 的输出、一轮结束、
//! 关闭……），一行一行转给界面。讨论由引擎启动、守卫、隔离、记账；客户端只转发，不自己启动 AI 会话（设计 5、9.3）。
//!
//! - **参数**：只有两种写法，`discuss <CHG-n|D-n|CAND-n>` 和 `discuss <CHG-n|D-n|CAND-n> --new`（不接着上一次的会话），末尾加 `--json`。
//!   需求候选的讨论（CAND-）是评审页的事，这一批不放。
//! - **发给引擎的**：只由这里拼：`{"type":"message","text":...}`、`{"type":"interrupt"}`、`{"type":"end"}`。人写的字放进 JSON
//!   的一个字符串，不会变成别的类型的消息；最长 MAX_MESSAGE 个字（贴进来的需求文档也在里面）。
//! - **结束**：发 `end`、关掉标准输入，引擎打断进行中的一轮（结束会话的整个进程组）、记账、清掉标记后自己退出。
//!   END_GRACE 之内没退出才结束引擎的进程（会话的进程组归引擎管，直接结束引擎可能留下它，所以先请引擎自己收尾）。
//! - **时限**：引擎自己有一轮的时限（turn_minutes）和空闲的时限（idle_minutes），到了就打断或关闭。客户端另有一道保险：
//!   打开之前 START_TIMEOUT 内没有输出、打开之后比引擎的两个时限都长出 SILENCE_MARGIN 还没有任何输出，就当它卡住了，照上面的办法结束。
//! - 不经过 shell；环境变量和只读、写命令一样（engine::engine_process：去掉 AIPM_ 开头的，签名密钥不带，讨论不签名）。

use crate::engine::{self, EngineCommand, EngineError};
use crate::keychain;
use serde::Serialize;
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::Path;
use std::process::{Child, ChildStdin, Stdio};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

/// 打开之前（引擎核对能不能开、准备隔离）最多等多久没有输出。
pub const START_TIMEOUT: Duration = Duration::from_secs(120);
/// 打开之后：比引擎的一轮时限、空闲时限都长出这么多还没有任何输出，算卡住了。
pub const SILENCE_MARGIN: Duration = Duration::from_secs(5 * 60);
/// 请引擎结束之后等它自己收尾多久。
pub const END_GRACE: Duration = Duration::from_secs(20);
/// 一条消息最长多少个字（贴进来的需求文档也算在里面）。
pub const MAX_MESSAGE: usize = 200_000;
/// 引擎的默认时限（02-engine.md 30.4），`opened` 里没写时用。
const DEFAULT_TURN_MINUTES: f64 = 15.0;
const DEFAULT_IDLE_MINUTES: f64 = 60.0;

/// `aipm discuss` 的参数：对象只能是变更或草稿的编号，`--new` 可选。
pub fn start_args(target: &str, fresh: bool) -> Result<Vec<String>, EngineError> {
    if !["CHG", "D", "CAND"].iter().any(|p| engine::is_prefixed_id(target, p)) {
        return Err(EngineError::new("not_allowed", format!("只能和变更（CHG-）、草稿（D-）或新需求建议（CAND-）讨论，不是 {target}")));
    }
    let mut out = vec!["discuss".to_string(), target.to_string()];
    if fresh {
        out.push("--new".into());
    }
    out.push("--json".into());
    Ok(out)
}

/// 人说的一句话 → 发给引擎的一行。
pub fn message_line(text: &str, id: Option<&str>) -> Result<String, String> {
    let t = text.trim();
    if t.is_empty() {
        return Err("话不能是空的".into());
    }
    if t.chars().count() > MAX_MESSAGE {
        return Err(format!("一次最多发 {MAX_MESSAGE} 个字"));
    }
    if t.chars().any(|c| c.is_control() && c != '\n' && c != '\t' && c != '\r') {
        return Err("里面有控制字符".into());
    }
    let mut msg = json!({"type": "message", "text": t});
    if let Some(id) = id {
        if id.is_empty() || id.len() > 40 || !id.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_') {
            return Err(format!("消息的编号不对：{id}"));
        }
        msg["id"] = Value::String(id.into());
    }
    Ok(msg.to_string())
}

/// 引擎转来的一行，或者进程结束了。
#[derive(Debug, Clone, Serialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum DiscussEvent {
    /// 协议里的一行（opened、accepted、output、turn_done、closed、refused、error……）
    Line { line: Value },
    /// 不是 JSON 的一行（引擎不该这样，原样交给界面）
    Raw { text: String },
    /// 进程结束了。reason：exited（自己退出）、stopped（请它结束后退出）、timeout（卡住了，客户端结束了它）、killed（请它结束后没退出）
    Exit { exit_code: Option<i32>, stderr: String, reason: String },
}

struct Shared {
    last_output: Instant,
    opened: bool,
    silence: Duration,
    end_requested: Option<Instant>,
    reason: Option<&'static str>,
    finished: bool,
}

/// 引擎的标准输入。单独一把锁：写一条长消息（贴进来的文档）时，读输出的线程照常拿得到状态的锁。
type Input = Arc<Mutex<Option<ChildStdin>>>;

/// 一次讨论（一个 aipm discuss 进程）。
pub struct Discussion {
    shared: Arc<Mutex<Shared>>,
    input: Input,
}

fn silence_after_open(line: &Value) -> Duration {
    let minutes = |k: &str, d: f64| line.get(k).and_then(Value::as_f64).filter(|v| *v > 0.0).unwrap_or(d);
    let longest = minutes("turn_minutes", DEFAULT_TURN_MINUTES).max(minutes("idle_minutes", DEFAULT_IDLE_MINUTES));
    Duration::from_secs_f64(longest * 60.0) + SILENCE_MARGIN
}

impl Discussion {
    /// 启动 `aipm discuss`。on_event 在后台线程里一行一行地调用，最后一次是 Exit。
    /// claude_token：从钥匙串读出来的 Claude 登录令牌（keychain::for_discussion），只放进这个进程的环境变量；不放进 cmd，
    /// 那里的内容会显示给人（describe）。
    pub fn start<F>(cmd: &EngineCommand, project: &Path, target: &str, fresh: bool, claude_token: Option<&str>, on_event: F) -> Result<Self, EngineError>
    where
        F: Fn(DiscussEvent) + Send + Sync + 'static,
    {
        Self::start_with(cmd, project, target, fresh, claude_token, START_TIMEOUT, on_event)
    }

    pub fn start_with<F>(
        cmd: &EngineCommand,
        project: &Path,
        target: &str,
        fresh: bool,
        claude_token: Option<&str>,
        start_timeout: Duration,
        on_event: F,
    ) -> Result<Self, EngineError>
    where
        F: Fn(DiscussEvent) + Send + Sync + 'static,
    {
        let args = start_args(target, fresh)?;
        let mut c = engine::engine_process(cmd, project, &args);
        // 讨论不签名：人的签名密钥不交给讨论的进程（它启动的 AI 会话更拿不到）
        c.env_remove(engine::SIGNING_KEY_ENV);
        if let Some(token) = claude_token {
            c.env(keychain::TOKEN_ENV, token);
        }
        c.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child: Child = c.spawn().map_err(|e| engine::spawn_error(cmd, e))?;
        let stdout = child.stdout.take().expect("stdout");
        let mut stderr = child.stderr.take().expect("stderr");
        let input: Input = Arc::new(Mutex::new(child.stdin.take()));
        let shared = Arc::new(Mutex::new(Shared {
            last_output: Instant::now(),
            opened: false,
            silence: start_timeout,
            end_requested: None,
            reason: None,
            finished: false,
        }));
        let on_event = Arc::new(on_event);

        let (done_tx, done_rx) = mpsc::channel::<()>();
        {
            let shared = shared.clone();
            let on_event = on_event.clone();
            thread::spawn(move || {
                for line in BufReader::new(stdout).lines() {
                    let Ok(line) = line else { break };
                    if line.trim().is_empty() {
                        continue;
                    }
                    let parsed: Option<Value> = serde_json::from_str(&line).ok().filter(Value::is_object);
                    {
                        let mut s = shared.lock().unwrap();
                        s.last_output = Instant::now();
                        if let Some(v) = &parsed {
                            if v.get("type").and_then(Value::as_str) == Some("opened") {
                                s.opened = true;
                                s.silence = silence_after_open(v);
                            }
                        }
                    }
                    on_event(match parsed {
                        Some(line) => DiscussEvent::Line { line },
                        None => DiscussEvent::Raw { text: line },
                    });
                }
                let _ = done_tx.send(());
            });
        }
        let err_buf = Arc::new(Mutex::new(Vec::<u8>::new()));
        {
            let err_buf = err_buf.clone();
            thread::spawn(move || {
                let mut b = Vec::new();
                let _ = stderr.read_to_end(&mut b);
                *err_buf.lock().unwrap() = b;
            });
        }
        {
            let shared = shared.clone();
            let input = input.clone();
            thread::spawn(move || {
                let status = loop {
                    match child.try_wait() {
                        Ok(Some(st)) => break Some(st),
                        Err(_) => break None,
                        Ok(None) => {}
                    }
                    let (kill, stuck) = {
                        // 锁只在这一小段里拿着：读输出的线程、发消息的界面都要用它
                        let mut s = shared.lock().unwrap();
                        match s.end_requested {
                            Some(at) if at.elapsed() > END_GRACE => {
                                if s.reason != Some("timeout") {
                                    s.reason = Some("killed");
                                }
                                (true, false)
                            }
                            None if s.last_output.elapsed() > s.silence => {
                                s.reason = Some("timeout");
                                s.end_requested = Some(Instant::now());
                                (false, true)
                            }
                            _ => (false, false),
                        }
                    };
                    if stuck {
                        // 卡住了：先请引擎自己收尾（打断这一轮、记账、清标记），宽限期过了再结束它
                        close_input(&input, true);
                    }
                    if kill {
                        let _ = child.kill();
                    }
                    thread::sleep(Duration::from_millis(100));
                };
                // 输出读完再报结束（读的线程在进程结束、管道关上之后几乎马上读完）
                let _ = done_rx.recv_timeout(Duration::from_secs(5));
                thread::sleep(Duration::from_millis(50));
                let stderr = String::from_utf8_lossy(&err_buf.lock().unwrap()).into_owned();
                *input.lock().unwrap() = None;
                let reason = {
                    let mut s = shared.lock().unwrap();
                    s.finished = true;
                    s.reason.unwrap_or(if s.end_requested.is_some() { "stopped" } else { "exited" })
                };
                on_event(DiscussEvent::Exit {
                    exit_code: status.and_then(|st| st.code()),
                    stderr: engine::tail(&stderr, 4000),
                    reason: reason.into(),
                });
            });
        }
        Ok(Discussion { shared, input })
    }

    /// 发一句话。一轮进行中发的由引擎排队，这一轮结束后按顺序发出。
    pub fn send(&self, text: &str, id: Option<&str>) -> Result<(), String> {
        let line = message_line(text, id)?;
        self.write(&line)
    }

    /// 打断进行中的这一轮（没有进行中的一轮时引擎回 error）。
    pub fn interrupt(&self) -> Result<(), String> {
        self.write(r#"{"type":"interrupt"}"#)
    }

    /// 结束讨论：发 end、关掉标准输入；END_GRACE 内没退出就结束进程。
    pub fn end(&self) {
        {
            let mut s = self.shared.lock().unwrap();
            if s.finished || s.end_requested.is_some() {
                return;
            }
            s.end_requested = Some(Instant::now());
        }
        close_input(&self.input, true);
    }

    pub fn running(&self) -> bool {
        !self.shared.lock().unwrap().finished
    }

    fn write(&self, line: &str) -> Result<(), String> {
        {
            let s = self.shared.lock().unwrap();
            if s.finished || s.end_requested.is_some() {
                return Err("讨论已经结束了".into());
            }
        }
        let mut input = self.input.lock().unwrap();
        let Some(w) = input.as_mut() else { return Err("讨论已经结束了".into()) };
        if w.write_all(line.as_bytes()).and_then(|_| w.write_all(b"\n")).and_then(|_| w.flush()).is_ok() {
            Ok(())
        } else {
            *input = None;
            Err("发不出去：讨论的进程已经不在了".into())
        }
    }
}

/// 请引擎结束（发 end，send_end 为假时不发）并关掉标准输入（引擎读到 EOF 也会结束）。
fn close_input(input: &Input, send_end: bool) {
    let mut guard = input.lock().unwrap();
    if let (true, Some(w)) = (send_end, guard.as_mut()) {
        let _ = w.write_all(b"{\"type\":\"end\"}\n").and_then(|_| w.flush());
    }
    *guard = None;
}

impl Drop for Discussion {
    /// 客户端不要这次讨论了（换项目、关窗口）：请引擎结束。
    fn drop(&mut self) {
        self.end();
    }
}

/// 讨论记录（.aipm/agents/discussions/<对象>.jsonl，引擎写的；一行 `{"dir":"in"|"out","at",...}`）的最后一段，给界面重开讨论窗格时
/// 补上之前说过的话。只读最后 max_bytes 个字节（第一行可能不完整，丢掉），一行不是 JSON 的跳过。没有这个文件时是空的。
pub fn history(project: &Path, target: &str, max_bytes: u64) -> Result<Vec<Value>, EngineError> {
    start_args(target, false)?;
    let path = project.join(".aipm/agents/discussions").join(format!("{target}.jsonl"));
    let Ok(mut f) = std::fs::File::open(&path) else { return Ok(vec![]) };
    let len = f.metadata().map(|m| m.len()).unwrap_or(0);
    let from = len.saturating_sub(max_bytes);
    use std::io::Seek;
    f.seek(std::io::SeekFrom::Start(from)).map_err(|e| EngineError::new("io", format!("读不了讨论记录：{e}")))?;
    let mut buf = Vec::new();
    f.read_to_end(&mut buf).map_err(|e| EngineError::new("io", format!("读不了讨论记录：{e}")))?;
    let text = String::from_utf8_lossy(&buf);
    let mut lines = text.split('\n');
    if from > 0 {
        lines.next();
    }
    Ok(lines.filter_map(|l| serde_json::from_str::<Value>(l.trim()).ok().filter(Value::is_object)).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn history_reads_the_tail_of_the_engines_record() {
        let dir = crate::testdir::TempDir::new();
        assert!(history(dir.path(), "D-0001", 1000).unwrap().is_empty());
        assert_eq!(history(dir.path(), "../x", 1000).unwrap_err().kind, "not_allowed");
        let rec = dir.path().join(".aipm/agents/discussions");
        std::fs::create_dir_all(&rec).unwrap();
        let lines: Vec<String> = (0..50).map(|i| format!(r#"{{"dir":"out","type":"output","seq":{i},"text":"第 {i} 段"}}"#)).collect();
        std::fs::write(rec.join("D-0001.jsonl"), lines.join("\n") + "\nnot json\n").unwrap();
        let all = history(dir.path(), "D-0001", 1 << 20).unwrap();
        assert_eq!(all.len(), 50);
        let tail = history(dir.path(), "D-0001", 200).unwrap();
        assert!(!tail.is_empty() && tail.len() < 5);
        assert_eq!(tail.last().unwrap()["seq"], 49);
    }

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn only_changes_drafts_and_candidates_can_be_discussed() {
        assert_eq!(start_args("CAND-0001", false).unwrap(), s(&["discuss", "CAND-0001", "--json"]));
        assert_eq!(start_args("D-0001", false).unwrap(), s(&["discuss", "D-0001", "--json"]));
        assert_eq!(start_args("CHG-0002", true).unwrap(), s(&["discuss", "CHG-0002", "--new", "--json"]));
        for bad in ["SIG-0001", "Q-1", "--new", "D-0001 --check", "d-0001", "", "CHG-", "../x"] {
            assert_eq!(start_args(bad, false).unwrap_err().kind, "not_allowed", "{bad}");
        }
    }

    #[test]
    fn a_message_is_one_json_string_and_cannot_become_another_type() {
        let line = message_line("  先确认范围\n\"}{\"type\":\"end\"}  ", Some("m1")).unwrap();
        assert!(!line.contains('\n'));
        let v: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(v["type"], "message");
        assert_eq!(v["id"], "m1");
        assert_eq!(v["text"], "先确认范围\n\"}{\"type\":\"end\"}");
        assert!(message_line("  ", None).is_err());
        assert!(message_line("a\u{7}b", None).is_err());
        assert!(message_line("ok", Some("bad id")).is_err());
        assert!(message_line(&"字".repeat(MAX_MESSAGE + 1), None).is_err());
        assert!(message_line(&"字".repeat(MAX_MESSAGE), None).is_ok());
    }

    #[test]
    fn silence_limit_follows_the_engines_own_limits() {
        assert_eq!(silence_after_open(&json!({"turn_minutes": 15, "idle_minutes": 60})), Duration::from_secs(65 * 60));
        assert_eq!(silence_after_open(&json!({"turn_minutes": 90, "idle_minutes": 30.0})), Duration::from_secs(95 * 60));
        assert_eq!(silence_after_open(&json!({})), Duration::from_secs(65 * 60));
    }

    // 用 /bin/sh 扮演 aipm discuss：读标准输入，一行一个 JSON 地回
    fn fake(script: &str) -> EngineCommand {
        EngineCommand { program: "/bin/sh".into(), args: s(&["-c", script, "sh"]), env: vec![], source: "test" }
    }

    struct Collected {
        rx: mpsc::Receiver<DiscussEvent>,
    }

    impl Collected {
        fn next(&self) -> DiscussEvent {
            self.rx.recv_timeout(Duration::from_secs(10)).expect("等不到下一行")
        }
        fn until_exit(&self) -> (Vec<DiscussEvent>, DiscussEvent) {
            let mut seen = vec![];
            loop {
                let e = self.next();
                if matches!(e, DiscussEvent::Exit { .. }) {
                    return (seen, e);
                }
                seen.push(e);
            }
        }
    }

    fn start(script: &str, target: &str, fresh: bool, timeout: Duration) -> (Discussion, Collected, crate::testdir::TempDir) {
        let dir = crate::testdir::TempDir::new();
        let (tx, rx) = mpsc::channel();
        let tx = Mutex::new(tx);
        let d = Discussion::start_with(&fake(script), dir.path(), target, fresh, None, timeout, move |e| {
            let _ = tx.lock().unwrap().send(e);
        })
        .unwrap();
        (d, Collected { rx }, dir)
    }

    const ECHO: &str = r#"
printf '{"type":"opened","args":"%s","turn_minutes":15,"idle_minutes":60}\n' "$*"
echo 'not json'
while IFS= read -r line; do
  case "$line" in
    *'"type":"end"'*) printf '{"type":"closed","reason":"end"}\n'; exit 0;;
    *) printf '{"type":"echo","got":%s}\n' "$line";;
  esac
done
printf '{"type":"closed","reason":"eof"}\n'
"#;

    #[test]
    fn streams_lines_sends_messages_and_ends() {
        let (d, c, _dir) = start(ECHO, "D-0001", true, START_TIMEOUT);
        match c.next() {
            DiscussEvent::Line { line } => {
                assert_eq!(line["type"], "opened");
                assert_eq!(line["args"], "discuss D-0001 --new --json");
            }
            e => panic!("{e:?}"),
        }
        assert_eq!(c.next(), DiscussEvent::Raw { text: "not json".into() });
        d.send("你好 $(rm -rf x)", Some("m1")).unwrap();
        match c.next() {
            DiscussEvent::Line { line } => assert_eq!(line["got"], json!({"type": "message", "text": "你好 $(rm -rf x)", "id": "m1"})),
            e => panic!("{e:?}"),
        }
        d.interrupt().unwrap();
        match c.next() {
            DiscussEvent::Line { line } => assert_eq!(line["got"]["type"], "interrupt"),
            e => panic!("{e:?}"),
        }
        d.end();
        let (seen, exit) = c.until_exit();
        assert!(matches!(&seen[..], [DiscussEvent::Line { line }] if line["reason"] == "end"), "{seen:?}");
        assert_eq!(exit, DiscussEvent::Exit { exit_code: Some(0), stderr: String::new(), reason: "stopped".into() });
        assert!(!d.running());
        assert!(d.send("还在吗", None).is_err());
    }

    #[test]
    fn a_long_message_and_a_flood_of_output_both_get_through() {
        // 引擎先输出很多行、再读标准输入：一条 20 万字的消息（贴进来的文档）照样发得出去，输出一行不少
        let script = r#"i=0; while [ $i -lt 3000 ]; do echo "{\"type\":\"output\",\"seq\":$i}"; i=$((i+1)); done
IFS= read -r line; printf '{"type":"got","bytes":%s}\n' "${#line}"; IFS= read -r line"#;
        let (d, c, _dir) = start(script, "D-0001", false, START_TIMEOUT);
        let long = "字".repeat(MAX_MESSAGE);
        d.send(&long, None).unwrap();
        let mut outputs = 0;
        loop {
            match c.next() {
                DiscussEvent::Line { line } if line["type"] == "output" => outputs += 1,
                DiscussEvent::Line { line } if line["type"] == "got" => {
                    assert!(line["bytes"].as_u64().unwrap() > (MAX_MESSAGE as u64));
                    break;
                }
                e => panic!("{e:?}"),
            }
        }
        assert_eq!(outputs, 3000);
        d.end();
        let (_, exit) = c.until_exit();
        assert!(matches!(exit, DiscussEvent::Exit { exit_code: Some(0), .. }), "{exit:?}");
    }

    #[test]
    fn refusal_comes_through_and_the_process_exits_by_itself() {
        let (_d, c, _dir) = start(r#"echo '{"type":"refused","reason":"讨论开着"}'; echo '错误：x' >&2; exit 2"#, "CHG-0002", false, START_TIMEOUT);
        let (seen, exit) = c.until_exit();
        assert!(matches!(&seen[..], [DiscussEvent::Line { line }] if line["reason"] == "讨论开着"));
        assert_eq!(exit, DiscussEvent::Exit { exit_code: Some(2), stderr: "错误：x".into(), reason: "exited".into() });
    }

    #[test]
    fn dropping_the_discussion_asks_the_engine_to_end() {
        let dir = crate::testdir::TempDir::new();
        let marker = dir.path().join("ended");
        let script = format!(r#"echo '{{"type":"opened"}}'; while IFS= read -r line; do case "$line" in *end*) touch {}; exit 0;; esac; done"#, marker.display());
        let (tx, rx) = mpsc::channel();
        let tx = Mutex::new(tx);
        let d = Discussion::start(&fake(&script), dir.path(), "D-0001", false, None, move |e| {
            let _ = tx.lock().unwrap().send(e);
        })
        .unwrap();
        assert!(matches!(rx.recv_timeout(Duration::from_secs(10)).unwrap(), DiscussEvent::Line { .. }));
        drop(d);
        loop {
            if let DiscussEvent::Exit { reason, .. } = rx.recv_timeout(Duration::from_secs(10)).unwrap() {
                assert_eq!(reason, "stopped");
                break;
            }
        }
        assert!(marker.exists());
    }

    #[test]
    fn a_silent_engine_is_asked_to_end_then_stopped() {
        // 打开之前一直没有输出：到了时限先发 end；这个假引擎理会 end，于是自己退出
        let (_d, c, _dir) = start(r#"while IFS= read -r line; do case "$line" in *end*) exit 0;; esac; done"#, "D-0001", false, Duration::from_millis(300));
        let (_, exit) = c.until_exit();
        assert_eq!(exit, DiscussEvent::Exit { exit_code: Some(0), stderr: String::new(), reason: "timeout".into() });
    }

    #[test]
    fn the_signing_key_never_reaches_the_discussion() {
        let dir = crate::testdir::TempDir::new();
        let (tx, rx) = mpsc::channel();
        let tx = Mutex::new(tx);
        let mut cmd = fake(r#"printf '{"type":"env","key":"%s"}\n' "${AIPM_SIGNING_KEY:-none}""#);
        cmd.env.push((engine::SIGNING_KEY_ENV.into(), "/home/me/.ssh/id_ed25519".into()));
        let _d = Discussion::start(&cmd, dir.path(), "D-0001", false, None, move |e| {
            let _ = tx.lock().unwrap().send(e);
        })
        .unwrap();
        match rx.recv_timeout(Duration::from_secs(10)).unwrap() {
            DiscussEvent::Line { line } => assert_eq!(line["key"], "none"),
            e => panic!("{e:?}"),
        }
    }

    #[test]
    fn the_claude_token_goes_into_the_environment_of_that_process_only() {
        let dir = crate::testdir::TempDir::new();
        let (tx, rx) = mpsc::channel();
        let tx = Mutex::new(tx);
        let cmd = fake(r#"printf '{"type":"env","token":"%s","args":"%s"}\n' "${CLAUDE_CODE_OAUTH_TOKEN:-none}" "$*""#);
        let _d = Discussion::start(&cmd, dir.path(), "D-0001", false, Some("sk-ant-oat01-for-this-one"), move |e| {
            let _ = tx.lock().unwrap().send(e);
        })
        .unwrap();
        match rx.recv_timeout(Duration::from_secs(30)).unwrap() {
            DiscussEvent::Line { line } => {
                assert_eq!(line["token"], "sk-ant-oat01-for-this-one");
                assert_eq!(line["args"], "discuss D-0001 --json"); // 不在参数里
            }
            e => panic!("{e:?}"),
        }
        assert_ne!(std::env::var(keychain::TOKEN_ENV).ok().as_deref(), Some("sk-ant-oat01-for-this-one"));
    }

    #[test]
    fn refused_targets_never_start_the_engine() {
        let dir = crate::testdir::TempDir::new();
        let marker = dir.path().join("ran");
        let r = Discussion::start(&fake(&format!("touch {}", marker.display())), dir.path(), "SIG-0001", false, None, |_| {});
        assert_eq!(r.err().unwrap().kind, "not_allowed");
        assert!(!marker.exists());
    }

    // 在一个真实项目上照工作台的写法开一次讨论（客户端的参数、标准输入的每一行都和界面一样），打印每个事件：
    // WORKBENCH_TEST_PROJECT=<项目> WORKBENCH_DISCUSS_TARGET=D-0001 WORKBENCH_DISCUSS_SAY=<一句话> [WORKBENCH_DISCUSS_FRESH=1]
    //   cargo test -- --ignored --nocapture discuss_on_a_project
    // 发一句话，等这一轮结束（turn_done），再“结束讨论”。WORKBENCH_DISCUSS_INTERRUPT=1 时收到第一段输出就“停下这一轮”。
    #[test]
    #[ignore]
    fn discuss_on_a_project() {
        let project = std::env::var("WORKBENCH_TEST_PROJECT").expect("设置 WORKBENCH_TEST_PROJECT");
        let target = std::env::var("WORKBENCH_DISCUSS_TARGET").expect("设置 WORKBENCH_DISCUSS_TARGET");
        let words = std::env::var("WORKBENCH_DISCUSS_SAY").unwrap_or_else(|_| "你好".into());
        let fresh = std::env::var("WORKBENCH_DISCUSS_FRESH").is_ok();
        let interrupt = std::env::var("WORKBENCH_DISCUSS_INTERRUPT").is_ok();
        let dir = engine::check_project(&project).unwrap();
        let cmd = EngineCommand::dev_default();
        let (tx, rx) = mpsc::channel();
        let tx = Mutex::new(tx);
        let started = Instant::now();
        let d = Discussion::start(&cmd, &dir, &target, fresh, None, move |e| {
            let _ = tx.lock().unwrap().send(e);
        })
        .unwrap();
        println!("== {:?}", start_args(&target, fresh).unwrap());
        d.send(&words, Some("c1")).unwrap();
        let mut interrupted = false;
        loop {
            let e = rx.recv_timeout(Duration::from_secs(600)).expect("10 分钟没有输出");
            let t = started.elapsed().as_secs_f32();
            match &e {
                DiscussEvent::Line { line } => {
                    let kind = line["type"].as_str().unwrap_or("");
                    let mut short = line.clone();
                    if let Some(o) = short.as_object_mut() {
                        o.remove("data");
                    }
                    println!("{t:6.1}s {kind}: {}", engine::tail(&short.to_string(), 600));
                    if kind == "output" && interrupt && !interrupted {
                        interrupted = true;
                        d.interrupt().unwrap();
                        println!("{t:6.1}s >> interrupt");
                    }
                    if kind == "turn_done" {
                        d.end();
                        println!("{t:6.1}s >> end");
                    }
                }
                DiscussEvent::Raw { text } => println!("{t:6.1}s raw: {text}"),
                DiscussEvent::Exit { .. } => {
                    println!("{t:6.1}s exit: {e:?}");
                    break;
                }
            }
        }
        assert!(!d.running());
    }
}
