//! One bounded synchronous DB executor per reader. SQLite work never runs
//! on an async handler thread. Accepted work is drained on deliberate stop.
use crate::storage::{Result, Store, StoreError, StoreOptions};
use std::{
    path::PathBuf,
    sync::{Arc, Mutex, mpsc},
    thread::{self, JoinHandle},
    time::Duration,
};
use time::OffsetDateTime;
use tokio::sync::{Semaphore, oneshot};

type Job = Box<dyn FnOnce(&mut Store) + Send + 'static>;
const CAPACITY: usize = 8; // active plus queued jobs, no greater than eight handlers
pub(crate) const SHUTDOWN: Duration = Duration::from_secs(30);
struct Admission {
    accepting: bool,
    sender: mpsc::SyncSender<Job>,
}
#[derive(Clone)]
pub struct StorageHandle {
    admission: Arc<Mutex<Admission>>,
    slots: Arc<Semaphore>,
}
impl StorageHandle {
    fn enqueue<T, F>(&self, operation: F) -> Result<oneshot::Receiver<Result<T>>>
    where
        T: Send + 'static,
        F: FnOnce(&mut Store) -> Result<T> + Send + 'static,
    {
        let (answer, receive) = oneshot::channel();
        {
            let admission = self.admission.lock().map_err(|_| StoreError::Closed)?;
            if !admission.accepting {
                return Err(StoreError::Closed);
            }
            let slot = self
                .slots
                .clone()
                .try_acquire_owned()
                .map_err(|_| StoreError::QueueFull)?;
            let job: Job = Box::new(move |store| {
                let outcome = operation(store);
                // A caller may immediately submit its next sequential DB
                // operation after receiving the answer. Release completed
                // work's admission slot before making that answer visible.
                drop(slot);
                let _ = answer.send(outcome);
            });
            match admission.sender.try_send(job) {
                Ok(()) => {}
                Err(mpsc::TrySendError::Full(_)) => return Err(StoreError::QueueFull),
                Err(mpsc::TrySendError::Disconnected(_)) => return Err(StoreError::Closed),
            }
        }
        Ok(receive)
    }
    pub async fn call<T, F>(&self, operation: F) -> Result<T>
    where
        T: Send + 'static,
        F: FnOnce(&mut Store) -> Result<T> + Send + 'static,
    {
        let receive = self.enqueue(operation)?;
        // A dropped request does not abandon an accepted synchronous SQLite
        // transaction. The bounded worker finishes it and discards the result.
        receive.await.map_err(|_| StoreError::Closed)?
    }
}
pub struct StorageWorker {
    handle: StorageHandle,
    thread: Option<JoinHandle<()>>,
    finished: Option<oneshot::Receiver<Result<()>>>,
}
impl StorageWorker {
    pub async fn start(root: PathBuf, options: StoreOptions) -> Result<Self> {
        let (sender, receiver) = mpsc::sync_channel::<Job>(CAPACITY);
        let admission = Arc::new(Mutex::new(Admission {
            accepting: true,
            sender,
        }));
        let handle = StorageHandle {
            admission: admission.clone(),
            slots: Arc::new(Semaphore::new(CAPACITY)),
        };
        let (ready_tx, ready_rx) = oneshot::channel();
        let (finished_tx, finished_rx) = oneshot::channel();
        let thread = thread::Builder::new()
            .name("bth-storage".into())
            .spawn(move || {
                let mut store = match Store::open(&root, options, OffsetDateTime::now_utc()) {
                    Ok(store) => store,
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };
                if ready_tx.send(Ok(())).is_err() {
                    let _ = store.close(OffsetDateTime::now_utc());
                    return;
                }
                loop {
                    match receiver.recv_timeout(Duration::from_millis(50)) {
                        Ok(job) => job(&mut store),
                        Err(mpsc::RecvTimeoutError::Disconnected) => break,
                        Err(mpsc::RecvTimeoutError::Timeout) => {
                            if !admission.lock().map(|a| a.accepting).unwrap_or(false) {
                                // An accepted send can coincide with the
                                // receive timeout just before admission is
                                // closed. No new sends can now occur, but
                                // already accepted jobs must still finish.
                                for job in receiver.try_iter() {
                                    job(&mut store);
                                }
                                break;
                            }
                        }
                    }
                }
                let _ = finished_tx.send(store.close(OffsetDateTime::now_utc()));
            })?;
        let worker = Self {
            handle,
            thread: Some(thread),
            finished: Some(finished_rx),
        };
        ready_rx.await.map_err(|_| StoreError::Closed)??;
        Ok(worker)
    }
    pub fn handle(&self) -> StorageHandle {
        self.handle.clone()
    }
    fn stop_admission(&self) {
        if let Ok(mut admission) = self.handle.admission.lock() {
            admission.accepting = false;
        }
    }
    /// Close admissions, drain accepted work, flush hit accounting, checkpoint
    /// and reap the dedicated thread. A timeout is a worker-process failure;
    /// the enclosing supervisor must not continue using this storage state.
    pub async fn shutdown(mut self) -> Result<()> {
        self.stop_admission();
        let finished = self.finished.take().ok_or(StoreError::Closed)?;
        let result = tokio::time::timeout(SHUTDOWN, finished)
            .await
            .map_err(|_| StoreError::ShutdownTimeout)?
            .map_err(|_| StoreError::Closed)?;
        let thread = self.thread.take().ok_or(StoreError::Closed)?;
        // Completion was already signalled after close; joining cannot wait
        // on a database operation.
        thread.join().map_err(|_| StoreError::Closed)?;
        result
    }
}
impl Drop for StorageWorker {
    fn drop(&mut self) {
        self.stop_admission();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        persistence::{CacheScope, ScopeInput},
        storage::CacheEntry,
    };
    use std::{fs, os::unix::fs::DirBuilderExt};

