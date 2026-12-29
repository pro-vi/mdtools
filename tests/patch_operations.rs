use mdtools::document::Document;
use mdtools::fragment::SectionFragment;
use mdtools::patch::{
    BlockInsertionTarget, DocumentEdge, FrontmatterPatchTarget, HeadingPatchTarget, Patch, PatchOp,
    PreamblePatchTarget, RelativePosition, ReplaceBlockTarget, SectionMovePosition,
    SectionPatchTarget, TablePatchTarget, TableRowPatchTarget, TaskPatchTarget,
};
use mdtools::target::{TargetAddress, TargetKind, TargetSnapshot, TargetSummary};
use mdtools::{BlockKind, TaskStatus};

fn apply(document: &Document, operations: Vec<PatchOp>) -> Document {
    Patch {
        base_revision: document.revision().clone(),
        operations,
    }
    .apply(document)
    .unwrap()
    .document
}

fn snapshots(document: &Document, kind: TargetKind) -> Vec<TargetSnapshot> {
    document
        .map()
        .unwrap()
        .into_iter()
        .filter(|snapshot| snapshot.kind == kind)
        .collect()
}

fn block_with(document: &Document, needle: &str) -> TargetSnapshot {
    snapshots(document, TargetKind::Block)
        .into_iter()
        .find(|snapshot| matches!(&snapshot.summary, TargetSummary::Block { preview, .. } if preview.contains(needle)))
        .unwrap()
}

fn section(document: &Document, heading: &str) -> TargetSnapshot {
    snapshots(document, TargetKind::Section)
        .into_iter()
        .find(|snapshot| matches!(&snapshot.summary, TargetSummary::Section { heading: value, .. } if value == heading))
        .unwrap()
}

#[test]
fn block_delete_insert_and_move_use_canonical_evidence() {
    let document = Document::parse("one\n\ntwo\n\nthree\n").unwrap();
    let one = ReplaceBlockTarget::try_from(&block_with(&document, "one")).unwrap();
    let two = ReplaceBlockTarget::try_from(&block_with(&document, "two")).unwrap();
    let three = ReplaceBlockTarget::try_from(&block_with(&document, "three")).unwrap();

    let deleted = apply(
        &document,
        vec![PatchOp::DeleteBlock {
            target: two.clone(),
        }],
    );
    assert!(!deleted.source().contains("two"));

    let inserted = apply(
        &document,
        vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::Before {
                anchor: two.clone(),
            },
            markdown: "inserted".into(),
        }],
    );
    assert!(inserted.source().find("inserted").unwrap() < inserted.source().find("two").unwrap());

    let moved = apply(
        &document,
        vec![PatchOp::MoveBlock {
            source: three,
            destination: one,
            position: RelativePosition::Before,
        }],
    );
    assert!(moved.source().find("three").unwrap() < moved.source().find("one").unwrap());

    let edge = apply(
        &document,
        vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: document.revision().clone(),
            },
            markdown: "tail".into(),
        }],
    );
    assert!(edge.source().ends_with("tail"));
}

#[test]
fn section_replace_delete_and_move_preserve_existing_kernels() {
    let document = Document::parse("# A\n\na\n\n# B\n\nb\n\n# C\n\nc\n").unwrap();
    let a = HeadingPatchTarget::try_from(&section(&document, "A")).unwrap();
    let b = SectionPatchTarget::try_from(&section(&document, "B")).unwrap();
    let move_b = HeadingPatchTarget::try_from(&section(&document, "B")).unwrap();
    let c = HeadingPatchTarget::try_from(&section(&document, "C")).unwrap();

    let replaced = apply(
        &document,
        vec![PatchOp::ReplaceSection {
            target: a,
            fragment: SectionFragment::Semantic {
                markdown: "# A\n\nchanged".into(),
            },
        }],
    );
    assert!(replaced.source().contains("changed"));

    let deleted = apply(
        &document,
        vec![PatchOp::DeleteSection { target: b.clone() }],
    );
    assert!(!deleted.source().contains("# B"));

    let moved = apply(
        &document,
        vec![PatchOp::MoveSection {
            source: c,
            destination: move_b,
            position: SectionMovePosition::BeforeSibling,
            keep_level: true,
        }],
    );
    assert!(moved.source().find("# C").unwrap() < moved.source().find("# B").unwrap());
}

#[test]
fn block_move_carries_the_moved_blocks_own_separator() {
    let source = "# H\n\n```\nx\n```\nP1\n\nP2\n";
    let document = Document::parse(source).unwrap();
    let blocks = snapshots(&document, TargetKind::Block);
    let fence = blocks
        .iter()
        .find(|snapshot| {
            matches!(
                snapshot.summary,
                TargetSummary::Block {
                    kind: BlockKind::CodeFence,
                    ..
                }
            )
        })
        .unwrap();
    let p2 = blocks
        .iter()
        .find(|snapshot| {
            matches!(&snapshot.summary, TargetSummary::Block { preview, .. } if preview == "P2")
        })
        .unwrap();
    let outcome = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::MoveBlock {
            source: ReplaceBlockTarget::try_from(fence).unwrap(),
            destination: ReplaceBlockTarget::try_from(p2).unwrap(),
            position: RelativePosition::After,
        }],
    }
    .apply(&document)
    .unwrap();
    let kinds = snapshots(&outcome.document, TargetKind::Block)
        .into_iter()
        .map(|snapshot| match snapshot.summary {
            TargetSummary::Block { kind, .. } => kind,
            _ => unreachable!(),
        })
        .collect::<Vec<_>>();
    assert_eq!(
        kinds,
        vec![
            BlockKind::Paragraph,
            BlockKind::Paragraph,
            BlockKind::CodeFence
        ]
    );
}

#[test]
fn block_move_preserves_unindexed_content_in_the_moved_blocks_gap() {
    let document = Document::parse("A text\n\n[^1]: note text\n\nB text").unwrap();
    let outcome = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::MoveBlock {
            source: ReplaceBlockTarget::try_from(&block_with(&document, "A text")).unwrap(),
            destination: ReplaceBlockTarget::try_from(&block_with(&document, "B text")).unwrap(),
            position: RelativePosition::After,
        }],
    }
    .apply(&document)
    .unwrap();

    assert_eq!(
        outcome.document.source(),
        "B text\n\nA text\n\n[^1]: note text\n\n"
    );
}

