mod cli;
mod errors;
mod output;
mod usage;

use clap::FromArgMatches;
use std::process::ExitCode;

use cli::{Cli, Command};
use errors::CommandError;

fn main() -> ExitCode {
    // Failed argument parsing has no authoritative input-file set to protect
    // from a colliding log sink. Syntax/control exits occur without measurement.
    let matches = match cli::keywords::parse(std::env::args_os()) {
        Ok(cli::keywords::Parsed::Invocation(matches)) => matches,
        Ok(cli::keywords::Parsed::Display(text)) => {
            use std::io::Write;
            return if std::io::stdout().write_all(text.as_bytes()).is_ok() {
                ExitCode::SUCCESS
            } else {
                ExitCode::from(5)
            };
        }
        Err(message) => {
            eprint!("{message}");
            return ExitCode::from(2);
        }
    };
    let cli = Cli::from_arg_matches(&matches).unwrap_or_else(|error| error.exit());
    let usage = usage::Usage::from_env();
    let command = matches.subcommand_name().expect("clap requires a command");
    let mut output = output::Output::new(usage);
    let (exit, diagnostic) = match run(&cli, &mut output) {
        Ok(()) => (errors::MdExitCode::Success, None),
        Err(mut e) => {
            if e.hint.is_none() {
                if let Some(action) = matches
                    .subcommand_matches("patch")
                    .and_then(|m| m.subcommand_name())
                {
                    e.hint = Some(if matches!(e.code, errors::DiagnosticCode::Conflict) {
                        "repeat the original read with refs and inspect the current content before using its new reference; snapshot-file callers can repeat snapshot with a new path".into()
                    } else {
                        format!("md help patch {}", cli::keywords::action_words(action))
                    });
                }
            }
            output.format(if cli.json { "error_json" } else { "error_text" });
            if cli.json {
                if let Some(envelope) = errors::error_envelope_json(&e, None) {
                    let _ = output.json(&envelope);
                }
            }
            let _ = output.stderr(&format!("{e}\n"));
            (e.exit_code, Some(e.code))
        }
    };
    output.finish(command, exit as u8, diagnostic);
    exit.into()
}

fn run(cli: &Cli, output: &mut output::Output) -> Result<(), CommandError> {
    match &cli.command {
        Command::Tasks(args) => cli::data::run_tasks(args, output),
        Command::Links(args) => cli::data::run_links(args, output),
        Command::Frontmatter(args) => cli::data::run_frontmatter(args, output),
        Command::Outline(args) => cli::data::run_outline(args, output),
        Command::Tables(args) => cli::data::run_tables(args, output),
        Command::Map(args) => cli::structural::run_map(args, cli.json, output),
        Command::Read(args) => cli::structural::run_read(args, cli.json, output),
        Command::Query(args) => cli::structural::run_query(args, cli.json, output),
        Command::Patch(args) => cli::structural::run_patch(args, cli.json, output),
        Command::Schema => {
            output.format("schema_json");
            output.json(&cli::keywords::schema())
        }
    }
}
