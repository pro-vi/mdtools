#![cfg(feature = "cli")]

use mdtools::patch::{HeadingPatchTarget, Patch, PatchOp, SectionMovePosition, TaskPatchTarget};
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

fn reference(root: &Path, command: &str, extra: &[&str]) -> String {
    let mut args = vec![command, "doc.md", "--refs"];
    args.extend_from_slice(extra);
    let output = md(root, &args);
    success(&output);
    let value: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    let selected = if value.is_array() { &value[0] } else { &value };
    selected["ref"].as_str().unwrap().to_owned()
}

#[test]
fn task_reference_edits_without_snapshot_files_and_rejects_stale_reuse() {
    let root = directory();
    let original = "# Work\n\n- [ ] Ship\n";
    std::fs::write(root.join("doc.md"), original).unwrap();
    let observed = reference(&root, "tasks", &[]);
    let preview = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            &observed,
            "--status",
            "done",
        ],
    );
    success(&preview);
    assert_eq!(preview.stdout, b"# Work\n\n- [x] Ship\n");
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        original
    );
    let edit = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            &observed,
            "--status",
            "done",
            "-i",
        ],
    );
    success(&edit);
    assert_eq!(
        std::fs::read_dir(&root).unwrap().count(),
        1,
        "no evidence file or cache"
    );
    let stale = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            &observed,
            "--status",
            "pending",
            "-i",
        ],
    );
    assert_eq!(stale.status.code(), Some(4));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        "# Work\n\n- [x] Ship\n"
    );
}

#[test]
fn section_reference_replacement_keeps_literal_and_semantic_modes_distinct() {
    let root = directory();
    let original = "# Parent\n\n## Config\n\nold\n\n## Next\n\nkeep\n";
    let payload = "## Config\n\nnew $(literal) ${VALUE} `ticks`\\path\n";
    std::fs::write(root.join("doc.md"), original).unwrap();
    std::fs::write(root.join("payload.md"), payload).unwrap();
    let observed = reference(&root, "read", &["--section", "Config"]);
    let args = [
        "patch",
        "doc.md",
        "replace-section",
        "--target",
        &observed,
        "--from",
        "payload.md",
    ];
    let semantic = md(&root, &args);
    success(&semantic);
    let mut literal_args = args.to_vec();
    literal_args.push("--literal");
    let literal = md(&root, &literal_args);
    success(&literal);
    assert_eq!(
        String::from_utf8(literal.stdout).unwrap(),
        format!("# Parent\n\n{payload}## Next\n\nkeep\n")
    );
    assert_eq!(
        String::from_utf8(semantic.stdout).unwrap(),
        format!("# Parent\n\n{payload}\n## Next\n\nkeep\n")
    );
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        original
    );
}

#[test]
fn inline_section_replacement_matches_file_payload() {
    let original = "# Parent\n\n## Config\n\nold\n\n## Next\n\nkeep\n";
    let payload = "## Config\n\nnew 'quoted' $(literal) ${VALUE} `ticks`\\path 中文\n";
    for literal in [false, true] {
        let root = directory();
        std::fs::write(root.join("doc.md"), original).unwrap();
        std::fs::write(root.join("payload.md"), payload).unwrap();
        let observed = reference(&root, "read", &["--section", "Config"]);
        let mut inline = vec![
            "patch",
            "doc.md",
            "replace-section",
            "--target",
            &observed,
            "--text",
            payload,
        ];
        let mut file = vec![
            "patch",
            "doc.md",
            "replace-section",
            "--target",
            &observed,
            "--from",
            "payload.md",
        ];
        if literal {
            inline.push("--literal");
            file.push("--literal");
        }
        let inline_preview = md(&root, &inline);
        success(&inline_preview);
        let file_preview = md(&root, &file);
        success(&file_preview);
        assert_eq!(inline_preview.stdout, file_preview.stdout);
        assert!(inline_preview.stderr.is_empty());
        assert_eq!(
            std::fs::read_to_string(root.join("doc.md")).unwrap(),
            original
        );
        inline.push("-i");
        let committed = md(&root, &inline);
        success(&committed);
        let receipts: serde_json::Value = serde_json::from_slice(&committed.stdout).unwrap();
        assert_eq!(receipts[0]["outcome"]["disposition"], "replaced");
        assert_eq!(
            std::fs::read(root.join("doc.md")).unwrap(),
            file_preview.stdout
        );
        let stale = md(&root, &inline);
        assert_eq!(stale.status.code(), Some(4));
        assert_eq!(
            std::fs::read(root.join("doc.md")).unwrap(),
            file_preview.stdout
        );
    }
}