#[test]
fn a_replacement_cannot_introduce_an_unindexed_line_break() {
    let document = Document::parse("Before\n\nAfter\n").unwrap();
    for markdown in ["text\r# H", "text\r- [ ] task", "text\r"] {
        let patch = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::ReplaceBlock {
                target: ReplaceBlockTarget::try_from(&block_with(&document, "Before")).unwrap(),
                markdown: markdown.into(),
            }],
        };
        let error = patch.apply(&document).err().expect(markdown);
        assert!(error.to_string().contains("carriage return"), "{error}");
    }
}

#[test]
fn invalid_markdown_is_refused_before_line_endings_can_change() {
    let document = Document::parse("Keep\n\n# H\n\nbody\n").unwrap();
    let first = block_with(&document, "Keep");
    let preamble = snapshots(&document, TargetKind::Preamble).remove(0);
    for (operation, location) in [
        (
            PatchOp::ReplaceBlock {
                target: ReplaceBlockTarget::try_from(&first).unwrap(),
                markdown: "\r\r\n".into(),
            },
            "line 1, column 1",
        ),
        (
            PatchOp::InsertBlock {
                target: BlockInsertionTarget::DocumentEdge {
                    edge: DocumentEdge::Start,
                    revision: document.revision().clone(),
                },
                markdown: "before\r\né\r\r\nafter".into(),
            },
            "line 2, column 3",
        ),
        (
            PatchOp::ReplacePreamble {
                target: PreamblePatchTarget::try_from(&preamble).unwrap(),
                markdown: "before\r".into(),
            },
            "line 1, column 7",
        ),
    ] {
        let patch = Patch {
            base_revision: document.revision().clone(),
            operations: vec![operation],
        };
        let error = patch.apply(&document).err().expect(location).to_string();
        assert!(
            error.contains("carriage return") && error.contains(location),
            "{error}"
        );
    }
}

#[test]
fn a_block_move_is_refused_when_the_block_behind_it_would_disappear() {
    for (source, behind) in [
        ("- A\n\nB\n\n    [r]: /u\n", "[r]: /u"),
        ("A\n\n[^1]: note\n\nB\n\n    code\n", "code"),
    ] {
        for source_ending in ["\n", "\r\n"] {
            let source = source.replace('\n', source_ending);
            let document = Document::parse(source.clone()).unwrap();
            let target = |text| ReplaceBlockTarget::try_from(&block_with(&document, text)).unwrap();
            let patch = |also: Option<PatchOp>| Patch {
                base_revision: document.revision().clone(),
                operations: std::iter::once(PatchOp::MoveBlock {
                    source: target("A"),
                    destination: target("B"),
                    position: RelativePosition::After,
                })
                .chain(also)
                .collect(),
            };
            let error = patch(None).apply(&document).err().expect(&source);
            assert!(error.to_string().contains("block"), "{source:?}: {error}");

            // The same move is fine when the patch also replaces that block.
            let outcome = patch(Some(PatchOp::ReplaceBlock {
                target: target(behind),
                markdown: "C".into(),
            }))
            .apply(&document)
            .unwrap_or_else(|error| panic!("{source:?}: {error}"));
            assert!(outcome.document.source().contains('C'), "{source:?}");
        }
    }
}

#[test]
fn moving_a_block_allows_a_separate_edit_to_remove_the_last_reference() {
    let document = Document::parse("A\n\nB\n\n[^n]: note\n\nC[^n]\n").unwrap();
    let target = |text| ReplaceBlockTarget::try_from(&block_with(&document, text)).unwrap();
    let updated = apply(
        &document,
        vec![
            PatchOp::MoveBlock {
                source: target("A"),
                destination: target("B"),
                position: RelativePosition::After,
            },
            PatchOp::ReplaceBlock {
                target: target("C[^n]"),
                markdown: "C".into(),
            },
        ],
    );
    assert_eq!(updated.source(), "B\n\nA\n\n[^n]: note\n\nC\n");
}

#[test]
fn block_move_writes_the_text_between_blocks_exactly_once() {
    use RelativePosition::{After, Before};
    for (source, moved, position, destination, expected) in [
        (
            "A\n\nB\n\n[r]: /u\nC\n",
            "B",
            Before,
            "A",
            "B\n\n[r]: /u\n\nA\n\nC\n",
        ),
        (
            "A\n\nB\n\n[r]: /u\nC\n",
            "A",
            After,
            "B",
            "B\n\n[r]: /u\n\nA\n\nC\n",
        ),
        (
            "A\n\nB\n\n[r]: /u\nC\n",
            "C",
            Before,
            "A",
            "C\n\nA\n\nB\n\n[r]: /u\n",
        ),
        (
            "A\n\nB\n\n[r]: /u\n\nC [r]\n",
            "B",
            Before,
            "A",
            "B\n\n[r]: /u\n\nA\n\nC [r]\n",
        ),
        (
            "A\n\nB\n\n[r]: /u\n",
            "B",
            Before,
            "A",
            "B\n\n[r]: /u\n\nA\n",
        ),
        (
            "A\n\n[^1]: note\n> Q\n\nC\n",
            "A",
            After,
            "Q",
            "> Q\n\nA\n\n[^1]: note\n\nC\n",
        ),
        (
            "A\n\nB\n\n[r]: /u\n\n   ~~~python\n   print(1)\n   ~~~\n",
            "B",
            Before,
            "A",
            "B\n\n[r]: /u\n\nA\n\n   ~~~python\n   print(1)\n   ~~~\n",
        ),
        (
            "A\n\nB\n\n[r]: /u\n\n   ~~~python\n   print(1)\n   ~~~\n",
            "print(1)",
            Before,
            "A",
            "   ~~~python\n   print(1)\n   ~~~\n\nA\n\nB\n\n[r]: /u\n\n",
        ),
        (
            "\u{feff}   ~~~python\n   print(1)\n   ~~~\n\nB\n\nC\n",
            "print(1)",
            After,
            "B",
            "\u{feff}B\n\n   ~~~python\n   print(1)\n   ~~~\n\nC\n",
        ),
        (
            "  A\n\n   B\n\n  C\n",
            "B",
            Before,
            "A",
            "   B\n\n  A\n\n  C\n",
        ),
    ] {
        for source_ending in ["\n", "\r\n"] {
            let source = source.replace('\n', source_ending);
            let document = Document::parse(source.clone()).unwrap();
            let outcome = Patch {
                base_revision: document.revision().clone(),
                operations: vec![PatchOp::MoveBlock {
                    source: ReplaceBlockTarget::try_from(&block_with(&document, moved)).unwrap(),
                    destination: ReplaceBlockTarget::try_from(&block_with(&document, destination))
                        .unwrap(),
                    position,
                }],
            }
            .apply(&document)
            .unwrap_or_else(|error| panic!("{source:?}, {moved} to {destination}: {error}"));
            assert_eq!(
                outcome.document.source(),
                expected.replace('\n', source_ending),
                "{source:?}, {moved} to {destination}"
            );
        }
    }
}

