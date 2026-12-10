//! 监听项目里引擎状态的变化，去抖之后通知界面重新读取。
//!
//! 引擎的状态都在仓库里（docs/design/02-engine.md）：
//! - `.aipm/state/`：状态分支的工作区，各变更的 status.yaml、流转记录，引擎自己提交
//! - `.aipm/locks/`：调度锁和最近一次调度的结果（inbox 的 dispatcher）
//! - `.aipm/drafts/`、`.aipm/candidates/`：草稿、候选的起草目录
//! - `.aipm/onboard/`：项目初始化做到哪一步（state.json）
//! - `.aipm/worktrees/<变更>/change/changes/`：进行中的变更的文档，AI 在这里改
//! - `changes/`：结束了的变更的文档；项目根目录的 aipm.yaml、lanes.yaml
//! - `.git/refs/heads/`：状态分支、变更分支的提交
//!
//! 不整棵树递归地监听：变更的工作区是整个项目的副本（可能带 node_modules、target），Linux 上递归监听要给每个目录加一个 watch。
//! 只监听上面这些目录，每次通知之后重新扫一遍，新出现的变更工作区也加进来。会话的日志在跑会话时不停地写，不算变化。
//!
//! 这里是规则（监听哪些目录、哪些变化不算、怎么去抖），真正的监听在 Tauri 那一层（../src/watch.rs，用 notify）。

use std::collections::BTreeSet;
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

/// 最后一次变化之后安静多久才通知。
pub const QUIET: Duration = Duration::from_millis(400);
/// 一直有变化时最多攒多久也要通知一次。
pub const MAX_WAIT: Duration = Duration::from_secs(2);

const IGNORED_NAMES: &[&str] = &[
    "node_modules",
    "target",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "dist",
];
const IGNORED_PREFIXES: &[&str] = &[".aipm/agents/logs", ".aipm/agents/prompts", ".aipm/timings.jsonl"];

/// 要监听的目录和是否递归。
pub fn targets(root: &Path) -> BTreeSet<(PathBuf, bool)> {
    let mut out = BTreeSet::new();
    let mut add = |p: PathBuf, recursive: bool| {
        if p.is_dir() {
            out.insert((p, recursive));
        }
    };
    add(root.to_path_buf(), false);
    add(root.join("changes"), true);
    add(root.join(".git/refs/heads"), true);
    let aipm = root.join(".aipm");
    add(aipm.clone(), false);
    if let Ok(entries) = std::fs::read_dir(&aipm) {
        for e in entries.flatten() {
            let name = e.file_name();
            if name == "worktrees" || !e.path().is_dir() {
                continue;
            }
            if name == "agents" {
                add(e.path(), false);
                add(e.path().join("locks"), true);
                continue;
            }
            add(e.path(), true);
        }
    }
    let worktrees = aipm.join("worktrees");
    add(worktrees.clone(), false);
    if let Ok(entries) = std::fs::read_dir(&worktrees) {
        for e in entries.flatten() {
            let change = e.path().join("change");
            add(e.path(), false);
            add(change.clone(), false);
            add(change.join("changes"), true);
        }
    }
    out
}

/// 一次文件变化值不值得通知界面。
pub fn relevant(root: &Path, path: &Path) -> bool {
    let Ok(rel) = path.strip_prefix(root) else { return true };
    if rel
        .components()
        .any(|c| matches!(c, Component::Normal(n) if IGNORED_NAMES.iter().any(|x| n == *x)))
    {
        return false;
    }
    !IGNORED_PREFIXES.iter().any(|p| rel.starts_with(p))
}

/// 去抖：第一次变化之后，等到安静 QUIET 或者攒满 MAX_WAIT 再通知一次。
#[derive(Debug, Default)]
pub struct Debounce {
    first: Option<Instant>,
    last: Option<Instant>,
}

impl Debounce {
    pub fn event(&mut self, now: Instant) {
        self.first.get_or_insert(now);
        self.last = Some(now);
    }

    pub fn pending(&self) -> bool {
        self.first.is_some()
    }

    pub fn due(&self, now: Instant) -> bool {
        match (self.first, self.last) {
            (Some(f), Some(l)) => now.duration_since(l) >= QUIET || now.duration_since(f) >= MAX_WAIT,
            _ => false,
        }
    }