#[test]
fn inline_section_insertion_matches_file_payload() {
    let original = "# Parent\n\n## Old\n\nbody\n\n# Last\n";
    for placement in ["--before", "--after", "--into"] {
        for literal in [false, true] {
            let payload = match (literal, placement) {
                (true, "--into") => "### Added\n\nnew\n\n",
                (true, _) => "## Added\n\nnew\n\n",
                (false, _) => "# Added\n\nnew\n",
            };
            let root = directory();
            std::fs::write(root.join("doc.md"), original).unwrap();
            std::fs::write(root.join("payload.md"), payload).unwrap();
            let observed = reference(&root, "read", &["--section", "Old"]);
            let mut inline = vec![
                "patch",
                "doc.md",
                "insert-section",
                placement,
                &observed,
                "--text",
                payload,
            ];
            let mut file = vec![
                "patch",
                "doc.md",
                "insert-section",
                placement,
                &observed,
                "--from",
                "payload.md",
            ];
            if literal {
                inline.push("--literal");
                file.push("--literal");
            }
            let preview = md(&root, &inline);
            success(&preview);
            let expected = md(&root, &file);
            success(&expected);
            assert_eq!(preview.stdout, expected.stdout);
            assert_eq!(
                std::fs::read_to_string(root.join("doc.md")).unwrap(),
                original
            );
            inline.push("-i");
            let committed = md(&root, &inline);
            success(&committed);
            let receipts: serde_json::Value = serde_json::from_slice(&committed.stdout).unwrap();
            assert_eq!(receipts[0]["outcome"]["disposition"], "inserted");
            assert_eq!(std::fs::read(root.join("doc.md")).unwrap(), expected.stdout);
            assert_eq!(md(&root, &inline).status.code(), Some(4));
            assert_eq!(std::fs::read(root.join("doc.md")).unwrap(), expected.stdout);
        }
        let root = directory();
        std::fs::write(root.join("doc.md"), original).unwrap();
        std::fs::write(root.join("bad.md"), "# Wrong level\n\nbody\n\n").unwrap();
        let observed = reference(&root, "read", &["--section", "Old"]);
        for source in [
            vec!["--from", "bad.md"],
            vec!["--text", "# Wrong level\n\nbody\n\n"],
        ] {
            let mut args = vec![
                "patch",
                "doc.md",
                "insert-section",
                placement,
                &observed,
                "--literal",
                "-i",
            ];
            args.extend(source);
            assert_eq!(md(&root, &args).status.code(), Some(3));
            assert_eq!(
                std::fs::read_to_string(root.join("doc.md")).unwrap(),
                original
            );
        }
    }
}

#[test]
fn inline_section_sources_are_exclusive_before_file_access() {
    let root = directory();
    for (action, target_flag) in [
        ("replace-section", "--target"),
        ("insert-section", "--before"),
    ] {
        let help = md(&root, &["patch", "doc.md", action, "--help"]);
        success(&help);
        assert!(String::from_utf8_lossy(&help.stdout).contains("--text"));
        for payload in [
            vec![],
            vec!["--from", "missing-payload.md", "--text", "# New"],
        ] {
            let mut arguments = vec![
                "patch",
                "missing.md",
                action,
                target_flag,
                "missing-snapshot.json",
                "-i",
            ];
            arguments.extend(payload);
            let output = md(&root, &arguments);
            assert_eq!(output.status.code(), Some(2));
            assert!(output.stdout.is_empty());
            assert!(String::from_utf8_lossy(&output.stderr).contains("Usage:"));
            assert!(!root.join("missing.md").exists());
        }
    }
}

