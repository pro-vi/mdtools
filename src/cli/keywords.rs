//! Public keyword syntax derived from the existing typed command declarations.

use std::collections::HashSet;
use std::ffi::OsString;

use clap::{Arg, ArgMatches, Command, CommandFactory};
use serde_json::{json, Value};

use super::Cli;

const FILE_OPTION: &str = "__file";

pub enum Parsed {
    Invocation(ArgMatches),
    Display(String),
}

fn keyword(long: &str) -> &str {
    match long {
        "contains" => "text",
        "in-place" => "write",
        "save-snapshot" => "snapshot",
        "key-path" => "keypath",
        "keep-level" => "keeplevel",
        "at-start" => "start",
        "at-end" => "end",
        other => other,
    }
}

pub fn action_words(name: &str) -> String {
    if name == "set-task-status" {
        "set task".into()
    } else {
        name.replace('-', " ")
    }
}

fn tree() -> Command {
    let mut command = Cli::command();
    command.build();
    command
}

fn options(command: &Command) -> impl Iterator<Item = &Arg> {
    command.get_arguments().filter(|arg| {
        arg.get_long()
            .is_some_and(|long| !matches!(long, "help" | "version"))
    })
}

fn help_route(path: &[String]) -> String {
    format!(
        "md help{}",
        if path.is_empty() {
            String::new()
        } else {
            format!(" {}", path.join(" "))
        }
    )
}

fn invalid(message: impl std::fmt::Display, path: &[String]) -> String {
    format!("error: {message}\nhint: {}\n", help_route(path))
}

fn child_at<'a>(command: &'a Command, arguments: &[OsString]) -> Option<(&'a Command, usize)> {
    command.get_subcommands().find_map(|child| {
        let words = action_words(child.get_name());
        let words: Vec<_> = words.split(' ').collect();
        (arguments.len() >= words.len()
            && words.iter().zip(arguments).all(|(word, arg)| arg == word))
        .then_some((child, words.len()))
    })
}

pub fn parse(arguments: impl IntoIterator<Item = OsString>) -> Result<Parsed, String> {
    let root = tree();
    let arguments: Vec<_> = arguments.into_iter().skip(1).collect();
    let mut public_path = Vec::new();
    if arguments.is_empty() || arguments[0] == "help" {
        let mut command = &root;
        let mut rest = arguments.get(1..).unwrap_or_default();
        while !rest.is_empty() {
            let (child, count) = child_at(command, rest).ok_or_else(|| {
                invalid(format!("unknown help topic {:?}", rest[0]), &public_path)
            })?;
            public_path.push(action_words(child.get_name()));
            command = child;
            rest = &rest[count..];
        }
        return Ok(Parsed::Display(help(command, &public_path)));
    }
    if arguments[0] == "version" {
        return if arguments.len() == 1 {
            Ok(Parsed::Display(format!(
                "md {}\n",
                env!("CARGO_PKG_VERSION")
            )))
        } else {
            Err(invalid("version takes no arguments", &[]))
        };
    }
    let (mut command, count) = child_at(&root, &arguments)
        .ok_or_else(|| invalid(format!("unknown command {:?}", arguments[0]), &[]))?;
    public_path.push(action_words(command.get_name()));
    let mut canonical = vec![OsString::from("md"), OsString::from(command.get_name())];
    let mut rest = &arguments[count..];
    for _ in command.get_positionals() {
        let (value, remaining) = rest.split_first().ok_or_else(|| {
            invalid(
                "a file is required immediately after the command",
                &public_path,
            )
        })?;
        let mut file = OsString::from(format!("--{FILE_OPTION}="));
        file.push(value);
        canonical.push(file);
        rest = remaining;
    }
    if let Some((child, count)) = child_at(command, rest) {
        canonical.push(child.get_name().into());
        public_path.push(action_words(child.get_name()));
        command = child;
        rest = &rest[count..];
    }
    let mut seen = HashSet::new();
    while let Some((name, remaining)) = rest.split_first() {
        let argument = options(command)
            .find(|arg| name == keyword(arg.get_long().expect("option has a long name")))
            .ok_or_else(|| invalid(format!("unknown keyword {name:?}"), &public_path))?;
        let long = argument.get_long().expect("option has a long name");
        if !seen.insert(argument.get_id().to_string()) {
            return Err(invalid(
                format!("repeated keyword {}", keyword(long)),
                &public_path,
            ));
        }
        rest = remaining;
        let mut spelling = OsString::from(format!("--{long}"));
        if argument.get_action().takes_values() {
            let (value, remaining) = rest.split_first().ok_or_else(|| {
                invalid(format!("{} requires a value", keyword(long)), &public_path)
            })?;
            // An attached option value cannot be mistaken for another flag by Clap.
            spelling.push("=");
            spelling.push(value);
            rest = remaining;
        }
        canonical.push(spelling);
    }
    // The public parser consumed FILE already. Bind it as a value so Clap
    // cannot reinterpret a filename as one of its flags or action names.
    Cli::command()
        .mut_subcommands(|child| {
            if child.get_positionals().any(|arg| arg.get_id() == "file") {
                child.mut_arg("file", |arg| arg.index(None).long(FILE_OPTION).hide(true))
            } else {
                child
            }
        })
        .try_get_matches_from(canonical)
        .map(Parsed::Invocation)
        .map_err(|error| {
            use clap::error::ContextKind;
            let mut message = error.kind().to_string();
            for kind in [
                ContextKind::InvalidArg,
                ContextKind::PriorArg,
                ContextKind::InvalidValue,
                ContextKind::ValidValue,
            ] {
                if let Some(value) = error.get(kind) {
                    let text = value.to_string();
                    // Argument labels belong to the CLI; user values are echoed unchanged.
                    let text = if matches!(kind, ContextKind::InvalidArg | ContextKind::PriorArg) {
                        wording(&text)
                    } else {
                        text
                    };
                    message.push_str(&format!("; {kind}: {text}"));
                }
            }
            if let Some(cause) = std::error::Error::source(&error) {
                message.push_str(&format!("; {cause}"));
            }
            invalid(message, &public_path)
        })
}

