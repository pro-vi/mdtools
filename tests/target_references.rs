use mdtools::core_error::CoreError;
use mdtools::document::Document;
use mdtools::patch::{FrontmatterPatchTarget, Patch, PatchOp, TaskPatchTarget};
use mdtools::target::{TargetAddress, TargetKind};
use mdtools::target_reference::TargetReference;
use mdtools::TaskStatus;

const SOURCE: &str = "---\ntitle: Example\n---\n\n# Work\n\n- [ ] Ship\n- [x] Verify\n\n| Name | State |\n| --- | --- |\n| one | open |\n| two | done |\n\n[a](https://example.com)\n";

#[test]
fn references_round_trip_every_mapped_target_without_changing_evidence() {
    let document = Document::parse(SOURCE).unwrap();
    let plain = document.map().unwrap();
    let referenced = document.map_with_references().unwrap();
    assert_eq!(referenced.len(), plain.len());
    for (ordinal, ((reference, snapshot), expected)) in
        referenced.into_iter().zip(plain).enumerate()
    {
        assert_eq!(snapshot, expected);
        assert!(reference.to_string().starts_with(&format!("@{ordinal}:")));
        assert_eq!(reference.to_string().split(':').nth(1).unwrap().len(), 64);
        let wire = serde_json::to_string(&reference).unwrap();
        let decoded: TargetReference = serde_json::from_str(&wire).unwrap();
        assert_eq!(reference, decoded);
        assert_eq!(
            document.resolve_reference(&decoded).unwrap().snapshot(),
            &expected
        );
        assert_eq!(document.reference(&expected.address).unwrap(), reference);
    }
}

#[test]
fn malformed_references_are_rejected_by_both_string_and_json_inputs() {
    let digest = "a".repeat(64);
    for invalid in [
        String::new(),
        format!("0:{digest}"),
        format!("@-1:{digest}"),
        format!("@01:{digest}"),
        format!("@+1:{digest}"),
        format!("@4294967296:{digest}"),
        format!("@1:{}", "A".repeat(64)),
        format!("@1:{digest}:extra"),
        "@1:short".into(),
        format!(" @1:{digest}"),
    ] {
        assert!(matches!(
            invalid.parse::<TargetReference>(),
            Err(CoreError::InvalidTargetReference(_))
        ));
        assert!(serde_json::from_value::<TargetReference>(serde_json::json!(invalid)).is_err());
    }
}

#[test]
fn filtered_task_results_keep_full_map_ordinals() {
    let document = Document::parse(SOURCE).unwrap();
    let tasks: Vec<_> = document
        .map_with_references()
        .unwrap()
        .into_iter()
        .filter(|(_, snapshot)| snapshot.kind == TargetKind::Task)
        .collect();
    assert_eq!(tasks.len(), 2);
    for (reference, snapshot) in tasks {
        assert!(!reference.to_string().starts_with("@0:"));
        assert_eq!(
            document.resolve_reference(&reference).unwrap().snapshot(),
            &snapshot
        );
    }
}

#[test]
fn references_reject_changed_source_including_unrelated_and_container_bytes() {
    let original = Document::parse(SOURCE).unwrap();
    let observed = original.map_with_references().unwrap();
    for changed in [
        SOURCE.replace("Ship", "Ship now"),
        SOURCE.replace("| two | done |", "| two | open |"),
        format!("{SOURCE}\nUnrelated addition.\n"),
        SOURCE.replace("# Work", "# Renamed"),
    ] {
        let document = Document::parse(changed).unwrap();
        for (reference, _) in &observed {
            assert!(matches!(
                document.resolve_reference(reference),
                Err(CoreError::TargetReferenceMismatch)
            ));
        }
    }
}

