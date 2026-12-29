//! Every span must cover the bytes its element was written with, including
//! when a link, its label or a definition runs over more than one line.

use mdtools::document::Document;
use mdtools::patch::{
    BlockInsertionTarget, DocumentEdge, FrontmatterPatchTarget, HeadingPatchTarget, Patch, PatchOp,
    PreamblePatchTarget, SectionMovePosition, TaskPatchTarget,
};
use mdtools::read::{LinkRead, TargetRead};
use mdtools::target::{TargetAddress, TargetKind, TargetSummary};
use mdtools::{LinkKind, TaskStatus};

fn links(document: &Document) -> Vec<LinkRead> {
    document
        .map()
        .unwrap()
        .iter()
        .filter(|snapshot| snapshot.kind == TargetKind::Link)
        .map(|snapshot| {
            let resolved = document.resolve(&snapshot.address).unwrap();
            match document.read_target(&resolved).unwrap() {
                TargetRead::Link(link) => link,
                other => panic!("link target read as {other:?}"),
            }
        })
        .collect()
}

fn link_sources(source: &str) -> Vec<String> {
    let document = Document::parse(source).unwrap_or_else(|error| panic!("{source:?}: {error}"));
    links(&document)
        .into_iter()
        .map(|link| link.markdown)
        .collect()
}

fn block_sources(source: &str) -> Vec<String> {
    let document = Document::parse(source).unwrap_or_else(|error| panic!("{source:?}: {error}"));
    document
        .map()
        .unwrap()
        .iter()
        .filter(|snapshot| matches!(snapshot.summary, TargetSummary::Block { .. }))
        .map(|snapshot| {
            let span = snapshot.selection_span.expect("blocks have a span");
            document.slice(&span).unwrap().trim_end().to_string()
        })
        .collect()
}

const LINK_CASES: &[(&str, &[&str])] = &[
    (
        "See [the guide](\nhttps://example.com) here and [next](v).\n",
        &["[the guide](\nhttps://example.com)", "[next](v)"],
    ),
    (
        "See [the guide](https://example.com\n\"title\") here and [next](v).\n",
        &["[the guide](https://example.com\n\"title\")", "[next](v)"],
    ),
    (
        "See [text][the\nlabel] here and [next](v).\n\n[the label]: https://example.com\n",
        &["[text][the\nlabel]", "[next](v)"],
    ),
    (
        "See [the guide][\nref] here and [next](v).\n\n[ref]: https://example.com\n",
        &["[the guide][\nref]", "[next](v)"],
    ),
    (
        "A [long\ntext](u) and [next](v)\nlast [third](w)\n",
        &["[long\ntext](u)", "[next](v)", "[third](w)"],
    ),
    (
        "A [first](\nu) b [second](\nv) c\nlast [third](w)\n",
        &["[first](\nu)", "[second](\nv)", "[third](w)"],
    ),
    (
        "![pic](\nhttps://example.com/a.png) end [next](v)\n",
        &["[next](v)"],
    ),
    (
        "世界 [说明](\nhttps://example.com) 和 [二](v)。\n",
        &["[说明](\nhttps://example.com)", "[二](v)"],
    ),
    (
        "> See [the guide](\n> https://example.com) and [next](v).\n",
        &["[the guide](\n> https://example.com)", "[next](v)"],
    ),
    (
        "- See [the guide](\n  https://example.com) and [next](v).\n",
        &["[the guide](\n  https://example.com)", "[next](v)"],
    ),
    (
        "[ref]: https://example.com\nA [ref] here with *more* words [ref].\n",
        &["[ref]", "[ref]"],
    ),
    (
        "[ref]:\nhttps://example.com\nA sentence [ref] and [ref].\n",
        &["[ref]", "[ref]"],
    ),
    ("[a]: u\n[b]: v\nBoth [a] and\n[b].\n", &["[a]", "[b]"]),
    ("[ref]: https://example.com\nTitle [ref]\n===\n", &["[ref]"]),
];

