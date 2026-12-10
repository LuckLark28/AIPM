//! 最近打开的项目。这是客户端自己存的两样东西之一（另一样是窗口状态），放在应用的配置目录里，
//! 只有路径、名字和打开的时间，不存任何业务数据（docs/design/03-workbench.md 1.2）。

use serde::{Deserialize, Serialize};
use std::path::Path;

pub const FILE: &str = "recent-projects.json";
pub const MAX: usize = 12;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct Recent {
    pub path: String,
    pub name: String,
    pub opened_at: u64,
}

pub fn name_of(path: &str) -> String {
    Path::new(path)
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| path.to_string())
}

/// 记一次打开：放到最前面，同一个路径只留一条，最多留 MAX 条。
pub fn remember(mut list: Vec<Recent>, path: &str, now: u64) -> Vec<Recent> {
    list.retain(|r| r.path != path);
    list.insert(
        0,
        Recent {
            path: path.to_string(),
            name: name_of(path),
            opened_at: now,
        },
    );
    list.truncate(MAX);
    list
}

pub fn forget(mut list: Vec<Recent>, path: &str) -> Vec<Recent> {
    list.retain(|r| r.path != path);
    list
}

pub fn load(dir: &Path) -> Vec<Recent> {
    std::fs::read_to_string(dir.join(FILE))
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

pub fn save(dir: &Path, list: &[Recent]) -> Result<(), String> {
    std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    let tmp = dir.join(format!("{FILE}.tmp"));
    std::fs::write(&tmp, serde_json::to_vec_pretty(list).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    std::fs::rename(&tmp, dir.join(FILE)).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn remember_moves_to_front_and_dedupes() {
        let l = remember(vec![], "/a/shop", 1);
        let l = remember(l, "/b/site", 2);
        let l = remember(l, "/a/shop", 3);
        assert_eq!(l.iter().map(|r| r.path.as_str()).collect::<Vec<_>>(), ["/a/shop", "/b/site"]);
        assert_eq!(l[0].name, "shop");
        assert_eq!(l[0].opened_at, 3);
    }

    #[test]
    fn keeps_at_most_max() {
        let mut l = vec![];
        for i in 0..20 {
            l = remember(l, &format!("/p/{i}"), i);
        }
        assert_eq!(l.len(), MAX);
        assert_eq!(l[0].path, "/p/19");
    }

    #[test]
    fn forget_and_round_trip() {
        let dir = crate::testdir::TempDir::new();
        assert!(load(dir.path()).is_empty());
        let l = remember(remember(vec![], "/a", 1), "/b", 2);
        save(dir.path(), &l).unwrap();
        assert_eq!(load(dir.path()), l);
        assert_eq!(forget(l, "/a").len(), 1);
        std::fs::write(dir.path().join(FILE), "not json").unwrap();
        assert!(load(dir.path()).is_empty());
    }
}
