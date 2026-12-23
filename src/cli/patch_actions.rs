use std::path::{Path, PathBuf};

use clap::{ArgGroup, Args, Subcommand};
use mdtools::document::Document;
use mdtools::fragment::SectionFragment;
use mdtools::patch::{BlockInsertionTarget, DocumentEdge, SectionMovePosition};
use mdtools::patch::{
    FrontmatterPatchTarget, HeadingPatchTarget, Patch, PatchOp, PreamblePatchTarget,
    RelativePosition, ReplaceBlockTarget, SectionInsertionTarget, SectionPatchTarget,
    TablePatchTarget, TableRowPatchTarget, TaskPatchTarget,
};
use mdtools::target::{GuardAuthority, TargetAddress, TargetKind, TargetSnapshot};
use mdtools::TaskStatus;

use crate::errors::{CommandError, DiagnosticCode};
use crate::output::{self, Output};

#[derive(Subcommand)]
pub enum PatchAction {
    /// Move an observed block before or after another block.
    #[command(
        after_help = "Example:\n  md patch doc.md move-block --source block.json --after destination.json -i"
    )]
    MoveBlock {
        #[arg(short = 'u', long, value_name = "REF|SNAPSHOT")]
        source: PathBuf,
        #[command(flatten)]
        placement: BlockPlacementArgs,
    },
    /// Move an observed section beside or inside another section.
    #[command(group = ArgGroup::new("placement").required(true).args(["before", "after", "into"]))]
    #[command(
        after_help = "Example:\n  md patch doc.md move-section --source section.json --after destination.json -i\nHeadings rebase at the destination unless --keep-level is set."
    )]
    MoveSection {
        #[arg(short = 'u', long, value_name = "REF|SNAPSHOT")]
        source: PathBuf,
        #[arg(short = 'b', long, value_name = "REF|SNAPSHOT")]
        before: Option<PathBuf>,
        #[arg(short = 'a', long, value_name = "REF|SNAPSHOT")]
        after: Option<PathBuf>,
        #[arg(short = 'I', long, value_name = "REF|SNAPSHOT")]
        into: Option<PathBuf>,
        #[arg(short = 'L', long)]
        keep_level: bool,
    },
    /// Insert a block beside an observed block or at an observed document edge.
    #[command(group = ArgGroup::new("placement").required(true).args(["before", "after", "target"]))]
    #[command(group = ArgGroup::new("edge").args(["at_start", "at_end"]))]
    #[command(
        after_help = "Example:\n  md patch doc.md insert-block --after block.json --from new.md -i\nFor document edges: --target document.json --at-start or --at-end. Save document.json with a whole-document read."
    )]
    InsertBlock {
        #[arg(short = 'b', long, value_name = "REF|SNAPSHOT")]
        before: Option<PathBuf>,
        #[arg(short = 'a', long, value_name = "REF|SNAPSHOT")]
        after: Option<PathBuf>,
        #[arg(short = 't', long, value_name = "REF|SNAPSHOT", requires = "edge")]
        target: Option<PathBuf>,
        #[arg(short = 'B', long, requires = "target")]
        at_start: bool,
        #[arg(short = 'E', long, requires = "target")]
        at_end: bool,
        /// Block Markdown, or '-' for stdin.
        #[arg(short = 'f', long, value_name = "PATH")]
        from: PathBuf,
    },
    /// Replace one observed block with Markdown.
    #[command(
        after_help = "Example:\n  md patch doc.md replace-block --target block.json --from replacement.md -i"
    )]
    ReplaceBlock(TargetPayloadArgs),
    /// Delete one observed block.
    #[command(after_help = "Example:\n  md patch doc.md delete-block --target block.json -i")]
    DeleteBlock(TargetArgs),
    /// Replace a headed section, rebasing headings unless --literal is set.
    #[command(
        after_help = "Example:\n  md read doc.md --section Config --refs\n  md patch doc.md replace-section --target REF --from replacement.md --literal -i\nCopy REF from the read. --literal preserves exact payload bytes; omit it for heading rebasing and boundary normalization. Saved snapshot paths also work."
    )]
    ReplaceSection {
        #[command(flatten)]
        input: TargetPayloadArgs,
        #[arg(short = 'l', long)]
        literal: bool,
    },
    /// Delete an observed headed section or preamble.
    #[command(after_help = "Example:\n  md patch doc.md delete-section --target section.json -i")]
    DeleteSection(TargetArgs),
    /// Replace an observed preamble with literal Markdown.
    #[command(
        after_help = "Example:\n  md patch doc.md replace-preamble --target preamble.json --from replacement.md -i"
    )]
    ReplacePreamble(TargetPayloadArgs),
    /// Set an observed frontmatter field from a JSON value.
    #[command(
        after_help = "Examples:\n  md frontmatter doc.md --refs\n  md patch doc.md set-frontmatter --target REF --key release.channel --value '\"stable\"' -i\n  md patch doc.md set-frontmatter --target field.json --from value.json -i\nCopy REF from the frontmatter read. Values are JSON, not YAML. --key-path '[\"literal.key\"]' selects a literal key. Use a container observation when adding a missing field."
    )]
    SetFrontmatter(FrontmatterValueArgs),
    /// Delete an observed frontmatter field.
    #[command(
        after_help = "Examples:\n  md patch doc.md delete-frontmatter --target REF --key release.channel -i\n  md patch doc.md delete-frontmatter --target field.json -i\nUse a frontmatter container ref with --key, or an existing field snapshot without --key."
    )]
    DeleteFrontmatter(FrontmatterTargetArgs),
    /// Replace one table body row using its observed container guard.
    #[command(
        after_help = "Example:\n  md patch doc.md replace-table-row --target row.json --from row.md -i"
    )]
    ReplaceTableRow(TargetPayloadArgs),
    /// Delete one observed table body row.
    #[command(after_help = "Example:\n  md patch doc.md delete-table-row --target row.json -i")]
    DeleteTableRow(TargetArgs),
    /// Insert a table body row at a zero-based index; row count appends.
    #[command(
        after_help = "Example:\n  md patch doc.md insert-table-row --target table.json --row 0 --from row.md -i"
    )]
    InsertTableRow {
        #[command(flatten)]
        input: TargetPayloadArgs,
        #[arg(short = 'w', long)]
        row: u32,
    },
    /// Set one or more observed checkboxes to a specific status in one edit.
    #[command(
        after_help = "Example:\n  md tasks tasks.md --contains Ship --refs\n  md patch tasks.md set-task-status --target REF --status done -i\n  md patch tasks.md set-task-status --target REF1 REF2 --status done -i\nCopy the chosen tasks' refs from one read. All targets change together, or none do. Saved snapshot files and '-' for snapshot stdin also work."
    )]
    SetTaskStatus {
        /// Observed refs or saved TargetSnapshot paths; '-' reads snapshot JSON from stdin.
        #[arg(short = 't', long = "target", value_name = "REF|SNAPSHOT", required = true, num_args = 1..)]
        targets: Vec<PathBuf>,
        #[arg(short = 's', long, value_parser = parse_status)]
        status: TaskStatus,
    },
    /// Insert a section before/after a sibling, or append it inside a parent.
    #[command(group = ArgGroup::new("placement").required(true).args(["before", "after", "into"]))]
    #[command(
        after_help = "Example:\n  md patch changelog.md insert-section --before anchor.json --from section.md -i\nSave anchor.json first with md read changelog.md --section 'v1.0' --save-snapshot anchor.json\n--before/--after create a sibling; --into appends a child. Headings rebase unless --literal is set."
    )]
    InsertSection {
        #[arg(short = 'b', long, value_name = "REF|SNAPSHOT")]
        before: Option<PathBuf>,
        #[arg(short = 'a', long, value_name = "REF|SNAPSHOT")]
        after: Option<PathBuf>,
        #[arg(short = 'I', long, value_name = "REF|SNAPSHOT")]
        into: Option<PathBuf>,
        /// Section Markdown, or '-' for stdin.
        #[arg(short = 'f', long, value_name = "PATH")]
        from: PathBuf,
        /// Preserve payload bytes instead of rebasing headings.
        #[arg(short = 'l', long)]
        literal: bool,
    },
}

