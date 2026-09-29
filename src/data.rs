//! Domain data projections over the document's existing indexed targets.

use schemars::JsonSchema;
use serde::Serialize;

use crate::core_error::CoreError;
use crate::document::Document;
use crate::target::{
    query_matches, SectionAddress, TargetAddress, TargetKind, TargetQuery, TargetSnapshot,
    TargetSummary,
};
use crate::target_reference::TargetReference;
use crate::{
    BlockKind, ColumnAlignment, FrontmatterFormat, HeadingMatchMode, LinkKind, SourceSpan,
    TaskStatus,
};

#[derive(Clone, Debug, PartialEq, Serialize, JsonSchema)]
pub struct TaskData {
    pub line: u32,
    pub nearest_heading: Option<String>,
    pub text: String,
    pub status: TaskStatus,
    pub depth: u32,
    #[serde(rename = "ref", skip_serializing_if = "Option::is_none")]
    pub reference: Option<TargetReference>,
}

#[derive(Clone, Debug, PartialEq, Serialize, JsonSchema)]
pub struct LinkData {
    pub line: u32,
    pub kind: LinkKind,
    pub text: String,
    pub destination: Option<String>,
    pub title: Option<String>,
    #[serde(rename = "ref", skip_serializing_if = "Option::is_none")]
    pub reference: Option<TargetReference>,
}

#[derive(Clone, Debug, PartialEq, Serialize, JsonSchema)]
pub struct OutlineData {
    pub line: u32,
    pub level: u8,
    pub heading: String,
    #[serde(rename = "ref", skip_serializing_if = "Option::is_none")]
    pub reference: Option<TargetReference>,
}

#[derive(Clone, Debug, PartialEq, Serialize, JsonSchema)]
pub struct TableData {
    pub line: u32,
    pub headers: Vec<String>,
    pub alignments: Vec<ColumnAlignment>,
    pub rows: Vec<Vec<String>>,
    #[serde(rename = "ref", skip_serializing_if = "Option::is_none")]
    pub reference: Option<TargetReference>,
}

#[derive(Clone, Debug, PartialEq, Serialize, JsonSchema)]
pub struct FrontmatterData {
    pub present: bool,
    pub format: Option<FrontmatterFormat>,
    pub value: serde_json::Value,
    #[serde(rename = "ref", skip_serializing_if = "Option::is_none")]
    pub reference: Option<TargetReference>,
}

type ObservedTarget = (Option<TargetReference>, TargetSnapshot);

fn targets(document: &Document, references: bool) -> Result<Vec<ObservedTarget>, CoreError> {
    if references {
        Ok(document
            .map_with_references()?
            .into_iter()
            .map(|(reference, snapshot)| (Some(reference), snapshot))
            .collect())
    } else {
        Ok(document
            .map()?
            .into_iter()
            .map(|snapshot| (None, snapshot))
            .collect())
    }
}

fn section_span(
    targets: &[ObservedTarget],
    section: Option<&str>,
) -> Result<Option<SourceSpan>, CoreError> {
    let Some(text) = section else { return Ok(None) };
    let query = TargetQuery::Section {
        text: text.into(),
        match_mode: HeadingMatchMode::Exact,
    };
    let selected: Vec<_> = targets
        .iter()
        .filter(|(_, snapshot)| query_matches(&query, snapshot))
        .collect();
    match selected.as_slice() {
        [] => Err(CoreError::TargetNotFound {
            target: format!("section {text:?}"),
        }),
        [(_, snapshot)] => Ok(Some(required_span(snapshot)?)),
        _ => Err(CoreError::AmbiguousTargetQuery {
            count: selected.len(),
        }),
    }
}

fn required_span(snapshot: &TargetSnapshot) -> Result<SourceSpan, CoreError> {
    snapshot.selection_span.ok_or_else(|| {
        CoreError::PatchInvariant("indexed content target has no source span".into())
    })
}

fn in_section(snapshot: &TargetSnapshot, section: Option<SourceSpan>) -> bool {
    section.is_none_or(|section| {
        snapshot.selection_span.is_some_and(|span| {
            section.byte_start <= span.byte_start && span.byte_end <= section.byte_end
        })
    })
}

