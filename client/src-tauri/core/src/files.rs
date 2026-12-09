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

/// 人选的已有需求文档最大多少字节（交给 AI 整理成 intent.md，整段放进讨论的一条消息里）。
pub const MAX_REQUIREMENT_BYTES: u64 = 256 * 1024;

/// 人在文件对话框里选的已有需求文档（Markdown 或纯文本）：要是 UTF-8 文字，不超过 MAX_REQUIREMENT_BYTES。
/// 返回（文件名，内容）。客户端不存它，内容随讨论的一条消息交给引擎。
pub fn read_requirement_file(path: &Path) -> Result<(String, String), String> {
    let name = path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let meta = std::fs::metadata(path).map_err(|e| format!("读不了 {name}：{e}"))?;
    if !meta.is_file() {
        return Err(format!("{name} 不是文件"));
    }
    if meta.len() > MAX_REQUIREMENT_BYTES {
        return Err(format!("{name} 太大（{} KB，最多 {} KB）。只要需求的文字部分", meta.len() / 1024, MAX_REQUIREMENT_BYTES / 1024));
    }
    let bytes = std::fs::read(path).map_err(|e| format!("读不了 {name}：{e}"))?;
    let text = String::from_utf8(bytes).map_err(|_| format!("{name} 不是 UTF-8 的文字。Word、PDF 先另存为 Markdown 或纯文本"))?;
    if text.trim().is_empty() {
        return Err(format!("{name} 是空的"));
    }
    if text.contains('\0') {
        return Err(format!("{name} 不是文字文件"));
    }
    Ok((name, text))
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

    #[test]
    fn requirement_files_are_utf8_text_and_not_too_big() {
        let dir = crate::testdir::TempDir::new();
        let ok = dir.path().join("需求.md");
        fs::write(&ok, "# 导出\n要能导出 CSV").unwrap();
        assert_eq!(read_requirement_file(&ok).unwrap(), ("需求.md".to_string(), "# 导出\n要能导出 CSV".to_string()));
        let bin = dir.path().join("a.docx");
        fs::write(&bin, [0x50u8, 0x4b, 0x03, 0x04, 0xff, 0xfe]).unwrap();
        assert!(read_requirement_file(&bin).unwrap_err().contains("UTF-8"));
        let big = dir.path().join("big.txt");
        fs::write(&big, "x".repeat(MAX_REQUIREMENT_BYTES as usize + 1)).unwrap();
        assert!(read_requirement_file(&big).unwrap_err().contains("太大"));
        let empty = dir.path().join("e.md");
        fs::write(&empty, "  \n").unwrap();
        assert!(read_requirement_file(&empty).is_err());
        assert!(read_requirement_file(dir.path()).is_err());
    }
}