    #[tokio::test]
    async fn completed_job_releases_its_slot_before_notifying_the_waiter() {
        use std::{
            future::Future,
            pin::Pin,
            task::{Context, Wake, Waker},
        };

        struct Observe {
            slots: Arc<Semaphore>,
            observed: mpsc::Sender<usize>,
        }
        impl Wake for Observe {
            fn wake(self: Arc<Self>) {
                let _ = self.observed.send(self.slots.available_permits());
            }
        }
        let root = std::env::temp_dir().join(format!("bth-m2-wake-{}", uuid::Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        struct Cleanup(PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let _cleanup = Cleanup(root.clone());
        let worker = StorageWorker::start(root, StoreOptions::default())
            .await
            .unwrap();
        let handle = worker.handle();
        let (release_tx, release_rx) = mpsc::channel();
        let mut answer = handle
            .enqueue(move |_| {
                release_rx
                    .recv_timeout(Duration::from_secs(5))
                    .map_err(|_| StoreError::Closed)?;
                Ok(())
            })
            .unwrap();
        let (observed_tx, observed_rx) = mpsc::channel();
        let waker = Waker::from(Arc::new(Observe {
            slots: handle.slots.clone(),
            observed: observed_tx,
        }));
        assert!(
            Pin::new(&mut answer)
                .poll(&mut Context::from_waker(&waker))
                .is_pending()
        );
        release_tx.send(()).unwrap();
        let at_wake = observed_rx.recv_timeout(Duration::from_secs(5)).unwrap();
        answer.await.unwrap().unwrap();
        worker.shutdown().await.unwrap();
        assert_eq!(
            at_wake, CAPACITY,
            "a completed job must not occupy a slot when its caller resumes"
        );
    }
    fn scope() -> CacheScope {
        CacheScope::try_from(ScopeInput {
            tenant: "fixture".into(),
            book_id: "book".into(),
            chapter_id: "chapter".into(),
            context_hash: "context".into(),
            provider: "local".into(),
            model: "fixture".into(),
            prompt_hash: "prompt".into(),
            protocol_version: "fixture".into(),
        })
        .unwrap()
    }
    #[tokio::test]
    async fn eight_slots_drain_pending_hits_before_shutdown() {
        let root = std::env::temp_dir().join(format!("bth-m2-worker-{}", uuid::Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        struct Cleanup(PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let _cleanup = Cleanup(root.clone());
        let worker = StorageWorker::start(root.clone(), StoreOptions::default())
            .await
            .unwrap();
        let handle = worker.handle();
        handle
            .call(|store| {
                store.put_many(
                    &[CacheEntry {
                        text: "fixture",
                        source: "English",
                        target: "Spanish",
                        translation: "texto",
                        scope: &scope(),
                    }],
                    OffsetDateTime::now_utc(),
                )
            })
            .await
            .unwrap();
        let (started_tx, started_rx) = oneshot::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let first = handle
            .enqueue(move |_| {
                let _ = started_tx.send(());
                release_rx
                    .recv_timeout(Duration::from_secs(5))
                    .map_err(|_| StoreError::Closed)?;
                Ok(())
            })
            .unwrap();
        started_rx.await.unwrap();
        let mut queued = Vec::new();
        for _ in 0..7 {
            queued.push(
                handle
                    .enqueue(|store| {
                        store.get(
                            "fixture",
                            "English",
                            "Spanish",
                            &scope(),
                            true,
                            OffsetDateTime::now_utc(),
                        )
                    })
                    .unwrap(),
            );
        }
        assert!(matches!(
            handle.enqueue(|_| Ok(())),
            Err(StoreError::QueueFull)
        ));
        worker.stop_admission();
        assert!(matches!(
            handle.enqueue(|_| Ok(())),
            Err(StoreError::Closed)
        ));
        // Simulate expiry of HTTP drain with a synchronous job still in
        // progress. Shutdown waits within its own, additional allowance.
        let shutdown = worker.shutdown();
        tokio::pin!(shutdown);
        assert!(
            tokio::time::timeout(Duration::from_millis(20), &mut shutdown)
                .await
                .is_err()
        );
        release_tx.send(()).unwrap();
        shutdown.await.unwrap();
        first.await.unwrap().unwrap();
        for answer in queued {
            assert_eq!(answer.await.unwrap().unwrap().as_deref(), Some("texto"));
        }
        let conn = rusqlite::Connection::open(root.join("translations.db")).unwrap();
        assert_eq!(
            conn.query_row("SELECT hit_count FROM translations_v2", [], |r| r
                .get::<_, i64>(0))
                .unwrap(),
            7
        );
    }

    /// H12: a deliberate shutdown drains and closes cleanly enough that
    /// a fresh worker on the same root reads the persisted value back
    /// (the DB-restart half of a busy-shutdown cycle).
    #[tokio::test]
    async fn shutdown_then_restart_reads_the_persisted_value() {
        let root = std::env::temp_dir().join(format!("bth-m2-restart-{}", uuid::Uuid::new_v4()));
        fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
        struct Cleanup(PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let _cleanup = Cleanup(root.clone());
        let worker = StorageWorker::start(root.clone(), StoreOptions::default())
            .await
            .unwrap();
        let fixture_scope = scope();
        worker
            .handle()
            .call(move |store| {
                store.put_many(
                    &[CacheEntry {
                        text: "fixture",
                        source: "English",
                        target: "Spanish",
                        translation: "texto",
                        scope: &fixture_scope,
                    }],
                    OffsetDateTime::now_utc(),
                )
            })
            .await
            .unwrap();
        worker.shutdown().await.unwrap();

        let restarted = StorageWorker::start(root, StoreOptions::default())
            .await
            .unwrap();
        let scope = scope();
        let hit = restarted
            .handle()
            .call(move |store| {
                store.get(
                    "fixture",
                    "English",
                    "Spanish",
                    &scope,
                    false,
                    OffsetDateTime::now_utc(),
                )
            })
            .await
            .unwrap();
        assert_eq!(hit.as_deref(), Some("texto"));
        restarted.shutdown().await.unwrap();
    }
}
