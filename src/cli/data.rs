use std::path::PathBuf;

use clap::Args;
use mdtools::data;
use mdtools::TaskStatus;

use crate::errors::CommandError;
use crate::output::Output;

#[derive(Args)]
pub struct DataArgs {
    pub file: PathBuf,
    /// Include observed target references for later guarded edits.
    #[arg(short = 'R', long)]
    pub refs: bool,
}

#[derive(Args)]
#[command(
    after_help = "Examples:\n  md tasks notes.md --status pending\n  md tasks notes.md --section Release --refs\nCopy a task's ref into md patch FILE set-task-status --target REF --status done -i."
)]
pub struct TasksArgs {
    #[command(flatten)]
    pub data: DataArgs,
    #[arg(short = 's', long, value_parser = parse_status)]
    pub status: Option<TaskStatus>,
    /// Case-sensitive substring of task text.
    #[arg(short = 'c', long)]
    pub contains: Option<String>,
    /// Exact visible heading, including descendant sections; duplicates reject.
    #[arg(short = 'S', long)]
    pub section: Option<String>,
}

#[derive(Args)]
#[command(
    after_help = "Examples:\n  md tables notes.md\n  md tables notes.md --section Results --refs"
)]
pub struct TablesArgs {
    #[command(flatten)]
    pub data: DataArgs,
    /// Exact visible heading, including descendant sections; duplicates reject.
    #[arg(short = 'S', long)]
    pub section: Option<String>,
}

fn parse_status(value: &str) -> Result<TaskStatus, serde::de::value::Error> {
    serde::Deserialize::deserialize(serde::de::value::StrDeserializer::new(value))
}

pub fn run_tasks(args: &TasksArgs, output: &mut Output) -> Result<(), CommandError> {
    output.protect_inputs(&args.data.file, None);
    output.format("data_json");
    let loaded = mdtools::file::load(&args.data.file)
        .map_err(|error| super::structural::document_load_error(error, &args.data.file))?;
    output.json(&data::tasks(
        loaded.document(),
        args.status,
        args.contains.as_deref(),
        args.section.as_deref(),
        args.data.refs,
    )?)
}

pub fn run_links(args: &DataArgs, output: &mut Output) -> Result<(), CommandError> {
    output.protect_inputs(&args.file, None);
    output.format("data_json");
    let loaded = mdtools::file::load(&args.file)
        .map_err(|error| super::structural::document_load_error(error, &args.file))?;
    output.json(&data::links(loaded.document(), args.refs)?)
}

pub fn run_outline(args: &DataArgs, output: &mut Output) -> Result<(), CommandError> {
    output.protect_inputs(&args.file, None);
    output.format("data_json");
    let loaded = mdtools::file::load(&args.file)
        .map_err(|error| super::structural::document_load_error(error, &args.file))?;
    output.json(&data::outline(loaded.document(), args.refs)?)
}

pub fn run_tables(args: &TablesArgs, output: &mut Output) -> Result<(), CommandError> {
    output.protect_inputs(&args.data.file, None);
    output.format("data_json");
    let loaded = mdtools::file::load(&args.data.file)
        .map_err(|error| super::structural::document_load_error(error, &args.data.file))?;
    output.json(&data::tables(
        loaded.document(),
        args.section.as_deref(),
        args.data.refs,
    )?)
}

pub fn run_frontmatter(args: &DataArgs, output: &mut Output) -> Result<(), CommandError> {
    output.protect_inputs(&args.file, None);
    output.format("data_json");
    let loaded = mdtools::file::load_for_frontmatter_read(&args.file)
        .map_err(|error| super::structural::document_load_error(error, &args.file))?;
    output.json(&data::frontmatter(loaded.document(), args.refs)?)
}
