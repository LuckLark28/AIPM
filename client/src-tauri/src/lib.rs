//! AIPM 工作台的命令层。界面只能通过这里的命令碰到本机：
//! - `engine_run`：运行白名单里的只读 aipm 命令（core/src/engine.rs 的 READ_ONLY）
//! - `engine_act`：运行白名单里的写命令（批准、退回、回答、裁决、暂缓、恢复、退回、废弃……，engine.rs 的 WRITE）
//! - `read_project_file`：读项目里的文档（core/src/files.rs）
//! - `open_project`、`recent_projects`、`forget_project`、`pick_project_folder`：项目选择（core/src/recent.rs）
//! - `watch_project`、`unwatch_project`：监听引擎状态的变化，发 `project-changed` 事件（watch.rs，规则在 core/src/watch.rs）
//! - `signing_key_info`、`set_signing_key`、`inspect_signing_key`、`pick_key_file`：签名用的密钥（core/src/keys.rs、settings.rs）
//! - `schedule_plan`、`schedule_status`、`schedule_install`、`schedule_remove`：调度器的定时任务（core/src/schedule.rs）
//!
//! 规则和测试都在 core 这个包里（不依赖 Tauri）；这里只做转接。
//!
//! 客户端自己只存最近打开的项目、窗口状态和自己的设置（签名密钥的路径，settings.json）；定时任务的 plist 是它装的
//! （docs/design/03-workbench.md 1.2、第 2 节）。

mod watch;

use aipm_workbench_core::engine::{self, EngineCommand, EngineError};
use aipm_workbench_core::{files, keys, recent, schedule, settings};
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
fn engine_for(app: &AppHandle) -> Result<EngineCommand, EngineError> {
    let stored = settings::load(&config_dir(app)?).signing_key;
    Ok(engine_command()?.with_signing_key(signing_env().as_deref(), stored.as_deref()))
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

/// 写命令：参数按 WRITE 里的写法核对，时限 5 分钟（engine::WRITE_TIMEOUT）。在后台线程里等，界面不卡。
#[tauri::command]
async fn engine_act(app: AppHandle, project: String, args: Vec<String>) -> Result<engine::ActOutcome, EngineError> {
    let cmd = engine_for(&app)?;
    let dir = engine::check_project(&project)?;
    tauri::async_runtime::spawn_blocking(move || engine::act(&cmd, &dir, &args, engine::WRITE_TIMEOUT))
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
async fn pick_project_folder(app: AppHandle, title: Option<String>) -> Result<Option<String>, EngineError> {
    let title = title.unwrap_or_else(|| "打开本地项目".into());
    let picked = tauri::async_runtime::spawn_blocking(move || app.dialog().file().set_title(title).blocking_pick_folder())
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?;
    Ok(picked.and_then(|p| p.into_path().ok()).map(|p| p.to_string_lossy().into_owned()))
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
    tauri::async_runtime::spawn_blocking(move || launchctl()?.remove(&plan).map_err(|e| EngineError::new("schedule", e)))
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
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
            signing_key_info,
            inspect_signing_key,
            set_signing_key,
            pick_key_file,
            schedule_plan,
            schedule_status,
            schedule_install,
            schedule_remove,
            watch_project,
            unwatch_project
        ])
        .run(tauri::generate_context!())
        .expect("启动工作台失败");
}