#[test]
fn links_cover_their_own_bytes_when_a_paragraph_wraps_or_follows_definitions() {
    for (source, expected) in LINK_CASES {
        assert_eq!(link_sources(source), *expected, "{source:?}");

        let crlf = source.replace('\n', "\r\n");
        let expected = expected
            .iter()
            .map(|link| link.replace('\n', "\r\n"))
            .collect::<Vec<_>>();
        assert_eq!(link_sources(&crlf), expected, "{crlf:?}");
    }
}

#[test]
fn links_after_a_definition_keep_their_kind_and_destination() {
    let document = Document::parse("[ref]: https://example.com\nA [text][ref] here.\n").unwrap();
    let links = links(&document);
    let [link] = links.as_slice() else {
        panic!("expected one link: {links:?}")
    };
    assert_eq!(link.markdown, "[text][ref]");
    assert_eq!(link.kind, LinkKind::Reference);
    assert_eq!(link.destination.as_deref(), Some("https://example.com"));
}

#[test]
fn a_paragraph_starts_after_the_definitions_above_it() {
    for source in [
        "[ref]: https://example.com\nA sentence.\n",
        "[ref]: https://example.com\n\nA sentence.\n",
        "[ref]:\nhttps://example.com\nA sentence.\n",
    ] {
        assert_eq!(block_sources(source), ["A sentence."], "{source:?}");
    }
}

#[test]
fn a_byte_order_mark_stays_outside_the_first_element() {
    for (source, heading) in [
        ("\u{feff}# Title\n\nbody [a](b)\n", "# Title"),
        ("\u{feff}Title\n===\n\nbody [a](b)\n", "Title\n==="),
    ] {
        let document = Document::parse(source).unwrap();
        assert_eq!(document.source(), source);
        let map = document.map().unwrap();
        let section = map
            .iter()
            .find(|snapshot| snapshot.kind == TargetKind::Section)
            .unwrap_or_else(|| panic!("{source:?} has no section"));
        let section = document
            .resolve(&section.address)
            .unwrap()
            .read_section(&document)
            .unwrap();
        assert_eq!(section.heading, "Title");
        assert!(
            section.markdown.starts_with(heading),
            "{:?}",
            section.markdown
        );
        assert_eq!(link_sources(source), ["[a](b)"]);
    }

    for (source, blocks) in [
        ("\u{feff}A sentence.\n", vec!["A sentence."]),
        ("\u{feff}    code\n", vec!["    code"]),
        ("\u{feff}***\n\nbody\n", vec!["***", "body"]),
        ("\u{feff}- item\n\nbody\n", vec!["- item", "body"]),
        ("\u{feff}> quote\n\nbody\n", vec!["> quote", "body"]),
        ("\u{feff}| a |\n| - |\n| b |\n", vec!["| a |\n| - |\n| b |"]),
    ] {
        assert_eq!(block_sources(source), blocks, "{source:?}");
    }
}

type Operation = fn(&Document) -> PatchOp;

fn section_target(document: &Document, heading: &str) -> HeadingPatchTarget {
    let map = document.map().unwrap();
    let snapshot = map
        .iter()
        .find(|snapshot| {
            matches!(&snapshot.summary, TargetSummary::Section { heading: found, .. } if found == heading)
        })
        .unwrap_or_else(|| panic!("no section {heading}"));
    HeadingPatchTarget::try_from(snapshot).unwrap()
}

fn move_last_before_first(document: &Document) -> PatchOp {
    PatchOp::MoveSection {
        source: section_target(document, "Last"),
        destination: section_target(document, "First"),
        position: SectionMovePosition::BeforeSibling,
        keep_level: true,
    }
}

fn insert_at_the_start(document: &Document) -> PatchOp {
    PatchOp::InsertBlock {
        target: BlockInsertionTarget::DocumentEdge {
            edge: DocumentEdge::Start,
            revision: document.revision().clone(),
        },
        markdown: "hello".into(),
    }
}

fn replace_the_preamble(document: &Document) -> PatchOp {
    let preamble = document.resolve(&TargetAddress::Preamble).unwrap();
    PatchOp::ReplacePreamble {
        target: PreamblePatchTarget::try_from(preamble.snapshot()).unwrap(),
        markdown: "lead\n\n".into(),
    }
}

