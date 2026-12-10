//! AIPM 工作台的命令层。界面只能通过这里的命令碰到本机：
//! - `engine_run`：运行白名单里的只读 aipm 命令（core/src/engine.rs 的 READ_ONLY）
//! - `engine_act`：运行白名单里的写命令（批准、退回、回答、裁决、暂缓、恢复、退回、废弃……，engine.rs 的 WRITE）
//! - `read_project_file`：读项目里的文档（core/src/files.rs）
//! - `open_project`、`recent_projects`、`forget_project`、`pick_project_folder`：项目选择（core/src/recent.rs）
//! - `watch_project`、`unwatch_project`：监听引擎状态的变化，发 `project-changed` 事件（watch.rs，规则在 core/src/watch.rs）
//! - `signing_key_info`、`set_signing_key`、`inspect_signing_key`、`pick_key_file`：签名用的密钥（core/src/keys.rs、settings.rs）
//! - `connect_project`：接入项目时自动做的那一串，返回停在哪里、为什么（core/src/connect.rs）
//! - `prepare_signing`：准备签名身份，没有密钥时生成工作台自己的、项目没有审批人时登记（core/src/identity.rs）
//! - `schedule_plan`、`schedule_status`、`schedule_install`、`schedule_remove`：调度器的定时任务（core/src/schedule.rs）
//! - `discuss_start`、`discuss_send`、`discuss_interrupt`、`discuss_end`、`discuss_list`、`discuss_history`：和 AI 讨论
//!   （`aipm discuss` 一直开着，输出一行一行地作为 `discuss-event` 事件发给界面；core/src/discuss.rs）
//! - `claude_info`、`claude_prepare`：找 claude、给出推荐的 agents.command（core/src/claude.rs）
//! - `claude_setup_in_terminal`：打开终端运行 `claude setup-token`（命令层自己写的脚本，不接受界面传来的命令）
//! - `claude_token_status`、`claude_token_save`、`claude_token_delete`：Claude 登录令牌存进、删出钥匙串（core/src/keychain.rs）。
//!   没有把令牌交给界面的命令：界面只知道存了没有
//! - `pick_requirement_file`：选一份已有的需求文档，读出文字（新建需求时交给 AI 整理）
//!
//! 客户端启动的每个引擎进程，PATH 最前面都是启动脚本 aipm 所在的目录（和定时任务一样）；开讨论之前先写好这个启动脚本，
//! 这样引擎启动的 AI 会话在 Bash 里、hook 里都找得到 aipm。
//!
//! 规则和测试都在 core 这个包里（不依赖 Tauri）；这里只做转接。
//!
//! 客户端自己只存最近打开的项目、窗口状态、自己的设置（签名密钥的路径，settings.json）和自动接入做过的两件事（connect.json）；定时任务的 plist 是它装的
//! （docs/design/03-workbench.md 1.2、第 2 节）。

mod watch;

use aipm_workbench_core::engine::{self, EngineCommand, EngineError};
use aipm_workbench_core::discuss::{self, DiscussEvent, Discussion};
use aipm_workbench_core::{claude, connect, files, identity, keychain, keys, recent, schedule, settings};
use std::collections::HashMap;
use serde::Serialize;
use serde_json::Value;
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};
use tauri::{AppHandle, Emitter, Manager, State};
use tauri_plugin_dialog::DialogExt;

/// 现在监听的项目（同一时间只有一个窗口、一个项目）。编号用来区分新旧两次监听：旧的取消不会把新的也停掉。
#[derive(Default)]
struct Watching(Mutex<(u64, Option<watch::ProjectWatch>)>);

#[derive(Clone, Serialize)]
struct Changed {
    project: String,
}

fn engine_command() -> Result<EngineCommand, EngineError> {
    EngineCommand::resolve().map_err(|e| EngineError::new("config", e))
}

fn signing_env() -> Option<String> {
    std::env::var(engine::SIGNING_KEY_ENV).ok()
}