#[test]
fn inline_section_payload_allows_snapshot_stdin() {
    use std::io::Write;
    use std::process::Stdio;
    let root = directory();
    let original = "# Config\n\nold\n\n# Last\n\nkeep\n";
    std::fs::write(root.join("doc.md"), original).unwrap();
    let observed = md(&root, &["read", "doc.md", "--section", "Config", "--json"]);
    success(&observed);
    let value: serde_json::Value = serde_json::from_slice(&observed.stdout).unwrap();
    let payload = "# Config\n\nnew\n\n";
    let mut child = Command::new(env!("CARGO_BIN_EXE_md"))
        .current_dir(&root)
        .env_remove("MD_USAGE_LOG")
        .args([
            "patch",
            "doc.md",
            "replace-section",
            "--target",
            "-",
            "--text",
            payload,
            "--literal",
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
        .write_all(&serde_json::to_vec(&value["snapshot"]).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    success(&output);
    assert_eq!(output.stdout, b"# Config\n\nnew\n\n# Last\n\nkeep\n");
    assert!(output.stderr.is_empty());
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        original
    );
}

#[test]
fn frontmatter_container_reference_supports_inline_values_and_explicit_key_paths() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "# Body\n").unwrap();
    let observed = reference(&root, "frontmatter", &[]);
    success(&md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-frontmatter",
            "--target",
            &observed,
            "--key",
            "release.channel",
            "--value",
            "\"stable\"",
            "-i",
        ],
    ));
    let observed = reference(&root, "frontmatter", &[]);
    success(&md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-frontmatter",
            "--target",
            &observed,
            "--key-path",
            "[\"literal.dot/文\"]",
            "--value",
            "true",
            "-i",
        ],
    ));
    let data: serde_json::Value =
        serde_json::from_slice(&md(&root, &["frontmatter", "doc.md"]).stdout).unwrap();
    assert_eq!(data["value"]["release"]["channel"], "stable");
    assert_eq!(data["value"]["literal.dot/文"], true);
    let observed = reference(&root, "frontmatter", &[]);
    success(&md(
        &root,
        &[
            "patch",
            "doc.md",
            "delete-frontmatter",
            "--target",
            &observed,
            "--key-path",
            "[\"literal.dot/文\"]",
            "-i",
        ],
    ));
    let data: serde_json::Value =
        serde_json::from_slice(&md(&root, &["frontmatter", "doc.md"]).stdout).unwrap();
    assert!(data["value"].get("literal.dot/文").is_none());
}

#[test]
fn inline_frontmatter_values_are_json_not_argument_strings() {
    for value in [
        serde_json::json!("stable"),
        serde_json::json!(true),
        serde_json::json!(-2),
        serde_json::json!([1, "two"]),
        serde_json::json!({"nested":false}),
        serde_json::Value::Null,
    ] {
        let root = directory();
        std::fs::write(root.join("doc.md"), "# Body\n").unwrap();
        let observed = reference(&root, "frontmatter", &[]);
        success(&md(
            &root,
            &[
                "patch",
                "doc.md",
                "set-frontmatter",
                "--target",
                &observed,
                "--key",
                "value",
                "--value",
                &value.to_string(),
                "-i",
            ],
        ));
        let actual: serde_json::Value =
            serde_json::from_slice(&md(&root, &["frontmatter", "doc.md"]).stdout).unwrap();
        assert_eq!(actual["value"]["value"], value);
    }
    let root = directory();
    let invalid = md(
        &root,
        &[
            "patch",
            "missing.md",
            "set-frontmatter",
            "--target",
            "missing.json",
            "--value",
            "not JSON",
        ],
    );
    assert_eq!(invalid.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&invalid.stderr).contains("expected a JSON value"));
}

#[test]
fn toml_reference_field_edit_preserves_comments_quotes_and_body() {
    let root = directory();
    let source = "+++\n# configuration\ntitle = 'Release Notes'\n\n[release]\nchannel = \"beta\" # keep\nversion = '1.2.3'\n+++\n\n# Body\n\nKeep this.\n";
    std::fs::write(root.join("doc.md"), source).unwrap();
    let observed = reference(&root, "frontmatter", &[]);
    let preview = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-frontmatter",
            "--target",
            &observed,
            "--key",
            "release.channel",
            "--value",
            "\"stable\"",
        ],
    );
    success(&preview);
    assert_eq!(
        String::from_utf8(preview.stdout).unwrap(),
        source.replace("\"beta\"", "\"stable\"")
    );
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        source
    );
    success(&md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-frontmatter",
            "--target",
            &observed,
            "--key",
            "release.channel",
            "--value",
            "\"stable\"",
            "-i",
        ],
    ));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        source.replace("\"beta\"", "\"stable\"")
    );
    let current = std::fs::read_to_string(root.join("doc.md")).unwrap();
    let observed = reference(&root, "frontmatter", &[]);
    for invalid in ["null", "18446744073709551615"] {
        let result = md(
            &root,
            &[
                "patch",
                "doc.md",
                "set-frontmatter",
                "--target",
                &observed,
                "--key",
                "release.channel",
                "--value",
                invalid,
                "-i",
            ],
        );
        assert!(!result.status.success());
        assert_eq!(
            std::fs::read_to_string(root.join("doc.md")).unwrap(),
            current
        );
    }
}

