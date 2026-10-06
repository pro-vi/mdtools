#![cfg(feature = "cli")]

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use mdtools::document::Document;
use mdtools::target::TargetKind;
use mdtools::target_reference::TargetReference;
use serde_json::{json, Value};

fn fixture(source: &str) -> PathBuf {
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "mdtools-data-{}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos(),
        NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    ));
    std::fs::create_dir(&root).unwrap();
    std::fs::write(root.join("doc.md"), source).unwrap();
    root
}

fn md(root: &Path, arguments: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_md"))
        .env_remove("MD_USAGE_LOG")
        .current_dir(root)
        .args(arguments)
        .output()
        .unwrap()
}

fn value(output: Output) -> Value {
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(output.stderr.is_empty());
    serde_json::from_slice(&output.stdout).unwrap()
}

fn document_input_commands(file: &str) -> Vec<Vec<&str>> {
    vec![
        vec!["read", file],
        vec!["read", file, "--address", r#"{"kind":"frontmatter"}"#],
        vec!["map", file],
        vec!["query", file, "--kind", "section"],
        vec!["tasks", file],
        vec!["links", file],
        vec!["outline", file],
        vec!["tables", file],
        vec!["frontmatter", file],
        vec!["patch", file, "delete-section", "--target", "unused.json"],
    ]
}

#[test]
fn document_path_errors_include_relative_path_and_working_directory() {
    let root = fixture("# Existing\n");
    let cwd = root.canonicalize().unwrap();
    for missing in ["absent.md", "missing 'quoted'\".md", "missing\nline.md"] {
        for args in document_input_commands(missing) {
            let plain = md(&root, &args);
            assert_eq!(plain.status.code(), Some(5), "{args:?}");
            assert!(plain.stdout.is_empty());
            let error = String::from_utf8(plain.stderr).unwrap();
            assert!(
                error.contains(&format!("cannot read document {:?}", Path::new(missing))),
                "{error}"
            );
            assert!(
                error.contains(&format!("Current directory: {cwd:?}")),
                "{error}"
            );
            let mut args = args;
            args.push("--json");
            let json = md(&root, &args);
            assert_eq!(json.status.code(), Some(5));
            let envelope: Value = serde_json::from_slice(&json.stdout).unwrap();
            assert_eq!(envelope["error"], "io");
            assert_eq!(envelope["exit_code"], 5);
            assert!(envelope["message"]
                .as_str()
                .unwrap()
                .contains(&format!("{:?}", Path::new(missing))));
            assert!(envelope["hint"]
                .as_str()
                .unwrap()
                .contains("not at the repository root"));
            assert!(!envelope["message"].as_str().unwrap().contains('\n'));
        }
    }
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        "# Existing\n"
    );
}

#[test]
fn document_path_errors_keep_absolute_paths_and_content_errors_distinct() {
    let root = fixture("# Existing\n");
    let missing = root.join("absent.md");
    for mut args in document_input_commands(missing.to_str().unwrap()) {
        args.push("--json");
        let output = md(&root, &args);
        assert_eq!(output.status.code(), Some(5));
        let error: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert!(error["message"]
            .as_str()
            .unwrap()
            .contains(&format!("{missing:?}")));
        if args[0] == "patch" {
            assert_eq!(error["hint"], "md patch FILE delete-section --help");
        } else {
            assert!(error["hint"].is_null());
        }
    }
    std::fs::write(root.join("invalid.md"), [0xff]).unwrap();
    for args in [
        vec!["read", "invalid.md", "--json"],
        vec![
            "read",
            "doc.md",
            "--save-snapshot",
            "absent-dir/snapshot.json",
            "--json",
        ],
    ] {
        let output = md(&root, &args);
        assert_eq!(output.status.code(), Some(5));
        let error: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(error["error"], "io");
        assert!(error["hint"].is_null());
        assert!(!error["message"]
            .as_str()
            .unwrap()
            .contains("cannot read document"));
    }
    std::fs::write(root.join("bad-frontmatter.md"), "---\nkey: [\n---\n").unwrap();
    let output = md(&root, &["frontmatter", "bad-frontmatter.md", "--json"]);
    assert_eq!(output.status.code(), Some(2));
    let error: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(error["error"], "parse");
    assert!(error["hint"].is_null());
}