#[derive(Args)]
#[group(required = true, multiple = false)]
pub struct BlockPlacementArgs {
    #[arg(short = 'b', long, value_name = "REF|SNAPSHOT")]
    before: Option<PathBuf>,
    #[arg(short = 'a', long, value_name = "REF|SNAPSHOT")]
    after: Option<PathBuf>,
}

fn require_same_revision(
    source: &TargetSnapshot,
    destination: &TargetSnapshot,
) -> Result<(), CommandError> {
    if source.revision != destination.revision {
        Err(CommandError::new(
            DiagnosticCode::InvalidInput,
            "all snapshots must have the same revision; read both again",
        ))
    } else {
        Ok(())
    }
}

#[derive(Args)]
pub struct TargetArgs {
    /// Observed ref or saved TargetSnapshot path; '-' reads snapshot JSON from stdin.
    #[arg(short = 't', long, value_name = "REF|SNAPSHOT")]
    target: PathBuf,
}

#[derive(Args)]
pub struct TargetPayloadArgs {
    #[command(flatten)]
    target: TargetArgs,
    /// Payload file, or '-' for stdin; see the action's required format.
    #[arg(short = 'f', long, value_name = "PATH")]
    from: PathBuf,
}

#[derive(Args)]
#[command(group = ArgGroup::new("field_path").args(["key", "key_path"]))]
pub struct FrontmatterTargetArgs {
    #[command(flatten)]
    target: TargetArgs,
    /// Dotted key path selected within an observed frontmatter container.
    #[arg(short = 'K', long, value_parser = dotted_key)]
    key: Option<String>,
    /// JSON array of literal key segments; preserves dots, slashes and empty keys.
    #[arg(short = 'P', long, value_name = "JSON")]
    key_path: Option<String>,
}