#[test]
fn reference_action_rejects_malformed_wrong_kind_and_conflicting_field_inputs() {
    let root = directory();
    let original = "---\ntitle: Before\n---\n\n# Body\n";
    std::fs::write(root.join("doc.md"), original).unwrap();
    let container = reference(&root, "frontmatter", &[]);
    for key in ["", ".title", "title.", "release..channel"] {
        let result = md(
            &root,
            &[
                "patch",
                "doc.md",
                "set-frontmatter",
                "--target",
                &container,
                "--key",
                key,
                "--value",
                "true",
                "-i",
            ],
        );
        assert!(!result.status.success());
    }
    let wrong_kind = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            &container,
            "--status",
            "done",
            "-i",
        ],
    );
    assert_eq!(wrong_kind.status.code(), Some(3));
    let invalid_ref = md(
        &root,
        &[
            "patch",
            "doc.md",
            "delete-section",
            "--target",
            "@bad",
            "-i",
        ],
    );
    assert_eq!(invalid_ref.status.code(), Some(3));
    assert!(!String::from_utf8_lossy(&invalid_ref.stderr).contains("cannot read protocol file"));
    let conflict = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-frontmatter",
            "--target",
            &container,
            "--key",
            "title",
            "--key-path",
            "[\"title\"]",
            "--value",
            "true",
            "-i",
        ],
    );
    assert_eq!(conflict.status.code(), Some(2));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        original
    );
}

#[test]
fn reference_pair_move_and_table_row_edit_keep_existing_patch_authority() {
    let root = directory();
    let original = "# One\n\nfirst\n\n# Two\n\nsecond\n";
    std::fs::write(root.join("doc.md"), original).unwrap();
    let first = reference(&root, "read", &["--section", "One"]);
    let second = reference(&root, "read", &["--section", "Two"]);
    let document = mdtools::document::Document::parse(original).unwrap();
    let expected = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::MoveSection {
            source: HeadingPatchTarget::try_from(
                document
                    .resolve_reference(&second.parse().unwrap())
                    .unwrap()
                    .snapshot(),
            )
            .unwrap(),
            destination: HeadingPatchTarget::try_from(
                document
                    .resolve_reference(&first.parse().unwrap())
                    .unwrap()
                    .snapshot(),
            )
            .unwrap(),
            position: SectionMovePosition::BeforeSibling,
            keep_level: false,
        }],
    }
    .apply(&document)
    .unwrap()
    .document;
    success(&md(
        &root,
        &[
            "patch",
            "doc.md",
            "move-section",
            "--source",
            &second,
            "--before",
            &first,
            "-i",
        ],
    ));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        expected.source()
    );
    std::fs::write(
        root.join("doc.md"),
        "| Key | Value |\n| --- | --- |\n| a | before |\n",
    )
    .unwrap();
    let query = r#"{"type":"kind","kind":"table_row"}"#;
    let row = reference(&root, "read", &["--query", query]);
    std::fs::write(root.join("row.md"), "| a | after |\n").unwrap();
    success(&md(
        &root,
        &[
            "patch",
            "doc.md",
            "replace-table-row",
            "--target",
            &row,
            "--from",
            "row.md",
            "-i",
        ],
    ));
    assert!(std::fs::read_to_string(root.join("doc.md"))
        .unwrap()
        .contains("| a | after |"));
    let stale = md(
        &root,
        &[
            "patch",
            "doc.md",
            "delete-table-row",
            "--target",
            &row,
            "-i",
        ],
    );
    assert_eq!(stale.status.code(), Some(4));
}

#[test]
fn reference_operands_do_not_hide_payload_paths_from_usage_protection() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "before\n").unwrap();
    let block = reference(
        &root,
        "read",
        &["--query", r#"{"type":"kind","kind":"block"}"#],
    );
    // The same text is a reference in --target and an actual filename in --from.
    let payload = root.join(&block);
    std::fs::write(&payload, "after\n").unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_md"))
        .current_dir(&root)
        .env("MD_USAGE_LOG", &payload)
        .args([
            "patch",
            "doc.md",
            "replace-block",
            "--target",
            &block,
            "--from",
            &block,
            "-i",
        ])
        .output()
        .unwrap();
    success(&output);
    assert_eq!(std::fs::read_to_string(&payload).unwrap(), "after\n");
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        "after\n"
    );
}

#[test]
fn reference_commit_survives_receipt_output_failure_without_retry() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "- [ ] Ship\n").unwrap();
    let observed = reference(&root, "tasks", &[]);
    let mut child = Command::new(env!("CARGO_BIN_EXE_md"))
        .current_dir(&root)
        .env_remove("MD_USAGE_LOG")
        .args([
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            &observed,
            "--status",
            "done",
            "-i",
        ])
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .unwrap();
    drop(child.stdout.take());
    let result = child.wait_with_output().unwrap();
    success(&result);
    assert!(String::from_utf8_lossy(&result.stderr).contains("file commit succeeded"));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        "- [x] Ship\n"
    );
}