#[cfg(target_os = "macos")]
#[test]
fn document_path_permission_denials_preserve_io_status_and_add_context() {
    let root = fixture("# Existing\n\n- [ ] task\n");
    assert!(md(&root, &["read", "doc.md"]).status.success());
    let file = root.join("doc.md").canonicalize().unwrap();
    let profile = format!(
        "(version 1)(allow default)(deny file-read-data (literal {}))",
        serde_json::to_string(file.to_str().unwrap()).unwrap()
    );
    for mut args in document_input_commands("doc.md") {
        args.push("--json");
        let output = Command::new("/usr/bin/sandbox-exec")
            .current_dir(&root)
            .env_remove("MD_USAGE_LOG")
            .args(["-p", &profile, env!("CARGO_BIN_EXE_md")])
            .args(&args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(5), "{args:?}");
        let error: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(error["error"], "io");
        assert!(error["message"]
            .as_str()
            .unwrap()
            .contains("cannot read document \"doc.md\""));
        assert!(error["hint"]
            .as_str()
            .unwrap()
            .contains("Current directory:"));
    }
    assert_eq!(
        std::fs::read_to_string(&file).unwrap(),
        "# Existing\n\n- [ ] task\n"
    );
}

#[test]
fn short_options_preserve_data_selection_and_literal_values() {
    let root =
        fixture("# status\n\n- [ ] ship -s\n- [x] ship done\n\n## Child\n\n- [ ] ship help\n");
    let long = value(md(
        &root,
        &[
            "tasks",
            "doc.md",
            "--contains",
            "ship",
            "--status",
            "pending",
            "--section",
            "status",
            "--refs",
        ],
    ));
    let short = value(md(
        &root,
        &[
            "tasks", "doc.md", "-R", "-S", "status", "-s", "pending", "-c", "ship",
        ],
    ));
    assert_eq!(long, short);
    assert_eq!(short.as_array().unwrap().len(), 2);
    let literal = value(md(&root, &["tasks", "doc.md", "-c=-s"]));
    assert_eq!(
        literal,
        value(md(&root, &["tasks", "doc.md", "--contains=-s"]))
    );
    assert_eq!(literal[0]["text"], "ship -s");
    let long = md(&root, &["read", "doc.md", "--section", "Child"]);
    let short = md(&root, &["read", "doc.md", "-S", "Child"]);
    assert!(long.status.success() && short.status.success());
    assert_eq!(long.stdout, short.stdout);
}

#[test]
fn short_options_preserve_preview_write_and_stale_refusal() {
    let source = "# Work\n\n- [ ] Ship\n";
    let root = fixture(source);
    let tasks = value(md(&root, &["tasks", "doc.md", "--refs"]));
    let reference = tasks[0]["ref"].as_str().unwrap();
    let long = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "--target",
            reference,
            "--status",
            "done",
        ],
    );
    let short = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "-t",
            reference,
            "-s",
            "done",
        ],
    );
    assert!(long.status.success() && short.status.success());
    assert_eq!(long.stdout, short.stdout);
    assert_eq!(
        std::fs::read_to_string(root.join("doc.md")).unwrap(),
        source
    );
    value(md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "-t",
            reference,
            "-s",
            "done",
            "-i",
        ],
    ));
    let committed = std::fs::read(root.join("doc.md")).unwrap();
    assert_eq!(committed, b"# Work\n\n- [x] Ship\n");
    let stale = md(
        &root,
        &[
            "patch",
            "doc.md",
            "set-task-status",
            "-t",
            reference,
            "-s",
            "pending",
            "-i",
        ],
    );
    assert_eq!(stale.status.code(), Some(4));
    assert_eq!(std::fs::read(root.join("doc.md")).unwrap(), committed);
}

#[test]
fn short_options_reflect_native_aliases_and_common_help() {
    let root = fixture("# Doc\n");
    let schema = value(md(&root, &["schema"]));
    assert_eq!(schema["cli_option_aliases"]["--contains"], "-c");
    assert_eq!(schema["cli_option_aliases"]["--status"], "-s");
    assert_eq!(schema["cli_option_aliases"]["--section"], "-S");
    assert_eq!(schema["cli_option_aliases"]["--target"], "-t");
    let long = md(&root, &["tasks", "--help"]);
    let short = md(&root, &["tasks", "-h"]);
    assert!(long.status.success() && short.status.success());
    assert_eq!(long.stdout, short.stdout);
    assert!(String::from_utf8_lossy(&long.stdout).contains("-c, --contains"));
}

