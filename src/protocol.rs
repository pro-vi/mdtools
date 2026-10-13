use schemars::{generate::SchemaSettings, schema_for, JsonSchema};
use serde::Serialize;

use crate::patch::{Patch, PatchReceipt};
use crate::read::TargetRead;
use crate::target::{
    QueryResult, TargetAddress, TargetQuery, TargetSnapshot, TargetSummary,
    NON_EMPTY_QUERY_TEXT_MIN_LENGTH, NON_EMPTY_SECTION_MATCH_MODES,
};

pub const MAP_SUMMARY: &str = "List exact targets; --json includes full snapshots";
pub const READ_SUMMARY: &str =
    "Read a document or selected content; --json includes its typed view";
pub const QUERY_SUMMARY: &str = "Discover targets and search evidence with compact results";
pub const PATCH_SUMMARY: &str = "Apply one guarded patch to a Markdown document";
pub const SCHEMA_SUMMARY: &str = "Print the generated mdtools protocol schema";
pub const TASKS_SUMMARY: &str = "Read task data: source lines, headings, text and status";
pub const LINKS_SUMMARY: &str = "Read link data: kind, text, destination and title";
pub const FRONTMATTER_SUMMARY: &str = "Read parsed frontmatter data and its format";
pub const OUTLINE_SUMMARY: &str = "Read heading data: source lines, levels and text";
pub const TABLES_SUMMARY: &str = "Read table data: headers, alignments and rows";

/// Concise executable examples for agents, published with the producer schema.
pub const AGENT_REFERENCE: &str = r#"Relative file paths start from the command's current working directory, not the repository root.
Try a supplied relative path unchanged before adding parent directories or changing directories.

Data reads already return JSON; no --json flag is needed:
md tasks doc.md --status pending
md links doc.md
md frontmatter doc.md
md outline doc.md
md tables doc.md
Tasks include line, nearest_heading, text, status and depth. Use --contains TEXT or --section HEADING to narrow tasks. Section names match exactly; duplicates require choosing an exact target.
Read original Markdown with md read FILE, or md read FILE --section HEADING.
For an edit, add --refs to the relevant data read or md read. Copy the selected ref unchanged into the edit. No evidence file is needed. Any document change invalidates old refs; inspect a fresh read before editing again.
For a section ref, run md read doc.md --section HEADING --refs. A whole-document ref is not a section ref.
md patch doc.md set-task-status --target REF --status done -i
md patch doc.md replace-section --target REF --from replacement.md --literal -i
When the replacement file is prepared and the exact section is known, capture its ref and apply the edit in one Bash call without copying the ref through the conversation:
set -o pipefail
ref=$(md read doc.md --section Config --refs | jq -er '.ref') && md patch doc.md replace-section --target "$ref" --from replacement.md --literal -i
md patch doc.md insert-section --before REF --from new-section.md --literal -i
For insert-section, --before/--after add a sibling; --into appends a child. The ref selects an existing section, not the new heading.
md patch doc.md set-frontmatter --target REF --key name --value '"Updated"' -i
For set-frontmatter use a frontmatter container ref. --key parent.child selects nested fields; --key-path '["literal.key"]' selects a literal key. --value is JSON, including quotes for strings.
--literal preserves replacement bytes; omit it only when heading rebasing and boundary normalization are intended. -i saves the edit; omit it to preview.
Other operations: md patch --help, then md patch FILE ACTION --help. Find exact block or row refs with:
md query doc.md --kind block --refs
md query doc.md --kind table_row --refs
--json on structural commands exposes full protocol evidence, which ordinary data reads do not need."#;

#[derive(Clone, Copy, Debug, Serialize, JsonSchema)]
pub struct CliCommandMetadata {
    pub name: &'static str,
    pub summary: &'static str,
    pub input: &'static str,
    pub output: &'static str,
    pub mutating: bool,
}