#[test]
fn reference_edits_reject_mixed_revisions_and_field_snapshot_key_reinterpretation() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "# One\n\nfirst\n\n# Two\n\nsecond\n").unwrap();
    let before = reference(&root, "read", &["--section", "One"]);
    let current = "# One\n\nchanged\n\n# Two\n\nsecond\n";
    std::fs::write(root.join("doc.md"), current).unwrap();
    let source = reference(&root, "read", &["--section", "Two"]);
    let mixed = md(
        &root,
        &[
            "patch",
            "doc.md",
            "move-section",
            "--source",
            &source,
            "--before",
            &before,
            "-i",
        ],
    );
    assert_eq!(mixed.status.code(), Some(4));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        current
    );
    let current = "---\ntitle: Before\n---\n\n# Body\n";
    std::fs::write(root.join("doc.md"), current).unwrap();
    let field = reference(
        &root,
        "read",
        &[
            "--address",
            r#"{"kind":"frontmatter_field","path":["title"]}"#,
        ],
    );
    let result = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-frontmatter",
            "--target",
            &field,
            "--key",
            "another",
            "--value",
            "true",
            "-i",
        ],
    );
    assert_eq!(result.status.code(), Some(3));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        current
    );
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

#[test]
fn single_target_actions_match_raw_patches() {
    use mdtools::document::Document;
    use mdtools::fragment::SectionFragment;
    use mdtools::patch::*;
    use mdtools::target::{TargetAddress, TargetKind, TargetSummary};
    use mdtools::BlockKind;
    let table = "| a | b |\n|---|---|\n| one | two |\n| keep | row |\n";
    for (action, source, payload) in [
        ("replace-block", "old\n", Some("new\n")),
        ("delete-block", "old\n", None),
        ("replace-section", "# Old\n\nbody\n", Some("# New\n\nnew")),
        ("delete-section", "# Old\n\nbody\n\n# Kept\n", None),
        (
            "replace-preamble",
            "intro\n\n# Kept\n",
            Some("new intro\n\n"),
        ),
        (
            "set-frontmatter",
            "---\na: old\n---\n\nbody\n",
            Some("null"),
        ),
        ("delete-frontmatter", "---\na: old\n---\n\nbody\n", None),
        ("replace-table-row", table, Some("| x | y |")),
        ("insert-table-row", table, Some("| x | y |")),
        ("delete-table-row", table, None),
    ] {
        let root = directory();
        std::fs::write(root.join("doc.md"), source).unwrap();
        let document = Document::parse(source).unwrap();
        let targets = document.map().unwrap();
        let address = match action {
            "set-frontmatter" | "delete-frontmatter" => TargetAddress::FrontmatterField {
                path: vec!["a".into()],
            },
            "replace-preamble" => TargetAddress::Preamble,
            _ => targets
                .iter()
                .find(|target| match action {
                    "replace-block" | "delete-block" => matches!(
                        target.summary,
                        TargetSummary::Block {
                            kind: BlockKind::Paragraph,
                            ..
                        }
                    ),
                    "replace-section" | "delete-section" => target.kind == TargetKind::Section,
                    "insert-table-row" => matches!(
                        target.summary,
                        TargetSummary::Block {
                            kind: BlockKind::Table,
                            ..
                        }
                    ),
                    _ => target.kind == TargetKind::TableRow,
                })
                .unwrap()
                .address
                .clone(),
        };
        success(&md(
            &root,
            &[
                "read",
                "doc.md",
                "--address",
                &serde_json::to_string(&address).unwrap(),
                "--save-snapshot",
                "target.json",
            ],
        ));
        let observed: TargetSnapshot =
            serde_json::from_slice(&std::fs::read(root.join("target.json")).unwrap()).unwrap();
        let markdown = payload.unwrap_or("").to_string();
        let operation = match action {
            "replace-block" => PatchOp::ReplaceBlock {
                target: ReplaceBlockTarget::try_from(&observed).unwrap(),
                markdown,
            },
            "delete-block" => PatchOp::DeleteBlock {
                target: ReplaceBlockTarget::try_from(&observed).unwrap(),
            },
            "replace-section" => PatchOp::ReplaceSection {
                target: HeadingPatchTarget::try_from(&observed).unwrap(),
                fragment: SectionFragment::Semantic { markdown },
            },
            "delete-section" => PatchOp::DeleteSection {
                target: SectionPatchTarget::try_from(&observed).unwrap(),
            },
            "replace-preamble" => PatchOp::ReplacePreamble {
                target: PreamblePatchTarget::try_from(&observed).unwrap(),
                markdown,
            },
            "set-frontmatter" => PatchOp::SetFrontmatter {
                target: FrontmatterPatchTarget::try_from(&observed).unwrap(),
                value: serde_json::Value::Null,
            },
            "delete-frontmatter" => PatchOp::DeleteFrontmatter {
                target: FrontmatterPatchTarget::try_from(&observed).unwrap(),
            },
            "replace-table-row" => PatchOp::ReplaceTableRow {
                target: TableRowPatchTarget::try_from(&observed).unwrap(),
                markdown,
            },
            "insert-table-row" => PatchOp::InsertTableRow {
                target: TablePatchTarget::try_from(&observed).unwrap(),
                row: 1,
                markdown,
            },
            "delete-table-row" => PatchOp::DeleteTableRow {
                target: TableRowPatchTarget::try_from(&observed).unwrap(),
            },
            _ => unreachable!(),
        };
        let patch = Patch {
            base_revision: observed.revision.clone(),
            operations: vec![operation],
        };
        std::fs::write(root.join("raw.json"), serde_json::to_vec(&patch).unwrap()).unwrap();
        let raw = md(&root, &["patch", "doc.md", "--from", "raw.json", "--json"]);
        success(&raw);
        let mut args = vec![
            "patch",
            "doc.md",
            action,
            "--target",
            "target.json",
            "--json",
        ];
        if let Some(payload) = payload {
            std::fs::write(root.join("payload"), payload).unwrap();
            args.extend(["--from", "payload"]);
        }
        if action == "insert-table-row" {
            args.extend(["--row", "1"]);
        }
        let result = md(&root, &args);
        success(&result);
        assert_eq!(result.stdout, raw.stdout, "{action}");
        assert_eq!(
            std::fs::read_to_string(root.join("doc.md")).unwrap(),
            source
        );
        args.push("--in-place");
        success(&md(&root, &args));
        let expected: serde_json::Value = serde_json::from_slice(&raw.stdout).unwrap();
        assert_eq!(
            std::fs::read_to_string(root.join("doc.md")).unwrap(),
            expected["source"].as_str().unwrap(),
            "{action}"
        );
    }
}