/// Translate CLI-authored prose only, never user content or operand values.
pub fn wording(text: &str) -> String {
    fn collect(command: &Command, replacements: &mut Vec<(String, String)>) {
        for argument in options(command) {
            let long = argument.get_long().expect("option has a long name");
            replacements.push((format!("--{long}"), keyword(long).into()));
        }
        for child in command.get_subcommands() {
            replacements.push((child.get_name().into(), action_words(child.get_name())));
            collect(child, replacements);
        }
    }
    let mut replacements = Vec::new();
    collect(&tree(), &mut replacements);
    replacements.sort_by_key(|(source, _)| std::cmp::Reverse(source.len()));
    replacements.dedup();
    let mut rendered = text.to_owned();
    for (source, target) in replacements {
        rendered = rendered.replace(&source, &target);
    }
    rendered
}

fn help(command: &Command, path: &[String]) -> String {
    let mut text = format!(
        "{}\n\nUsage: md",
        wording(
            &command
                .get_about()
                .map(ToString::to_string)
                .unwrap_or_default()
        )
    );
    if !path.is_empty() {
        text.push_str(&format!(" {}", path[0]));
        if path[0] != "schema" {
            text.push_str(" FILE");
        }
        if path.len() > 1 {
            text.push_str(&format!(" {}", path[1..].join(" ")));
        }
        text.push_str(" [KEYWORDS]\n");
    } else {
        text.push_str(" COMMAND FILE [KEYWORDS]\n");
    }
    let children: Vec<_> = command.get_subcommands().collect();
    if !children.is_empty() {
        text.push_str("\nCommands:\n");
        for child in children {
            text.push_str(&format!(
                "  {}  {}\n",
                action_words(child.get_name()),
                wording(
                    &child
                        .get_about()
                        .map(ToString::to_string)
                        .unwrap_or_default()
                )
            ));
        }
    }
    text.push_str("\nKeywords:\n");
    for argument in options(command) {
        let long = argument.get_long().expect("option has a long name");
        let value = if argument.get_action().takes_values() {
            format!(
                " {}",
                argument
                    .get_value_names()
                    .and_then(|names| names.first())
                    .map(ToString::to_string)
                    .unwrap_or_else(|| "VALUE".into())
            )
        } else {
            String::new()
        };
        text.push_str(&format!(
            "  {}{}  {}\n",
            keyword(long),
            value,
            wording(
                &argument
                    .get_help()
                    .map(ToString::to_string)
                    .unwrap_or_default()
            )
        ));
    }
    text.push_str(&format!(
        "\nHelp: {}\nVersion: md version\n",
        help_route(path)
    ));
    if let Some(examples) = command.get_after_help() {
        text.push_str(&format!("\n{examples}\n"));
    } else if path.is_empty() {
        text.push_str(&format!(
            "\nExamples:\n{}\n",
            mdtools::protocol::AGENT_REFERENCE
        ));
    }
    text
}