pub const CLI_COMMANDS: &[CliCommandMetadata] = &[
    CliCommandMetadata { name: "tasks", summary: TASKS_SUMMARY, input: "file; optional --status, --contains, --section, --refs", output: "TaskData[]", mutating: false },
    CliCommandMetadata { name: "links", summary: LINKS_SUMMARY, input: "file; optional --refs", output: "LinkData[]", mutating: false },
    CliCommandMetadata { name: "frontmatter", summary: FRONTMATTER_SUMMARY, input: "file; optional --refs", output: "FrontmatterData", mutating: false },
    CliCommandMetadata { name: "outline", summary: OUTLINE_SUMMARY, input: "file; optional --refs", output: "OutlineData[]", mutating: false },
    CliCommandMetadata { name: "tables", summary: TABLES_SUMMARY, input: "file; optional --section, --refs", output: "TableData[]", mutating: false },
    CliCommandMetadata {
        name: "map",
        summary: MAP_SUMMARY,
        input: "file; optional --refs",
        output: "TargetOverview[]; --refs: ReferencedTargetOverview[]; --json: TargetSnapshot[]",
        mutating: false,
    },
    CliCommandMetadata {
        name: "read",
        summary: READ_SUMMARY,
        input: "file (whole document by default); optional --section HEADING, --ref REF, TargetAddress (--address/--from), or TargetQuery (--query, exactly one match); --refs returns content and a reference; --save-snapshot PATH saves evidence separately",
        output: "Markdown or FrontmatterFieldValue; --refs: ReferencedRead; --json: TargetRead",
        mutating: false,
    },
    CliCommandMetadata {
        name: "query",
        summary: QUERY_SUMMARY,
        input: "--kind KIND or TargetQuery (--query/--from)",
        output: "QueryOverview[]; --refs: referenced target overviews and unchanged search evidence; --json: QueryResult[]",
        mutating: false,
    },
    CliCommandMetadata {
        name: "patch",
        summary: PATCH_SUMMARY,
        input: "Patch (--patch/--from), or an edit action consuming observed refs or saved TargetSnapshot files; frontmatter --key/--key-path selects a field from a container observation and --value accepts inline JSON",
        output: "PatchReceipt[], PatchPreview, or Markdown",
        mutating: true,
    },
    CliCommandMetadata {
        name: "schema",
        summary: SCHEMA_SUMMARY,
        input: "none",
        output: "JSON Schema",
        mutating: false,
    },
];

/// Short examples of existing input types; never a replacement decoder or schema.
/// Called only after authoritative typed deserialization failed.
pub fn input_guidance(expected: &str, source: &str) -> String {
    match expected {
        "TargetQuery" => {
            let rejected = serde_json::from_str::<serde_json::Value>(source).ok();
            let kind = rejected
                .as_ref()
                .and_then(|value| value.get("type"))
                .and_then(serde_json::Value::as_str);
            let example = match kind {
                Some("section") => TargetQuery::Section {
                    // Static example text prevents rejected document values entering guidance.
                    text: "Heading".into(),
                    match_mode: crate::HeadingMatchMode::Exact,
                },
                Some("search") => TargetQuery::Search {
                    text: "text".into(),
                    match_mode: crate::SearchMatchMode::Literal,
                    block_kinds: Vec::new(),
                    include_source_gaps: false,
                    max_results: 100,
                },
                Some("task") => TargetQuery::Task {
                    status: Some(crate::TaskStatus::Pending),
                    contains: None,
                },
                Some("link") => TargetQuery::Link {
                    text: None,
                    destination: None,
                },
                Some("frontmatter_field") => TargetQuery::FrontmatterField {
                    path: vec!["field".into()],
                },
                Some("all") => TargetQuery::All,
                _ => TargetQuery::Kind {
                    kind: crate::target::TargetKind::Section,
                },
            };
            format!(
                "Example{}: {}; schema: md schema | jq -c .target_query",
                if kind == Some("section") {
                    " (exact section match)"
                } else {
                    ""
                },
                serde_json::to_string(&example).expect("typed query example serializes")
            )
        }
        "TargetAddress" => format!(
            "Example: {}; schema: md schema | jq -c .target_address",
            serde_json::to_string(&TargetAddress::Preamble)
                .expect("typed address example serializes")
        ),
        "Patch" => "use observed revisions and guards; schema: md schema | jq -c .patch".into(),
        _ => "use `md schema` for the generated input shape".into(),
    }
}

/// Discovery presentation of an existing target, without mutation evidence.
#[derive(Clone, Copy, Debug, Serialize, JsonSchema)]
pub struct TargetOverview<'a> {
    pub address: &'a TargetAddress,
    pub summary: &'a TargetSummary,
}