#[test]
fn field_actions_preserve_absence_null_and_nochange() {
    let root = directory();
    std::fs::write(root.join("doc.md"), "---\nkept: true\n---\n\nbody\n").unwrap();
    let field = r#"{"kind":"frontmatter_field","path":["added"]}"#;
    let missing = md(
        &root,
        &[
            "read",
            "doc.md",
            "--address",
            field,
            "--save-snapshot",
            "missing.json",
        ],
    );
    success(&missing);
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&missing.stdout).unwrap()["present"],
        false
    );
    std::fs::write(root.join("value.json"), "null").unwrap();
    success(&md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-frontmatter",
            "--target",
            "missing.json",
            "--from",
            "value.json",
            "-i",
        ],
    ));
    let present = md(
        &root,
        &[
            "read",
            "doc.md",
            "--address",
            field,
            "--save-snapshot",
            "present.json",
        ],
    );
    success(&present);
    assert_eq!(
        serde_json::from_slice::<serde_json::Value>(&present.stdout).unwrap(),
        serde_json::json!({"present": true, "value": null})
    );
    for _ in 0..2 {
        let unchanged = md(
            &root,
            &[
                "patch",
                "doc.md",
                "set-frontmatter",
                "--target",
                "present.json",
                "--from",
                "value.json",
                "-i",
            ],
        );
        success(&unchanged);
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&unchanged.stdout).unwrap()[0]["outcome"]
                ["disposition"],
            "no_change"
        );
    }
    std::fs::write(root.join("value.json"), "not JSON").unwrap();
    let before = std::fs::read(root.join("doc.md")).unwrap();
    let invalid = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-frontmatter",
            "--target",
            "present.json",
            "--from",
            "value.json",
            "-i",
        ],
    );
    assert_eq!(invalid.status.code(), Some(3));
    assert_eq!(std::fs::read(root.join("doc.md")).unwrap(), before);
}