#[test]
fn task_frontmatter_and_table_operations_use_semantic_targets() {
    let source = "---\na.b: old\n---\n\n# Work\n\n- [ ] task\n\n| Name | State |\n| --- | --- |\n| A | open |\n";
    let document = Document::parse_for_frontmatter_mutation(source).unwrap();
    let task = TaskPatchTarget::try_from(&snapshots(&document, TargetKind::Task)[0]).unwrap();
    let table = snapshots(&document, TargetKind::Block)
        .into_iter()
        .find(|snapshot| {
            matches!(
                snapshot.summary,
                TargetSummary::Block {
                    kind: BlockKind::Table,
                    ..
                }
            )
        })
        .unwrap();
    let table_target = TablePatchTarget::try_from(&table).unwrap();
    let row =
        TableRowPatchTarget::try_from(&snapshots(&document, TargetKind::TableRow)[0]).unwrap();
    let field = document
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["a.b".into()],
        })
        .unwrap();
    let field = FrontmatterPatchTarget::try_from(field.snapshot()).unwrap();

    let task_changed = apply(
        &document,
        vec![PatchOp::SetTaskStatus {
            target: task,
            status: TaskStatus::Done,
        }],
    );
    assert!(task_changed.source().contains("- [x] task"));

    let frontmatter_changed = apply(
        &document,
        vec![PatchOp::SetFrontmatter {
            target: field.clone(),
            value: serde_json::json!("new"),
        }],
    );
    assert_eq!(
        frontmatter_changed
            .resolve(&TargetAddress::FrontmatterField {
                path: vec!["a.b".into()]
            })
            .unwrap()
            .read_frontmatter_field(&frontmatter_changed)
            .unwrap()
            .value,
        Some(serde_json::json!("new"))
    );
    let frontmatter_deleted = apply(
        &document,
        vec![PatchOp::DeleteFrontmatter { target: field }],
    );
    assert_eq!(
        frontmatter_deleted
            .resolve(&TargetAddress::FrontmatterField {
                path: vec!["a.b".into()]
            })
            .unwrap()
            .read_frontmatter_field(&frontmatter_deleted)
            .unwrap()
            .value,
        None
    );

    let row_replaced = apply(
        &document,
        vec![PatchOp::ReplaceTableRow {
            target: row.clone(),
            markdown: "| A | closed |".into(),
        }],
    );
    assert!(row_replaced.source().contains("| A | closed |"));
    let row_inserted = apply(
        &document,
        vec![PatchOp::InsertTableRow {
            target: table_target,
            row: 1,
            markdown: "| B | open |".into(),
        }],
    );
    assert!(row_inserted.source().contains("| B | open |"));
    let row_deleted = apply(&document, vec![PatchOp::DeleteTableRow { target: row }]);
    assert!(!row_deleted.source().contains("| A | open |"));
}

#[test]
fn frontmatter_empty_key_segments_remain_addressable_but_unstable_mutation_refuses() {
    let document =
        Document::parse_for_frontmatter_mutation("---\n\"\":\n  \"\": old\n---\n\nbody\n").unwrap();
    let address = TargetAddress::FrontmatterField {
        path: vec![String::new(), String::new()],
    };
    let resolved = document.resolve(&address).unwrap();
    let target = FrontmatterPatchTarget::try_from(resolved.snapshot()).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::SetFrontmatter {
            target,
            value: serde_json::json!("new"),
        }],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::InvalidPatch(_))
    ));
    assert_eq!(
        document
            .resolve(&address)
            .unwrap()
            .read_frontmatter_field(&document)
            .unwrap()
            .value,
        Some(serde_json::json!("old"))
    );
}

#[test]
fn toml_field_replacements_preserve_unrelated_source_bytes() {
    let cases = [
        "+++\n# retained comment\ntitle = 'Release Notes'\nreleased = 2024-01-02T03:04:05Z\n\n[release] # header\nchannel   = \"beta\"  # keep\nversion = '1.2.3'\n+++\n\n# Body\n\nUnchanged.\n",
        "+++\nrelease = { channel=\"beta\", version = '1.2.3' } # keep\ntitle = 'Raw'\n+++\n\n# Body\n",
        "+++\nrelease . channel = \"beta\" # retained\ntitle='Raw'\nrelease.version = '1.2.3'\n+++\n\n# Body\n",
        "+++\n[release]\n\"channel\" = \"beta\" # quoted key\n[other]\nnotes = '''first\n  second\n'''\n+++\n\n# Body\n",
    ];
    for (case, source) in cases.into_iter().enumerate() {
        for source in [
            source.to_owned(),
            source.replace('\n', "\r\n"),
            source.replacen('\n', "\r\n", 1),
        ] {
            let document = Document::parse_for_frontmatter_mutation(&source).unwrap();
            let field = document
                .resolve(&TargetAddress::FrontmatterField {
                    path: vec!["release".into(), "channel".into()],
                })
                .unwrap();
            let outcome = Patch {
                base_revision: document.revision().clone(),
                operations: vec![PatchOp::SetFrontmatter {
                    target: FrontmatterPatchTarget::try_from(field.snapshot()).unwrap(),
                    value: serde_json::json!("stable"),
                }],
            }
            .apply(&document)
            .unwrap_or_else(|error| {
                panic!("case {case}, {:?}: {error}", document.line_ending_style())
            });
            assert_eq!(
                outcome.document.source(),
                source.replace("\"beta\"", "\"stable\"")
            );
            assert_eq!(
                outcome.receipts[0].disposition(),
                mdtools::MutationDisposition::Replaced
            );
        }
    }
}