fn set_a_frontmatter_field(document: &Document) -> PatchOp {
    let field = document
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["a".into()],
        })
        .unwrap();
    PatchOp::SetFrontmatter {
        target: FrontmatterPatchTarget::try_from(field.snapshot()).unwrap(),
        value: serde_json::json!("new"),
    }
}

#[test]
fn an_edit_gives_the_same_text_behind_a_byte_order_mark() {
    let cases: &[(&str, Operation)] = &[
        ("# Title\n", insert_at_the_start),
        ("text\n", insert_at_the_start),
        ("[r]: /u\n", insert_at_the_start),
        ("", insert_at_the_start),
        ("---\na: old\n---\n\n# Title\n", insert_at_the_start),
        ("# Title\n", replace_the_preamble),
        ("intro\n\n# Title\n", replace_the_preamble),
        ("# First\n\n# Last\n", move_last_before_first),
        (
            "First\n===\n\ntext\n\n# Last\n\nlast text\n",
            move_last_before_first,
        ),
        ("First\n===\n\nLast\n===\n", move_last_before_first),
        ("# Title\n", set_a_frontmatter_field),
        ("---\na: old\n---\n\n# Title\n", set_a_frontmatter_field),
        (
            "+++\na = \"old\"\n+++\n\n# Title\n",
            set_a_frontmatter_field,
        ),
        ("", set_a_frontmatter_field),
    ];
    for (source, operation) in cases {
        let edit = |source: String| {
            let document = Document::parse_for_frontmatter_mutation(source.clone()).unwrap();
            Patch {
                base_revision: document.revision().clone(),
                operations: vec![operation(&document)],
            }
            .apply(&document)
            .unwrap_or_else(|error| panic!("{source:?}: {error}"))
            .document
            .source()
            .to_string()
        };
        let plain = edit(source.to_string());
        assert_ne!(plain, *source);
        assert_eq!(
            edit(format!("\u{feff}{source}")),
            format!("\u{feff}{plain}")
        );
    }
}

#[test]
fn footnote_definitions_stay_inside_the_block_they_are_written_in() {
    for (source, blocks) in [
        (
            "a[^1] b[^2]\n\n[^1]: one\n\n    [^2]: two [n](v)\n\nend\n",
            vec!["a[^1] b[^2]", "[^1]: one\n\n    [^2]: two [n](v)", "end"],
        ),
        (
            "a[^1]\n\n> quote\n>\n> [^1]: one [n](v)\n\nend\n",
            vec!["a[^1]", "> quote\n>\n> [^1]: one [n](v)", "end"],
        ),
        (
            "a[^1]\n\n- item\n\n  [^1]: one [n](v)\n\nend\n",
            vec!["a[^1]", "- item\n\n  [^1]: one [n](v)", "end"],
        ),
    ] {
        assert_eq!(block_sources(source), blocks, "{source:?}");
        assert_eq!(link_sources(source), ["[n](v)"], "{source:?}");
    }
}

#[test]
fn valid_frontmatter_line_endings_preserve_the_following_task_targets() {
    let tail = "- [ ] a\n- [ ] b\n\n[one](u) `two` [three](v)\n\n[^a]: x\n";
    for head in [
        "---\nk: v\n---\n",
        "---\n#\r\n#\n---\n",
        "---\r\nk: v\r\nj: w # c\r\n---\r\n",
        "+++\nk = \"v\"\n\r\n+++\n",
        "\u{feff}---\n#\r\n#\n---\n",
    ] {
        let source = format!("{head}{tail}");
        assert_eq!(
            block_sources(&source),
            ["- [ ] a\n- [ ] b", "[one](u) `two` [three](v)"],
            "{source:?}"
        );
        assert_eq!(link_sources(&source), ["[one](u)", "[three](v)"]);

        let document = Document::parse(source.clone()).unwrap();
        assert!(document.has_frontmatter(), "{source:?}");
        let first_task = document
            .map()
            .unwrap()
            .into_iter()
            .find(|snapshot| snapshot.kind == TargetKind::Task)
            .unwrap();
        let edited = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::SetTaskStatus {
                target: TaskPatchTarget::try_from(&first_task).unwrap(),
                status: TaskStatus::Done,
            }],
        }
        .apply(&document)
        .unwrap_or_else(|error| panic!("{source:?}: {error}"));
        assert_eq!(
            edited.document.source(),
            source.replace("- [ ] a", "- [x] a")
        );
    }
}

