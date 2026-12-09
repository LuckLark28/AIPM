//! AIPM 工作台的命令层。界面只能通过这里的命令碰到本机：
//! - `engine_run`：运行白名单里的只读 aipm 命令（core/src/engine.rs 的 READ_ONLY）
//! - `engine_act`：运行白名单里的写命令（批准、退回、回答、裁决、暂缓、恢复、退回、废弃……，engine.rs 的 WRITE）
//! - `read_project_file`：读项目里的文档（core/src/files.rs）
//! - `open_project`、`recent_projects`、`forget_project`、`pick_project_folder`：项目选择（core/src/recent.rs）
//! - `watch_project`、`unwatch_project`：监听引擎状态的变化，发 `project-changed` 事件（watch.rs，规则在 core/src/watch.rs）
//!
//! 规则和测试都在 core 这个包里（不依赖 Tauri）；这里只做转接。
//!
//! 客户端自己只存最近打开的项目和窗口状态（docs/design/03-workbench.md 1.2）。

mod watch;

use aipm_workbench_core::engine::{self, EngineCommand, EngineError};
use aipm_workbench_core::{files, recent};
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

async fn run_blocking(project: String, args: Vec<String>) -> Result<Value, EngineError> {
    let cmd = engine_command()?;
    let dir = engine::check_project(&project)?;
    tauri::async_runtime::spawn_blocking(move || engine::run(&cmd, &dir, &args, engine::TIMEOUT))
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?
}

#[tauri::command]
async fn engine_run(project: String, args: Vec<String>) -> Result<Value, EngineError> {
    run_blocking(project, args).await
}

/// 写命令：参数按 WRITE 里的写法核对，时限 5 分钟（engine::WRITE_TIMEOUT）。在后台线程里等，界面不卡。
#[tauri::command]
async fn engine_act(project: String, args: Vec<String>) -> Result<engine::ActOutcome, EngineError> {
    let cmd = engine_command()?;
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
    run_blocking(canonical.clone(), vec!["inbox".into()]).await?;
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
    let picked = tauri::async_runtime::spawn_blocking(move || app.dialog().file().set_title("打开本地项目").blocking_pick_folder())
        .await
        .map_err(|e| EngineError::new("spawn", e.to_string()))?;
    Ok(picked.and_then(|p| p.into_path().ok()).map(|p| p.to_string_lossy().into_owned()))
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
            watch_project,
            unwatch_project
        ])
        .run(tauri::generate_context!())
        .expect("启动工作台失败");
}
