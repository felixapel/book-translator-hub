#![allow(dead_code)] // Each test crate uses a different subset.
//! CI runs the Rust tests as root, but the candidate's API and hub refuse
//! root. Tests that launch them use this identity instead of skipping.
use std::{
    path::{Path, PathBuf},
    process::Command,
};

/// `nobody`/`nogroup` in the CI container and in a mapped user namespace.
pub const ID: u32 = 65534;

pub fn is_root() -> bool {
    rustix::process::geteuid().is_root()
}

fn setpriv() -> PathBuf {
    std::env::var_os("PATH")
        .into_iter()
        .flat_map(|path| std::env::split_paths(&path).collect::<Vec<_>>())
        .map(|dir| dir.join("setpriv"))
        .find(|candidate| candidate.is_file())
        .expect("root test runs need util-linux setpriv")
}

/// `program`, run as `ID:ID` with no supplementary groups when the test is root.
pub fn command(program: &str) -> Command {
    if is_root() {
        let mut command = Command::new(setpriv());
        command.args([
            format!("--reuid={ID}"),
            format!("--regid={ID}"),
            "--clear-groups".into(),
            "--".into(),
            program.into(),
        ]);
        command
    } else {
        Command::new(program)
    }
}

/// Hand a scratch path to the identity that `command` runs as.
pub fn own(path: &Path) {
    if is_root() {
        rustix::fs::chown(
            path,
            Some(rustix::fs::Uid::from_raw(ID)),
            Some(rustix::fs::Gid::from_raw(ID)),
        )
        .unwrap();
    }
}
