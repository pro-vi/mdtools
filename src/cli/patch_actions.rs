use std::path::{Path, PathBuf};

use clap::{ArgGroup, Subcommand};
use mdtools::fragment::SectionFragment;
use mdtools::patch::{
    HeadingPatchTarget, Patch, PatchOp, RelativePosition, SectionInsertionTarget, TaskPatchTarget,
};
use mdtools::target::TargetSnapshot;
use mdtools::TaskStatus;

use crate::errors::{CommandError, DiagnosticCode};
use crate::output::{self, Output};

#[derive(Subcommand)]
pub enum PatchAction {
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