#[test]
fn toml_field_updates_support_missing_paths_noops_and_reject_unrepresentable_values() {
    let source =
        "+++\n# retained\ntitle = 'Release Notes'\n[release]\nchannel = \"beta\"\n+++\n\n# Body\n";
    let document = Document::parse_for_frontmatter_mutation(source).unwrap();
    let target = |path: Vec<String>| {
        FrontmatterPatchTarget::try_from(
            document
                .resolve(&TargetAddress::FrontmatterField { path })
                .unwrap()
                .snapshot(),
        )
        .unwrap()
    };
    let patch = |path: Vec<String>, value| Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::SetFrontmatter {
            target: target(path),
            value,
        }],
    };
    let unchanged = patch(
        vec!["release".into(), "channel".into()],
        serde_json::json!("beta"),
    )
    .apply(&document)
    .unwrap();
    assert_eq!(unchanged.document.source(), source);
    assert_eq!(
        unchanged.receipts[0].disposition(),
        mdtools::MutationDisposition::NoChange
    );
    for (path, value) in [
        (
            vec!["release".into(), "tags".into()],
            serde_json::json!(["one", "two"]),
        ),
        (
            vec!["new".into(), "nested".into(), "enabled".into()],
            serde_json::json!(true),
        ),
        (vec!["literal.dot".into()], serde_json::json!({"value": 4})),
    ] {
        let outcome = patch(path.clone(), value.clone()).apply(&document).unwrap();
        assert!(outcome
            .document
            .source()
            .contains("# retained\ntitle = 'Release Notes'"));
        assert!(outcome.document.source().ends_with("+++\n\n# Body\n"));
        let field = outcome
            .document
            .resolve(&TargetAddress::FrontmatterField { path })
            .unwrap()
            .read_frontmatter_field(&outcome.document)
            .unwrap();
        assert_eq!(field.value, Some(value));
    }
    for value in [
        serde_json::Value::Null,
        serde_json::json!(u64::MAX),
        serde_json::json!({"nested":null}),
    ] {
        assert!(matches!(
            patch(vec!["release".into(), "channel".into()], value).apply(&document),
            Err(mdtools::core_error::CoreError::FrontmatterParseFailed(_))
        ));
        assert_eq!(document.source(), source);
    }
}

#[test]
fn toml_structural_changes_refuse_unrelated_reordering_and_scalar_prefixes() {
    let source = "+++\na.b = 1\nx = 'keep'\na.c = 2\n+++\n\nbody\n";
    let document = Document::parse_for_frontmatter_mutation(source).unwrap();
    for path in [
        vec!["a".into(), "new".into()],
        vec!["x".into(), "child".into()],
    ] {
        let target = FrontmatterPatchTarget::try_from(
            document
                .resolve(&TargetAddress::FrontmatterField { path })
                .unwrap()
                .snapshot(),
        )
        .unwrap();
        let result = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::SetFrontmatter {
                target,
                value: serde_json::json!(3),
            }],
        }
        .apply(&document);
        assert!(matches!(
            result,
            Err(mdtools::core_error::CoreError::InvalidPatch(_))
                | Err(mdtools::core_error::CoreError::FrontmatterFieldConflict { .. })
        ));
    }
    assert_eq!(document.source(), source);
}

#[test]
fn frontmatter_field_mutation_rejects_lossy_round_trip_and_preserves_crlf() {
    let commented = Document::parse_for_frontmatter_mutation(
        "---\n# pinned comment\naliases: [a, b]\n---\n\nbody\n",
    )
    .unwrap();
    let target = commented
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["aliases".into()],
        })
        .unwrap();
    let patch = Patch {
        base_revision: commented.revision().clone(),
        operations: vec![PatchOp::SetFrontmatter {
            target: FrontmatterPatchTarget::try_from(target.snapshot()).unwrap(),
            value: serde_json::json!(["c"]),
        }],
    };
    assert!(matches!(
        patch.apply(&commented),
        Err(mdtools::core_error::CoreError::InvalidPatch(_))
    ));

    let quoted =
        Document::parse_for_frontmatter_mutation("---\ntitle: 'hello'\nx: old\n---\n\nbody\n")
            .unwrap();
    let target = quoted
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["x".into()],
        })
        .unwrap();
    let patch = Patch {
        base_revision: quoted.revision().clone(),
        operations: vec![PatchOp::SetFrontmatter {
            target: FrontmatterPatchTarget::try_from(target.snapshot()).unwrap(),
            value: serde_json::json!("new"),
        }],
    };
    assert!(matches!(
        patch.apply(&quoted),
        Err(mdtools::core_error::CoreError::InvalidPatch(_))
    ));

    let unchanged_target = quoted
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["x".into()],
        })
        .unwrap();
    let unchanged = Patch {
        base_revision: quoted.revision().clone(),
        operations: vec![PatchOp::SetFrontmatter {
            target: FrontmatterPatchTarget::try_from(unchanged_target.snapshot()).unwrap(),
            value: serde_json::json!("old"),
        }],
    }
    .apply(&quoted)
    .unwrap();
    assert_eq!(unchanged.document.source(), quoted.source());
    assert_eq!(
        unchanged.receipts[0].disposition(),
        mdtools::MutationDisposition::NoChange
    );

    let quoted_toml = Document::parse_for_frontmatter_mutation(
        "+++\ntitle = 'hello'\nx = \"old\"\n+++\n\nbody\n",
    )
    .unwrap();
    let target = quoted_toml
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["x".into()],
        })
        .unwrap();
    let patch = Patch {
        base_revision: quoted_toml.revision().clone(),
        operations: vec![PatchOp::SetFrontmatter {
            target: FrontmatterPatchTarget::try_from(target.snapshot()).unwrap(),
            value: serde_json::json!("new"),
        }],
    };
    assert_eq!(
        patch.apply(&quoted_toml).unwrap().document.source(),
        "+++\ntitle = 'hello'\nx = \"new\"\n+++\n\nbody\n"
    );

    let crlf =
        Document::parse_for_frontmatter_mutation("---\r\na: old\r\n---\r\n\r\nbody\r\n").unwrap();
    let target = crlf
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["a".into()],
        })
        .unwrap();
    let outcome = Patch {
        base_revision: crlf.revision().clone(),
        operations: vec![PatchOp::SetFrontmatter {
            target: FrontmatterPatchTarget::try_from(target.snapshot()).unwrap(),
            value: serde_json::json!("new"),
        }],
    }
    .apply(&crlf)
    .unwrap();
    assert_eq!(
        outcome.document.source(),
        "---\r\na: new\r\n---\r\n\r\nbody\r\n"
    );

    let absent = Document::parse_for_frontmatter_mutation("body\r\n").unwrap();
    let target = absent
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["a".into()],
        })
        .unwrap();
    let inserted = Patch {
        base_revision: absent.revision().clone(),
        operations: vec![PatchOp::SetFrontmatter {
            target: FrontmatterPatchTarget::try_from(target.snapshot()).unwrap(),
            value: serde_json::json!("new"),
        }],
    }
    .apply(&absent)
    .unwrap();
    assert_eq!(
        inserted.document.line_ending_style(),
        mdtools::LineEndingStyle::Crlf
    );
    assert_eq!(
        inserted.document.source(),
        "---\r\na: new\r\n---\r\n\r\nbody\r\n"
    );
}