#[derive(Args)]
#[command(group = ArgGroup::new("field_value").required(true).args(["value", "from"]))]
pub struct FrontmatterValueArgs {
    #[command(flatten)]
    field: FrontmatterTargetArgs,
    /// Inline JSON value; quote string values as JSON strings.
    #[arg(short = 'v', long, value_name = "JSON", allow_hyphen_values = true, value_parser = parse_json_value)]
    value: Option<serde_json::Value>,
    /// Read a JSON value from a file, or '-' for stdin.
    #[arg(short = 'f', long, value_name = "PATH")]
    from: Option<PathBuf>,
}

fn dotted_key(value: &str) -> Result<String, String> {
    if value.split('.').any(str::is_empty) {
        Err("key segments must not be empty; use --key-path JSON for literal keys".into())
    } else {
        Ok(value.into())
    }
}

fn parse_json_value(value: &str) -> Result<serde_json::Value, String> {
    serde_json::from_str(value).map_err(|error| format!("expected a JSON value: {error}"))
}

impl FrontmatterTargetArgs {
    fn path(&self) -> Result<Option<Vec<String>>, CommandError> {
        if let Some(path) = &self.key {
            Ok(Some(path.split('.').map(str::to_owned).collect()))
        } else if let Some(path) = &self.key_path {
            let path: Vec<String> = serde_json::from_str(path).map_err(|_| {
                CommandError::new(
                    DiagnosticCode::InvalidInput,
                    "--key-path requires a nonempty JSON array of string key segments",
                )
            })?;
            if path.is_empty() {
                return Err(CommandError::new(
                    DiagnosticCode::InvalidInput,
                    "--key-path requires at least one key segment",
                ));
            }
            Ok(Some(path))
        } else {
            Ok(None)
        }
    }

    fn refine(&self, observed: &TargetSnapshot) -> Result<FrontmatterPatchTarget, CommandError> {
        Ok(match self.path()? {
            Some(path) => FrontmatterPatchTarget::from_container(observed, path)?,
            None => FrontmatterPatchTarget::try_from(observed)?,
        })
    }
}

enum ActionInput<'a> {
    Observation(&'a Path),
    Payload(&'a Path),
}

impl<'a> ActionInput<'a> {
    fn file_path(&self) -> Option<&'a Path> {
        match self {
            Self::Observation(path) if reference_text(path).is_some() => None,
            Self::Observation(path) | Self::Payload(path) => Some(path),
        }
    }
}

fn reference_text(path: &Path) -> Option<&str> {
    path.to_str().filter(|value| value.starts_with('@'))
}

fn target_patch(
    path: &Path,
    document: &Document,
    operation: impl FnOnce(&TargetSnapshot) -> Result<PatchOp, CommandError>,
) -> Result<Patch, CommandError> {
    let observed = snapshot(path, document)?;
    let operation = operation(&observed)?;
    Ok(Patch {
        base_revision: observed.revision,
        operations: vec![operation],
    })
}

