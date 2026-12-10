//! 客户端自己的设置（应用的配置目录下的 `settings.json`），和最近打开的项目一样只在这台电脑上，不是业务数据
//! （docs/design/03-workbench.md 1.2）。现在只有一项：签名用的密钥的路径（私钥文件，或 ssh-agent 里的密钥对应的公钥文件）。
//! 只存路径，不读、不存私钥的内容；写命令运行时作为 AIPM_SIGNING_KEY 交给引擎（engine::signing_key 说明谁优先）。

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

pub const FILE: &str = "settings.json";

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct Settings {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub signing_key: Option<String>,
}

pub fn load(dir: &Path) -> Settings {
    std::fs::read_to_string(dir.join(FILE))
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

pub fn save(dir: &Path, settings: &Settings) -> Result<(), String> {
    std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    let tmp = dir.join(format!("{FILE}.tmp"));
    std::fs::write(&tmp, serde_json::to_vec_pretty(settings).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    std::fs::rename(&tmp, dir.join(FILE)).map_err(|e| e.to_string())
}

/// 拿住配置目录下的一把锁（丢掉返回的文件就放开）：自动准备的步骤两处同时触发时一个接一个地做，后一个看到已经做好。
pub fn lock(dir: &Path, name: &str) -> Result<std::fs::File, String> {
    std::fs::create_dir_all(dir).map_err(|e| format!("建不了客户端的配置目录：{e}"))?;
    let file = std::fs::OpenOptions::new().create(true).truncate(false).write(true).open(dir.join(name));
    file.and_then(|f| f.lock().map(|_| f)).map_err(|e| format!("等不到 {name} 这把锁：{e}"))
}

/// `~/` 开头的换成家目录；别的必须是绝对路径。
pub fn expand(path: &str, home: Option<&Path>) -> Result<PathBuf, String> {
    let p = path.trim();
    let expanded = match (p.strip_prefix("~/"), home) {
        (Some(rest), Some(h)) => h.join(rest),
        (Some(_), None) => return Err("找不到家目录，写完整的路径".into()),
        (None, _) => PathBuf::from(p),
    };
    if !expanded.is_absolute() {
        return Err(format!("要写完整的路径（/ 或 ~/ 开头）：{p}"));
    }
    Ok(expanded)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trip_and_bad_files() {
        let dir = crate::testdir::TempDir::new();
        assert_eq!(load(dir.path()), Settings::default());
        let s = Settings { signing_key: Some("/Users/me/.ssh/id_ed25519".into()) };
        save(dir.path(), &s).unwrap();
        assert_eq!(load(dir.path()), s);
        let text = std::fs::read_to_string(dir.path().join(FILE)).unwrap();
        assert!(text.contains("signing_key") && !text.contains("PRIVATE"));
        save(dir.path(), &Settings::default()).unwrap();
        assert_eq!(std::fs::read_to_string(dir.path().join(FILE)).unwrap().trim(), "{}");
        std::fs::write(dir.path().join(FILE), "not json").unwrap();
        assert_eq!(load(dir.path()), Settings::default());
    }

    #[test]
    fn expands_home_and_requires_absolute_paths() {
        let home = Path::new("/Users/me");
        assert_eq!(expand("~/.ssh/id_ed25519", Some(home)).unwrap(), PathBuf::from("/Users/me/.ssh/id_ed25519"));
        assert_eq!(expand(" /k/a ", Some(home)).unwrap(), PathBuf::from("/k/a"));
        assert!(expand(".ssh/id", Some(home)).is_err());
        assert!(expand("~/.ssh/id", None).is_err());
    }
}