#[test]
fn core_patch_refuses_unclaimed_frontmatter_delimiters() {
    for source in ["---\na: [\n---\n\nbody\n", "---\n\n# Title\n"] {
        let document = Document::parse(source).unwrap();
        let target = document
            .resolve(&TargetAddress::FrontmatterField {
                path: vec!["a".into()],
            })
            .unwrap();
        let patch = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::SetFrontmatter {
                target: FrontmatterPatchTarget::try_from(target.snapshot()).unwrap(),
                value: serde_json::json!("new"),
            }],
        };
        assert!(matches!(
            patch.apply(&document),
            Err(mdtools::core_error::CoreError::FrontmatterParseFailed(_))
        ));
        assert_eq!(document.source(), source);
    }
}

#[test]
fn rust_insert_block_rejects_an_empty_payload() {
    let document = Document::parse("body\n").unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: document.revision().clone(),
            },
            markdown: String::new(),
        }],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::InvalidPatch(_))
    ));
}

#[test]
fn patch_fragments_apply_document_resource_limits_before_parsing() {
    let document = Document::parse("body\n").unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: document.revision().clone(),
            },
            markdown: format!("{} nested", ">".repeat(2_048)),
        }],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::ParseFailed(message))
            if message.contains("AST exceeds")
    ));

    let emphasis = "*".repeat(5_000);
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: document.revision().clone(),
            },
            markdown: format!("{emphasis}nested{emphasis}"),
        }],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::ParseFailed(message))
            if message.contains("AST exceeds")
    ));

    let literal_quotes = format!("```text\n{}\n```", ">".repeat(2_048));
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: document.revision().clone(),
            },
            markdown: literal_quotes,
        }],
    };
    assert!(patch.apply(&document).is_ok());
}

#[test]
fn block_insertion_must_create_exactly_one_body_block() {
    let document = Document::parse("body\n").unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: document.revision().clone(),
            },
            markdown: "# New heading".into(),
        }],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::InvalidPatch(_))
    ));
}

#[test]
fn block_insertion_accepts_parser_excluded_boundary_whitespace() {
    for (markdown, preview) in [
        ("two\n", "two"),
        ("two\n\n", "two"),
        (" two", "two"),
        ("  two", "two"),
        ("   two", "two"),
        ("    code", "    code"),
    ] {
        let document = Document::parse("one\n").unwrap();
        let patch = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::InsertBlock {
                target: BlockInsertionTarget::DocumentEdge {
                    edge: DocumentEdge::End,
                    revision: document.revision().clone(),
                },
                markdown: markdown.into(),
            }],
        };
        let outcome = patch.apply(&document).unwrap();
        let blocks = snapshots(&outcome.document, TargetKind::Block);
        assert!(
            blocks
                .iter()
                .any(|snapshot| matches!(&snapshot.summary, TargetSummary::Block { preview: value, .. } if value == preview)),
            "payload {markdown:?} produced {blocks:?}"
        );
    }
}

#[test]
fn inserting_before_a_block_keeps_its_first_line_indented() {
    for original in [
        "  - [ ] one [go](\n    file.md)\n  - [ ] two\n",
        "   ~~~python\n   print(1)\n   ~~~\n",
    ] {
        for ending in ["\n", "\r\n"] {
            let body = original.replace('\n', ending);
            for prefix in ["", "\u{feff}", "lead\n\n"] {
                let prefix = prefix.replace('\n', ending);
                let document = Document::parse(format!("{prefix}{body}")).unwrap();
                let anchor = snapshots(&document, TargetKind::Block).pop().unwrap();
                let mut targets = vec![BlockInsertionTarget::Before {
                    anchor: ReplaceBlockTarget::try_from(&anchor).unwrap(),
                }];
                if !prefix.contains('\n') {
                    targets.push(BlockInsertionTarget::DocumentEdge {
                        edge: DocumentEdge::Start,
                        revision: document.revision().clone(),
                    });
                }
                for target in targets {
                    let after = apply(
                        &document,
                        vec![PatchOp::InsertBlock {
                            target,
                            markdown: "start".into(),
                        }],
                    );
                    assert_eq!(
                        after.source(),
                        format!("{prefix}start{ending}{ending}{body}")
                    );
                    let tasks = snapshots(&after, TargetKind::Task);
                    if original.contains("[ ]") {
                        assert_eq!(tasks.len(), 2);
                        assert!(matches!(
                            &tasks[1].address,
                            TargetAddress::Task { path, .. } if path.as_slice() == [1]
                        ));
                    }
                }
            }
        }
    }
}