/// Read real GFM tasks, optionally filtered by status, text and an exact section.
pub fn tasks(
    document: &Document,
    status: Option<TaskStatus>,
    contains: Option<&str>,
    section: Option<&str>,
    references: bool,
) -> Result<Vec<TaskData>, CoreError> {
    let targets = targets(document, references)?;
    let section = section_span(&targets, section)?;
    let query = TargetQuery::Task {
        status,
        contains: contains.map(str::to_owned),
    };
    targets
        .into_iter()
        .filter(|(_, snapshot)| query_matches(&query, snapshot) && in_section(snapshot, section))
        .map(|(reference, snapshot)| {
            let read = document.resolve(&snapshot.address)?.read_task(document)?;
            let nearest_heading = match &snapshot.address {
                TargetAddress::Task { block, .. } => match &block.section {
                    SectionAddress::Heading { path } => {
                        path.last().map(|heading| heading.text.clone())
                    }
                    SectionAddress::Preamble => None,
                },
                _ => {
                    return Err(CoreError::PatchInvariant(
                        "task query returned a non-task address".into(),
                    ))
                }
            };
            Ok(TaskData {
                line: required_span(&snapshot)?.line_start,
                nearest_heading,
                text: read.summary,
                status: read.status,
                depth: read.depth,
                reference,
            })
        })
        .collect()
}

/// Read indexed links in source order; images and code lookalikes are not links.
pub fn links(document: &Document, references: bool) -> Result<Vec<LinkData>, CoreError> {
    targets(document, references)?
        .into_iter()
        .filter(|(_, snapshot)| snapshot.kind == TargetKind::Link)
        .map(|(reference, snapshot)| {
            let read = document.resolve(&snapshot.address)?.read_link(document)?;
            Ok(LinkData {
                line: required_span(&snapshot)?.line_start,
                kind: read.kind,
                text: read.text,
                destination: read.destination,
                title: read.title,
                reference,
            })
        })
        .collect()
}

/// Read the source-ordered heading outline without rendering section bodies.
pub fn outline(document: &Document, references: bool) -> Result<Vec<OutlineData>, CoreError> {
    targets(document, references)?
        .into_iter()
        .filter(|(_, snapshot)| snapshot.kind == TargetKind::Section)
        .map(|(reference, snapshot)| {
            let line = required_span(&snapshot)?.line_start;
            let TargetSummary::Section { level, heading } = snapshot.summary else {
                return Err(CoreError::PatchInvariant(
                    "section target has no heading facts".into(),
                ));
            };
            Ok(OutlineData {
                line,
                level,
                heading,
                reference,
            })
        })
        .collect()
}

/// Read table facts, optionally restricted to one exact section and its descendants.
pub fn tables(
    document: &Document,
    section: Option<&str>,
    references: bool,
) -> Result<Vec<TableData>, CoreError> {
    let targets = targets(document, references)?;
    let section = section_span(&targets, section)?;
    targets
        .into_iter()
        .filter(|(_, snapshot)| {
            matches!(
                snapshot.summary,
                TargetSummary::Block {
                    kind: BlockKind::Table,
                    ..
                }
            ) && in_section(snapshot, section)
        })
        .map(|(reference, snapshot)| {
            let read = document.resolve(&snapshot.address)?.read_table(document)?;
            Ok(TableData {
                line: required_span(&snapshot)?.line_start,
                headers: read.headers,
                alignments: read.alignments,
                rows: read.rows,
                reference,
            })
        })
        .collect()
}

/// Read parsed frontmatter with explicit presence; invalid payloads remain errors.
pub fn frontmatter(document: &Document, references: bool) -> Result<FrontmatterData, CoreError> {
    let read = document
        .resolve(&TargetAddress::Frontmatter)?
        .read_frontmatter(document)?;
    let reference = references
        .then(|| document.reference(&TargetAddress::Frontmatter))
        .transpose()?;
    Ok(FrontmatterData {
        present: read.present,
        format: read.format,
        value: if read.present {
            read.data
        } else {
            serde_json::Value::Null
        },
        reference,
    })
}
