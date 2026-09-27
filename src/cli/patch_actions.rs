use std::path::{Path, PathBuf};

use clap::Subcommand;
use mdtools::patch::{Patch, PatchOp, TaskPatchTarget};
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
    pub fn protect_inputs(&self, output: &mut Output) {
        match self {
            Self::SetTaskStatus { target, .. } => output.protect_input(target),
        }
    }

    pub fn patch(&self) -> Result<Patch, CommandError> {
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
        }
    }
}
