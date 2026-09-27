#![cfg(feature = "cli")]

use mdtools::patch::{Patch, PatchOp, TaskPatchTarget};
use mdtools::target::TargetSnapshot;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn directory() -> PathBuf {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let directory = std::env::temp_dir().join(format!(
        "mdtools-edit-actions-{}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    std::fs::create_dir(&directory).unwrap();
    directory
}

fn md(root: &Path, args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_md"))
        .env_remove("MD_USAGE_LOG")
        .current_dir(root)
        .args(args)
        .output()
        .unwrap()
}

fn success(output: &Output) {
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

fn observe_task(root: &Path) -> TargetSnapshot {
    let output = md(
        root,
        &[
            "read",
            "doc.md",
            "--query",
            r#"{"type":"task","contains":"Ship"}"#,
            "--save-snapshot",
            "task.json",
        ],
    );
    success(&output);
    serde_json::from_slice(&std::fs::read(root.join("task.json")).unwrap()).unwrap()
}

#[test]
fn snapshot_save_is_content_preserving_and_exclusive() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "# Tasks\n\n- [ ] Ship\n").unwrap();
    let plain = md(&root, &["read", "doc.md", "--section", "Tasks"]);
    let saved = md(
        &root,
        &[
            "read",
            "doc.md",
            "--section",
            "Tasks",
            "--save-snapshot",
            "section.json",
        ],
    );
    success(&saved);
    assert_eq!(plain.stdout, saved.stdout);
    assert!(saved.stderr.is_empty());
    let bytes = std::fs::read(root.join("section.json")).unwrap();
    let full = md(&root, &["read", "doc.md", "--section", "Tasks", "--json"]);
    let read: serde_json::Value = serde_json::from_slice(&full.stdout).unwrap();
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&bytes).unwrap(),
        read["snapshot"]
    );
    let again = md(
        &root,
        &["read", "doc.md", "--save-snapshot", "section.json"],
    );
    assert!(!again.status.success());
    assert!(again.stdout.is_empty());
    assert_eq!(std::fs::read(root.join("section.json")).unwrap(), bytes);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            std::fs::metadata(root.join("section.json"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
    }
}

#[test]
fn action_matches_raw_patch() {
    let root = directory();
    let original = "# Tasks\n\n- [ ] Ship\n";
    std::fs::write(root.join("doc.md"), original).unwrap();
    let snapshot = observe_task(&root);
    let patch = Patch {
        base_revision: snapshot.revision.clone(),
        operations: vec![PatchOp::SetTaskStatus {
            target: TaskPatchTarget::try_from(&snapshot).unwrap(),
            status: mdtools::TaskStatus::Done,
        }],
    };
    std::fs::write(root.join("patch.json"), serde_json::to_vec(&patch).unwrap()).unwrap();
    let raw = md(
        &root,
        &["patch", "doc.md", "--from", "patch.json", "--json"],
    );
    let action = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            "task.json",
            "--status",
            "done",
            "--json",
        ],
    );
    success(&raw);
    success(&action);
    assert_eq!(raw.stdout, action.stdout);
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        original
    );
    let committed = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            "task.json",
            "--status",
            "done",
            "--in-place",
        ],
    );
    success(&committed);
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        "# Tasks\n\n- [x] Ship\n"
    );
    assert!(root.join("task.json").exists());
    let replay = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            "task.json",
            "--status",
            "done",
            "-i",
        ],
    );
    assert_eq!(replay.status.code(), Some(4));
}

#[test]
fn action_rejects_stale_observation() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "- [ ] Ship\n").unwrap();
    observe_task(&root);
    let changed = "- [ ] Ship\n\nUnrelated addition\n";
    std::fs::write(root.join("doc.md"), changed).unwrap();
    let output = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            "task.json",
            "--status",
            "done",
            "-i",
        ],
    );
    assert_eq!(output.status.code(), Some(4));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        changed
    );
}

