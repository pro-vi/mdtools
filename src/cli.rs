use clap::{Parser, Subcommand};

pub(crate) mod data;
pub(crate) mod keywords;
mod patch_actions;
pub(crate) mod structural;
pub use structural::{ApplyPatchArgs, MapArgs, QueryTargetsArgs, ReadTargetArgs};

#[derive(Parser)]
#[command(
    name = "md",
    about = "Indexed Markdown reads and guarded patch transactions",
    version,
    disable_help_subcommand = true
)]
pub struct Cli {
    /// Full protocol JSON for structural commands; data commands already return JSON.
    #[arg(long, global = true)]
    pub json: bool,

    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand)]
pub enum Command {
    #[command(about = mdtools::protocol::TASKS_SUMMARY)]
    Tasks(data::TasksArgs),
    #[command(about = mdtools::protocol::LINKS_SUMMARY, after_help = "Example:\n  md links notes.md")]
    Links(data::DataArgs),
    #[command(about = mdtools::protocol::FRONTMATTER_SUMMARY, after_help = "Examples:\n  md frontmatter notes.md\n  md frontmatter notes.md --refs")]
    Frontmatter(data::DataArgs),
    #[command(about = mdtools::protocol::OUTLINE_SUMMARY, after_help = "Example:\n  md outline notes.md")]
    Outline(data::DataArgs),
    #[command(about = mdtools::protocol::TABLES_SUMMARY)]
    Tables(data::TablesArgs),
    #[command(about = mdtools::protocol::MAP_SUMMARY)]
    Map(MapArgs),
    #[command(about = mdtools::protocol::READ_SUMMARY)]
    Read(ReadTargetArgs),
    #[command(about = mdtools::protocol::QUERY_SUMMARY)]
    Query(QueryTargetsArgs),
    #[command(about = mdtools::protocol::PATCH_SUMMARY)]
    Patch(ApplyPatchArgs),
    #[command(about = mdtools::protocol::SCHEMA_SUMMARY)]
    Schema,
}
