#![forbid(unsafe_code)]

use bth_candidate::{
    hub::{EX_CONFIG, HubPaths, run},
    proxy_config::environ_from_os,
    runtime::ensure_nonroot,
};
use std::process::ExitCode;

fn main() -> ExitCode {
    if ensure_nonroot().is_err() {
        eprintln!("[hub] ERROR: hub refuses root execution");
        return ExitCode::from(EX_CONFIG);
    }
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    let env = environ_from_os(std::env::vars_os());
    ExitCode::from(run(&args, &env, &HubPaths::production()))
}