#[test]
fn row_actions_retain_container_guards_and_payload_validation() {
    use mdtools::document::Document;
    use mdtools::target::TargetKind;
    let root = directory();
    let source = "| A | B |\n|---|---|\n| one | two |\n";
    std::fs::write(root.join("doc.md"), source).unwrap();
    let document = Document::parse(source).unwrap();
    let row = document
        .map()
        .unwrap()
        .into_iter()
        .find(|s| s.kind == TargetKind::TableRow)
        .unwrap();
    success(&md(
        &root,
        &[
            "read",
            "doc.md",
            "--address",
            &serde_json::to_string(&row.address).unwrap(),
            "--save-snapshot",
            "row.json",
        ],
    ));
    std::fs::write(root.join("payload.md"), "| wrong | column | count |").unwrap();
    let invalid = md(
        &root,
        &[
            "patch",
            "doc.md",
            "replace-table-row",
            "--target",
            "row.json",
            "--from",
            "payload.md",
            "-i",
        ],
    );
    assert!(!invalid.status.success());
    assert!(String::from_utf8_lossy(&invalid.stderr).contains("column"));
    let mut forged = serde_json::to_value(&row).unwrap();
    forged["guard"]["etag"] = serde_json::json!("0".repeat(64));
    std::fs::write(root.join("row.json"), serde_json::to_vec(&forged).unwrap()).unwrap();
    let invalid = md(
        &root,
        &[
            "patch",
            "doc.md",
            "delete-table-row",
            "--target",
            "row.json",
            "-i",
        ],
    );
    assert_eq!(invalid.status.code(), Some(4));
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        source
    );
    let wrong_kind = md(
        &root,
        &[
            "patch",
            "doc.md",
            "delete-block",
            "--target",
            "row.json",
            "-i",
        ],
    );
    assert_eq!(wrong_kind.status.code(), Some(3));
}

#[test]
fn move_and_block_insert_actions_preserve_observation_revisions() {
    use mdtools::document::Document;
    use mdtools::target::TargetKind;
    for (action, source, kind) in [
        (
            "move-block",
            "first\n\nsecond\n\nthird\n",
            TargetKind::Block,
        ),
        (
            "move-section",
            "# First\n\nfirst\n\n# Second\n\nsecond\n",
            TargetKind::Section,
        ),
    ] {
        let root = directory();
        std::fs::write(root.join("doc.md"), source).unwrap();
        let document = Document::parse(source).unwrap();
        let targets: Vec<_> = document
            .map()
            .unwrap()
            .into_iter()
            .filter(|s| s.kind == kind)
            .collect();
        for (index, name) in [(0, "source.json"), (1, "destination.json")] {
            success(&md(
                &root,
                &[
                    "read",
                    "doc.md",
                    "--address",
                    &serde_json::to_string(&targets[index].address).unwrap(),
                    "--save-snapshot",
                    name,
                ],
            ));
        }
        let output = md(
            &root,
            &[
                "patch",
                "doc.md",
                action,
                "--source",
                "source.json",
                "--after",
                "destination.json",
                "-i",
            ],
        );
        success(&output);
        let changed = std::fs::read_to_string(root.join("doc.md")).unwrap();
        assert!(changed.find("second").unwrap() < changed.find("first").unwrap());
        let observed = md(
            &root,
            &[
                "read",
                "doc.md",
                "--address",
                &serde_json::to_string(&targets[0].address).unwrap(),
                "--save-snapshot",
                "changed.json",
            ],
        );
        success(&observed);
        let mixed = md(
            &root,
            &[
                "patch",
                "doc.md",
                action,
                "--source",
                "changed.json",
                "--before",
                "destination.json",
                "-i",
            ],
        );
        assert_eq!(mixed.status.code(), Some(3));
        assert!(String::from_utf8_lossy(&mixed.stderr).contains("same revision"));
        assert_eq!(
            std::fs::read_to_string(root.join("doc.md")).unwrap(),
            changed
        );
    }
    for edge in ["--at-start", "--at-end"] {
        let root = directory();
        std::fs::write(root.join("doc.md"), "middle\n").unwrap();
        std::fs::write(root.join("new.md"), "new\n").unwrap();
        success(&md(
            &root,
            &["read", "doc.md", "--save-snapshot", "document.json"],
        ));
        let output = md(
            &root,
            &[
                "patch",
                "doc.md",
                "insert-block",
                "--target",
                "document.json",
                edge,
                "--from",
                "new.md",
                "-i",
            ],
        );
        success(&output);
        let changed = std::fs::read_to_string(root.join("doc.md")).unwrap();
        assert_eq!(
            changed.find("new").unwrap() < changed.find("middle").unwrap(),
            edge == "--at-start"
        );
    }
}

