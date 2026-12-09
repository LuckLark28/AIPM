// 发布版在 Windows 上不弹控制台窗口（这个应用只做 macOS 和 Linux，留着这行是 Tauri 的惯例，不影响别的平台）
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

fn main() {
    aipm_workbench_lib::run()
}
