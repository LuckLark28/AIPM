//! 真正的文件监听（notify）。监听哪些目录、哪些变化不算、怎么去抖，规则在 core/src/watch.rs。

use aipm_workbench_core::watch::{relevant, targets, Debounce};
use notify::{RecommendedWatcher, RecursiveMode, Watcher};
use std::collections::BTreeSet;
use std::path::PathBuf;
use std::sync::mpsc::{channel, RecvTimeoutError};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

/// 一个项目的监听。丢掉它就停止监听。
pub struct ProjectWatch {
    _watcher: Arc<Mutex<RecommendedWatcher>>,
}

fn apply(watcher: &mut RecommendedWatcher, have: &mut BTreeSet<(PathBuf, bool)>, want: BTreeSet<(PathBuf, bool)>) {
    for t in have.difference(&want) {
        let _ = watcher.unwatch(&t.0);
    }
    for t in want.difference(have) {
        let mode = if t.1 {
            RecursiveMode::Recursive
        } else {
            RecursiveMode::NonRecursive
        };
        let _ = watcher.watch(&t.0, mode);
    }
    *have = want;
}

pub fn start(root: PathBuf, notify_ui: impl Fn() + Send + 'static) -> Result<ProjectWatch, String> {
    let (tx, rx) = channel::<()>();
    let filter_root = root.clone();
    let watcher = notify::recommended_watcher(move |res: notify::Result<notify::Event>| {
        if let Ok(event) = res {
            if event.paths.is_empty() || event.paths.iter().any(|p| relevant(&filter_root, p)) {
                let _ = tx.send(());
            }
        }
    })
    .map_err(|e| format!("监听不了项目目录：{e}"))?;
    let watcher = Arc::new(Mutex::new(watcher));
    let mut have = BTreeSet::new();
    apply(&mut watcher.lock().unwrap(), &mut have, targets(&root));

    // 后台线程只持有弱引用：ProjectWatch 被丢掉之后监听器释放，通道断开，线程退出
    let weak = Arc::downgrade(&watcher);
    thread::spawn(move || {
        let mut d = Debounce::default();
        loop {
            let timeout = d.wait(Instant::now()).unwrap_or(Duration::from_secs(3600));
            match rx.recv_timeout(timeout) {
                Ok(()) => d.event(Instant::now()),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return,
            }
            if d.pending() && d.due(Instant::now()) {
                d.fire();
                let Some(w) = weak.upgrade() else { return };
                apply(&mut w.lock().unwrap(), &mut have, targets(&root)); // 新出现的变更工作区
                drop(w);
                notify_ui();
            }
        }
    });
    Ok(ProjectWatch { _watcher: watcher })
}