#[test]
fn a_lone_carriage_return_is_refused_before_frontmatter_or_body_parsing() {
    for (source, place) in [
        ("x\ry\n\n- [ ] a\n- [ ] b\n[^a]: x\n", "line 1, column 2"),
        ("-\r[ ] TODO\n", "line 1, column 2"),
        ("# A\r# B\n", "line 1, column 4"),
        ("```\n10%\r20%\n```\n", "line 2, column 4"),
        ("---\nk: v\n---\n\none\rtwo\n", "line 5, column 4"),
        ("one\r\n\rtwo\r\n", "line 2, column 1"),
        ("one\rtwo\rthree", "line 1, column 4"),
        ("one\n\ntwo\r", "line 3, column 4"),
        (
            "---\na: 1\rb: 2\n---\n- [ ] a\n- [ ] b\n",
            "line 2, column 5",
        ),
        ("---\n#\n---\r# B\n---\n", "line 3, column 4"),
        ("\u{feff}---\n#\r#\n---\n", "line 2, column 2"),
        ("+++\na = 1\rb = 2\n+++\n", "line 2, column 6"),
        ("- [\r] combine\n", "line 1, column 4"),
        ("a|b\n-|-\nx|y\ru|v\n", "line 3, column 4"),
        ("é\r\r\n", "line 1, column 3"),
    ] {
        for result in [
            Document::parse(source),
            Document::parse_for_frontmatter(source),
            Document::parse_for_frontmatter_mutation(source),
        ] {
            let error = result.err().expect(source).to_string();
            assert!(
                error.contains(place) && error.contains("carriage return"),
                "{source:?}: {error}"
            );
        }
    }
}

#[test]
fn yaml_fields_can_be_separated_by_crlf() {
    let document = Document::parse("---\na: 1\r\nb: 2\n---\n\ntext\n").unwrap();
    let field = document
        .resolve(&TargetAddress::FrontmatterField {
            path: vec!["b".into()],
        })
        .unwrap();
    match document.read_target(&field).unwrap() {
        TargetRead::FrontmatterField(read) => assert_eq!(read.value, Some(serde_json::json!(2))),
        other => panic!("field read as {other:?}"),
    }
}

#[test]
fn a_definition_in_use_is_read_inside_one_that_is_not() {
    let source = "A[^b]\n\n[^a]: outer\n\n    [^b]: needle [n](v)\n";
    assert_eq!(link_sources(source), ["[n](v)"]);
    assert_eq!(
        block_sources(source),
        ["A[^b]", "[^a]: outer\n\n    [^b]: needle [n](v)"]
    );
    assert_eq!(block_sources("A\n\n[^a]: outer [n](v)\n"), ["A"]);
}

#[test]
fn nothing_in_a_footnote_that_is_not_rendered_is_a_target() {
    let targets = |source: &str| -> Vec<String> {
        let document =
            Document::parse(source).unwrap_or_else(|error| panic!("{source:?}: {error}"));
        document
            .map()
            .unwrap()
            .iter()
            .filter(|snapshot| matches!(snapshot.kind, TargetKind::Task | TargetKind::Link))
            .map(|snapshot| {
                let span = snapshot.selection_span.unwrap();
                let place = match &snapshot.address {
                    TargetAddress::Task { path, .. } => format!("{path:?} "),
                    _ => String::new(),
                };
                format!("{place}{}", document.slice(&span).unwrap().trim_end())
            })
            .collect()
    };
    for (source, expected) in [
        (
            "> [^u]: note\n>\n>     - [ ] unseen [n](v)\n>\n> - [ ] seen\n\nend\n",
            vec!["[0, 0] - [ ] seen"],
        ),
        (
            "> - [ ] seen\n>\n> [^u]: note\n>\n>     - [ ] unseen [n](v)\n\nend\n",
            vec!["[0, 0] - [ ] seen"],
        ),
        (
            "[^u]: note\n\n    - [ ] unseen [n](v)\n\n- [ ] seen\n",
            vec!["[0] - [ ] seen"],
        ),
        (
            "A[^b]\n\n[^a]: - [ ] unseen [n](v)\n\n    [^b]: - [ ] seen\n",
            vec!["[0, 0] - [ ] seen"],
        ),
        ("[^a]: see[^b]\n[^b]: - [ ] unseen [n](v)\n", vec![]),
        ("[^a]: see[^b]\n[^b]: see[^a] [n](v)\n", vec![]),
        (
            "> [^a]: see[^b]\n>\n> [^b]: - [ ] unseen\n>\n> - [ ] seen\n",
            vec!["[0, 0] - [ ] seen"],
        ),
        (
            "A[^a]\n\n[^a]: see[^b]\n[^b]: - [ ] seen\n",
            vec!["[0, 0] - [ ] seen"],
        ),
        (
            "A[^a]\n\n[^a]: - [ ] seen\n\n[^a]: - [ ] unseen\n",
            vec!["[0, 0] - [ ] seen"],
        ),
    ] {
        assert_eq!(targets(source), expected, "{source:?}");
    }
}