#[test]
fn edited_reference_rejects_reuse_but_no_change_remains_valid() {
    let document = Document::parse(SOURCE).unwrap();
    let (reference, snapshot) = document
        .map_with_references()
        .unwrap()
        .into_iter()
        .find(|(_, snapshot)| snapshot.kind == TargetKind::Task)
        .unwrap();
    let apply = |status| {
        Patch {
            base_revision: snapshot.revision.clone(),
            operations: vec![PatchOp::SetTaskStatus {
                target: TaskPatchTarget::try_from(&snapshot).unwrap(),
                status,
            }],
        }
        .apply(&document)
        .unwrap()
        .document
    };
    assert!(apply(TaskStatus::Pending)
        .resolve_reference(&reference)
        .is_ok());
    assert!(matches!(
        apply(TaskStatus::Done).resolve_reference(&reference),
        Err(CoreError::TargetReferenceMismatch)
    ));
}

#[test]
fn altered_ordinal_or_fingerprint_never_selects_a_different_target() {
    let document = Document::parse(SOURCE).unwrap();
    let reference = document.map_with_references().unwrap()[0].0.to_string();
    let digest = reference.split(':').nth(1).unwrap();
    for changed in [
        format!("@1:{digest}"),
        format!("@4294967295:{digest}"),
        format!("@0:{}", "0".repeat(64)),
    ] {
        let changed: TargetReference = changed.parse().unwrap();
        assert!(matches!(
            document.resolve_reference(&changed),
            Err(CoreError::TargetReferenceMismatch)
        ));
    }
}

#[test]
fn identical_source_documents_accept_the_same_observation() {
    let first = Document::parse(SOURCE).unwrap();
    let second = Document::parse(SOURCE.to_owned()).unwrap();
    for (reference, snapshot) in first.map_with_references().unwrap() {
        assert_eq!(
            second.resolve_reference(&reference).unwrap().snapshot(),
            &snapshot
        );
    }
}

#[test]
fn strict_invalid_frontmatter_refuses_reference_resolution() {
    let text = "---\ntitle: [\n---\n# Heading\n\nbody\n";
    let lenient = Document::parse(text).unwrap();
    let strict = Document::parse_for_frontmatter(text).unwrap();
    assert_eq!(lenient.revision(), strict.revision());
    assert!(matches!(
        strict.map(),
        Err(CoreError::FrontmatterParseFailed(_))
    ));
    let reference = lenient.reference(&TargetAddress::Document).unwrap();
    assert!(matches!(
        strict.resolve_reference(&reference),
        Err(CoreError::FrontmatterParseFailed(_))
    ));
}

#[test]
fn frontmatter_container_refines_present_absent_and_literal_key_paths() {
    for text in ["# Body\n", "---\ntitle: Before\n---\n\n# Body\n"] {
        let document = Document::parse(text).unwrap();
        let reference = document.reference(&TargetAddress::Frontmatter).unwrap();
        let observed = document.resolve_reference(&reference).unwrap();
        for path in [
            vec!["title".into()],
            vec!["release".into(), "channel".into()],
            vec!["a.b/文".into()],
            vec![String::new()],
        ] {
            let target =
                FrontmatterPatchTarget::from_container(observed.snapshot(), path.clone()).unwrap();
            let field = document
                .resolve(&TargetAddress::FrontmatterField { path })
                .unwrap();
            assert_eq!(
                target,
                FrontmatterPatchTarget::try_from(field.snapshot()).unwrap()
            );
        }
        assert!(FrontmatterPatchTarget::from_container(observed.snapshot(), vec![]).is_err());
        let changed = Patch {
            base_revision: document.revision().clone(),
            operations: vec![PatchOp::SetFrontmatter {
                target: FrontmatterPatchTarget::from_container(
                    observed.snapshot(),
                    vec!["title".into()],
                )
                .unwrap(),
                value: serde_json::json!("After"),
            }],
        }
        .apply(&document)
        .unwrap();
        assert!(changed.document.source().contains("title: After"));
        assert!(matches!(
            changed.document.resolve_reference(&reference),
            Err(CoreError::TargetReferenceMismatch)
        ));
    }
}

#[test]
fn frontmatter_container_refinement_refuses_other_target_kinds() {
    let document = Document::parse(SOURCE).unwrap();
    for (_, snapshot) in document.map_with_references().unwrap() {
        if snapshot.kind != TargetKind::Frontmatter {
            assert!(
                FrontmatterPatchTarget::from_container(&snapshot, vec!["title".into()]).is_err()
            );
        }
    }
}