/// Say which of several targets an error is about, and that stale ones can be retried together.
fn task_target_error(mut error: CommandError, target: &Path, targets: &[PathBuf]) -> CommandError {
    if targets.len() > 1 {
        error.message = format!("{}: {}", target.display(), error.message);
    }
    if matches!(error.code, DiagnosticCode::Conflict) {
        return error.with_hint("repeat the original read with --refs and inspect the current content before using its new reference; if several tasks need the same status, pass their new refs together after one --target; snapshot-file callers can repeat --save-snapshot with a new path");
    }
    error
}

/// Build one patch from every target, so that a refused target leaves the file unchanged.
fn task_status_patch(
    targets: &[PathBuf],
    status: TaskStatus,
    document: &Document,
) -> Result<Patch, CommandError> {
    let mut observations: Vec<TargetSnapshot> = Vec::with_capacity(targets.len());
    let mut operations = Vec::with_capacity(targets.len());
    for path in targets {
        let named = |error| task_target_error(error, path, targets);
        let observed = snapshot(path, document).map_err(named)?;
        if observed.revision != *document.revision() {
            let stale = mdtools::core_error::CoreError::DocumentRevisionMismatch {
                expected: observed.revision.to_string(),
                actual: document.revision().to_string(),
            };
            return Err(named(stale.into()));
        }
        let target = TaskPatchTarget::try_from(&observed).map_err(|error| named(error.into()))?;
        if observations
            .iter()
            .any(|earlier| earlier.address == observed.address)
        {
            return Err(named(CommandError::new(
                DiagnosticCode::InvalidInput,
                "this task is already a target; pass each task once",
            )));
        }
        operations.push(PatchOp::SetTaskStatus { target, status });
        observations.push(observed);
    }
    Ok(Patch {
        base_revision: document.revision().clone(),
        operations,
    })
}

fn section_fragment(from: &Path, literal: bool) -> Result<SectionFragment, CommandError> {
    let markdown = output::read_content(Some(from))?;
    Ok(if literal {
        SectionFragment::Literal { markdown }
    } else {
        SectionFragment::Semantic { markdown }
    })
}

fn parse_status(value: &str) -> Result<TaskStatus, serde::de::value::Error> {
    serde::Deserialize::deserialize(serde::de::value::StrDeserializer::new(value))
}

fn snapshot(path: &Path, document: &Document) -> Result<TargetSnapshot, CommandError> {
    if let Some(value) = reference_text(path) {
        let reference = value.parse::<mdtools::target_reference::TargetReference>()?;
        return Ok(document.resolve_reference(&reference)?.snapshot().clone());
    }
    let input = output::read_content(Some(path))?;
    serde_json::from_str(&input).map_err(|_| {
        CommandError::new(
            DiagnosticCode::InvalidInput,
            "expected saved TargetSnapshot JSON",
        )
        .with_hint("copy a ref from md read FILE --refs, or save a fresh observation with md read FILE --save-snapshot PATH")
    })
}