#[test]
fn inserting_before_an_indented_block_still_conflicts_with_replacing_it() {
    let document = Document::parse("  B\n").unwrap();
    let anchor = ReplaceBlockTarget::try_from(&block_with(&document, "B")).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![
            PatchOp::InsertBlock {
                target: BlockInsertionTarget::Before {
                    anchor: anchor.clone(),
                },
                markdown: "A".into(),
            },
            PatchOp::ReplaceBlock {
                target: anchor,
                markdown: "C".into(),
            },
        ],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::PatchInvariant(message))
            if message.contains("overlap")
    ));
}

#[test]
fn block_insertion_after_and_unterminated_end_synthesizes_a_blank_boundary() {
    let mid = Document::parse("one\n\ntwo\n").unwrap();
    let one = ReplaceBlockTarget::try_from(&block_with(&mid, "one")).unwrap();
    let outcome = Patch {
        base_revision: mid.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::After { anchor: one },
            markdown: "X".into(),
        }],
    }
    .apply(&mid)
    .unwrap();
    assert_eq!(outcome.document.source(), "one\n\nX\n\ntwo\n");

    let eof = Document::parse("one").unwrap();
    let outcome = Patch {
        base_revision: eof.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: eof.revision().clone(),
            },
            markdown: "X".into(),
        }],
    }
    .apply(&eof)
    .unwrap();
    assert_eq!(outcome.document.source(), "one\n\nX");
}

#[test]
fn preamble_replacement_preserves_literal_boundaries() {
    for (source, markdown, expected) in [
        ("# H\n", "lead\n\n", "lead\n\n# H\n"),
        ("intro\n\n# H\n", "lead\n\n", "lead\n\n\n\n# H\n"),
    ] {
        let document = Document::parse(source).unwrap();
        let preamble = snapshots(&document, TargetKind::Preamble)
            .into_iter()
            .next()
            .unwrap();
        let outcome = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::ReplacePreamble {
                target: PreamblePatchTarget::try_from(&preamble).unwrap(),
                markdown: markdown.into(),
            }],
        }
        .apply(&document)
        .unwrap();
        assert_eq!(outcome.document.source(), expected);
        assert_eq!(
            outcome.receipts[0].disposition(),
            mdtools::MutationDisposition::Replaced
        );
    }
}

#[test]
fn heading_section_replacement_never_resolves_as_preamble() {
    let document = Document::parse("# A\n\nbody\n").unwrap();
    for markdown in ["plain", "plain\n"] {
        let patch = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::ReplaceSection {
                target: HeadingPatchTarget::try_from(&section(&document, "A")).unwrap(),
                fragment: SectionFragment::Literal {
                    markdown: markdown.into(),
                },
            }],
        };
        assert!(matches!(
            patch.apply(&document),
            Err(mdtools::core_error::CoreError::InvalidPatch(_))
        ));
    }
}

#[test]
fn block_replacement_accepts_one_space_indentation() {
    let document = Document::parse("one\n").unwrap();
    let target = ReplaceBlockTarget::try_from(&block_with(&document, "one")).unwrap();
    let outcome = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::ReplaceBlock {
            target,
            markdown: " two".into(),
        }],
    }
    .apply(&document)
    .unwrap();
    assert_eq!(outcome.document.source(), " two\n");
}

#[test]
fn block_insertion_rejects_multiple_body_blocks() {
    let document = Document::parse("one\n").unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: document.revision().clone(),
            },
            markdown: "two\n\nthree".into(),
        }],
    };
    let error = match patch.apply(&document) {
        Err(error) => error,
        Ok(_) => panic!("multiple-block insert unexpectedly succeeded"),
    };
    assert!(error.to_string().contains("insert_block payload"));
}

#[test]
fn block_replacement_rejects_multiple_body_blocks_with_operation_specific_error() {
    let document = Document::parse("one\n").unwrap();
    let target = ReplaceBlockTarget::try_from(&block_with(&document, "one")).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::ReplaceBlock {
            target,
            markdown: "two\n\nthree".into(),
        }],
    };
    let error = match patch.apply(&document) {
        Err(error) => error,
        Ok(_) => panic!("multiple-block replacement unexpectedly succeeded"),
    };
    assert!(error.to_string().contains("replace_block payload"));
}

#[test]
fn a_block_fragment_cannot_hide_the_code_that_follows_it() {
    for (payload, code) in [("- A", "[r]: /u"), ("A\n\n[^1]: note", "code")] {
        for ending in ["\n", "\r\n"] {
            let source = format!("B{ending}{ending}    {code}{ending}");
            let document = Document::parse(&source).unwrap();
            let first = ReplaceBlockTarget::try_from(&block_with(&document, "B")).unwrap();
            let last = ReplaceBlockTarget::try_from(&block_with(&document, code)).unwrap();
            let operations = [
                PatchOp::ReplaceBlock {
                    target: first.clone(),
                    markdown: payload.into(),
                },
                PatchOp::InsertBlock {
                    target: BlockInsertionTarget::After { anchor: first },
                    markdown: payload.into(),
                },
                PatchOp::InsertBlock {
                    target: BlockInsertionTarget::Before {
                        anchor: last.clone(),
                    },
                    markdown: payload.into(),
                },
            ];
            for operation in operations {
                let patch = Patch {
                    base_revision: document.revision().clone(),
                    operations: vec![operation],
                };
                assert!(
                    matches!(
                        patch.apply(&document),
                        Err(mdtools::core_error::CoreError::PatchInvariant(message))
                            if message.contains("source-block closure")
                    ),
                    "{patch:?}"
                );
                assert_eq!(document.source(), source);
            }
            let updated = apply(
                &document,
                vec![
                    PatchOp::ReplaceBlock {
                        target: ReplaceBlockTarget::try_from(&block_with(&document, "B")).unwrap(),
                        markdown: payload.into(),
                    },
                    PatchOp::ReplaceBlock {
                        target: last,
                        markdown: "C".into(),
                    },
                ],
            );
            assert_eq!(
                updated.source(),
                format!("{}{ending}{ending}C{ending}", payload.replace('\n', ending))
            );
        }
    }
}