/// 运行引擎用的命令：设置里选了签名密钥、环境变量和引擎命令里又都没有时，作为 AIPM_SIGNING_KEY 交给引擎。
/// PATH 最前面放启动脚本 aipm 所在的目录。
fn engine_for(app: &AppHandle) -> Result<EngineCommand, EngineError> {
    let stored = settings::load(&config_dir(app)?).signing_key;
    let mut cmd = engine_command()?.with_signing_key(signing_env().as_deref(), stored.as_deref());
    if let Some(h) = home(app) {
        cmd = cmd.with_path_first(&schedule::shim_dir(&h), std::env::var("PATH").ok().as_deref());
    }
    Ok(cmd)
}

async fn run_blocking(app: &AppHandle, project: String, args: Vec<String>) -> Result<Value, EngineError> {
    let cmd = engine_for(app)?;
    let dir = engine::check_project(&project)?;
    tauri::async_runtime::spawn_blocking(move || engine::run(&cmd, &dir, &args, engine::TIMEOUT))
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

#[tauri::command]
async fn engine_run(app: AppHandle, project: String, args: Vec<String>) -> Result<Value, EngineError> {
    run_blocking(&app, project, args).await
}

/// 写命令：参数按 WRITE 里的写法核对，时限见 engine::write_timeout；发布和回滚没有时限、和客户端脱开（engine::is_release）。
/// 在后台线程里等，界面不卡。
#[tauri::command]
async fn engine_act(app: AppHandle, project: String, args: Vec<String>) -> Result<engine::ActOutcome, EngineError> {
    let cmd = engine_for(&app)?;
    let dir = engine::check_project(&project)?;
    tauri::async_runtime::spawn_blocking(move || engine::act(&cmd, &dir, &args, engine::write_timeout(&args)))
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

#[tauri::command]
fn engine_command_text() -> Result<String, EngineError> {
    Ok(engine_command()?.describe())
}

#[tauri::command]
async fn read_project_file(project: String, rel: String) -> Result<Option<String>, EngineError> {
    let dir = engine::check_project(&project)?;
    tauri::async_runtime::spawn_blocking(move || files::read_project_file(&dir, &rel))
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
        .map_err(|e| EngineError::new("read", e))
}

fn config_dir(app: &AppHandle) -> Result<PathBuf, EngineError> {
    app.path().app_config_dir().map_err(|e| EngineError::new("config", e.to_string()))
}

fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

/// 打开一个项目：规范化路径，用只读的 `aipm inbox` 核对它是 AIPM 项目，通过了才记进最近打开的项目。
#[tauri::command]
async fn open_project(app: AppHandle, path: String) -> Result<String, EngineError> {
    let canonical = std::fs::canonicalize(&path)
        .map_err(|e| EngineError::new("bad_project", format!("找不到项目目录 {path}：{e}")))?
        .to_string_lossy()
        .into_owned();
    run_blocking(&app, canonical.clone(), vec!["inbox".into()]).await?;
    let dir = config_dir(&app)?;
    let list = recent::remember(recent::load(&dir), &canonical, now());
    recent::save(&dir, &list).map_err(|e| EngineError::new("config", e))?;
    Ok(canonical)
}

#[tauri::command]
fn recent_projects(app: AppHandle) -> Result<Vec<recent::Recent>, EngineError> {
    Ok(recent::load(&config_dir(&app)?))
}

#[tauri::command]
fn forget_project(app: AppHandle, path: String) -> Result<Vec<recent::Recent>, EngineError> {
    let dir = config_dir(&app)?;
    let list = recent::forget(recent::load(&dir), &path);
    recent::save(&dir, &list).map_err(|e| EngineError::new("config", e))?;
    Ok(list)
}

#[tauri::command]
async fn pick_project_folder(app: AppHandle) -> Result<Option<String>, EngineError> {
    let picked = tauri::async_runtime::spawn_blocking(move || app.dialog().file().set_title("打开项目").blocking_pick_folder())
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?;
    Ok(picked.and_then(|p| p.into_path().ok()).map(|p| p.to_string_lossy().into_owned()))
}

/// 接入（或者接着做完）这个项目：能自动做的都做了，返回停在哪里、为什么。skip_token：没有令牌也先进主窗口。
#[tauri::command]
async fn connect_project(app: AppHandle, project: String, skip_token: bool) -> Result<connect::Outcome, EngineError> {
    let cmd = engine_command()?;
    let dir = engine::check_project(&project)?;
    let config = config_dir(&app)?;
    let home = home(&app).ok_or_else(|| EngineError::new("config", "找不到家目录"))?;
    tauri::async_runtime::spawn_blocking(move || {
        let keys = keychain::supported().then(keychain::Keychain::system);
        let launchctl = if schedule::supported() { Some(launchctl()?) } else { None };
        let (env_key, path_env) = (signing_env(), std::env::var("PATH").ok());
        let at = connect::Places {
            home: &home,
            config: &config,
            env_key: env_key.as_deref(),
            path_env: path_env.as_deref(),
            has_token: &|| keychain::available(&cmd, keys.as_ref()),
            launchctl: launchctl.as_ref(),
        };
        connect::connect(&cmd, &dir, &at, skip_token)
    })
    .await
    .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

/// 一个目录的规范路径（接入项目时，定时任务和最近的项目都用它）。
#[tauri::command]
fn canonical_path(path: String) -> Result<String, EngineError> {
    std::fs::canonicalize(&path)
        .map(|p| p.to_string_lossy().into_owned())
        .map_err(|e| EngineError::new("bad_project", format!("找不到目录 {path}：{e}")))
}

// ---------- 签名密钥 ----------

fn home(app: &AppHandle) -> Option<PathBuf> {
    app.path().home_dir().ok()
}

#[derive(Serialize)]
struct SigningKeyInfo {
    /// 写命令现在用的密钥（路径）和它从哪里来：env、engine、settings、none
    #[serde(flatten)]
    current: engine::SigningKey,
    /// 设置里存的（环境变量优先时它不生效，但照样显示）
    stored: Option<String>,
}

#[tauri::command]
fn signing_key_info(app: AppHandle) -> Result<SigningKeyInfo, EngineError> {
    let stored = settings::load(&config_dir(&app)?).signing_key;
    let current = engine::signing_key(signing_env().as_deref(), &engine_command()?, stored.as_deref());
    Ok(SigningKeyInfo { current, stored })
}

/// 读选中的密钥旁边的公钥（不读私钥）。
#[tauri::command]
fn inspect_signing_key(app: AppHandle, path: String) -> Result<keys::KeyInfo, EngineError> {
    keys::inspect(&path, home(&app).as_deref()).map_err(|e| EngineError::new("key", e))
}

/// 存下签名密钥的路径（只存路径）；null 清掉。存之前核对旁边有公钥。
#[tauri::command]
fn set_signing_key(app: AppHandle, path: Option<String>) -> Result<SigningKeyInfo, EngineError> {
    let dir = config_dir(&app)?;
    let mut s = settings::load(&dir);
    s.signing_key = match path {
        Some(p) => Some(keys::inspect(&p, home(&app).as_deref()).map_err(|e| EngineError::new("key", e))?.key_path),
        None => None,
    };
    settings::save(&dir, &s).map_err(|e| EngineError::new("config", e))?;
    signing_key_info(app)
}

/// 准备签名身份（接入之后、打开还没有审批人的项目时自动运行；join：人点了“把我加为审批人”）。只准备，不签任何东西。
#[tauri::command]
async fn prepare_signing(app: AppHandle, project: String, join: bool) -> Result<identity::Identity, EngineError> {
    let cmd = engine_command()?;
    let dir = engine::check_project(&project)?;
    let config = config_dir(&app)?;
    let home = home(&app).ok_or_else(|| EngineError::new("identity", "找不到家目录"))?;
    tauri::async_runtime::spawn_blocking(move || {
        let env_key = signing_env();
        let _lock = connect::lock(&config)?; // 不和自动接入同时改 aipm.yaml
        identity::prepare(&cmd, &dir, &identity::Places { home: &home, config: &config, env_key: env_key.as_deref() }, join)
    })
    .await
    .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

#[tauri::command]
async fn pick_key_file(app: AppHandle) -> Result<Option<String>, EngineError> {
    let start = home(&app).map(|h| h.join(".ssh"));
    let picked = tauri::async_runtime::spawn_blocking(move || {
        let mut d = app.dialog().file().set_title("选签名用的 SSH 密钥（私钥文件，或 ssh-agent 里的密钥的 .pub）");
        if let Some(dir) = start.filter(|d| d.is_dir()) {
            d = d.set_directory(dir);
        }
        d.blocking_pick_file()
    })
    .await
    .map_err(|e| EngineError::new("spawn", e.to_string()))?;
    Ok(picked.and_then(|p| p.into_path().ok()).map(|p| p.to_string_lossy().into_owned()))
}

// ---------- 调度器的定时任务 ----------

fn schedule_plan_for(app: &AppHandle, project: &str) -> Result<schedule::Plan, EngineError> {
    let dir = engine::check_project(project)?;
    let dir = std::fs::canonicalize(&dir).unwrap_or(dir);
    let home = home(app).ok_or_else(|| EngineError::new("config", "找不到家目录"))?;
    Ok(schedule::plan(&engine_command()?, &dir, &home))
}

fn launchctl() -> Result<schedule::Launchctl, EngineError> {
    schedule::Launchctl::system().map_err(|e| EngineError::new("schedule", e))
}

/// 要装的定时任务（装之前给人看）。
#[tauri::command]
fn schedule_plan(app: AppHandle, project: String) -> Result<schedule::Plan, EngineError> {
    schedule_plan_for(&app, &project)
}

#[tauri::command]
async fn schedule_status(app: AppHandle, project: String) -> Result<schedule::Status, EngineError> {
    let plan = schedule_plan_for(&app, &project)?;
    if !schedule::supported() {
        return Ok(schedule::unsupported(&plan));
    }
    tauri::async_runtime::spawn_blocking(move || launchctl()?.query(&plan).map_err(|e| EngineError::new("schedule", e)))
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

#[tauri::command]
async fn schedule_install(app: AppHandle, project: String) -> Result<schedule::Status, EngineError> {
    let plan = schedule_plan_for(&app, &project)?;
    if !schedule::supported() {
        return Err(EngineError::new("schedule", schedule::unsupported(&plan).text));
    }
    tauri::async_runtime::spawn_blocking(move || launchctl()?.install(&plan).map_err(|e| EngineError::new("schedule", e)))
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

#[tauri::command]
async fn schedule_remove(app: AppHandle, project: String) -> Result<schedule::Status, EngineError> {
    let plan = schedule_plan_for(&app, &project)?;
    if !schedule::supported() {
        return Err(EngineError::new("schedule", schedule::unsupported(&plan).text));
    }
    let config = config_dir(&app)?;
    tauri::async_runtime::spawn_blocking(move || {
        connect::schedule_removed(&config, std::path::Path::new(&plan.project))?; // 先记下：以后打开项目不自动装回去
        launchctl()?.remove(&plan).map_err(|e| EngineError::new("schedule", e))
    })
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

// ---------- 和 AI 讨论 ----------

struct Live {
    project: String,
    target: String,
    discussion: Discussion,
}

/// 开着的讨论，按界面给的编号（界面先订阅事件、再开讨论，所以编号由界面定）。
#[derive(Default)]
struct Discussions(Mutex<HashMap<String, Live>>);

#[derive(Clone, Serialize)]
struct DiscussMessage {
    token: String,
    project: String,
    target: String,
    #[serde(flatten)]
    event: DiscussEvent,
}

#[derive(Serialize)]
struct DiscussStarted {
    token: String,
    /// 这个对象已经有一个开着的讨论（界面重新加载过）：没有新开，接着用它
    reused: bool,
}

fn check_token(token: &str) -> Result<(), EngineError> {
    if token.is_empty() || token.len() > 64 || !token.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_') {
        return Err(EngineError::new("not_allowed", format!("讨论的编号不对：{token}")));
    }
    Ok(())
}

/// 开讨论：`aipm discuss <对象> [--new] --json`。同一个项目、同一个对象已经开着一个时（界面重新加载过）接着用那个。
/// 引擎拒绝（讨论开着别处、这个阶段不能讨论、命令没有 hook……）时，refused 那一行和退出都作为事件发出去。
#[tauri::command]
async fn discuss_start(
    app: AppHandle,
    state: State<'_, Discussions>,
    project: String,
    target: String,
    fresh: bool,
    token: String,
) -> Result<DiscussStarted, EngineError> {
    check_token(&token)?;
    discuss::start_args(&target, fresh)?;
    let dir = engine::check_project(&project)?;
    // Claude 登录令牌：工作台的环境里没有时从钥匙串读，只给这个讨论的进程。在拿锁之前、后台线程里读（钥匙串可能要人点“允许”）。
    // 已经开着的（下面接着用那个）不用读
    let open = state.0.lock().unwrap().values().any(|l| l.project == project && l.target == target && l.discussion.running());
    let claude_token = if open || !keychain::supported() {
        None
    } else {
        let cmd = engine_command()?;
        tauri::async_runtime::spawn_blocking(move || keychain::for_discussion(keychain::in_env(), &cmd, &keychain::Keychain::system()))
            .await
            .map_err(|e| EngineError::new("spawn", e.to_string()))?
    };
    let mut map = state.0.lock().unwrap();
    map.retain(|_, l| l.discussion.running());
    if let Some((t, _)) = map.iter().find(|(_, l)| l.project == project && l.target == target) {
        if !fresh {
            return Ok(DiscussStarted { token: t.clone(), reused: true });
        }
        return Err(EngineError::new("busy", format!("{target} 的讨论还开着：先结束它，再重新开")));
    }
    if map.contains_key(&token) {
        return Err(EngineError::new("busy", "这个讨论编号已经用过了"));
    }
    // 引擎启动的会话要在 PATH 上找到 aipm（hook、会话里的命令）：启动脚本没有或者过时了就先写好
    let h = home(&app).ok_or_else(|| EngineError::new("config", "找不到家目录"))?;
    schedule::ensure_shim(&engine_command()?, &h).map_err(|e| EngineError::new("config", e))?;
    // 讨论不签名：不带人的签名密钥（设置里选的、引擎命令里写的都不带）；PATH 最前面是启动脚本的目录
    let cmd = engine_command()?
        .without_aipm_env()
        .with_path_first(&schedule::shim_dir(&h), std::env::var("PATH").ok().as_deref());
    let emitter = app.clone();
    let (tk, pj, tg) = (token.clone(), project.clone(), target.clone());
    let discussion = Discussion::start(&cmd, &dir, &target, fresh, claude_token.as_deref(), move |event| {
        let _ = emitter.emit("discuss-event", DiscussMessage { token: tk.clone(), project: pj.clone(), target: tg.clone(), event });
    })?;
    map.insert(token.clone(), Live { project, target, discussion });
    Ok(DiscussStarted { token, reused: false })
}

fn with_live<T>(state: &State<'_, Discussions>, token: &str, f: impl FnOnce(&Discussion) -> Result<T, String>) -> Result<T, EngineError> {
    let map = state.0.lock().unwrap();
    let live = map.get(token).ok_or_else(|| EngineError::new("gone", "这次讨论已经结束了"))?;
    f(&live.discussion).map_err(|e| EngineError::new("gone", e))
}

/// 说一句话（引擎排队：一轮进行中发的，这一轮结束后发出）。
#[tauri::command]
fn discuss_send(state: State<'_, Discussions>, token: String, text: String, id: Option<String>) -> Result<(), EngineError> {
    if let Err(e) = discuss::message_line(&text, id.as_deref()) {
        return Err(EngineError::new("not_allowed", e));
    }
    with_live(&state, &token, |d| d.send(&text, id.as_deref()))
}

#[tauri::command]
fn discuss_interrupt(state: State<'_, Discussions>, token: String) -> Result<(), EngineError> {
    with_live(&state, &token, |d| d.interrupt())
}

/// 结束讨论。已经结束了的不算错。
#[tauri::command]
fn discuss_end(state: State<'_, Discussions>, token: String) {
    if let Some(live) = state.0.lock().unwrap().get(&token) {
        live.discussion.end();
    }
}

#[derive(Serialize)]
struct LiveInfo {
    token: String,
    project: String,
    target: String,
}

/// 客户端开着的讨论（界面重新加载后接上）。
#[tauri::command]
fn discuss_list(state: State<'_, Discussions>) -> Vec<LiveInfo> {
    let mut map = state.0.lock().unwrap();
    map.retain(|_, l| l.discussion.running());
    map.iter()
        .map(|(t, l)| LiveInfo { token: t.clone(), project: l.project.clone(), target: l.target.clone() })
        .collect()
}

/// 引擎的讨论记录的最后一段（2 MB 以内）：重开窗格时补上之前说过的话。
#[tauri::command]
async fn discuss_history(project: String, target: String) -> Result<Vec<Value>, EngineError> {
    let dir = engine::check_project(&project)?;
    tauri::async_runtime::spawn_blocking(move || discuss::history(&dir, &target, 2 * 1024 * 1024))
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

// ---------- Claude Code 的启动命令 ----------

#[tauri::command]
fn claude_info(app: AppHandle) -> Result<claude::ClaudeInfo, EngineError> {
    let h = home(&app).ok_or_else(|| EngineError::new("config", "找不到家目录"))?;
    Ok(claude::info(std::env::var("PATH").ok().as_deref(), &h))
}

/// 用推荐的命令之前：要用启动脚本的先写好它。返回写好之后的情况（命令照旧由界面用 `config set agents.command` 写进项目）。
#[tauri::command]
fn claude_prepare(app: AppHandle) -> Result<claude::ClaudeInfo, EngineError> {
    let info = claude_info(app.clone())?;
    claude::prepare(&info).map_err(|e| EngineError::new("config", e))?;
    claude_info(app)
}

/// 在终端里运行 `claude setup-token`：写好固定内容的 .command 脚本，用系统的 open 打开它。
#[tauri::command]
async fn claude_setup_in_terminal(app: AppHandle) -> Result<(), EngineError> {
    let err = |e: String| EngineError::new("terminal", format!("打不开终端：{e}。把上面那条命令复制到自己的终端里运行"));
    if !cfg!(target_os = "macos") {
        return Err(err("现在只支持 macOS".into()));
    }
    let h = home(&app).ok_or_else(|| err("找不到家目录".into()))?;
    let script = claude::write_terminal_script(&claude_info(app)?, &h).map_err(err)?;
    let out = tauri::async_runtime::spawn_blocking(move || std::process::Command::new("/usr/bin/open").arg(script).output())
        .await
        .map_err(|e| err(e.to_string()))?
        .map_err(|e| err(e.to_string()))?;
    if out.status.success() { Ok(()) } else { Err(err(String::from_utf8_lossy(&out.stderr).trim().to_string())) }
}

// ---------- Claude 登录令牌（钥匙串） ----------

async fn with_keychain(
    f: impl FnOnce(&keychain::Keychain) -> Result<(), String> + Send + 'static,
) -> Result<keychain::TokenStatus, EngineError> {
    tauri::async_runtime::spawn_blocking(move || {
        let k = keychain::Keychain::system();
        f(&k).map(|()| k.status()).map_err(|e| EngineError::new("keychain", e))
    })
    .await
    .map_err(|_| EngineError::new("spawn", "钥匙串的操作没有做完"))?
}

/// 存了没有（不取出令牌）。
#[tauri::command]
async fn claude_token_status() -> Result<keychain::TokenStatus, EngineError> {
    if !keychain::supported() {
        return Ok(keychain::unsupported());
    }
    with_keychain(|_| Ok(())).await
}

#[tauri::command]
async fn claude_token_save(token: String) -> Result<keychain::TokenStatus, EngineError> {
    if !keychain::supported() {
        return Err(EngineError::new("keychain", keychain::unsupported().problem.unwrap_or_default()));
    }
    with_keychain(move |k| k.save(&token)).await
}

#[tauri::command]
async fn claude_token_delete() -> Result<keychain::TokenStatus, EngineError> {
    if !keychain::supported() {
        return Err(EngineError::new("keychain", keychain::unsupported().problem.unwrap_or_default()));
    }
    with_keychain(|k| k.delete()).await
}

#[derive(Serialize)]
struct RequirementFile {
    name: String,
    text: String,
}

/// 选一份已有的需求文档（Markdown、纯文本），读出文字。客户端不存它。
#[tauri::command]
async fn pick_requirement_file(app: AppHandle) -> Result<Option<RequirementFile>, EngineError> {
    let picked = tauri::async_runtime::spawn_blocking(move || {
        app.dialog()
            .file()
            .set_title("选一份已有的需求文档（Markdown 或纯文本）")
            .add_filter("需求文档", &["md", "markdown", "txt"])
            .blocking_pick_file()
    })
    .await
    .map_err(|e| EngineError::new("spawn", e.to_string()))?;
    let Some(path) = picked.and_then(|p| p.into_path().ok()) else { return Ok(None) };
    let (name, text) = files::read_requirement_file(&path).map_err(|e| EngineError::new("read", e))?;
    Ok(Some(RequirementFile { name, text }))
}

#[tauri::command]
fn watch_project(app: AppHandle, state: State<'_, Watching>, project: String) -> Result<u64, EngineError> {
    let dir = engine::check_project(&project)?;
    let emitter = app.clone();
    let name = project.clone();
    let w = watch::start(dir, move || {
        let _ = emitter.emit("project-changed", Changed { project: name.clone() });
    })
    .map_err(|e| EngineError::new("watch", e))?;
    let mut current = state.0.lock().unwrap();
    current.0 += 1;
    current.1 = Some(w); // 换项目时旧的监听随之释放
    Ok(current.0)
}

#[tauri::command]
fn unwatch_project(state: State<'_, Watching>, id: u64) {
    let mut current = state.0.lock().unwrap();
    if current.0 == id {
        current.1 = None;
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_window_state::Builder::default().build())
        .manage(Watching::default())
        .manage(Discussions::default())
        .invoke_handler(tauri::generate_handler![
            engine_run,
            engine_act,
            engine_command_text,
            read_project_file,
            open_project,
            recent_projects,
            forget_project,
            pick_project_folder,
            canonical_path,
            connect_project,
            signing_key_info,
            inspect_signing_key,
            set_signing_key,
            prepare_signing,
            pick_key_file,
            schedule_plan,
            schedule_status,
            schedule_install,
            schedule_remove,
            watch_project,
            unwatch_project,
            discuss_start,
            discuss_send,
            discuss_interrupt,
            discuss_end,
            discuss_list,
            discuss_history,
            claude_info,
            claude_prepare,
            claude_setup_in_terminal,
            claude_token_status,
            claude_token_save,
            claude_token_delete,
            pick_requirement_file
        ])
        .run(tauri::generate_context!())
        .expect("启动工作台失败");
}