impl PatchAction {
    fn inputs(&self) -> Vec<ActionInput<'_>> {
        match self {
            Self::MoveBlock { source, placement } => std::iter::once(source.as_path())
                .chain(
                    placement
                        .before
                        .iter()
                        .chain(&placement.after)
                        .map(PathBuf::as_path),
                )
                .map(ActionInput::Observation)
                .collect(),
            Self::MoveSection {
                source,
                before,
                after,
                into,
                ..
            } => std::iter::once(source.as_path())
                .chain(before.iter().chain(after).chain(into).map(PathBuf::as_path))
                .map(ActionInput::Observation)
                .collect(),
            Self::InsertBlock {
                before,
                after,
                target,
                from,
                ..
            } => before
                .iter()
                .chain(after)
                .chain(target)
                .map(PathBuf::as_path)
                .map(ActionInput::Observation)
                .chain(std::iter::once(ActionInput::Payload(from.as_path())))
                .collect(),
            Self::ReplaceBlock(input)
            | Self::ReplacePreamble(input)
            | Self::ReplaceTableRow(input)
            | Self::ReplaceSection { input, .. }
            | Self::InsertTableRow { input, .. } => {
                vec![
                    ActionInput::Observation(input.target.target.as_path()),
                    ActionInput::Payload(input.from.as_path()),
                ]
            }
            Self::DeleteBlock(input) | Self::DeleteSection(input) | Self::DeleteTableRow(input) => {
                vec![ActionInput::Observation(input.target.as_path())]
            }
            Self::SetTaskStatus { targets, .. } => targets
                .iter()
                .map(|target| ActionInput::Observation(target.as_path()))
                .collect(),
            Self::DeleteFrontmatter(input) => {
                vec![ActionInput::Observation(input.target.target.as_path())]
            }
            Self::SetFrontmatter(input) => std::iter::once(ActionInput::Observation(
                input.field.target.target.as_path(),
            ))
            .chain(
                input
                    .from
                    .iter()
                    .map(|path| ActionInput::Payload(path.as_path())),
            )
            .collect(),
            Self::InsertSection {
                before,
                after,
                into,
                from,
                ..
            } => before
                .iter()
                .chain(after)
                .chain(into)
                .map(PathBuf::as_path)
                .map(ActionInput::Observation)
                .chain(std::iter::once(ActionInput::Payload(from.as_path())))
                .collect(),
        }
    }

    pub fn protect_inputs(&self, output: &mut Output) {
        for path in self.inputs().iter().filter_map(ActionInput::file_path) {
            output.protect_input(path);
        }
    }

    pub fn validate_inputs(&self) -> Result<(), CommandError> {
        if self
            .inputs()
            .iter()
            .filter_map(ActionInput::file_path)
            .filter(|path| *path == Path::new("-"))
            .count()
            > 1
        {
            return Err(CommandError::new(
                DiagnosticCode::InvalidInput,
                "only one snapshot or payload may read stdin",
            ));
        }
        for input in self.inputs() {
            if let ActionInput::Observation(path) = input {
                if let Some(value) = reference_text(path) {
                    value
                        .parse::<mdtools::target_reference::TargetReference>()
                        .map_err(|error| match self {
                            Self::SetTaskStatus { targets, .. } => {
                                task_target_error(error.into(), path, targets)
                            }
                            _ => error.into(),
                        })?;
                }
            }
        }
        match self {
            Self::SetFrontmatter(input) => {
                input.field.path()?;
            }
            Self::DeleteFrontmatter(input) => {
                input.path()?;
            }
            _ => {}
        }
        Ok(())
    }

    pub fn patch(&self, document: &Document) -> Result<Patch, CommandError> {
        match self {
            Self::MoveBlock { source, placement } => target_patch(source, document, |observed| {
                let destination = snapshot(
                    placement
                        .before
                        .as_ref()
                        .or(placement.after.as_ref())
                        .expect("clap requires one block destination"),
                    document,
                )?;
                require_same_revision(observed, &destination)?;
                Ok(PatchOp::MoveBlock {
                    source: ReplaceBlockTarget::try_from(observed)?,
                    destination: ReplaceBlockTarget::try_from(&destination)?,
                    position: if placement.before.is_some() {
                        RelativePosition::Before
                    } else {
                        RelativePosition::After
                    },
                })
            }),
            Self::MoveSection {
                source,
                before,
                after,
                into,
                keep_level,
            } => target_patch(source, document, |observed| {
                let destination = snapshot(
                    before
                        .as_ref()
                        .or(after.as_ref())
                        .or(into.as_ref())
                        .expect("clap requires one section destination"),
                    document,
                )?;
                require_same_revision(observed, &destination)?;
                Ok(PatchOp::MoveSection {
                    source: HeadingPatchTarget::try_from(observed)?,
                    destination: HeadingPatchTarget::try_from(&destination)?,
                    position: if before.is_some() {
                        SectionMovePosition::BeforeSibling
                    } else if after.is_some() {
                        SectionMovePosition::AfterSibling
                    } else {
                        SectionMovePosition::IntoAsChild
                    },
                    keep_level: *keep_level,
                })
            }),
            Self::InsertBlock {
                before,
                after,
                target,
                at_start,
                from,
                ..
            } => {
                let path = before
                    .as_ref()
                    .or(after.as_ref())
                    .or(target.as_ref())
                    .expect("clap requires one block insertion target");
                target_patch(path, document, |observed| {
                    let target = if target.is_some() {
                        if observed.kind != TargetKind::Document
                            || observed.address != TargetAddress::Document
                            || !matches!(&observed.guard, GuardAuthority::Document { revision } if revision == &observed.revision)
                        {
                            return Err(CommandError::new(
                                DiagnosticCode::InvalidInput,
                                "document-edge insertion requires a whole-document snapshot",
                            ));
                        }
                        BlockInsertionTarget::DocumentEdge {
                            edge: if *at_start {
                                DocumentEdge::Start
                            } else {
                                DocumentEdge::End
                            },
                            revision: observed.revision.clone(),
                        }
                    } else if before.is_some() {
                        BlockInsertionTarget::Before {
                            anchor: ReplaceBlockTarget::try_from(observed)?,
                        }
                    } else {
                        BlockInsertionTarget::After {
                            anchor: ReplaceBlockTarget::try_from(observed)?,
                        }
                    };
                    Ok(PatchOp::InsertBlock {
                        target,
                        markdown: output::read_content(Some(from))?,
                    })
                })
            }
            Self::ReplaceBlock(input) => target_patch(&input.target.target, document, |s| {
                Ok(PatchOp::ReplaceBlock {
                    target: ReplaceBlockTarget::try_from(s)?,
                    markdown: output::read_content(Some(&input.from))?,
                })
            }),
            Self::DeleteBlock(input) => target_patch(&input.target, document, |s| {
                Ok(PatchOp::DeleteBlock {
                    target: ReplaceBlockTarget::try_from(s)?,
                })
            }),
            Self::ReplaceSection { input, literal } => {
                target_patch(&input.target.target, document, |s| {
                    Ok(PatchOp::ReplaceSection {
                        target: HeadingPatchTarget::try_from(s)?,
                        fragment: section_fragment(&input.from, *literal)?,
                    })
                })
            }
            Self::DeleteSection(input) => target_patch(&input.target, document, |s| {
                Ok(PatchOp::DeleteSection {
                    target: SectionPatchTarget::try_from(s)?,
                })
            }),
            Self::ReplacePreamble(input) => target_patch(&input.target.target, document, |s| {
                Ok(PatchOp::ReplacePreamble {
                    target: PreamblePatchTarget::try_from(s)?,
                    markdown: output::read_content(Some(&input.from))?,
                })
            }),
            Self::SetFrontmatter(input) => {
                target_patch(&input.field.target.target, document, |s| {
                    Ok(PatchOp::SetFrontmatter {
                        target: input.field.refine(s)?,
                        value: if let Some(value) = &input.value {
                            value.clone()
                        } else {
                            serde_json::from_str(&output::read_content(input.from.as_deref())?)
                                .map_err(|_| {
                                    CommandError::new(
                                        DiagnosticCode::InvalidInput,
                                        "set-frontmatter requires a JSON value payload",
                                    )
                                })?
                        },
                    })
                })
            }
            Self::DeleteFrontmatter(input) => target_patch(&input.target.target, document, |s| {
                Ok(PatchOp::DeleteFrontmatter {
                    target: input.refine(s)?,
                })
            }),
            Self::ReplaceTableRow(input) => target_patch(&input.target.target, document, |s| {
                Ok(PatchOp::ReplaceTableRow {
                    target: TableRowPatchTarget::try_from(s)?,
                    markdown: output::read_content(Some(&input.from))?,
                })
            }),
            Self::DeleteTableRow(input) => target_patch(&input.target, document, |s| {
                Ok(PatchOp::DeleteTableRow {
                    target: TableRowPatchTarget::try_from(s)?,
                })
            }),
            Self::InsertTableRow { input, row } => {
                target_patch(&input.target.target, document, |s| {
                    Ok(PatchOp::InsertTableRow {
                        target: TablePatchTarget::try_from(s)?,
                        row: *row,
                        markdown: output::read_content(Some(&input.from))?,
                    })
                })
            }
            Self::SetTaskStatus { targets, status } => {
                task_status_patch(targets, *status, document)
            }
            Self::InsertSection {
                before,
                after,
                into,
                from,
                literal,
            } => {
                let anchor = before
                    .as_ref()
                    .or(after.as_ref())
                    .or(into.as_ref())
                    .expect("clap requires one insertion placement");
                let observed = snapshot(anchor, document)?;
                let markdown = output::read_content(Some(from))?;
                let fragment = if *literal {
                    SectionFragment::Literal { markdown }
                } else {
                    SectionFragment::Semantic { markdown }
                };
                let operation = if into.is_some() {
                    PatchOp::InsertSection {
                        target: SectionInsertionTarget::try_from(&observed)?,
                        fragment,
                    }
                } else {
                    PatchOp::InsertSectionSibling {
                        anchor: HeadingPatchTarget::try_from(&observed)?,
                        position: if before.is_some() {
                            RelativePosition::Before
                        } else {
                            RelativePosition::After
                        },
                        fragment,
                    }
                };
                Ok(Patch {
                    base_revision: observed.revision.clone(),
                    operations: vec![operation],
                })
            }
        }
    }
}