#[test]
fn an_unused_footnote_cannot_absorb_the_next_paragraph() {
    for next in ["D", "Title\n===", "| h |\n| --- |\n| row |"] {
        let document = Document::parse(format!("***\n{next}\n\n    code\n")).unwrap();
        let patch = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::ReplaceBlock {
                target: ReplaceBlockTarget::try_from(&block_with(&document, "***")).unwrap(),
                markdown: "A\n\n[^n]: note".into(),
            }],
        };
        assert!(matches!(
            patch.apply(&document),
            Err(mdtools::core_error::CoreError::PatchInvariant(message))
                if message.contains("source-block closure")
        ));
    }
}

#[test]
fn a_replacement_can_remove_the_last_reference_to_a_footnote() {
    let document = Document::parse("A[^n]\n\n[^n]: note\n\nB\n").unwrap();
    let updated = apply(
        &document,
        vec![PatchOp::ReplaceBlock {
            target: ReplaceBlockTarget::try_from(&block_with(&document, "A")).unwrap(),
            markdown: "A".into(),
        }],
    );
    assert_eq!(updated.source(), "A\n\n[^n]: note\n\nB\n");
    assert_eq!(snapshots(&updated, TargetKind::Block).len(), 2);
}

#[test]
fn block_insertion_retains_reference_definitions_owned_by_the_fragment() {
    let document = Document::parse("one\n").unwrap();
    let markdown = "[label][ref]\n\n[ref]: https://example.com\n";
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::End,
                revision: document.revision().clone(),
            },
            markdown: markdown.into(),
        }],
    };

    let outcome = patch.apply(&document).unwrap();
    assert!(outcome.document.source().ends_with(markdown));
    assert_eq!(
        outcome.receipts[0].disposition(),
        mdtools::MutationDisposition::Inserted
    );
}

#[test]
fn document_start_insertion_uses_the_first_source_block_after_frontmatter() {
    let source = "---\ntitle: T\n---\n\n[^1]: note\n\nbody[^1]\n";
    let document = Document::parse_for_frontmatter(source).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::InsertBlock {
            target: BlockInsertionTarget::DocumentEdge {
                edge: DocumentEdge::Start,
                revision: document.revision().clone(),
            },
            markdown: "start".into(),
        }],
    };

    let outcome = patch.apply(&document).unwrap();
    assert!(
        outcome.document.source().find("start").unwrap()
            < outcome.document.source().find("[^1]: note").unwrap()
    );
    assert!(
        outcome.document.source().find("---\n\n").unwrap()
            < outcome.document.source().find("start").unwrap()
    );
}

#[test]
fn section_replacement_must_preserve_one_section_target() {
    let document = Document::parse("# A\n\nbody\n").unwrap();
    let target = HeadingPatchTarget::try_from(&section(&document, "A")).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::ReplaceSection {
            target,
            fragment: SectionFragment::Literal {
                markdown: "plain\n".into(),
            },
        }],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::InvalidPatch(_))
    ));
}

#[test]
fn section_deletion_preserves_every_surviving_parser_block() {
    let source = "lead\n## A\n\nbody\n\nB\n===\n";
    let document = Document::parse(source).unwrap();
    let target = SectionPatchTarget::try_from(&section(&document, "A")).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::DeleteSection { target }],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::PatchInvariant(message))
            if message.contains("source-block closure")
    ));
    assert_eq!(document.source(), source);
}

#[test]
fn deletion_closure_composes_with_other_guarded_operations() {
    let source = "# A\n\none\n\n# B\n\ntwo\n\n# C\n\nthree\n";
    let document = Document::parse(source).unwrap();
    let a = SectionPatchTarget::try_from(&section(&document, "A")).unwrap();
    let b = SectionPatchTarget::try_from(&section(&document, "B")).unwrap();
    let three = ReplaceBlockTarget::try_from(&block_with(&document, "three")).unwrap();

    let deleted = Patch {
        base_revision: document.revision().clone(),
        operations: vec![
            PatchOp::DeleteSection { target: a.clone() },
            PatchOp::DeleteSection { target: b },
        ],
    }
    .apply(&document)
    .unwrap();
    assert_eq!(deleted.document.source(), "# C\n\nthree\n");

    let mixed = Patch {
        base_revision: document.revision().clone(),
        operations: vec![
            PatchOp::DeleteSection { target: a },
            PatchOp::ReplaceBlock {
                target: three,
                markdown: "changed".into(),
            },
        ],
    }
    .apply(&document)
    .unwrap();
    assert_eq!(mixed.document.source(), "# B\n\ntwo\n\n# C\n\nchanged\n");
}

#[test]
fn block_deletion_refuses_to_merge_untouched_sibling_lists() {
    let source = "para A\n\n- item 1\n\npara B\n\n- item 2\n";
    let document = Document::parse(source).unwrap();
    let target = ReplaceBlockTarget::try_from(&block_with(&document, "para B")).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::DeleteBlock { target }],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::PatchInvariant(message))
            if message.contains("source-block closure")
    ));
    assert_eq!(document.source(), source);
}

#[test]
fn task_edits_do_not_suppress_containing_block_closure() {
    let source = "- [ ] a\n\npara\n\n- [x] b\n";
    let document = Document::parse(source).unwrap();
    let paragraph = ReplaceBlockTarget::try_from(&block_with(&document, "para")).unwrap();
    let tasks = snapshots(&document, TargetKind::Task);
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![
            PatchOp::DeleteBlock { target: paragraph },
            PatchOp::SetTaskStatus {
                target: TaskPatchTarget::try_from(&tasks[0]).unwrap(),
                status: TaskStatus::Done,
            },
            PatchOp::SetTaskStatus {
                target: TaskPatchTarget::try_from(&tasks[1]).unwrap(),
                status: TaskStatus::Pending,
            },
        ],
    };
    assert!(matches!(
        patch.apply(&document),
        Err(mdtools::core_error::CoreError::PatchInvariant(message))
            if message.contains("source-block closure")
    ));
    assert_eq!(document.source(), source);
}

