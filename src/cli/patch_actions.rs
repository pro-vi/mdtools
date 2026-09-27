use std::path::{Path, PathBuf};

use clap::{ArgGroup, Args, Subcommand};
use mdtools::fragment::SectionFragment;
use mdtools::patch::{
    FrontmatterPatchTarget, HeadingPatchTarget, Patch, PatchOp, PreamblePatchTarget,
    RelativePosition, ReplaceBlockTarget, SectionInsertionTarget, SectionPatchTarget,
    TablePatchTarget, TableRowPatchTarget, TaskPatchTarget,
};
use mdtools::target::TargetSnapshot;
use mdtools::TaskStatus;

use crate::errors::{CommandError, DiagnosticCode};
use crate::output::{self, Output};

#[derive(Subcommand)]
pub enum PatchAction {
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
        after_help = "Example:\n  md patch doc.md replace-section --target section.json --from replacement.md -i"
    )]
    ReplaceSection {
        #[command(flatten)]
        input: TargetPayloadArgs,
        #[arg(long)]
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
        after_help = "Example:\n  md patch doc.md set-frontmatter --target field.json --from value.json -i\nThe payload is a JSON value, not YAML. An absent field can be observed with md read --address."
    )]
    SetFrontmatter(TargetPayloadArgs),
    /// Delete an observed frontmatter field.
    #[command(
        after_help = "Example:\n  md patch doc.md delete-frontmatter --target field.json -i"
    )]
    DeleteFrontmatter(TargetArgs),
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
        #[arg(long)]
        row: u32,
    },
    /// Set one observed checkbox to a specific status.
    #[command(
        after_help = "Example:\n  md patch tasks.md set-task-status --target task.json --status done -i\nSave task.json first with md read tasks.md --query '{\"type\":\"task\",\"contains\":\"Ship\"}' --save-snapshot task.json"
    )]
    SetTaskStatus {
        /// Saved TargetSnapshot JSON; '-' reads stdin.
        #[arg(long, value_name = "PATH")]
        target: PathBuf,
        #[arg(long, value_parser = parse_status)]
        status: TaskStatus,
    },
    /// Insert a section before/after a sibling, or append it inside a parent.
    #[command(group = ArgGroup::new("placement").required(true).args(["before", "after", "into"]))]
    #[command(
        after_help = "Example:\n  md patch changelog.md insert-section --before anchor.json --from section.md -i\nSave anchor.json first with md read changelog.md --section 'v1.0' --save-snapshot anchor.json\n--before/--after create a sibling; --into appends a child. Headings rebase unless --literal is set."
    )]
    InsertSection {
        #[arg(long, value_name = "SNAPSHOT")]
        before: Option<PathBuf>,
        #[arg(long, value_name = "SNAPSHOT")]
        after: Option<PathBuf>,
        #[arg(long, value_name = "SNAPSHOT")]
        into: Option<PathBuf>,
        /// Section Markdown, or '-' for stdin.
        #[arg(long, value_name = "PATH")]
        from: PathBuf,
        /// Preserve payload bytes instead of rebasing headings.
        #[arg(long)]
        literal: bool,
    },
}

#[derive(Args)]
pub struct TargetArgs {
    /// Saved TargetSnapshot JSON; '-' reads stdin.
    #[arg(long, value_name = "SNAPSHOT")]
    target: PathBuf,
}

#[derive(Args)]
pub struct TargetPayloadArgs {
    #[command(flatten)]
    target: TargetArgs,
    /// Payload file, or '-' for stdin; see the action's required format.
    #[arg(long, value_name = "PATH")]
    from: PathBuf,
}

