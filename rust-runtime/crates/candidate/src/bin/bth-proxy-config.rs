#![forbid(unsafe_code)]

use bth_candidate::proxy_config::{SystemFiles, environ_from_os, run};
use std::process::ExitCode;

fn main() -> ExitCode {
    let args: Vec<_> = std::env::args_os().collect();
    let env = environ_from_os(std::env::vars_os());
    let system = SystemFiles {
        resolv_conf: "/etc/resolv.conf".into(),
        hosts_file: "/etc/hosts".into(),
        route_file: "/proc/net/route".into(),
    };
    ExitCode::from(run(&args, &env, &system, &mut std::io::stderr()))
}
