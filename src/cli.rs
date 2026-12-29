use clap::{CommandFactory, Parser, Subcommand};
use std::collections::BTreeMap;

pub(crate) mod data;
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
    #[arg(short = 'j', long, global = true)]
    pub json: bool,

    #[command(subcommand)]
    pub command: Command,
}

pub fn option_aliases() -> BTreeMap<String, String> {
    fn collect(command: &clap::Command, aliases: &mut BTreeMap<String, String>) {
        for argument in command.get_arguments() {
            if let (Some(long), Some(short)) = (argument.get_long(), argument.get_short()) {
                let value = format!("-{short}");
                if let Some(previous) = aliases.insert(format!("--{long}"), value.clone()) {
                    assert_eq!(previous, value, "an option must have one short spelling");
                }
            }
        }
        for child in command.get_subcommands() {
            collect(child, aliases);
        }
    }
    let mut command = Cli::command();
    command.build();
    let mut aliases = BTreeMap::new();
    collect(&command, &mut aliases);
    aliases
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reflected_short_options_are_complete_and_unambiguous() {
        Cli::command().debug_assert();
        let aliases = option_aliases();
        assert_eq!(aliases.len(), 28);
        assert_eq!(
            aliases
                .values()
                .collect::<std::collections::BTreeSet<_>>()
                .len(),
            aliases.len()
        );
    }
}