#[test]
fn deletion_closure_handles_trailing_thematic_break_blank_lines() {
    let source = "lead\n\n## A\n\nbody\n\n# B\n\n---\n\n";
    let document = Document::parse(source).unwrap();
    let thematic = block_with(&document, "---");
    assert_eq!(
        thematic.selection_span.unwrap().byte_end,
        source.find("---").unwrap() as u32 + 3
    );
    let target = SectionPatchTarget::try_from(&section(&document, "A")).unwrap();
    let outcome = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::DeleteSection { target }],
    }
    .apply(&document)
    .unwrap();
    assert_eq!(outcome.document.source(), "lead\n\n# B\n\n---\n\n");
}

#[test]
fn thematic_break_replacement_preserves_all_boundary_line_endings() {
    for (source, expected_end) in [("---\n\n\n", 3), ("---\r\n\r\n\r\n", 3)] {
        let document = Document::parse(source).unwrap();
        let snapshot = block_with(&document, "---");
        let span = snapshot.selection_span.unwrap();
        assert_eq!(span.line_start, 1);
        assert_eq!(span.line_end, 1);
        assert_eq!(span.byte_end, expected_end);
        let outcome = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::ReplaceBlock {
                target: ReplaceBlockTarget::try_from(&snapshot).unwrap(),
                markdown: "***".into(),
            }],
        }
        .apply(&document)
        .unwrap();
        assert_eq!(outcome.document.source(), source.replacen("---", "***", 1));
    }
}

#[test]
fn table_append_extends_containing_block_during_sibling_deletion_closure() {
    let source = "para\n\n| A |\n| --- |\n| x |\n";
    let document = Document::parse(source).unwrap();
    let paragraph = ReplaceBlockTarget::try_from(&block_with(&document, "para")).unwrap();
    let table = snapshots(&document, TargetKind::Block)
        .into_iter()
        .find(|snapshot| {
            matches!(
                snapshot.summary,
                TargetSummary::Block {
                    kind: BlockKind::Table,
                    ..
                }
            )
        })
        .unwrap();
    let outcome = Patch {
        base_revision: document.revision().clone(),
        operations: vec![
            PatchOp::DeleteBlock { target: paragraph },
            PatchOp::InsertTableRow {
                target: TablePatchTarget::try_from(&table).unwrap(),
                row: 1,
                markdown: "| y |".into(),
            },
        ],
    }
    .apply(&document)
    .unwrap();
    assert_eq!(
        outcome.document.source(),
        "\n\n| A |\n| --- |\n| x |\n| y |\n"
    );
}

#[test]
fn last_table_row_deletion_shrinks_containing_block_during_sibling_closure() {
    let source = "para\n\n| A |\n| --- |\n| x |\n| y |\n";
    let document = Document::parse(source).unwrap();
    let paragraph = ReplaceBlockTarget::try_from(&block_with(&document, "para")).unwrap();
    let rows = snapshots(&document, TargetKind::TableRow);
    let outcome = Patch {
        base_revision: document.revision().clone(),
        operations: vec![
            PatchOp::DeleteBlock { target: paragraph },
            PatchOp::DeleteTableRow {
                target: TableRowPatchTarget::try_from(&rows[1]).unwrap(),
            },
        ],
    }
    .apply(&document)
    .unwrap();
    assert_eq!(outcome.document.source(), "\n\n| A |\n| --- |\n| x |\n");
}

#[test]
fn renamed_section_receipt_carries_the_result_address() {
    let document = Document::parse("# A\n\nbody\n").unwrap();
    let target = HeadingPatchTarget::try_from(&section(&document, "A")).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::ReplaceSection {
            target,
            fragment: SectionFragment::Semantic {
                markdown: "# Renamed\n\nbody".into(),
            },
        }],
    };
    let outcome = patch.apply(&document).unwrap();
    let mdtools::patch::PatchReceipt::ReplaceSection {
        outcome: section_outcome,
    } = &outcome.receipts[0]
    else {
        panic!("receipt is replace_section")
    };
    let (before, after) = match section_outcome {
        mdtools::patch::ReplaceSectionOutcome::NoChange { before, after }
        | mdtools::patch::ReplaceSectionOutcome::Replaced { before, after } => (before, after),
    };
    assert_ne!(before.path, after.path);
    assert_eq!(after.revision, *outcome.document.revision());
    let target = TargetAddress::Section {
        path: after.path.clone(),
    };
    assert!(outcome.document.resolve(&target).is_ok());
}

#[test]
fn section_move_planning_preserves_strict_frontmatter_policy() {
    let source = "---\ntitle: [\n---\n# A\n\na\n\n# B\n\nb\n";
    let document = Document::parse_for_frontmatter(source).unwrap();
    let address = |text: &str| TargetAddress::Section {
        path: vec![mdtools::target::HeadingAddressSegment {
            text: text.into(),
            occurrence: 1,
        }],
    };
    let a = document.resolve(&address("A")).unwrap();
    let b = document.resolve(&address("B")).unwrap();
    let patch = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::MoveSection {
            source: HeadingPatchTarget::try_from(b.snapshot()).unwrap(),
            destination: HeadingPatchTarget::try_from(a.snapshot()).unwrap(),
            position: SectionMovePosition::BeforeSibling,
            keep_level: true,
        }],
    };

    let outcome = patch.apply(&document).unwrap();
    assert!(
        outcome.document.source().find("# B").unwrap()
            < outcome.document.source().find("# A").unwrap()
    );
    assert!(outcome.document.has_frontmatter());
}

#[test]
fn move_section_accepts_flush_eof_destination_without_trailing_newline() {
    let document = Document::parse("# A\n\na\n\n# B\n\nb").unwrap();
    let outcome = Patch {
        base_revision: document.revision().clone(),
        operations: vec![PatchOp::MoveSection {
            source: HeadingPatchTarget::try_from(&section(&document, "A")).unwrap(),
            destination: HeadingPatchTarget::try_from(&section(&document, "B")).unwrap(),
            position: SectionMovePosition::AfterSibling,
            keep_level: true,
        }],
    }
    .apply(&document)
    .unwrap();
    assert!(
        outcome.document.source().find("# B").unwrap()
            < outcome.document.source().find("# A").unwrap()
    );
}