#[test]
fn tasks_inside_list_item_containers_keep_distinct_edit_targets() {
    for (source, expected) in [
        (
            "- item\n\n  > - [ ] inside\n",
            vec![("inside", vec![0, 0, 0])],
        ),
        (
            "- [ ] parent\n\n  > - [ ] inside\n\n  - [ ] first\n  - [ ] next\n",
            vec![
                ("parent", vec![0]),
                ("inside", vec![0, 2, 0]),
                ("first", vec![0, 0]),
                ("next", vec![0, 1]),
            ],
        ),
        (
            "- [ ] parent\n  - [ ] nested\n  > - [ ] inside\n\n  1. [ ] sibling\n",
            vec![
                ("parent", vec![0]),
                ("nested", vec![0, 0, 0]),
                ("inside", vec![0, 2, 0]),
                ("sibling", vec![0, 1, 0]),
            ],
        ),
        (
            "- [ ] owner[^n]\n\n  [^n]: - [ ] inside\n\n  - [ ] other\n",
            vec![
                ("owner", vec![0]),
                ("inside", vec![0, 1, 0]),
                ("other", vec![0, 0]),
            ],
        ),
        (
            "- [ ] owner\n\n  [^n]: - [ ] hidden\n\n  - [ ] other\n",
            vec![("owner", vec![0]), ("other", vec![0, 0])],
        ),
        (
            "- [ ] parent\n  - [^u]: ignored\n\n    [ ] behind\n",
            vec![("parent", vec![0]), ("behind", vec![0, 0])],
        ),
        (
            "Text[^u]\n\n1. [^u]: note\n\n   [^u]: again\n\n   [ ] behind\n",
            vec![("behind", vec![0])],
        ),
        (
            "> - [^u]: ignored\n>\n>   [ ] behind\n",
            vec![("behind", vec![0, 0])],
        ),
        ("- [^u]: ignored\n\n  \\[ ] escaped\n", vec![]),
        ("- [^u]: ignored\n\n  text\n\n  [ ] second\n", vec![]),
    ] {
        let document = Document::parse(source).unwrap();
        let targets = document.map().unwrap();
        let tasks: Vec<_> = targets
            .iter()
            .filter(|t| t.kind == TargetKind::Task)
            .collect();
        assert_eq!(tasks.len(), expected.len(), "{source:?}");
        for (task, (label, expected_path)) in tasks.into_iter().zip(expected) {
            let TargetAddress::Task { path, .. } = &task.address else {
                unreachable!()
            };
            assert_eq!(path, &expected_path, "{source:?}: {label}");
            assert!(
                matches!(&task.summary, TargetSummary::Task { text, .. } if text.starts_with(label)),
                "{source:?}: {label}: {:?}",
                task.summary
            );
            let edited = Patch {
                base_revision: document.revision().clone(),
                operations: vec![PatchOp::SetTaskStatus {
                    target: TaskPatchTarget::try_from(task).unwrap(),
                    status: TaskStatus::Done,
                }],
            }
            .apply(&document)
            .unwrap();
            let expected = source.replace(&format!("[ ] {label}"), &format!("[x] {label}"));
            assert_eq!(edited.document.source(), expected, "{source:?}: {label}");
        }
    }
}