impl<'a> From<&'a TargetSnapshot> for TargetOverview<'a> {
    fn from(target: &'a TargetSnapshot) -> Self {
        Self {
            address: &target.address,
            summary: &target.summary,
        }
    }
}

/// Compact query presentation. Source evidence remains explicitly targetless.
#[derive(Clone, Copy, Debug, Serialize, JsonSchema)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum QueryOverview<'a, T = TargetOverview<'a>> {
    Target {
        target: T,
    },
    Evidence {
        target: &'a TargetAddress,
        span: &'a crate::SourceSpan,
        preview: &'a str,
    },
    SourceEvidence {
        span: &'a crate::SourceSpan,
        preview: &'a str,
    },
}

#[derive(Clone, Debug, Serialize, JsonSchema)]
pub struct ReferencedTargetOverview<'a> {
    #[serde(flatten)]
    pub target: TargetOverview<'a>,
    #[serde(rename = "ref")]
    pub reference: crate::target_reference::TargetReference,
}

/// The content-only read shape, shared by plain output and referenced reads.
#[derive(Clone, Debug, Serialize, JsonSchema)]
#[serde(untagged)]
pub enum ReadContent<'a> {
    Text(&'a str),
    Field(FrontmatterFieldValue<'a>),
}

impl<'a> From<&'a TargetRead> for ReadContent<'a> {
    fn from(read: &'a TargetRead) -> Self {
        Self::Text(match read {
            TargetRead::Document(value) => &value.source,
            TargetRead::Preamble(value) => &value.markdown,
            TargetRead::Section(value) => &value.markdown,
            TargetRead::Block(value) => &value.markdown,
            TargetRead::Task(value) => &value.markdown,
            TargetRead::Table(value) => &value.markdown,
            TargetRead::TableRow(value) => &value.markdown,
            TargetRead::Frontmatter(value) => value.raw.as_deref().unwrap_or(""),
            TargetRead::FrontmatterField(value) => {
                return Self::Field(FrontmatterFieldValue {
                    present: value.value.is_some(),
                    value: value.value.as_ref(),
                })
            }
            TargetRead::Link(value) => &value.markdown,
        })
    }
}

#[derive(Clone, Debug, Serialize, JsonSchema)]
pub struct ReferencedRead<'a> {
    #[serde(rename = "ref")]
    pub reference: crate::target_reference::TargetReference,
    pub content: ReadContent<'a>,
}

impl<'a> QueryOverview<'a, ReferencedTargetOverview<'a>> {
    pub fn referenced(
        result: &'a QueryResult,
        reference: Option<crate::target_reference::TargetReference>,
    ) -> Result<Self, crate::core_error::CoreError> {
        Ok(match QueryOverview::from(result) {
            QueryOverview::Target { target } => Self::Target {
                target: ReferencedTargetOverview {
                    target,
                    reference: reference.ok_or_else(|| {
                        crate::core_error::CoreError::PatchInvariant(
                            "target result has no observation reference".into(),
                        )
                    })?,
                },
            },
            QueryOverview::Evidence {
                target,
                span,
                preview,
            } => Self::Evidence {
                target,
                span,
                preview,
            },
            QueryOverview::SourceEvidence { span, preview } => {
                Self::SourceEvidence { span, preview }
            }
        })
    }
}

impl<'a> From<&'a QueryResult> for QueryOverview<'a> {
    fn from(result: &'a QueryResult) -> Self {
        match result {
            QueryResult::Target { target } => Self::Target {
                target: target.into(),
            },
            QueryResult::Evidence { evidence } => Self::Evidence {
                target: &evidence.target,
                span: &evidence.span,
                preview: &evidence.preview,
            },
            QueryResult::SourceEvidence { evidence } => Self::SourceEvidence {
                span: &evidence.span,
                preview: &evidence.preview,
            },
        }
    }
}

/// Field content preserves the distinction between an absent field and JSON null.
#[derive(Clone, Copy, Debug, Serialize, JsonSchema)]
pub struct FrontmatterFieldValue<'a> {
    pub present: bool,
    pub value: Option<&'a serde_json::Value>,
}

#[derive(Clone, Debug, Serialize, JsonSchema)]
pub struct PatchPreview {
    pub source: String,
    pub receipts: Vec<PatchReceipt>,
}

#[derive(Clone, Copy, Debug, Serialize, JsonSchema)]
pub enum ProtocolSchemaVersion {
    #[serde(rename = "mdtools.v3")]
    V3,
}

