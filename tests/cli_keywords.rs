#![cfg(feature = "cli")]

use serde_json::Value;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn fixture() -> PathBuf {
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "mdtools-keywords-{}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos(),
        NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    ));
    std::fs::create_dir(&root).unwrap();
    std::fs::write(
        root.join("doc.md"),
        "# write\n\n- [ ] ship status\n- [x] ship help\n",
    )
    .unwrap();
    root
}

fn md(root: &Path, arguments: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_md"))
        .current_dir(root)
        .env_remove("MD_USAGE_LOG")
        .args(arguments)
        .output()
        .unwrap()
}

fn json(output: Output) -> Value {
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

#[test]
fn word_help_and_version_work_without_a_document() {
    let root = fixture();
    for args in [
        vec!["help"],
        vec!["help", "tasks"],
        vec!["help", "patch", "set", "task"],
        vec!["help", "patch", "replace", "table", "row"],
        vec!["version"],
    ] {
        let output = md(&root, &args);
        assert!(
            output.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(!output.stdout.is_empty());
        assert!(!String::from_utf8_lossy(&output.stdout).contains("--"));
    }
}

#[test]
fn keyword_values_remain_literal_and_filters_may_reorder() {
    let root = fixture();
    let first = json(md(
        &root,
        &[
            "tasks", "doc.md", "text", "status", "status", "pending", "section", "write", "refs",
        ],
    ));
    let second = json(md(
        &root,
        &[
            "tasks", "doc.md", "refs", "section", "write", "status", "pending", "text", "status",
        ],
    ));
    assert_eq!(first, second);
    assert_eq!(first.as_array().unwrap().len(), 1);
    assert_eq!(first[0]["text"], "ship status");
    std::fs::write(root.join("-notes.md"), "# help\n\n- [ ] --status\n").unwrap();
    let negative = json(md(&root, &["tasks", "-notes.md", "text", "--status"]));
    assert_eq!(negative[0]["text"], "--status");
    std::fs::write(root.join("help"), "literal filename\n").unwrap();
    assert_eq!(md(&root, &["read", "help"]).stdout, b"literal filename\n");
}

#[test]
fn keyword_write_preserves_preview_and_stale_reference_guards() {
    let root = fixture();
    let before = std::fs::read(root.join("doc.md")).unwrap();
    let tasks = json(md(&root, &["tasks", "doc.md", "status", "pending", "refs"]));
    let reference = tasks[0]["ref"].as_str().unwrap();
    let mut args = vec![
        "patch", "doc.md", "set", "task", "target", reference, "status", "done",
    ];
    let preview = md(&root, &args);
    assert!(preview.status.success());
    assert_eq!(std::fs::read(root.join("doc.md")).unwrap(), before);
    args.push("write");
    assert!(md(&root, &args).status.success());
    assert_eq!(std::fs::read(root.join("doc.md")).unwrap(), preview.stdout);
    assert_eq!(md(&root, &args).status.code(), Some(4));
    assert_eq!(std::fs::read(root.join("doc.md")).unwrap(), preview.stdout);
}

#[test]
fn invalid_keyword_syntax_never_reads_stdin_or_creates_usage_output() {
    let root = fixture();
    let before = std::fs::read(root.join("doc.md")).unwrap();
    for args in [
        vec!["--help"],
        vec!["tasks", "doc.md", "--status", "pending"],
        vec!["tasks", "doc.md", "text"],
        vec!["tasks", "doc.md", "refs", "refs"],
        vec!["tasks", "doc.md", "unknown", "x"],
        vec!["patch", "doc.md", "set-task-status"],
        vec![
            "patch", "doc.md", "set", "task", "target", "-", "status", "done", "write", "write",
        ],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_md"))
            .current_dir(&root)
            .env("MD_USAGE_LOG", root.join("doc.md"))
            .args(&args)
            .output()
            .unwrap();
        assert!(!output.status.success(), "{args:?}");
        assert_eq!(std::fs::read(root.join("doc.md")).unwrap(), before);
        assert!(
            String::from_utf8_lossy(&output.stderr).contains("md help"),
            "{args:?}"
        );
    }
}

#[test]
fn literal_frontmatter_keys_and_negative_values_survive_translation() {
    let root = fixture();
    std::fs::write(root.join("doc.md"), "+++\npath = 1\n+++\n\nbody\n").unwrap();
    let observed = json(md(&root, &["frontmatter", "doc.md", "refs"]));
    let reference = observed["ref"].as_str().unwrap();
    let output = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set",
            "frontmatter",
            "target",
            reference,
            "key",
            "path",
            "value",
            "-2",
            "write",
        ],
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        json(md(&root, &["frontmatter", "doc.md"]))["value"]["path"],
        -2
    );
}

#[test]
fn every_reflected_help_path_uses_keyword_examples() {
    let root = fixture();
    let schema = json(md(&root, &["schema"]));
    for command in schema["cli_syntax"]["commands"].as_array().unwrap() {
        let mut args = vec!["help"];
        args.extend(
            command["path"]
                .as_array()
                .unwrap()
                .iter()
                .map(|word| word.as_str().unwrap()),
        );
        let output = md(&root, &args);
        assert!(output.status.success(), "{args:?}");
        let help = String::from_utf8(output.stdout).unwrap();
        assert!(!help.contains("--"), "{args:?}: {help}");
    }
}

#[test]
fn syntax_shaped_filenames_are_read_and_edited_as_files() {
    let root = fixture();
    let original = "# Work\n\n- [ ] ship\n";
    for name in [
        "--refs",
        "--help",
        "--json",
        "--",
        "set-task-status",
        "replace-section",
    ] {
        std::fs::write(root.join(name), original).unwrap();
        assert_eq!(
            md(&root, &["read", name]).stdout,
            original.as_bytes(),
            "{name}"
        );
        let tasks = json(md(&root, &["tasks", name, "refs"]));
        let reference = tasks[0]["ref"].as_str().unwrap();
        let output = md(
            &root,
            &[
                "patch", name, "set", "task", "target", reference, "status", "done", "write",
            ],
        );
        assert!(
            output.status.success(),
            "{name}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert_eq!(
            std::fs::read_to_string(root.join(name)).unwrap(),
            original.replace("[ ]", "[x]")
        );
    }
    let output = md(&root, &["read", "doc.md", "__file", "--help"]);
    assert_eq!(output.status.code(), Some(2));
}