#[test]
fn snapshot_save_never_clobbers_aliases() {
    let root = directory();
    let original = "# Kept\n";
    std::fs::write(root.join("doc.md"), original).unwrap();
    std::fs::hard_link(root.join("doc.md"), root.join("hard.md")).unwrap();
    #[cfg(unix)]
    std::os::unix::fs::symlink("doc.md", root.join("sym.md")).unwrap();
    for path in ["doc.md", "hard.md", "sym.md", "."] {
        let output = md(&root, &["read", "doc.md", "--save-snapshot", path]);
        assert_eq!(output.status.code(), Some(5), "{path}");
        assert!(output.stdout.is_empty());
        assert_eq!(
            std::fs::read_to_string(root.join("doc.md")).unwrap(),
            original
        );
    }
}

#[test]
fn snapshot_save_rejects_ambiguous_query_without_a_file() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "# Same\n\n# Same\n").unwrap();
    let output = md(
        &root,
        &[
            "read",
            "doc.md",
            "--section",
            "Same",
            "--save-snapshot",
            "snapshot.json",
        ],
    );
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("matched 2 sections"));
    assert!(!root.join("snapshot.json").exists());
}

#[test]
fn snapshot_save_survives_closed_stdout() {
    use std::process::Stdio;
    let root = directory();
    std::fs::write(root.join("doc.md"), "body\n".repeat(100_000)).unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_md"))
        .env_remove("MD_USAGE_LOG")
        .current_dir(&root)
        .args(["read", "doc.md", "--save-snapshot", "snapshot.json"])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    drop(child.stdout.take());
    let output = child.wait_with_output().unwrap();
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("snapshot saved"));
    let _: TargetSnapshot =
        serde_json::from_slice(&std::fs::read(root.join("snapshot.json")).unwrap()).unwrap();
}

#[test]
fn action_preserves_snapshot_authority() {
    let root = directory();
    let original = "- [ ] Ship\n";
    std::fs::write(root.join("doc.md"), original).unwrap();
    observe_task(&root);
    let mut forged: serde_json::Value =
        serde_json::from_slice(&std::fs::read(root.join("task.json")).unwrap()).unwrap();
    forged["guard"]["etag"] = serde_json::json!("0".repeat(64));
    std::fs::write(root.join("task.json"), serde_json::to_vec(&forged).unwrap()).unwrap();
    let output = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            "task.json",
            "--status",
            "done",
            "-i",
        ],
    );
    assert_eq!(output.status.code(), Some(4));
    assert!(String::from_utf8_lossy(&output.stderr).contains("authority"));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        original
    );
}

#[test]
fn snapshot_paths_are_protected_from_usage_logging() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "- [ ] Ship\n").unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_md"))
        .current_dir(&root)
        .env("MD_USAGE_LOG", root.join("task.json"))
        .args([
            "read",
            "doc.md",
            "--query",
            r#"{"type":"task","contains":"Ship"}"#,
            "--save-snapshot",
            "task.json",
        ])
        .output()
        .unwrap();
    success(&output);
    let bytes = std::fs::read(root.join("task.json")).unwrap();
    let _: TargetSnapshot = serde_json::from_slice(&bytes).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_md"))
        .current_dir(&root)
        .env("MD_USAGE_LOG", root.join("task.json"))
        .args([
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            "task.json",
            "--status",
            "done",
        ])
        .output()
        .unwrap();
    success(&output);
    assert_eq!(std::fs::read(root.join("task.json")).unwrap(), bytes);
    let output = Command::new(env!("CARGO_BIN_EXE_md"))
        .current_dir(&root)
        .env("MD_USAGE_LOG", root.join("usage.jsonl"))
        .args(["read", "doc.md", "--save-snapshot", "document.json"])
        .output()
        .unwrap();
    success(&output);
    let record: serde_json::Value =
        serde_json::from_slice(&std::fs::read(root.join("usage.jsonl")).unwrap()).unwrap();
    assert_eq!(record["stdout"]["bytes"], output.stdout.len());
}

#[test]
fn snapshot_publishers_cannot_both_claim_one_path() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "body\n").unwrap();
    let readers: Vec<_> = (0..2)
        .map(|_| {
            Command::new(env!("CARGO_BIN_EXE_md"))
                .env_remove("MD_USAGE_LOG")
                .current_dir(&root)
                .args(["read", "doc.md", "--save-snapshot", "snapshot.json"])
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .spawn()
                .unwrap()
        })
        .collect();
    let successful = readers
        .into_iter()
        .filter_map(|mut child| child.wait().unwrap().success().then_some(()))
        .count();
    assert_eq!(successful, 1);
    let _: TargetSnapshot =
        serde_json::from_slice(&std::fs::read(root.join("snapshot.json")).unwrap()).unwrap();
}

