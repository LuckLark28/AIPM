//! 选签名密钥（接入项目的审批人一步、设置页的“签名密钥”）：人选一个私钥文件（或 ssh-agent 里的密钥对应的 .pub 文件），
//! 这里找到它旁边的公钥、读出公钥那一行（登记审批人时交给 `aipm config approver`）。
//! 私钥文件只看它在不在，不打开、不读内容；只读 .pub。

use crate::engine::is_public_key;
use crate::settings::expand;
use serde::Serialize;
use std::path::Path;

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct KeyInfo {
    /// 签名时交给引擎的路径（AIPM_SIGNING_KEY）：私钥文件，或选的就是 .pub 时的 .pub（密钥在 ssh-agent 里）
    pub key_path: String,
    pub public_key_path: String,
    /// 公钥那一行
    pub public_key: String,
    /// 给人看的简写：类型和公钥的最后几位（ssh-ed25519 …k3Qa）
    pub short: String,
    pub comment: String,
}

const MAX_PUB: u64 = 16 * 1024;

pub fn short(public_key: &str) -> String {
    let mut parts = public_key.split(' ');
    let kind = parts.next().unwrap_or("");
    let body = parts.next().unwrap_or("").trim_end_matches('=');
    let tail: String = body.chars().rev().take(4).collect::<Vec<_>>().into_iter().rev().collect();
    format!("{kind} …{tail}")
}

pub fn inspect(path: &str, home: Option<&Path>) -> Result<KeyInfo, String> {
    let key = expand(path, home)?;
    if !key.is_file() {
        return Err(format!("找不到这个文件：{}", key.display()));
    }
    let shown = key.to_string_lossy().into_owned();
    let public = if shown.ends_with(".pub") { key.clone() } else { Path::new(&format!("{shown}.pub")).to_path_buf() };
    if !public.is_file() {
        return Err(format!(
            "{shown} 旁边没有公钥文件 {}。选私钥文件（例如 ~/.ssh/id_ed25519），它旁边要有同名的 .pub；密钥在 ssh-agent 里时选它的 .pub 文件",
            public.display()
        ));
    }
    let size = std::fs::metadata(&public).map_err(|e| e.to_string())?.len();
    if size > MAX_PUB {
        return Err(format!("{} 太大了，不像公钥文件", public.display()));
    }
    let text = std::fs::read_to_string(&public).map_err(|e| format!("读不了 {}：{e}", public.display()))?;
    if text.contains("PRIVATE KEY") {
        return Err(format!("{} 里是私钥，不是公钥", public.display()));
    }
    let line = text.trim();
    if line.lines().count() != 1 || !is_public_key(line) {
        return Err(format!("{} 不是一行 OpenSSH 公钥（ssh-ed25519 AAAA… 这样）", public.display()));
    }
    Ok(KeyInfo {
        key_path: shown,
        public_key_path: public.to_string_lossy().into_owned(),
        public_key: line.to_string(),
        short: short(line),
        comment: line.splitn(3, ' ').nth(2).unwrap_or("").to_string(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const PUB: &str = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBx7Gm4cJ0d0lJ2bW1G9b2q1wQ9Yt3c2Vv9zqC2k3Qa me@laptop";

    #[test]
    fn finds_the_public_key_next_to_the_private_key_without_reading_the_private_key() {
        let dir = crate::testdir::TempDir::new();
        let private = dir.path().join("id_ed25519");
        // 私钥文件不可读：只看它在不在，不打开
        std::fs::write(&private, "-----BEGIN OPENSSH PRIVATE KEY-----\nsecret\n").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&private, std::fs::Permissions::from_mode(0o000)).unwrap();
        }
        std::fs::write(dir.path().join("id_ed25519.pub"), format!("{PUB}\n")).unwrap();
        let info = inspect(&private.to_string_lossy(), None).unwrap();
        assert_eq!(info.key_path, private.to_string_lossy());
        assert_eq!(info.public_key, PUB);
        assert_eq!(info.short, "ssh-ed25519 …k3Qa");
        assert_eq!(info.comment, "me@laptop");
        // 选 .pub（密钥在 ssh-agent 里）：签名用的也是它
        let pubpath = dir.path().join("id_ed25519.pub");
        let info = inspect(&pubpath.to_string_lossy(), None).unwrap();
        assert_eq!(info.key_path, pubpath.to_string_lossy());
    }

    #[test]
    fn explains_what_is_wrong() {
        let dir = crate::testdir::TempDir::new();
        let p = |n: &str| dir.path().join(n).to_string_lossy().into_owned();
        assert!(inspect(&p("missing"), None).unwrap_err().contains("找不到"));
        std::fs::write(dir.path().join("lonely"), "x").unwrap();
        assert!(inspect(&p("lonely"), None).unwrap_err().contains("旁边没有公钥文件"));
        std::fs::write(dir.path().join("swapped"), "x").unwrap();
        std::fs::write(dir.path().join("swapped.pub"), "-----BEGIN OPENSSH PRIVATE KEY-----\n").unwrap();
        assert!(inspect(&p("swapped"), None).unwrap_err().contains("私钥"));
        std::fs::write(dir.path().join("two.pub"), format!("{PUB}\n{PUB}\n")).unwrap();
        assert!(inspect(&p("two.pub"), None).unwrap_err().contains("不是一行"));
        assert!(inspect("relative/key", None).is_err());
    }
}