    /// 离该通知还要等多久（没有待通知的变化时返回 None）。
    pub fn wait(&self, now: Instant) -> Option<Duration> {
        let (f, l) = (self.first?, self.last?);
        let a = (l + QUIET).saturating_duration_since(now);
        let b = (f + MAX_WAIT).saturating_duration_since(now);
        Some(a.min(b))
    }

    pub fn fire(&mut self) {
        self.first = None;
        self.last = None;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn watches_engine_state_but_not_whole_worktrees() {
        let dir = crate::testdir::TempDir::new();
        let r = dir.path();
        for d in [
            ".aipm/state/changes/CHG-0001",
            ".aipm/locks",
            ".aipm/drafts/D-0001",
            ".aipm/onboard/work",
            ".aipm/agents/logs",
            ".aipm/agents/locks",
            ".aipm/worktrees/CHG-0002/change/changes/CHG-0002",
            ".aipm/worktrees/CHG-0002/change/node_modules/x",
            ".aipm/worktrees/CHG-0002/dev/src",
            "changes/CHG-0001",
            ".git/refs/heads",
            "src",
        ] {
            fs::create_dir_all(r.join(d)).unwrap();
        }
        let t = targets(r);
        let has = |p: &str, rec: bool| t.contains(&(r.join(p).components().collect::<PathBuf>(), rec));
        assert!(has("", false));
        assert!(has("changes", true));
        assert!(has(".git/refs/heads", true));
        assert!(has(".aipm", false));
        assert!(has(".aipm/state", true));
        assert!(has(".aipm/locks", true));
        assert!(has(".aipm/drafts", true));
        assert!(has(".aipm/onboard", true));
        assert!(has(".aipm/agents", false));
        assert!(has(".aipm/agents/locks", true));
        assert!(has(".aipm/worktrees", false));
        assert!(has(".aipm/worktrees/CHG-0002/change/changes", true));
        // 递归监听的只有上面这些：工作区本身、src、会话日志都不递归
        let recursive: Vec<_> = t
            .iter()
            .filter(|x| x.1)
            .map(|x| x.0.strip_prefix(r).unwrap().to_string_lossy().into_owned())
            .collect();
        assert_eq!(recursive.len(), 8, "{recursive:?}");
        assert!(!has(".aipm/worktrees", true));
        assert!(!has(".aipm/agents/logs", true));
    }

    #[test]
    fn missing_dirs_are_skipped() {
        let dir = crate::testdir::TempDir::new();
        assert_eq!(targets(dir.path()).len(), 1);
    }

    #[test]
    fn ignores_noise() {
        let r = Path::new("/p");
        assert!(relevant(r, Path::new("/p/.aipm/state/changes/CHG-0001/status.yaml")));
        assert!(relevant(r, Path::new("/p/.aipm/locks/dispatch-last.json")));
        assert!(relevant(r, Path::new("/p/.aipm/onboard/state.json")));
        assert!(relevant(
            r,
            Path::new("/p/.aipm/worktrees/CHG-0002/change/changes/CHG-0002/spec.md")
        ));
        assert!(!relevant(r, Path::new("/p/.aipm/agents/logs/CHG-0002-dev.log")));
        assert!(!relevant(r, Path::new("/p/.aipm/timings.jsonl")));
        assert!(!relevant(r, Path::new("/p/changes/node_modules/x.js")));
        assert!(!relevant(r, Path::new("/p/src-tauri/target/debug/x")));
    }

    #[test]
    fn debounce_waits_for_quiet_but_not_forever() {
        let t0 = Instant::now();
        let mut d = Debounce::default();
        assert!(!d.pending() && !d.due(t0) && d.wait(t0).is_none());
        d.event(t0);
        assert!(!d.due(t0 + Duration::from_millis(100)));
        assert!(d.due(t0 + QUIET));
        // 一直有变化：每 100 毫秒一次，攒满 MAX_WAIT 也要通知
        let mut t = t0;
        while t < t0 + MAX_WAIT {
            t += Duration::from_millis(100);
            d.event(t);
        }
        assert!(d.due(t));
        assert_eq!(d.wait(t), Some(Duration::ZERO));
        d.fire();
        assert!(!d.pending());
    }
}
