//! Conformance of the real `bt-admin` binary (ADR-023, ABI 1) against values
//! observed from the reference `bt_admin.py` on the same inputs. Each
//! expectation below was recorded by running `python3 bt_admin.py 1 ...` on an
//! equivalent tree, loopback authority or database; none was read off the Rust.
use std::{
    collections::BTreeMap,
    fs,
    io::{Read, Write},
    net::{SocketAddr, TcpListener},
    os::unix::fs::{MetadataExt, PermissionsExt, symlink},
    path::{Path, PathBuf},
    process::{Command, Output},
    sync::{
        Arc, Mutex,
        atomic::{AtomicU32, Ordering},
    },
    thread,
};

const BIN: &str = env!("CARGO_BIN_EXE_bt-admin");
const KEY: &str = "reader_session_key";
const FAILED: &str = "bt-admin: operation failed\n";

struct Tree(PathBuf);
impl Tree {
    fn new() -> Self {
        static NEXT: AtomicU32 = AtomicU32::new(0);
        let path = std::env::temp_dir().join(format!(
            "bt-admin-contract-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        Tree(path)
    }
    fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }
    fn arg(&self, name: &str) -> String {
        self.path(name).to_str().unwrap().to_owned()
    }
}
impl Drop for Tree {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn dir(path: &Path, mode: u32) {
    fs::create_dir_all(path).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
}
fn file(path: &Path, size: usize, mode: u32) {
    fs::write(path, vec![b'k'; size]).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(mode)).unwrap();
}
fn fifo(path: &Path) {
    rustix::fs::mknodat(
        rustix::fs::CWD,
        path,
        rustix::fs::FileType::Fifo,
        rustix::fs::Mode::from_raw_mode(0o644),
        0,
    )
    .unwrap();
}

/// Entry type, permission bits, link count, and whether the current user owns it.
type Snapshot = BTreeMap<String, (char, u32, u64)>;

fn snapshot(root: &Path) -> Snapshot {
    fn visit(root: &Path, path: &Path, out: &mut Snapshot) {
        let meta = fs::symlink_metadata(path).unwrap();
        let ty = meta.file_type();
        let letter = if ty.is_dir() {
            'd'
        } else if ty.is_symlink() {
            'l'
        } else if ty.is_file() {
            'f'
        } else {
            'o'
        };
        let name = path
            .strip_prefix(root)
            .unwrap()
            .to_string_lossy()
            .into_owned();
        // Directory link counts depend on the filesystem (btrfs reports 1).
        let links = if ty.is_dir() { 0 } else { meta.nlink() };
        out.insert(name, (letter, meta.mode() & 0o7777, links));
        if ty.is_dir() {
            for entry in fs::read_dir(path).unwrap() {
                visit(root, &entry.unwrap().path(), out);
            }
        }
    }
    let mut out = Snapshot::new();
    visit(root, root, &mut out);
    out
}

fn ids(tree: &Tree) -> (String, String) {
    let meta = fs::metadata(&tree.0).unwrap();
    (meta.uid().to_string(), meta.gid().to_string())
}

fn bt(args: &[&str]) -> Output {
    let mut all = vec!["1"];
    all.extend_from_slice(args);
    Command::new(BIN).args(all).output().unwrap()
}

fn outcome(args: &[&str]) -> (i32, String, String) {
    let out = bt(args);
    (
        out.status.code().unwrap(),
        String::from_utf8(out.stdout).unwrap(),
        String::from_utf8(out.stderr).unwrap(),
    )
}

fn hub(root: &Path, readers: &[&str]) {
    dir(root, 0o755);
    for reader in readers {
        dir(&root.join(reader), 0o755);
        file(&root.join(reader).join(KEY), 32, 0o600);
    }
}

// ---------------------------------------------------------------- prepare-data

fn prepare_data_tree(tree: &Tree) {
    dir(&tree.path("r/a"), 0o755);
    file(&tree.path("r/a/f"), 1, 0o644);
    file(&tree.path("r/g"), 1, 0o644);
    fs::set_permissions(tree.path("r"), fs::Permissions::from_mode(0o700)).unwrap();
}

#[test]
fn prepare_data_owns_and_modes_the_tree_even_through_hard_links() {
    let tree = Tree::new();
    prepare_data_tree(&tree);
    // Python prepare-data does not check link counts: exit 0, both names 0640.
    fs::hard_link(tree.path("r/g"), tree.path("r/h")).unwrap();
    let (uid, gid) = ids(&tree);
    let r = tree.arg("r");
    assert_eq!(
        outcome(&["prepare-data", &r, &uid, &gid]),
        (0, String::new(), String::new())
    );
    let snap = snapshot(&tree.path("r"));
    assert_eq!(snap[""], ('d', 0o2750, 0));
    assert_eq!(snap["a"], ('d', 0o2750, 0));
    assert_eq!(snap["a/f"], ('f', 0o640, 1));
    assert_eq!(snap["g"], ('f', 0o640, 2));
    assert_eq!(snap["h"], ('f', 0o640, 2));
}

#[test]
fn prepare_data_rejects_before_mutating() {
    type Setup = fn(&Tree);
    let cases: [(&str, Setup); 4] = [
        ("symlink", |t| symlink("g", t.path("r/l")).unwrap()),
        ("fifo", |t| fifo(&t.path("r/p"))),
        ("root is a file", |t| {
            fs::remove_dir_all(t.path("r")).unwrap();
            file(&t.path("r"), 1, 0o644);
        }),
        ("root is a symlink", |t| {
            fs::rename(t.path("r"), t.path("real")).unwrap();
            symlink("real", t.path("r")).unwrap();
        }),
    ];
    for (name, setup) in cases {
        let tree = Tree::new();
        prepare_data_tree(&tree);
        setup(&tree);
        let before = snapshot(&tree.0);
        let (uid, gid) = ids(&tree);
        assert_eq!(
            outcome(&["prepare-data", &tree.arg("r"), &uid, &gid]),
            (3, String::new(), String::new()),
            "{name}"
        );
        assert_eq!(snapshot(&tree.0), before, "{name}");
    }
}

#[test]
fn prepare_data_missing_root_is_a_generic_failure() {
    let tree = Tree::new();
    let (uid, gid) = ids(&tree);
    assert_eq!(
        outcome(&["prepare-data", &tree.arg("missing"), &uid, &gid]),
        (1, String::new(), FAILED.to_owned())
    );
}

// ------------------------------------------------------------ prepare-hub-data

#[test]
fn prepare_hub_data_privatizes_a_reader_tree() {
    let tree = Tree::new();
    let root = tree.path("h");
    hub(&root, &["cwa", "kavita"]);
    dir(&root.join("cwa/x/y"), 0o755);
    file(&root.join("cwa/x/y/f"), 1, 0o644);
    file(&root.join("cwa/extra"), 1, 0o644);
    let (uid, gid) = ids(&tree);
    assert_eq!(
        outcome(&[
            "prepare-hub-data",
            &tree.arg("h"),
            &uid,
            &gid,
            "cwa",
            "kavita"
        ]),
        (0, String::new(), String::new())
    );
    let snap = snapshot(&root);
    assert_eq!(snap[""], ('d', 0o2750, 0));
    for dir in ["cwa", "kavita", "cwa/x", "cwa/x/y"] {
        assert_eq!(snap[dir].1, 0o700, "{dir}");
    }
    for f in [
        "cwa/x/y/f",
        "cwa/extra",
        "cwa/reader_session_key",
        "kavita/reader_session_key",
    ] {
        assert_eq!(snap[f], ('f', 0o600, 1), "{f}");
    }
}

#[test]
fn prepare_hub_data_accepts_a_subset_of_the_declared_readers() {
    let tree = Tree::new();
    hub(&tree.path("h"), &["cwa"]);
    let (uid, gid) = ids(&tree);
    assert_eq!(
        outcome(&[
            "prepare-hub-data",
            &tree.arg("h"),
            &uid,
            &gid,
            "cwa",
            "kavita"
        ])
        .0,
        0
    );
    assert_eq!(snapshot(&tree.path("h"))[""].1, 0o2750);
}

#[test]
fn prepare_hub_data_rejects_before_mutating() {
    type Setup = fn(&Path);
    let cases: [(&str, Setup); 10] = [
        ("foreign directory", |h| dir(&h.join("other"), 0o755)),
        ("foreign file", |h| file(&h.join("cwa2"), 0, 0o644)),
        ("reader is a file", |h| {
            fs::remove_dir_all(h.join("cwa")).unwrap();
            file(&h.join("cwa"), 0, 0o644);
        }),
        ("symlink to a directory", |h| {
            dir(&h.join("../t"), 0o755);
            symlink("../../t", h.join("cwa/l")).unwrap();
        }),
        ("symlink to a file", |h| {
            symlink(KEY, h.join("cwa/l")).unwrap()
        }),
        ("broken symlink", |h| {
            symlink("nowhere", h.join("cwa/l")).unwrap()
        }),
        ("hard link", |h| {
            fs::hard_link(h.join("cwa").join(KEY), h.join("kavita/hl")).unwrap()
        }),
        ("fifo", |h| fifo(&h.join("cwa/p"))),
        ("nested fifo", |h| {
            dir(&h.join("cwa/x"), 0o755);
            fifo(&h.join("cwa/x/p"));
        }),
        ("root is a symlink", |h| {
            fs::rename(h, h.with_extension("real")).unwrap();
            symlink("h.real", h).unwrap();
        }),
    ];
    for (name, setup) in cases {
        let tree = Tree::new();
        hub(&tree.path("h"), &["cwa", "kavita"]);
        setup(&tree.path("h"));
        let before = snapshot(&tree.0);
        let (uid, gid) = ids(&tree);
        assert_eq!(
            outcome(&[
                "prepare-hub-data",
                &tree.arg("h"),
                &uid,
                &gid,
                "cwa",
                "kavita"
            ]),
            (3, String::new(), String::new()),
            "{name}"
        );
        assert_eq!(snapshot(&tree.0), before, "{name}");
    }
}

// ------------------------------------------------------------ remove-hub-keys

#[test]
fn remove_hub_keys_removes_and_is_idempotent() {
    let tree = Tree::new();
    hub(&tree.path("h"), &["cwa", "kavita"]);
    fs::remove_file(tree.path("h/kavita").join(KEY)).unwrap();
    let h = tree.arg("h");
    for _ in 0..2 {
        assert_eq!(
            outcome(&["remove-hub-keys", &h, "cwa", "kavita"]),
            (0, String::new(), String::new())
        );
    }
    assert!(!tree.path("h/cwa").join(KEY).exists());
    assert!(tree.path("h/cwa").is_dir() && tree.path("h/kavita").is_dir());
}

#[test]
fn remove_hub_keys_rejects_any_unsafe_key_without_removing_the_others() {
    type Setup = fn(&Path);
    let cases: [(&str, Setup); 5] = [
        ("wrong size", |h| {
            file(&h.join("kavita").join(KEY), 31, 0o600)
        }),
        ("wrong mode", |h| {
            fs::set_permissions(
                h.join("kavita").join(KEY),
                fs::Permissions::from_mode(0o640),
            )
            .unwrap()
        }),
        ("hard link", |h| {
            fs::hard_link(h.join("kavita").join(KEY), h.join("hl")).unwrap()
        }),
        ("symlink", |h| {
            fs::remove_file(h.join("kavita").join(KEY)).unwrap();
            symlink("../cwa/reader_session_key", h.join("kavita").join(KEY)).unwrap();
        }),
        ("directory", |h| {
            fs::remove_file(h.join("kavita").join(KEY)).unwrap();
            dir(&h.join("kavita").join(KEY), 0o700);
        }),
    ];
    for (name, setup) in cases {
        let tree = Tree::new();
        hub(&tree.path("h"), &["cwa", "kavita"]);
        setup(&tree.path("h"));
        let before = snapshot(&tree.0);
        assert_eq!(
            outcome(&["remove-hub-keys", &tree.arg("h"), "cwa", "kavita"]),
            (3, String::new(), String::new()),
            "{name}"
        );
        assert_eq!(snapshot(&tree.0), before, "{name}");
    }
}

#[test]
fn remove_hub_keys_missing_or_symlinked_directories_fail() {
    let tree = Tree::new();
    hub(&tree.path("missing-reader"), &["cwa"]);
    hub(&tree.path("symlinked-reader"), &["kavita"]);
    dir(&tree.path("t"), 0o755);
    symlink("../t", tree.path("symlinked-reader/cwa")).unwrap();
    for root in ["missing-reader", "symlinked-reader", "nope"] {
        assert_eq!(
            outcome(&["remove-hub-keys", &tree.arg(root), "cwa", "kavita"]),
            (1, String::new(), FAILED.to_owned()),
            "{root}"
        );
    }
    assert!(tree.path("missing-reader/cwa").join(KEY).exists());
}

// ----------------------------------------------------------- inspect-hub-keys

#[test]
fn inspect_hub_keys_prints_sorted_compact_json() {
    let tree = Tree::new();
    let (uid, _) = ids(&tree);
    hub(&tree.path("both"), &["cwa", "kavita"]);
    hub(&tree.path("none"), &["cwa", "kavita"]);
    for reader in ["cwa", "kavita"] {
        fs::remove_file(tree.path("none").join(reader).join(KEY)).unwrap();
    }
    hub(&tree.path("no-dir"), &["kavita"]);
    let cases = [
        (
            vec!["kavita", "cwa"],
            "both",
            "{\"cwa\":true,\"kavita\":true}\n",
        ),
        (
            vec!["cwa", "kavita"],
            "none",
            "{\"cwa\":false,\"kavita\":false}\n",
        ),
        (
            vec!["cwa", "kavita"],
            "no-dir",
            "{\"cwa\":false,\"kavita\":true}\n",
        ),
        (vec!["kavita"], "both", "{\"kavita\":true}\n"),
    ];
    for (readers, root, expected) in cases {
        let root = tree.arg(root);
        let mut args = vec!["inspect-hub-keys", &root, &uid];
        args.extend(readers);
        assert_eq!(outcome(&args), (0, expected.to_owned(), String::new()));
    }
}

#[test]
fn inspect_hub_keys_rejections_and_failures() {
    type Setup = fn(&Path);
    let rejected: [(&str, Setup); 5] = [
        ("wrong size", |h| {
            file(&h.join("kavita").join(KEY), 31, 0o600)
        }),
        ("wrong mode", |h| {
            fs::set_permissions(h.join("cwa").join(KEY), fs::Permissions::from_mode(0o640)).unwrap()
        }),
        ("hard link", |h| {
            fs::hard_link(h.join("cwa").join(KEY), h.join("hl")).unwrap()
        }),
        ("symlink", |h| {
            fs::remove_file(h.join("cwa").join(KEY)).unwrap();
            symlink("../kavita/reader_session_key", h.join("cwa").join(KEY)).unwrap();
        }),
        ("key is a directory", |h| {
            fs::remove_file(h.join("cwa").join(KEY)).unwrap();
            dir(&h.join("cwa").join(KEY), 0o700);
        }),
    ];
    for (name, setup) in rejected {
        let tree = Tree::new();
        let (uid, _) = ids(&tree);
        hub(&tree.path("h"), &["cwa", "kavita"]);
        setup(&tree.path("h"));
        assert_eq!(
            outcome(&["inspect-hub-keys", &tree.arg("h"), &uid, "cwa", "kavita"]),
            (3, String::new(), String::new()),
            "{name}"
        );
    }
    let tree = Tree::new();
    let (uid, _) = ids(&tree);
    let wrong_owner = (uid.parse::<u32>().unwrap() + 1).to_string();
    hub(&tree.path("h"), &["cwa"]);
    assert_eq!(
        outcome(&["inspect-hub-keys", &tree.arg("h"), &wrong_owner, "cwa"]).0,
        3
    );
    // A reader that is a file or a symlink, and a missing root, are failures (exit 1).
    file(&tree.path("f"), 0, 0o644);
    dir(&tree.path("s"), 0o755);
    dir(&tree.path("t"), 0o755);
    symlink("../t", tree.path("s/cwa")).unwrap();
    dir(&tree.path("ff"), 0o755);
    file(&tree.path("ff/cwa"), 0, 0o644);
    for root in ["s", "ff", "nope"] {
        assert_eq!(
            outcome(&["inspect-hub-keys", &tree.arg(root), &uid, "cwa"]),
            (1, String::new(), FAILED.to_owned()),
            "{root}"
        );
    }
}

// ------------------------------------------------------------- verify-hub-data

/// Python checks the root's owner (101) first, so every tree this unprivileged
/// test can build is rejected with 3 before any other check; a missing root is
/// an exception (1). The positive path and the later checks run as UID 101 in
/// `root_cases_in_user_namespace`.
#[test]
fn verify_hub_data_without_owner_101() {
    let tree = Tree::new();
    hub(&tree.path("h"), &["cwa", "kavita"]);
    fs::set_permissions(tree.path("h"), fs::Permissions::from_mode(0o2750)).unwrap();
    hub(&tree.path("keyless"), &["cwa"]);
    fs::remove_file(tree.path("keyless/cwa").join(KEY)).unwrap();
    dir(&tree.path("t"), 0o755);
    symlink("t", tree.path("link")).unwrap();
    for (root, readers, expected) in [
        ("h", vec!["cwa", "kavita"], 3),
        ("keyless", vec!["cwa"], 3),
        ("link", vec!["cwa"], 3),
        ("nope", vec!["cwa"], 1),
    ] {
        let root = tree.arg(root);
        let mut args = vec!["verify-hub-data", root.as_str()];
        args.extend(readers);
        assert_eq!(outcome(&args).0, expected, "{args:?}");
    }
}

// ------------------------------------------------------------ remove-credential

#[test]
fn remove_credential_removes_only_a_private_key() {
    let tree = Tree::new();
    dir(&tree.path("ok"), 0o755);
    file(&tree.path("ok").join(KEY), 32, 0o600);
    assert_eq!(
        outcome(&["remove-credential", &tree.arg("ok"), KEY]),
        (0, String::new(), String::new())
    );
    assert!(!tree.path("ok").join(KEY).exists());

    type Setup = fn(&Path);
    let rejected: [(&str, Setup); 4] = [
        ("wrong size", |d| file(&d.join(KEY), 33, 0o600)),
        ("wrong mode", |d| file(&d.join(KEY), 32, 0o644)),
        ("symlink", |d| {
            file(&d.join("real"), 32, 0o600);
            symlink("real", d.join(KEY)).unwrap();
        }),
        ("hard link", |d| {
            file(&d.join(KEY), 32, 0o600);
            fs::hard_link(d.join(KEY), d.join("hl")).unwrap();
        }),
    ];
    for (name, setup) in rejected {
        let tree = Tree::new();
        dir(&tree.path("d"), 0o755);
        setup(&tree.path("d"));
        let before = snapshot(&tree.0);
        assert_eq!(
            outcome(&["remove-credential", &tree.arg("d"), KEY]),
            (3, String::new(), String::new()),
            "{name}"
        );
        assert_eq!(snapshot(&tree.0), before, "{name}");
    }
}

#[test]
fn remove_credential_missing_key_or_root_fails() {
    let tree = Tree::new();
    dir(&tree.path("empty"), 0o755);
    dir(&tree.path("t"), 0o755);
    symlink("t", tree.path("link")).unwrap();
    for root in ["empty", "link", "nope"] {
        assert_eq!(
            outcome(&["remove-credential", &tree.arg(root), KEY]),
            (1, String::new(), FAILED.to_owned()),
            "{root}"
        );
    }
}

// --------------------------------------------------------------- image-version

/// Run a freshly copied executable. Another test thread forking while the copy
/// was open for writing makes `exec` fail with ETXTBSY until that fork execs.
fn run_copy(exe: &Path, args: &[&str]) -> Output {
    for _ in 0..100 {
        match Command::new(exe).args(args).output() {
            Err(error) if error.kind() == std::io::ErrorKind::ExecutableFileBusy => {
                thread::sleep(std::time::Duration::from_millis(20));
            }
            result => return result.unwrap(),
        }
    }
    panic!("executable stayed busy");
}

#[test]
fn image_version_reads_version_beside_the_executable() {
    let tree = Tree::new();
    dir(&tree.path("app"), 0o755);
    let exe = tree.path("app/bt-admin");
    fs::copy(BIN, &exe).unwrap();
    // (VERSION bytes, exit for "2.5.3", for "", for "2.5.4")
    type VersionCase<'a> = (&'a str, Option<&'a [u8]>, [i32; 3]);
    let cases: [VersionCase; 9] = [
        ("plain", Some(b"2.5.3\n"), [0, 3, 3]),
        ("ascii whitespace", Some(b" 2.5.3 \t\r\n"), [0, 3, 3]),
        ("separators", Some(b"\x1c2.5.3\x1f\n"), [0, 3, 3]),
        (
            "no-break space",
            Some("\u{a0}2.5.3\u{a0}".as_bytes()),
            [0, 3, 3],
        ),
        ("empty", Some(b""), [3, 0, 3]),
        ("missing", None, [1, 1, 1]),
        ("invalid utf-8", Some(b"\xff2.5.3"), [1, 1, 1]),
        ("inner space", Some(b"2. 5.3"), [3, 3, 3]),
        ("other", Some(b"2.5.4\n"), [3, 3, 0]),
    ];
    for (name, content, expected) in cases {
        let _ = fs::remove_file(tree.path("app/VERSION"));
        if let Some(content) = content {
            fs::write(tree.path("app/VERSION"), content).unwrap();
        }
        for (wanted, code) in ["2.5.3", "", "2.5.4"].into_iter().zip(expected) {
            let out = run_copy(&exe, &["1", "image-version", wanted]);
            assert_eq!(out.status.code(), Some(code), "{name} vs {wanted:?}");
            assert!(out.stdout.is_empty(), "{name}");
        }
    }
    // The executable is canonicalized: a symlink finds the VERSION beside its target.
    fs::write(tree.path("app/VERSION"), "2.5.3\n").unwrap();
    dir(&tree.path("elsewhere"), 0o755);
    symlink(&exe, tree.path("elsewhere/bt-admin")).unwrap();
    let out = run_copy(
        &tree.path("elsewhere/bt-admin"),
        &["1", "image-version", "2.5.3"],
    );
    assert_eq!(out.status.code(), Some(0));
}

// ---------------------------------------------------------------------- probes

fn http_response(status: &str, headers: &[(&str, &str)], body: &[u8]) -> Vec<u8> {
    let mut text = format!("HTTP/1.1 {status}\r\n");
    for (name, value) in headers {
        text.push_str(&format!("{name}: {value}\r\n"));
    }
    text.push_str(&format!(
        "Content-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    ));
    let mut bytes = text.into_bytes();
    bytes.extend_from_slice(body);
    bytes
}

/// Loopback authority serving canned responses; records every requested path.
struct Authority {
    address: SocketAddr,
    requests: Arc<Mutex<Vec<String>>>,
}

fn authority() -> Authority {
    let plain = [("Content-Type", "text/plain")];
    let html = [("Content-Type", "text/html")];
    let mut routes: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    for code in [200, 204, 301, 302, 401, 403, 404, 418, 499, 500, 503] {
        routes.insert(
            format!("/s{code}"),
            http_response(&format!("{code} X"), &plain, b""),
        );
    }
    routes.insert(
        "/redirect".into(),
        http_response("302 Found", &[("Location", "/s200")], b""),
    );
    routes.insert("/html".into(), http_response("200 OK", &html, b"<html>"));
    routes.insert(
        "/chunked".into(),
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n6\r\n<html>\r\n7\r\n</html>\r\n0\r\n\r\n".to_vec(),
    );
    let mut early_hints =
        b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>; rel=preload; as=style\r\n\r\n".to_vec();
    early_hints.extend(http_response("200 OK", &html, b"<html>"));
    routes.insert("/early-hints".into(), early_hints);
    routes.insert(
        "/htmlcs".into(),
        http_response(
            "200 OK",
            &[("Content-Type", "TEXT/HTML; charset=UTF-8")],
            b"<html>",
        ),
    );
    routes.insert(
        "/htmlbad".into(),
        http_response("200 OK", &[("Content-Type", "text/html/x")], b"<html>"),
    );
    routes.insert("/noct".into(), http_response("200 OK", &[], b"hi"));
    routes.insert(
        "/json".into(),
        http_response("200 OK", &[("Content-Type", "application/json")], b"{}"),
    );
    routes.insert(
        "/big".into(),
        http_response("200 OK", &html, &vec![b'x'; 10_000]),
    );
    routes.insert("/html401".into(), http_response("401 U", &html, b"<html>"));
    routes.insert("/html500".into(), http_response("500 E", &html, b"<html>"));
    let routes = Arc::new(routes);
    let requests = Arc::new(Mutex::new(Vec::new()));
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let log = requests.clone();
    thread::spawn(move || {
        for stream in listener.incoming() {
            let (routes, log) = (routes.clone(), log.clone());
            thread::spawn(move || {
                let mut stream = stream.unwrap();
                let mut head = Vec::new();
                let mut chunk = [0u8; 1024];
                while !head.windows(4).any(|w| w == b"\r\n\r\n") {
                    match stream.read(&mut chunk) {
                        Ok(0) | Err(_) => return,
                        Ok(n) => head.extend_from_slice(&chunk[..n]),
                    }
                }
                let line = String::from_utf8_lossy(&head);
                let path = line.split(' ').nth(1).unwrap_or("").to_owned();
                log.lock().unwrap().push(path.clone());
                if let Some(reply) = routes.get(&path) {
                    let _ = stream.write_all(reply);
                }
            });
        }
    });
    Authority { address, requests }
}

fn closed_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn exit(args: &[&str]) -> i32 {
    outcome(args).0
}

#[test]
fn http_probes_classify_statuses_like_python() {
    let server = authority();
    let base = format!("http://{}", server.address);
    // (path, probe-http, probe-auth, reader-auth cwa, reader-auth kavita)
    let table: [(&str, [i32; 4]); 20] = [
        ("/s200", [0, 3, 3, 3]),
        ("/s204", [0, 3, 3, 3]),
        ("/s301", [0, 0, 0, 0]),
        ("/s302", [0, 0, 0, 0]),
        ("/s401", [0, 0, 0, 0]),
        ("/s403", [0, 0, 0, 0]),
        ("/s404", [0, 3, 3, 3]),
        ("/s418", [0, 3, 3, 3]),
        ("/s499", [0, 3, 3, 3]),
        ("/s500", [3, 3, 3, 3]),
        ("/s503", [3, 3, 3, 3]),
        ("/html", [0, 3, 0, 3]),
        ("/chunked", [0, 3, 0, 3]),
        ("/htmlcs", [0, 3, 0, 3]),
        ("/htmlbad", [0, 3, 3, 3]),
        ("/noct", [0, 3, 3, 3]),
        ("/json", [0, 3, 3, 3]),
        ("/big", [0, 3, 0, 3]),
        ("/html401", [0, 0, 0, 0]),
        ("/html500", [3, 3, 3, 3]),
    ];
    for (path, expected) in table {
        let url = format!("{base}{path}");
        let got = [
            exit(&["probe-http", &url]),
            exit(&["probe-auth", &url]),
            exit(&["probe-reader-auth", "cwa", &url]),
            exit(&["probe-reader-auth", "kavita", &url]),
        ];
        assert_eq!(got, expected, "{path}");
    }
}

#[test]
fn http_probes_classify_final_response_after_early_hints() {
    // Unlike Python urllib's handling of 103, hyper exposes the final 200.
    // Keep this standards-compliant candidate behavior explicitly separate
    // from the strict reference-equivalence matrix.
    let server = authority();
    let url = format!("http://{}/early-hints", server.address);
    assert_eq!(exit(&["probe-http", &url]), 0);
    assert_eq!(exit(&["probe-auth", &url]), 3);
    assert_eq!(exit(&["probe-reader-auth", "cwa", &url]), 0);
    assert_eq!(exit(&["probe-reader-auth", "kavita", &url]), 3);
}

#[test]
fn http_probes_do_not_follow_redirects_or_print() {
    let server = authority();
    let url = format!("http://{}/redirect", server.address);
    let out = bt(&["probe-auth", &url]);
    assert_eq!(
        (out.status.code(), out.stdout, out.stderr),
        (Some(0), vec![], vec![])
    );
    assert_eq!(*server.requests.lock().unwrap(), ["/redirect"]);
}

#[test]
fn http_probes_report_unreachable_targets_as_two() {
    let refused = format!("http://127.0.0.1:{}/", closed_port());
    let server = authority();
    let tls_on_plain = format!("https://{}/s200", server.address);
    // A TLS handshake against a plaintext peer runs into the 5 s timeout: once is enough.
    assert_eq!(exit(&["probe-http", &tls_on_plain]), 2);
    for url in [refused.as_str(), "ftp://127.0.0.1/", "notaurl", ""] {
        assert_eq!(
            outcome(&["probe-http", url]),
            (2, String::new(), String::new()),
            "{url:?}"
        );
        assert_eq!(exit(&["probe-auth", url]), 2, "{url:?}");
        assert_eq!(exit(&["probe-reader-auth", "cwa", url]), 2, "{url:?}");
    }
}

#[test]
fn sqlite_probe_matches_python() {
    let tree = Tree::new();
    let ok = tree.path("ok.db");
    {
        let db = rusqlite::Connection::open(&ok).unwrap();
        db.execute_batch("CREATE TABLE t(a); CREATE INDEX i ON t(a);")
            .unwrap();
        for i in 0..3000 {
            db.execute("INSERT INTO t VALUES (?1)", [i.to_string().repeat(5)])
                .unwrap();
        }
    }
    let mut bytes = fs::read(&ok).unwrap();
    bytes[8192..12288].fill(0);
    fs::write(tree.path("zeroed.db"), bytes).unwrap();
    fs::write(tree.path("text.db"), "hello world ".repeat(500)).unwrap();
    fs::write(tree.path("empty.db"), "").unwrap();
    dir(&tree.path("dir.db"), 0o755);
    for (name, expected) in [
        ("ok.db", 0),
        ("zeroed.db", 3),
        ("text.db", 2),
        ("empty.db", 0),
        ("dir.db", 2),
        ("missing.db", 2),
    ] {
        let path = tree.arg(name);
        assert_eq!(
            outcome(&["probe-sqlite", &path]),
            (expected, String::new(), String::new()),
            "{name}"
        );
    }
    // Probing is read-only: nothing was created.
    assert!(!tree.path("missing.db").exists());
}

// ------------------------------------------------- identities that need a root

/// UID 101 cannot traverse the build directory, so it runs a world-readable copy.
static RUNTIME_BIN: std::sync::OnceLock<PathBuf> = std::sync::OnceLock::new();

fn runtime_outcome(args: &[&str]) -> (i32, String) {
    let out = Command::new("setpriv")
        .args(["--reuid=101", "--regid=102", "--clear-groups"])
        .arg(RUNTIME_BIN.get().unwrap())
        .arg("1")
        .args(args)
        .output()
        .unwrap();
    (
        out.status.code().unwrap(),
        String::from_utf8(out.stdout).unwrap(),
    )
}

fn command_works(program: &str, args: &[&str]) -> bool {
    Command::new(program)
        .args(args)
        .output()
        .is_ok_and(|out| out.status.success())
}

fn give_to_runtime(path: &Path) {
    rustix::fs::chown(
        path,
        Some(rustix::fs::Uid::from_raw(101)),
        Some(rustix::fs::Gid::from_raw(102)),
    )
    .unwrap();
}

/// chown to 101:102, positive verify-hub-data and the euid comparisons need
/// real identities. Runs directly as root, or in a user namespace that maps
/// 101 (`unshare --map-auto --map-root-user`); otherwise it is skipped.
fn root_cases() {
    if rustix::process::geteuid().as_raw() != 0
        || !command_works(
            "setpriv",
            &["--reuid=101", "--regid=102", "--clear-groups", "true"],
        )
    {
        println!("SKIP root-only cases: need root with uid 101 mappable (unshare --map-auto)");
        return;
    }
    let tree = Tree::new();
    fs::copy(BIN, tree.path("bt-admin")).unwrap();
    fs::set_permissions(tree.path("bt-admin"), fs::Permissions::from_mode(0o755)).unwrap();
    RUNTIME_BIN.set(tree.path("bt-admin")).unwrap();
    let owner = |path: &Path| {
        let meta = fs::symlink_metadata(path).unwrap();
        (meta.uid(), meta.gid(), meta.mode() & 0o7777)
    };

    // prepare-hub-data -> verify-hub-data -> inspect/remove as the runtime user.
    let root = tree.path("hub");
    hub(&root, &["cwa", "kavita"]);
    file(&root.join("cwa/extra"), 1, 0o644);
    let h = tree.arg("hub");
    assert_eq!(
        outcome(&["prepare-hub-data", &h, "101", "102", "cwa", "kavita"]).0,
        0
    );
    assert_eq!(owner(&root), (101, 102, 0o2750));
    assert_eq!(owner(&root.join("cwa")), (101, 102, 0o700));
    assert_eq!(owner(&root.join("cwa/extra")), (101, 102, 0o600));
    assert_eq!(
        outcome(&["verify-hub-data", &h, "cwa", "kavita"]),
        (0, String::new(), String::new())
    );
    assert_eq!(
        runtime_outcome(&["inspect-hub-keys", &h, "101", "kavita", "cwa"]),
        (0, "{\"cwa\":true,\"kavita\":true}\n".to_owned())
    );
    // Root is not the key owner: the euid-bound operation refuses.
    assert_eq!(outcome(&["remove-hub-keys", &h, "cwa", "kavita"]).0, 3);
    assert_eq!(
        runtime_outcome(&["remove-hub-keys", &h, "cwa", "kavita"]).0,
        0
    );
    assert!(!root.join("cwa").join(KEY).exists() && root.join("cwa/extra").exists());
    assert_eq!(
        runtime_outcome(&["inspect-hub-keys", &h, "101", "cwa", "kavita"]),
        (0, "{\"cwa\":false,\"kavita\":false}\n".to_owned())
    );
    assert_eq!(
        runtime_outcome(&["remove-hub-keys", &h, "cwa", "kavita"]).0,
        0
    );
    // The key is gone, so the same tree is now an exception (1), as in Python.
    assert_eq!(outcome(&["verify-hub-data", &h, "cwa", "kavita"]).0, 1);

    // verify-hub-data rejection branches once the owner check passes.
    type Setup = fn(&Path);
    let cases: [(&str, Setup, i32); 5] = [
        (
            "wrong key size",
            |h| file(&h.join("cwa").join(KEY), 31, 0o600),
            3,
        ),
        (
            "wrong key mode",
            |h| {
                fs::set_permissions(h.join("cwa").join(KEY), fs::Permissions::from_mode(0o640))
                    .unwrap()
            },
            3,
        ),
        ("foreign entry", |h| dir(&h.join("other"), 0o700), 3),
        (
            "reader mode",
            |h| fs::set_permissions(h.join("cwa"), fs::Permissions::from_mode(0o750)).unwrap(),
            3,
        ),
        (
            "missing key",
            |h| fs::remove_file(h.join("cwa").join(KEY)).unwrap(),
            1,
        ),
    ];
    for (name, setup, expected) in cases {
        let tree = Tree::new();
        hub(&tree.path("hub"), &["cwa", "kavita"]);
        let h = tree.arg("hub");
        assert_eq!(
            outcome(&["prepare-hub-data", &h, "101", "102", "cwa", "kavita"]).0,
            0,
            "{name}"
        );
        setup(&tree.path("hub"));
        assert_eq!(
            outcome(&["verify-hub-data", &h, "cwa", "kavita"]).0,
            expected,
            "{name}"
        );
    }

    // remove-credential as the key owner (101) versus root.
    dir(&tree.path("cred"), 0o755);
    file(&tree.path("cred").join(KEY), 32, 0o600);
    give_to_runtime(&tree.path("cred").join(KEY));
    give_to_runtime(&tree.path("cred"));
    let c = tree.arg("cred");
    assert_eq!(outcome(&["remove-credential", &c, KEY]).0, 3);
    assert!(tree.path("cred").join(KEY).exists());
    assert_eq!(runtime_outcome(&["remove-credential", &c, KEY]).0, 0);
    assert!(!tree.path("cred").join(KEY).exists());

    // prepare-data owns the tree for 101:102.
    let data = tree.path("data");
    dir(&data.join("sub"), 0o755);
    file(&data.join("sub/f"), 1, 0o644);
    let d = tree.arg("data");
    assert_eq!(outcome(&["prepare-data", &d, "101", "102"]).0, 0);
    assert_eq!(owner(&data), (101, 102, 0o2750));
    assert_eq!(owner(&data.join("sub")), (101, 102, 0o2750));
    assert_eq!(owner(&data.join("sub/f")), (101, 102, 0o640));

    // -xdev: a mount point is listed (owned) but never descended into.
    let mounted = tree.path("mdata");
    dir(&mounted.join("mnt"), 0o755);
    let mnt = mounted.join("mnt");
    if command_works("mount", &["-t", "tmpfs", "none", mnt.to_str().unwrap()]) {
        file(&mnt.join("inner"), 1, 0o644);
        dir(&mnt.join("deep"), 0o755);
        let m = tree.arg("mdata");
        assert_eq!(outcome(&["prepare-data", &m, "101", "102"]).0, 0);
        assert_eq!(owner(&mnt), (101, 102, 0o2750));
        assert_eq!(owner(&mnt.join("inner")), (0, 0, 0o644));
        assert_eq!(owner(&mnt.join("deep")), (0, 0, 0o755));
        let _ = Command::new("umount").arg(&mnt).status();
    } else {
        println!("SKIP mount-point boundary: cannot mount a tmpfs here");
    }
}

#[test]
#[ignore = "re-executed inside a user namespace by root_cases_in_user_namespace"]
fn root_only_inner() {
    root_cases();
}

#[test]
fn root_cases_in_user_namespace() {
    if rustix::process::geteuid().as_raw() == 0 {
        return root_cases();
    }
    let flags = ["--map-auto", "--map-root-user", "--mount"];
    if !command_works("unshare", &[flags[0], flags[1], flags[2], "true"]) {
        println!("SKIP root-only cases: user namespace with subuid mapping unavailable");
        return;
    }
    let test = std::env::current_exe().unwrap();
    let out = Command::new("unshare")
        .args(flags)
        .arg(&test)
        .args(["--exact", "root_only_inner", "--ignored", "--nocapture"])
        .output()
        .unwrap();
    let text =
        String::from_utf8_lossy(&out.stdout).into_owned() + &String::from_utf8_lossy(&out.stderr);
    assert!(out.status.success(), "namespace run failed:\n{text}");
    assert!(
        !text.contains("SKIP root-only"),
        "namespace run skipped:\n{text}"
    );
}
