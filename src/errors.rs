use mdtools::core_error::CoreError;
use mdtools::protocol::{ErrorEnvelope, ProtocolSchemaVersion};
use std::process::ExitCode;

pub use mdtools::protocol::DiagnosticCode;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MdExitCode {
    Success = 0,
    NotFound = 1,
    Parse = 2,
    InvalidInput = 3,
    Conflict = 4,
    Io = 5,
}

impl From<MdExitCode> for ExitCode {
    fn from(code: MdExitCode) -> Self {
        ExitCode::from(code as u8)
    }
}

#[derive(Debug)]
pub struct CommandError {
    pub exit_code: MdExitCode,
    pub code: DiagnosticCode,
    pub message: String,
    pub hint: Option<String>,
}

impl CommandError {
    pub fn new(code: DiagnosticCode, message: impl Into<String>) -> Self {
        let exit_code = match code {
            DiagnosticCode::Io => MdExitCode::Io,
            DiagnosticCode::NotFound => MdExitCode::NotFound,
            DiagnosticCode::Parse => MdExitCode::Parse,
            DiagnosticCode::InvalidInput | DiagnosticCode::ResultLimit => MdExitCode::InvalidInput,
            DiagnosticCode::Conflict | DiagnosticCode::Invariant => MdExitCode::Conflict,
        };
        Self {
            exit_code,
            code,
            message: message.into(),
            hint: None,
        }
    }

    pub fn with_hint(mut self, hint: impl Into<String>) -> Self {
        self.hint = Some(hint.into());
        self
    }

    pub fn io(message: impl Into<String>) -> Self {
        Self::new(DiagnosticCode::Io, message)
    }
}

impl std::fmt::Display for CommandError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.message)?;
        if let Some(hint) = &self.hint {
            write!(formatter, "\nhint: {hint}")?;
        }
        Ok(())
    }
}

impl std::error::Error for CommandError {}

impl From<std::io::Error> for CommandError {
    fn from(error: std::io::Error) -> Self {
        Self::io(error.to_string())
    }
}

impl From<CoreError> for CommandError {
    fn from(error: CoreError) -> Self {
        let code = match error {
            CoreError::ParseFailed(_)
            | CoreError::FrontmatterParseFailed(_)
            | CoreError::InvalidSourcePosition { .. }
            | CoreError::InvalidSourceCoverage { .. } => DiagnosticCode::Parse,
            CoreError::TargetNotFound { .. }
            | CoreError::HeadingNotFound { .. }
            | CoreError::BlockIndexOutOfRange { .. }
            | CoreError::TaskNotFound { .. } => DiagnosticCode::NotFound,
            CoreError::DocumentRevisionMismatch { .. }
            | CoreError::TargetReferenceMismatch
            | CoreError::TargetAuthorityMismatch { .. }
            | CoreError::FrontmatterFieldConflict { .. }
            | CoreError::DuplicateHeading { .. }
            | CoreError::AmbiguousTargetAddress { .. }
            | CoreError::AmbiguousTargetQuery { .. } => DiagnosticCode::Conflict,
            CoreError::PatchInvariant(_) => DiagnosticCode::Invariant,
            CoreError::SearchResultLimitExceeded { .. } => DiagnosticCode::ResultLimit,
            _ => DiagnosticCode::InvalidInput,
        };
        Self::new(code, error.to_string())
    }
}

pub fn error_envelope_json(error: &CommandError, _file: Option<&str>) -> Option<serde_json::Value> {
    serde_json::to_value(ErrorEnvelope {
        schema_version: ProtocolSchemaVersion::V3,
        error: error.code,
        exit_code: error.exit_code as u8,
        message: &error.message,
        hint: error.hint.as_deref(),
    })
    .ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalid_parse_substrate_remains_a_parse_diagnostic() {
        for error in [
            CoreError::InvalidSourcePosition {
                line: 2,
                column: 0,
                reason: "outside source",
            },
            CoreError::InvalidSourceCoverage {
                reason: "overlap".into(),
            },
        ] {
            let command = CommandError::from(error);
            assert!(matches!(command.code, DiagnosticCode::Parse));
            assert_eq!(command.exit_code, MdExitCode::Parse);
        }
    }

    #[test]
    fn search_result_budget_has_a_distinct_retryable_diagnostic() {
        let command = CommandError::from(CoreError::SearchResultLimitExceeded { limit: 5 });
        assert!(matches!(command.code, DiagnosticCode::ResultLimit));
        assert_eq!(command.exit_code, MdExitCode::InvalidInput);
    }
}
