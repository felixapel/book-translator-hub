#![forbid(unsafe_code)]

use bth_candidate::{
    config::{CandidateConfig, Environment},
    http::CANDIDATE_VERSION,
    runtime,
};
use rustix::process::Pid;
use std::{ffi::OsString, process::ExitCode};

fn candidate_environment() -> Result<Environment, &'static str> {
    std::env::vars_os()
        .filter_map(|(name, value)| {
            let name = name.into_string().ok()?;
            if name.starts_with("BT_")
                || name.starts_with("LLM_")
                || matches!(
                    name.as_str(),
                    "PORT"
                        | "API_PORT"
                        | "DB_PATH"
                        | "LOCAL_LLM_URL"
                        | "LOCAL_URL"
                        | "VLLM_URL"
                        | "OLLAMA_URL"
                )
            {
                Some(
                    value
                        .into_string()
                        .map(|v| (name, v))
                        .map_err(|_| "candidate configuration contains non-Unicode input"),
                )
            } else {
                None
            }
        })
        .collect()
}

async fn run(args: Vec<OsString>) -> Result<(), String> {
    if args.len() == 1 && args[0] == "--version" {
        println!("{CANDIDATE_VERSION}");
        return Ok(());
    }
    let env = candidate_environment()?;
    let config = CandidateConfig::parse(&env).map_err(|e| e.to_string())?;
    match args.as_slice() {
        [command] if command == "validate-config" => {
            println!("{}", config.policy.reference_projection());
            Ok(())
        }
        [command] if command == "serve" => runtime::supervise(config, env)
            .await
            .map_err(|e| e.to_string()),
        [command, parent] if command == "worker" => {
            let parent = parent
                .to_str()
                .and_then(|s| s.parse::<i32>().ok())
                .and_then(Pid::from_raw)
                .ok_or("invalid candidate supervisor identity")?;
            runtime::run_worker(config, parent)
                .await
                .map_err(|e| e.to_string())
        }
        _ => Err("candidate requires an explicit serve or validate-config command".into()),
    }
}

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn main() -> ExitCode {
    match run(std::env::args_os().skip(1).collect()).await {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            // Error strings above are static configuration names or OS
            // errors; no token, request body, or deployment content.
            eprintln!("candidate startup/lifecycle failed: {error}");
            ExitCode::from(78)
        }
    }
}