#[test]
fn short_options_validate_before_logging_or_document_io() {
    let root = fixture("# Doc\n");
    let positive = value(md(&root, &["tasks", "doc.md", "-s", "pending"]));
    assert!(positive.as_array().unwrap().is_empty());
    for args in [
        vec!["tasks", "missing.md", "-s", "invalid"],
        vec!["read", "missing.md", "-S"],
        vec!["read", "missing.md", "-S", "Doc", "-A", "{}"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_md"))
            .current_dir(&root)
            .env("MD_USAGE_LOG", root.join("usage.jsonl"))
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(!root.join("usage.jsonl").exists());
    }
}

#[test]
fn tasks_return_source_ordered_facts_and_filter_real_nested_tasks() {
    let source = "# 主线\r\n\r\n- [ ] Ship\r\n  - [x] Verify\r\n\r\n## Later\r\n\r\n- [ ] Ship docs\r\n\r\n```text\r\n- [ ] fake\r\n```\r\n";
    let root = fixture(source);
    let tasks = value(md(&root, &["tasks", "doc.md"]));
    assert_eq!(
        tasks,
        json!([
            {"line":3,"nearest_heading":"主线","text":"Ship","status":"pending","depth":0},
            {"line":4,"nearest_heading":"主线","text":"Verify","status":"done","depth":1},
            {"line":8,"nearest_heading":"Later","text":"Ship docs","status":"pending","depth":0}
        ])
    );
    assert_eq!(value(md(&root, &["tasks", "doc.md", "--json"])), tasks);
    let selected = value(md(
        &root,
        &[
            "tasks",
            "doc.md",
            "--status",
            "pending",
            "--contains",
            "docs",
            "--section",
            "Later",
            "--refs",
        ],
    ));
    assert_eq!(selected.as_array().unwrap().len(), 1);
    assert_eq!(selected[0]["text"], "Ship docs");
    let reference: TargetReference = selected[0]["ref"].as_str().unwrap().parse().unwrap();
    let document = Document::parse(source).unwrap();
    let target = document.resolve_reference(&reference).unwrap();
    assert_eq!(target.snapshot().selection_span.unwrap().line_start, 8);
    assert_eq!(target.snapshot().kind, TargetKind::Task);
    assert_eq!(
        std::fs::read_dir(&root).unwrap().count(),
        1,
        "reads create no cache files"
    );
}

#[test]
fn section_filters_include_descendants_but_reject_ambiguous_and_missing_headings() {
    let root = fixture("# Group\n\n- [ ] parent\n\n## Child\n\n- [ ] child\n\n# Other\n\n- [ ] outside\n\n## Child\n");
    let rows = value(md(&root, &["tasks", "doc.md", "--section", "Group"]));
    assert_eq!(rows.as_array().unwrap().len(), 2);
    let duplicate = md(&root, &["tasks", "doc.md", "--section", "Child"]);
    assert_eq!(duplicate.status.code(), Some(4));
    assert!(duplicate.stdout.is_empty());
    let missing = md(&root, &["tables", "doc.md", "--section", "Absent"]);
    assert_eq!(missing.status.code(), Some(1));
    assert!(missing.stdout.is_empty());
}

#[test]
fn links_outline_and_tables_return_data_without_guard_wrappers() {
    let root = fixture("# Guide [home](https://example.com)\n\n[manual](https://example.com/manual \"Manual\") ![image](image.png) `not [a](link)`\n\n| Key | Value |\n| --- | ---: |\n| a\\|b | 2 |\n");
    let links = value(md(&root, &["links", "doc.md"]));
    assert_eq!(
        links,
        json!([
            {"line":1,"kind":"inline","text":"home","destination":"https://example.com","title":null},
            {"line":3,"kind":"inline","text":"manual","destination":"https://example.com/manual","title":"Manual"}
        ])
    );
    let outline = value(md(&root, &["outline", "doc.md"]));
    assert_eq!(
        outline,
        json!([{"line":1,"level":1,"heading":"Guide home"}])
    );
    let tables = value(md(&root, &["tables", "doc.md"]));
    assert_eq!(
        tables,
        json!([{"line":5,"headers":["Key","Value"],"alignments":["none","right"],"rows":[["a|b","2"]]}])
    );
    for command in ["links", "outline", "tables"] {
        let rows = value(md(&root, &[command, "doc.md", "--refs"]));
        assert!(rows[0]["ref"].as_str().unwrap().starts_with('@'));
        assert!(rows[0].get("snapshot").is_none() && rows[0].get("guard").is_none());
    }
}

#[test]
fn frontmatter_data_preserves_absence_null_and_strict_parse_errors() {
    for (source, expected) in [
        (
            "# Body\n",
            json!({"present":false,"format":null,"value":null}),
        ),
        (
            "---\nvalue: null\n---\n",
            json!({"present":true,"format":"yaml","value":{"value":null}}),
        ),
        (
            "+++\nname = 'Example'\n+++\n",
            json!({"present":true,"format":"toml","value":{"name":"Example"}}),
        ),
    ] {
        let root = fixture(source);
        assert_eq!(value(md(&root, &["frontmatter", "doc.md"])), expected);
        let referenced = value(md(&root, &["frontmatter", "doc.md", "--refs"]));
        let reference: TargetReference = referenced["ref"].as_str().unwrap().parse().unwrap();
        let document = Document::parse_for_frontmatter(source).unwrap();
        assert_eq!(
            document
                .resolve_reference(&reference)
                .unwrap()
                .snapshot()
                .kind,
            TargetKind::Frontmatter
        );
    }
    let root = fixture("---\ninvalid: [\n---\n# Body\n");
    assert_eq!(md(&root, &["frontmatter", "doc.md"]).status.code(), Some(2));
}

#[test]
fn read_map_and_query_references_round_trip_without_files_and_reject_drift() {
    let root = fixture("# One\n\n- [ ] Ship\n");
    let selected = value(md(&root, &["read", "doc.md", "--section", "One", "--refs"]));
    assert_eq!(selected["content"], "# One\n\n- [ ] Ship\n");
    let reference = selected["ref"].as_str().unwrap();
    let reread = md(&root, &["read", "doc.md", "--ref", reference]);
    assert!(reread.status.success());
    assert_eq!(
        String::from_utf8(reread.stdout).unwrap(),
        selected["content"].as_str().unwrap()
    );
    let map = value(md(&root, &["map", "doc.md", "--refs"]));
    assert!(map
        .as_array()
        .unwrap()
        .iter()
        .any(|row| row["ref"] == reference));
    let query = value(md(
        &root,
        &["query", "doc.md", "--kind", "section", "--refs"],
    ));
    assert_eq!(query[0]["target"]["ref"], reference);
    assert_eq!(std::fs::read_dir(&root).unwrap().count(), 1);
    std::fs::write(root.join("doc.md"), "# One\n\n- [x] Ship\n").unwrap();
    assert_eq!(
        md(&root, &["read", "doc.md", "--ref", reference])
            .status
            .code(),
        Some(4)
    );
}

#[test]
fn search_evidence_does_not_gain_edit_references() {
    let root = fixture("# Heading\n\nA needle here.\n\n[^unused]: needle gap\n");
    let query = r#"{"type":"search","text":"needle","match_mode":"literal","block_kinds":[],"include_source_gaps":true,"max_results":10}"#;
    let rows = value(md(&root, &["query", "doc.md", "--query", query, "--refs"]));
    assert!(rows
        .as_array()
        .unwrap()
        .iter()
        .all(|row| row.get("ref").is_none()));
    assert!(rows
        .as_array()
        .unwrap()
        .iter()
        .any(|row| row["type"] == "source_evidence"));
}

#[test]
fn empty_inputs_and_conflicting_flags_have_explicit_behavior() {
    let root = fixture("");
    for command in ["tasks", "links", "outline", "tables"] {
        assert_eq!(value(md(&root, &[command, "doc.md"])), json!([]));
    }
    for args in [
        vec!["read", "doc.md", "--refs", "--json"],
        vec!["map", "doc.md", "--refs", "--json"],
        vec!["query", "doc.md", "--kind", "task", "--refs", "--json"],
    ] {
        let result = md(&root, &args);
        assert_eq!(result.status.code(), Some(2));
    }
    assert_eq!(
        md(&root, &["read", "doc.md", "--ref", "@bad"])
            .status
            .code(),
        Some(2)
    );
}

#[test]
fn schema_agent_reference_is_usable_without_snapshot_files() {
    let root = fixture("---\nname: Example\n---\n\n# Config\n\n- [ ] Publish\n\n[guide](https://example.com)\n\n| Key | Value |\n| --- | --- |\n| a | b |\n\n# Last\n\nkeep\n");
    let schema = value(md(&root, &["schema"]));
    let reference = schema["agent_reference"]
        .as_str()
        .expect("producer owns its usage guidance");
    assert!(!reference.contains("--save-snapshot"));
    assert!(reference.contains("md read doc.md --section HEADING --refs"));
    assert!(reference.contains("whole-document ref is not a section ref"));
    for command in ["tasks", "links", "frontmatter", "outline", "tables"] {
        let example = reference
            .lines()
            .find(|line| line.starts_with(&format!("md {command} ")))
            .unwrap();
        let output = Command::new("/bin/bash")
            .current_dir(&root)
            .env_remove("MD_USAGE_LOG")
            .env("MD_EXAMPLE_BIN", env!("CARGO_BIN_EXE_md"))
            .args([
                "--noprofile",
                "--norc",
                "-c",
                &example.replacen("md ", "\"$MD_EXAMPLE_BIN\" ", 1),
            ])
            .output()
            .unwrap();
        value(output);
    }
    for action in [
        "set-task-status",
        "replace-section",
        "insert-section",
        "set-frontmatter",
    ] {
        let root =
            fixture("---\nname: Example\n---\n\n# Config\n\n- [ ] Publish\n\n# Last\n\nkeep\n");
        std::fs::write(root.join("replacement.md"), "# Config\n\nreplacement\n").unwrap();
        std::fs::write(root.join("new-section.md"), "# Added\n\nnew content\n\n").unwrap();
        let observation = match action {
            "set-task-status" => value(md(&root, &["tasks", "doc.md", "--refs"]))[0].clone(),
            "replace-section" | "insert-section" => value(md(
                &root,
                &["read", "doc.md", "--section", "Config", "--refs"],
            )),
            _ => value(md(&root, &["frontmatter", "doc.md", "--refs"])),
        };
        let example = reference
            .lines()
            .find(|line| line.starts_with(&format!("md patch doc.md {action} ")))
            .unwrap();
        let script = example
            .replacen("md ", "\"$MD_EXAMPLE_BIN\" ", 1)
            .replace(" REF ", " \"$MD_EXAMPLE_REF\" ");
        let output = Command::new("/bin/bash")
            .current_dir(&root)
            .env_remove("MD_USAGE_LOG")
            .env("MD_EXAMPLE_BIN", env!("CARGO_BIN_EXE_md"))
            .env("MD_EXAMPLE_REF", observation["ref"].as_str().unwrap())
            .args(["--noprofile", "--norc", "-c", &script])
            .output()
            .unwrap();
        let receipts = value(output);
        assert_eq!(receipts.as_array().unwrap().len(), 1);
        assert_eq!(
            receipts[0]["outcome"]["disposition"],
            if action == "insert-section" {
                "inserted"
            } else {
                "replaced"
            }
        );
        if action == "insert-section" {
            let source = std::fs::read_to_string(root.join("doc.md")).unwrap();
            assert!(source.contains("# Added\n\nnew content\n\n# Config"));
            assert!(source.ends_with("# Last\n\nkeep\n"));
        }
    }
    for example in reference
        .lines()
        .filter(|line| line.starts_with("md query "))
    {
        let output = Command::new("/bin/bash")
            .current_dir(&root)
            .env_remove("MD_USAGE_LOG")
            .env("MD_EXAMPLE_BIN", env!("CARGO_BIN_EXE_md"))
            .args([
                "--noprofile",
                "--norc",
                "-c",
                &example.replacen("md ", "\"$MD_EXAMPLE_BIN\" ", 1),
            ])
            .output()
            .unwrap();
        assert!(!value(output).as_array().unwrap().is_empty());
    }
}