pub fn schema() -> Value {
    fn describe(command: &Command, path: Vec<String>, entries: &mut Vec<Value>) {
        if !path.is_empty() {
            entries.push(json!({"path":path,"arguments":options(command).map(|argument| {
                json!({"keyword":keyword(argument.get_long().expect("option has a long name")),
                    "takes_value":argument.get_action().takes_values(),"required":argument.is_required_set()})
            }).collect::<Vec<_>>()}));
        }
        for child in command.get_subcommands() {
            let mut child_path = path.clone();
            child_path.extend(action_words(child.get_name()).split(' ').map(str::to_owned));
            describe(child, child_path, entries);
        }
    }
    let mut entries = Vec::new();
    describe(&tree(), Vec::new(), &mut entries);
    let mut schema = mdtools::protocol::protocol_schema();
    schema["cli_syntax"] =
        json!({"style":"keywords","help":["help"],"version":["version"],"commands":entries});
    schema
}

#[cfg(test)]
mod tests {
    use super::*;

    fn assert_literal_file(name: &str) {
        use clap::FromArgMatches;
        for command in ["read", "patch"] {
            let mut arguments = vec![OsString::from("md"), command.into(), name.into()];
            if command == "patch" {
                arguments.extend([OsString::from("patch"), "{}".into()]);
            }
            let Parsed::Invocation(matches) = parse(arguments).unwrap() else {
                panic!("file operand selected a control operation");
            };
            let cli = Cli::from_arg_matches(&matches).unwrap();
            let actual = match cli.command {
                super::super::Command::Read(args) => args.file,
                super::super::Command::Patch(args) => args.file,
                _ => panic!("unexpected command"),
            };
            assert_eq!(actual.as_os_str(), name);
        }
    }

    macro_rules! filename_case {
        ($test:ident, $name:literal) => {
            #[test]
            fn $test() {
                assert_literal_file($name);
            }
        };
    }

    filename_case!(literal_file_named_refs_flag, "--refs");
    filename_case!(literal_file_named_help_flag, "--help");
    filename_case!(literal_file_named_json_flag, "--json");
    filename_case!(literal_file_named_option_terminator, "--");
    filename_case!(literal_file_named_task_action, "set-task-status");
    filename_case!(literal_file_named_section_action, "replace-section");
    filename_case!(literal_file_named_help_word, "help");
    filename_case!(literal_file_with_unknown_dash_prefix, "-notes.md");

    #[test]
    fn reflected_keywords_have_unique_single_value_arity() {
        fn check(command: &Command) {
            let mut names = HashSet::new();
            for argument in options(command) {
                assert!(names.insert(keyword(argument.get_long().unwrap())));
                let arity = argument.get_num_args().unwrap();
                let count = usize::from(argument.get_action().takes_values());
                assert_eq!(arity.min_values(), count);
                assert_eq!(arity.max_values(), count);
            }
            for child in command.get_subcommands() {
                check(child);
            }
        }
        check(&tree());
    }

    #[cfg(unix)]
    #[test]
    fn non_utf8_file_and_payload_arguments_reach_typed_cli_unchanged() {
        use clap::FromArgMatches;
        use std::os::unix::ffi::OsStringExt;
        let name = OsString::from_vec(b"-file-\xff.md".to_vec());
        let payload = OsString::from_vec(b"-payload-\xfe.json".to_vec());
        let Parsed::Invocation(matches) = parse([
            OsString::from("md"),
            OsString::from("patch"),
            name.clone(),
            OsString::from("from"),
            payload.clone(),
        ])
        .unwrap() else {
            panic!("expected invocation");
        };
        let parsed = Cli::from_arg_matches(&matches).unwrap();
        let super::super::Command::Patch(arguments) = parsed.command else {
            panic!("expected patch");
        };
        assert_eq!(arguments.file.as_os_str(), name);
        assert_eq!(arguments.from.unwrap().as_os_str(), payload);
    }
}