#[test]
fn action_inventory_covers_canonical_operations_and_help_examples_execute() {
    use mdtools::document::Document;
    use mdtools::target::{TargetAddress, TargetKind, TargetSummary};
    use mdtools::BlockKind;
    use std::collections::BTreeSet;
    let schema = mdtools::protocol::protocol_schema();
    let expected: BTreeSet<String> = schema["patch"]["$defs"]["PatchOp"]["oneOf"]
        .as_array()
        .unwrap()
        .iter()
        .map(|op| {
            let name = op["properties"]["op"]["const"].as_str().unwrap();
            if name == "insert_section_sibling" {
                "insert-section".into()
            } else {
                name.replace('_', "-")
            }
        })
        .collect();
    let root = directory();
    let help = md(&root, &["patch", "--help"]);
    success(&help);
    let text = String::from_utf8(help.stdout).unwrap();
    let actual: BTreeSet<_> = text
        .lines()
        .skip_while(|line| *line != "Commands:")
        .skip(1)
        .take_while(|line| !line.is_empty())
        .filter_map(|line| line.split_whitespace().next())
        .filter(|name| *name != "help")
        .map(str::to_string)
        .collect();
    assert_eq!(actual, expected);
    for action in expected {
        let root = directory();
        let source = "---\nkey: old\nrelease:\n  channel: beta\n---\n\nintro\n\n# Config\n\nfirst\n\nsecond\n\n- [ ] Ship\n\n| A | B |\n|---|---|\n| one | two |\n\n# v1.0\n\nlast\n";
        for name in ["doc.md", "tasks.md", "changelog.md"] {
            std::fs::write(root.join(name), source).unwrap();
        }
        let document = Document::parse(source).unwrap();
        let targets = document.map().unwrap();
        let block = targets.iter().find(|s| matches!(&s.summary, TargetSummary::Block { kind: BlockKind::Paragraph, preview } if preview == "first")).unwrap();
        let second = targets.iter().find(|s| matches!(&s.summary, TargetSummary::Block { kind: BlockKind::Paragraph, preview } if preview == "second")).unwrap();
        let section = targets.iter().find(|s| matches!(&s.summary, TargetSummary::Section { heading, .. } if heading == "Config")).unwrap();
        let anchor = targets.iter().find(|s| matches!(&s.summary, TargetSummary::Section { heading, .. } if heading == "v1.0")).unwrap();
        let field = document
            .resolve(&TargetAddress::FrontmatterField {
                path: vec!["key".into()],
            })
            .unwrap()
            .snapshot()
            .clone();
        let observed = [
            ("block.json", block),
            ("section.json", section),
            ("anchor.json", anchor),
            (
                "destination.json",
                if action == "move-block" {
                    second
                } else {
                    anchor
                },
            ),
            (
                "preamble.json",
                targets
                    .iter()
                    .find(|s| s.kind == TargetKind::Preamble)
                    .unwrap(),
            ),
            (
                "task.json",
                targets.iter().find(|s| s.kind == TargetKind::Task).unwrap(),
            ),
            (
                "row.json",
                targets
                    .iter()
                    .find(|s| s.kind == TargetKind::TableRow)
                    .unwrap(),
            ),
            (
                "table.json",
                targets
                    .iter()
                    .find(|s| {
                        matches!(
                            s.summary,
                            TargetSummary::Block {
                                kind: BlockKind::Table,
                                ..
                            }
                        )
                    })
                    .unwrap(),
            ),
            ("field.json", &field),
        ];
        for (name, target) in observed {
            success(&md(
                &root,
                &[
                    "read",
                    "doc.md",
                    "--address",
                    &serde_json::to_string(&target.address).unwrap(),
                    "--save-snapshot",
                    name,
                ],
            ));
        }
        for (name, payload) in [
            (
                "replacement.md",
                if action == "replace-section" {
                    "# Replaced\n\nbody\n"
                } else {
                    "replaced\n\n"
                },
            ),
            ("new.md", "new\n"),
            ("section.md", "# New\n"),
            ("row.md", "| new | value |"),
            ("value.json", "null"),
        ] {
            std::fs::write(root.join(name), payload).unwrap();
        }
        let help = md(&root, &["patch", "doc.md", &action, "--help"]);
        success(&help);
        let help = String::from_utf8(help.stdout).unwrap();
        let example = help
            .lines()
            .map(str::trim)
            .find(|line| line.starts_with("md patch "))
            .unwrap();
        let reference_address = match action.as_str() {
            "set-frontmatter" | "delete-frontmatter" => &TargetAddress::Frontmatter,
            "set-task-status" => {
                &targets
                    .iter()
                    .find(|s| s.kind == TargetKind::Task)
                    .unwrap()
                    .address
            }
            _ => &section.address,
        };
        let reference = document.reference(reference_address).unwrap().to_string();
        // Run the shown shell quoting, substituting only the emitted observation.
        let script = example
            .replacen("md ", "\"$MD_EXAMPLE_BIN\" ", 1)
            .replace(" REF ", " \"$MD_EXAMPLE_REF\" ");
        let output = Command::new("/bin/bash")
            .current_dir(&root)
            .env_remove("MD_USAGE_LOG")
            .env("MD_EXAMPLE_BIN", env!("CARGO_BIN_EXE_md"))
            .env("MD_EXAMPLE_REF", reference)
            .args(["--noprofile", "--norc", "-c", &script])
            .output()
            .unwrap();
        success(&output);
    }
}