#[derive(Clone, Copy, Debug, Serialize, JsonSchema)]
#[serde(rename_all = "snake_case")]
pub enum DiagnosticCode {
    Io,
    Parse,
    InvalidInput,
    ResultLimit,
    NotFound,
    Conflict,
    Invariant,
}

#[derive(Clone, Debug, Serialize, JsonSchema)]
pub struct ErrorEnvelope<'a> {
    pub schema_version: ProtocolSchemaVersion,
    pub error: DiagnosticCode,
    #[schemars(range(min = 1, max = 5))]
    pub exit_code: u8,
    pub message: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    #[schemars(with = "String")]
    pub hint: Option<&'a str>,
}

pub fn patch_schema() -> serde_json::Value {
    serde_json::to_value(schema_for!(Patch)).expect("generated patch schema serializes")
}

pub fn patch_receipt_schema() -> serde_json::Value {
    serde_json::to_value(schema_for!(PatchReceipt))
        .expect("generated patch receipt schema serializes")
}

pub fn protocol_schema() -> serde_json::Value {
    serde_json::json!({
        "schema_version": crate::model::SCHEMA_VERSION,
        "agent_reference": AGENT_REFERENCE,
        "commands": CLI_COMMANDS,
        "target_address": serde_json::to_value(schema_for!(TargetAddress)).expect("target address schema serializes"),
        "target_query": target_query_schema(),
        "query_result": serde_json::to_value(schema_for!(QueryResult)).expect("query result schema serializes"),
        "target_snapshot": serde_json::to_value(schema_for!(TargetSnapshot)).expect("target snapshot schema serializes"),
        "target_reference": serde_json::to_value(schema_for!(crate::target_reference::TargetReference)).expect("target reference schema serializes"),
        "task_data": output_schema::<crate::data::TaskData>(),
        "link_data": output_schema::<crate::data::LinkData>(),
        "outline_data": output_schema::<crate::data::OutlineData>(),
        "table_data": output_schema::<crate::data::TableData>(),
        "frontmatter_data": output_schema::<crate::data::FrontmatterData>(),
        "referenced_target_overview": output_schema::<ReferencedTargetOverview<'static>>(),
        "referenced_query_overview": output_schema::<QueryOverview<'static, ReferencedTargetOverview<'static>>>(),
        "referenced_read": output_schema::<ReferencedRead<'static>>(),
        "target_read": serde_json::to_value(schema_for!(TargetRead)).expect("target read schema serializes"),
        "target_overview": output_schema::<TargetOverview<'static>>(),
        "query_overview": output_schema::<QueryOverview<'static>>(),
        "frontmatter_field_value": output_schema::<FrontmatterFieldValue<'static>>(),
        "patch": patch_schema(),
        "patch_receipt": patch_receipt_schema(),
        "patch_preview": serde_json::to_value(schema_for!(PatchPreview)).expect("patch preview schema serializes"),
        "error_envelope": output_schema::<ErrorEnvelope<'static>>(),
    })
}

fn target_query_schema() -> serde_json::Value {
    let mut schema =
        serde_json::to_value(schema_for!(TargetQuery)).expect("target query schema serializes");
    for variant in schema["oneOf"]
        .as_array_mut()
        .expect("target query schema has variants")
    {
        match variant["properties"]["type"]["const"].as_str() {
            Some("search") => {
                variant["properties"]["text"]["minLength"] =
                    serde_json::json!(NON_EMPTY_QUERY_TEXT_MIN_LENGTH);
            }
            Some("section") => {
                let modes = serde_json::to_value(NON_EMPTY_SECTION_MATCH_MODES)
                    .expect("section match modes serialize");
                variant["allOf"] = serde_json::json!([{
                    "if": {
                        "properties": {
                            "match_mode": {
                                "enum": modes
                            }
                        }
                    },
                    "then": {
                        "properties": {
                            "text": { "minLength": NON_EMPTY_QUERY_TEXT_MIN_LENGTH }
                        }
                    }
                }]);
            }
            _ => {}
        }
    }
    schema
}

fn output_schema<T: JsonSchema>() -> serde_json::Value {
    let generator = SchemaSettings::draft2020_12()
        .for_serialize()
        .into_generator();
    serde_json::to_value(generator.into_root_schema_for::<T>())
        .expect("generated output schema serializes")
}
