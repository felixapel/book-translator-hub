#![forbid(unsafe_code)]

use bth_candidate::{
    admin,
    auth::python_ip_network,
    config::{CandidateConfig, Environment, production_store},
    http::CANDIDATE_VERSION,
    persistence::python_strip,
    runtime,
    storage::Store,
};
use rustix::process::Pid;
use std::{ffi::OsString, process::ExitCode, time::Duration};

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

/// `python3 -c 'ipaddress.ip_network(c, strict=False) for c in v.split(",")
/// if c.strip()'` from the reference entrypoint: 0 valid, 1 invalid.
fn check_networks(value: &OsString) -> ExitCode {
    let valid = value.to_str().is_some_and(|value| {
        value
            .split(',')
            .filter(|item| !python_strip(item).is_empty())
            .all(reference_network)
    });
    if valid {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}

/// `ipaddress.ip_network(item, strict=False)`, including the IPv6 scope IDs
/// (`fe80::1%eth0/64`) that the candidate's trust parser does not accept: the
/// API then refuses such a list by name, a stricter outcome than the
/// reference's. Scope IDs are non-empty and contain no further `%`.
fn reference_network(item: &str) -> bool {
    if python_ip_network(item).is_some() {
        return true;
    }
    let (address, prefix) = match item.split_once('/') {
        Some((address, prefix)) => (address, Some(prefix)),
        None => (item, None),
    };
    let Some((base, scope)) = address.split_once('%') else {
        return false;
    };
    if scope.is_empty() || scope.contains('%') || prefix.is_some_and(|p| p.contains('/')) {
        return false;
    }
    let unscoped = match prefix {
        Some(prefix) => format!("{base}/{prefix}"),
        None => base.to_owned(),
    };
    matches!(python_ip_network(&unscoped), Some(ipnet::IpNet::V6(_)))
}

/// The image `HEALTHCHECK` for the api, proxy and all roles. It reads the raw
/// container environment exactly as the reference one-liner does: the proxy
/// role probes `/bt-api/ping` on `BT_PROXY_PORT`, every other role `/ping`
/// on `PORT`; healthy only on exactly HTTP 200 within 4 seconds.
async fn healthcheck() -> ExitCode {
    let var = |name: &str, default: &str| std::env::var(name).unwrap_or_else(|_| default.into());
    let proxy = std::env::var("BT_ROLE").is_ok_and(|role| role == "proxy");
    let (port, path) = if proxy {
        (var("BT_PROXY_PORT", "8080"), "/bt-api/ping")
    } else {
        (var("PORT", "8390"), "/ping")
    };
    let url = format!("http://127.0.0.1:{port}{path}");
    match admin::get_status(&url, Duration::from_secs(4)).await {
        Some(200) => ExitCode::SUCCESS,
        _ => ExitCode::FAILURE,
    }
}

/// `from cache import init_db; init_db()`: open (create, migrate, prune) the
/// production store once. Only the cache settings are read; every other
/// setting is validated, and reported by name, when `serve` starts.
fn init_storage() -> ExitCode {
    let result = candidate_environment()
        .map_err(str::to_owned)
        .and_then(|env| production_store(&env).map_err(|e| e.to_string()))
        .and_then(|(root, options)| {
            Store::open(&root, options, time::OffsetDateTime::now_utc())
                .map(drop)
                .map_err(|_| "cache database initialization failed".to_owned())
        });
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("candidate startup/lifecycle failed: {error}");
            ExitCode::from(78)
        }
    }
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
        [command] if command == "serve" => runtime::supervise(config, env, None)
            .await
            .map_err(|e| e.to_string()),
        // Only the production image entrypoint passes its derived timeout.
        [command, flag, seconds] if command == "serve" && flag == "--timeout" => {
            let seconds = seconds
                .to_str()
                .filter(|s| !s.is_empty() && s.len() <= 6 && s.bytes().all(|b| b.is_ascii_digit()))
                .and_then(|s| s.parse::<u64>().ok())
                .filter(|&s| s >= 120 && config.production)
                .ok_or("serve --timeout requires the production engine and whole seconds >= 120")?;
            runtime::supervise(config, env, Some(Duration::from_secs(seconds)))
                .await
                .map_err(|e| e.to_string())
        }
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
    let args: Vec<OsString> = std::env::args_os().skip(1).collect();
    // Image commands that never parse or validate the API configuration.
    match args.as_slice() {
        [command, value] if command == "check-networks" => return check_networks(value),
        [command] if command == "healthcheck" => return healthcheck().await,
        [command] if command == "init-storage" => return init_storage(),
        [command] if command == "worker-timeout" => {
            // The API validates malformed settings by name at startup.
            let raw = std::env::var("BT_REQUEST_DEADLINE_SECONDS").unwrap_or_default();
            let seconds = bth_candidate::config::python_float(&raw)
                .filter(|n| n.is_finite() && *n > 0.0)
                .unwrap_or(90.0);
            println!("{}", (seconds + 30.0).ceil().max(120.0) as u64);
            return ExitCode::SUCCESS;
        }
        [command] if command == "probe-providers" => {
            return ExitCode::from(admin::probe_providers(&admin::process_environment()).await);
        }
        _ => {}
    }
    match run(args).await {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            // Error strings above are static configuration names or OS
            // errors; no token, request body, or deployment content.
            eprintln!("candidate startup/lifecycle failed: {error}");
            ExitCode::from(78)
        }
    }
}
