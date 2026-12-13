//! Real SIGTERM/SIGINT delivery to the hub supervisor. One test, one process:
//! the signals are process-wide, so nothing else may run alongside it.
use bth_candidate::{
    hub::{PRODUCTION_TIMING, ProcessSpec, supervise, termination_signal},
    proxy_config::Environ,
};
use rustix::process::{Pid, Signal, getpid, kill_process, test_kill_process};
use std::{fs, path::Path, time::Duration};

fn child(dir: &Path, name: &str, stop: &str) -> ProcessSpec {
    let script = format!(
        "trap 'echo > {d}/{name}.{stop}; exit 0' {stop}; echo $$ > {d}/{name}.pid; \
         while :; do sleep 0.05; done",
        d = dir.display()
    );
    ProcessSpec {
        name: name.to_owned(),
        argv: vec!["/bin/sh".into(), "-c".into(), script],
        environment: Environ::from([("PATH".to_owned(), "/usr/bin:/bin".to_owned())]),
    }
}

fn pid(dir: &Path, name: &str) -> Option<Pid> {
    let text = fs::read_to_string(dir.join(format!("{name}.pid"))).ok()?;
    Pid::from_raw(text.trim().parse().ok()?)
}

fn deliver(signal: Signal) {
    let dir = std::env::temp_dir().join(format!(
        "bth-hub-signal-{}-{}",
        std::process::id(),
        signal.as_raw()
    ));
    fs::create_dir_all(&dir).unwrap();
    let specs = [child(&dir, "api-cwa", "TERM"), child(&dir, "nginx", "QUIT")];
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    let returncode = runtime.block_on(async {
        let shutdown = termination_signal().unwrap();
        let waiter = {
            let dir = dir.clone();
            std::thread::spawn(move || {
                while pid(&dir, "api-cwa").is_none() || pid(&dir, "nginx").is_none() {
                    std::thread::sleep(Duration::from_millis(10));
                }
                kill_process(getpid(), signal).unwrap();
            })
        };
        let returncode = supervise(&specs, PRODUCTION_TIMING, shutdown)
            .await
            .unwrap();
        waiter.join().unwrap();
        returncode
    });
    assert_eq!(returncode, 0, "signal {}", signal.as_raw());
    assert!(dir.join("api-cwa.TERM").exists(), "API child not told TERM");
    assert!(dir.join("nginx.QUIT").exists(), "nginx not told QUIT");
    for name in ["api-cwa", "nginx"] {
        assert!(
            test_kill_process(pid(&dir, name).unwrap()).is_err(),
            "{name} survived"
        );
    }
    let _ = fs::remove_dir_all(&dir);
}

#[test]
fn sigterm_and_sigint_stop_every_child_and_exit_zero() {
    deliver(Signal::TERM);
    deliver(Signal::INT);
}