fn target_patch(
    path: &Path,
    operation: impl FnOnce(&TargetSnapshot) -> Result<PatchOp, CommandError>,
) -> Result<Patch, CommandError> {
    let observed = snapshot(path)?;
    let operation = operation(&observed)?;
    Ok(Patch {
        base_revision: observed.revision,
        operations: vec![operation],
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

fn snapshot(path: &Path) -> Result<TargetSnapshot, CommandError> {
    let input = output::read_content(Some(path))?;
    serde_json::from_str(&input).map_err(|_| {
        CommandError::new(
            DiagnosticCode::InvalidInput,
            "expected saved TargetSnapshot JSON",
        )
        .with_hint("save a fresh observation with md read FILE --save-snapshot PATH")
    })
}

impl PatchAction {
    fn inputs(&self) -> Vec<&Path> {
        match self {
            Self::ReplaceBlock(input)
            | Self::ReplacePreamble(input)
            | Self::SetFrontmatter(input)
            | Self::ReplaceTableRow(input)
            | Self::ReplaceSection { input, .. }
            | Self::InsertTableRow { input, .. } => {
                vec![input.target.target.as_path(), input.from.as_path()]
            }
            Self::DeleteBlock(input)
            | Self::DeleteSection(input)
            | Self::DeleteFrontmatter(input)
            | Self::DeleteTableRow(input) => vec![input.target.as_path()],
            Self::SetTaskStatus { target, .. } => vec![target.as_path()],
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
                .chain(std::iter::once(from.as_path()))
                .collect(),
        }
    }

    pub fn protect_inputs(&self, output: &mut Output) {
        for path in self.inputs() {
            output.protect_input(path);
        }
    }

    pub fn patch(&self) -> Result<Patch, CommandError> {
        if self
            .inputs()
            .iter()
            .filter(|path| **path == Path::new("-"))
            .count()
            > 1
        {
            return Err(CommandError::new(
                DiagnosticCode::InvalidInput,
                "only one snapshot or payload may read stdin",
            ));
        }
        match self {
            Self::ReplaceBlock(input) => target_patch(&input.target.target, |s| {
                Ok(PatchOp::ReplaceBlock {
                    target: ReplaceBlockTarget::try_from(s)?,
                    markdown: output::read_content(Some(&input.from))?,
                })
            }),
            Self::DeleteBlock(input) => target_patch(&input.target, |s| {
                Ok(PatchOp::DeleteBlock {
                    target: ReplaceBlockTarget::try_from(s)?,
                })
            }),
            Self::ReplaceSection { input, literal } => target_patch(&input.target.target, |s| {
                Ok(PatchOp::ReplaceSection {
                    target: HeadingPatchTarget::try_from(s)?,
                    fragment: section_fragment(&input.from, *literal)?,
                })
            }),
            Self::DeleteSection(input) => target_patch(&input.target, |s| {
                Ok(PatchOp::DeleteSection {
                    target: SectionPatchTarget::try_from(s)?,
                })
            }),
            Self::ReplacePreamble(input) => target_patch(&input.target.target, |s| {
                Ok(PatchOp::ReplacePreamble {
                    target: PreamblePatchTarget::try_from(s)?,
                    markdown: output::read_content(Some(&input.from))?,
                })
            }),
            Self::SetFrontmatter(input) => target_patch(&input.target.target, |s| {
                Ok(PatchOp::SetFrontmatter {
                    target: FrontmatterPatchTarget::try_from(s)?,
                    value: serde_json::from_str(&output::read_content(Some(&input.from))?)
                        .map_err(|_| {
                            CommandError::new(
                                DiagnosticCode::InvalidInput,
                                "set-frontmatter requires a JSON value payload",
                            )
                        })?,
                })
            }),
            Self::DeleteFrontmatter(input) => target_patch(&input.target, |s| {
                Ok(PatchOp::DeleteFrontmatter {
                    target: FrontmatterPatchTarget::try_from(s)?,
                })
            }),
            Self::ReplaceTableRow(input) => target_patch(&input.target.target, |s| {
                Ok(PatchOp::ReplaceTableRow {
                    target: TableRowPatchTarget::try_from(s)?,
                    markdown: output::read_content(Some(&input.from))?,
                })
            }),
            Self::DeleteTableRow(input) => target_patch(&input.target, |s| {
                Ok(PatchOp::DeleteTableRow {
                    target: TableRowPatchTarget::try_from(s)?,
                })
            }),
            Self::InsertTableRow { input, row } => target_patch(&input.target.target, |s| {
                Ok(PatchOp::InsertTableRow {
                    target: TablePatchTarget::try_from(s)?,
                    row: *row,
                    markdown: output::read_content(Some(&input.from))?,
                })
            }),
            Self::SetTaskStatus { target, status } => {
                let observed = snapshot(target)?;
                Ok(Patch {
                    base_revision: observed.revision.clone(),
                    operations: vec![PatchOp::SetTaskStatus {
                        target: TaskPatchTarget::try_from(&observed)?,
                        status: *status,
                    }],
                })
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
                let observed = snapshot(anchor)?;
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
