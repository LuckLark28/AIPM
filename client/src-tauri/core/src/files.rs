//! 读项目里的文件（文档、lanes.yaml）。只读，只能读项目目录里面的：相对路径，不能有 `..`，
//! 顺着符号链接走出项目目录的也不行。

use std::path::{Component, Path};

/// 单个文件的上限。文档都是几十 KB。
pub const MAX_BYTES: u64 = 4 * 1024 * 1024;

pub fn read_project_file(project: &Path, rel: &str) -> Result<Option<String>, String> {
    let relp = Path::new(rel);
    if rel.is_empty() || relp.is_absolute() || !relp.components().all(|c| matches!(c, Component::Normal(_))) {
        return Err(format!("只能读项目里的相对路径：{rel}"));
    }
    let root = project
        .canonicalize()
        .map_err(|e| format!("找不到项目目录 {}：{e}", project.display()))?;
    let full = root.join(relp);
    if !full.exists() {
        return Ok(None);
    }
    let real = full.canonicalize().map_err(|e| format!("读不了 {rel}：{e}"))?;
    if !real.starts_with(&root) {
        return Err(format!("{rel} 指向项目目录之外"));
    }
    let meta = std::fs::metadata(&real).map_err(|e| format!("读不了 {rel}：{e}"))?;
    if !meta.is_file() {
        return Ok(None);
    }
    if meta.len() > MAX_BYTES {
        return Err(format!("{rel} 太大（{} 字节）", meta.len()));
    }
    let bytes = std::fs::read(&real).map_err(|e| format!("读不了 {rel}：{e}"))?;
    Ok(Some(String::from_utf8_lossy(&bytes).into_owned()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn reads_files_inside_the_project() {
        let dir = crate::testdir::TempDir::new();
        fs::create_dir_all(dir.path().join("changes/CHG-0001")).unwrap();
        fs::write(dir.path().join("changes/CHG-0001/spec.md"), "# 功能方案").unwrap();
        assert_eq!(
            read_project_file(dir.path(), "changes/CHG-0001/spec.md").unwrap().as_deref(),
            Some("# 功能方案")
        );
        assert_eq!(read_project_file(dir.path(), "changes/CHG-0001/missing.md").unwrap(), None);
        assert_eq!(read_project_file(dir.path(), "changes").unwrap(), None); // 目录不算
    }

    #[test]
    fn refuses_paths_outside_the_project() {
        let dir = crate::testdir::TempDir::new();
        let outside = crate::testdir::TempDir::new();
        fs::write(outside.path().join("secret"), "x").unwrap();
        for rel in ["", "/etc/passwd", "../secret", "a/../../secret", "./aipm.yaml"] {
            assert!(read_project_file(dir.path(), rel).is_err(), "{rel}");
        }
        std::os::unix::fs::symlink(outside.path().join("secret"), dir.path().join("link")).unwrap();
        assert!(read_project_file(dir.path(), "link").is_err());
    }
}
