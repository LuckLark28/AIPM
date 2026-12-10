//! AIPM 工作台命令层的核心，不依赖 Tauri（Tauri 的那一层在 ../src/lib.rs，只做转接）。

pub mod claude;
pub mod connect;
pub mod discuss;
pub mod engine;
pub mod files;
pub mod identity;
pub mod keychain;
pub mod keys;
pub mod recent;
pub mod schedule;
pub mod settings;
pub mod watch;

#[cfg(test)]
pub(crate) mod testdir {
    //! 测试用的临时目录（不为它引入 tempfile 这个依赖）。
    use std::path::{Path, PathBuf};
    use std::sync::atomic::{AtomicU32, Ordering};

    static N: AtomicU32 = AtomicU32::new(0);

    pub struct TempDir(PathBuf);

    impl TempDir {
        pub fn new() -> Self {
            let p = std::env::temp_dir().join(format!(
                "aipm-workbench-test-{}-{}",
                std::process::id(),
                N.fetch_add(1, Ordering::SeqCst)
            ));
            let _ = std::fs::remove_dir_all(&p);
            std::fs::create_dir_all(&p).unwrap();
            TempDir(p)
        }

        pub fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
}