#[test]
fn task_action_accepts_stdin_and_rejects_invalid_inputs() {
    use std::io::Write;
    use std::process::Stdio;
    let root = directory();
    std::fs::write(root.join("doc.md"), "- [ ] Ship\n").unwrap();
    observe_task(&root);
    let mut child = Command::new(env!("CARGO_BIN_EXE_md"))
        .current_dir(&root)
        .env_remove("MD_USAGE_LOG")
        .args([
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            "-",
            "--status",
            "done",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&std::fs::read(root.join("task.json")).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    success(&output);
    assert_eq!(output.stdout, b"- [x] Ship\n");
    std::fs::write(root.join("bad.json"), "{}").unwrap();
    let invalid = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            "bad.json",
            "--status",
            "done",
        ],
    );
    assert_eq!(invalid.status.code(), Some(3));
    assert!(String::from_utf8_lossy(&invalid.stderr).contains("save a fresh observation"));
    let conflict = md(
        &root,
        &[
            "patch",
            "doc.md",
            "--patch",
            "{}",
            "set-task-status",
            "--target",
            "task.json",
            "--status",
            "done",
        ],
    );
    assert_eq!(conflict.status.code(), Some(3));
    let help = md(&root, &["patch", "doc.md", "set-task-status", "--help"]);
    success(&help);
    assert!(String::from_utf8_lossy(&help.stdout).contains("Example:"));
}

#[test]
fn section_action_uses_explicit_placement_and_saved_evidence() {
    for (placement, expected) in [
        (
            "--before",
            "# Parent\n\n## New\n\n## Old\n\nbody\n\n# Last\n",
        ),
        (
            "--after",
            "# Parent\n\n## Old\n\nbody\n\n## New\n\n# Last\n",
        ),
        (
            "--into",
            "# Parent\n\n## Old\n\nbody\n\n### New\n\n# Last\n",
        ),
    ] {
        let root = directory();
        std::fs::write(
            root.join("doc.md"),
            "# Parent\n\n## Old\n\nbody\n\n# Last\n",
        )
        .unwrap();
        std::fs::write(root.join("new.md"), "# New").unwrap();
        success(&md(
            &root,
            &[
                "read",
                "doc.md",
                "--section",
                "Old",
                "--save-snapshot",
                "anchor.json",
            ],
        ));
        let output = md(
            &root,
            &[
                "patch",
                "doc.md",
                "insert-section",
                placement,
                "anchor.json",
                "--from",
                "new.md",
                "-i",
            ],
        );
        success(&output);
        assert_eq!(
            std::fs::read_to_string(root.join("doc.md")).unwrap(),
            expected
        );
        let receipts: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(receipts[0]["outcome"]["disposition"], "inserted");
        let stale = md(
            &root,
            &[
                "patch",
                "doc.md",
                "insert-section",
                placement,
                "anchor.json",
                "--from",
                "new.md",
                "-i",
            ],
        );
        assert_eq!(stale.status.code(), Some(4));
    }
}

#[test]
fn section_action_rejects_missing_conflicting_and_multiple_stdin_inputs() {
    let root = directory();
    for args in [
        vec!["patch", "missing.md", "insert-section", "--from", "-"],
        vec![
            "patch",
            "missing.md",
            "insert-section",
            "--before",
            "a.json",
            "--into",
            "b.json",
            "--from",
            "-",
        ],
    ] {
        let output = md(&root, &args);
        assert_eq!(output.status.code(), Some(2));
    }
    let output = md(
        &root,
        &[
            "patch",
            "missing.md",
            "insert-section",
            "--before",
            "-",
            "--from",
            "-",
        ],
    );
    assert_eq!(output.status.code(), Some(3));
    assert!(String::from_utf8_lossy(&output.stderr).contains("only one"));
}
