//! Stateless transport of a complete observed target, without snapshot files.

use std::str::FromStr;

use schemars::JsonSchema;
use serde::{Deserialize, Deserializer, Serialize};
use sha2::{Digest, Sha256};

use crate::core_error::CoreError;
use crate::document::Document;
use crate::target::{QueryResult, ResolvedTarget, TargetAddress, TargetQuery, TargetSnapshot};

/// A map position sealed by the full fingerprint of its observed snapshot.
///
/// References are portable between byte-identical documents. They are not
/// authenticated capabilities and do not replace patch or file-commit checks.
#[derive(Clone, Debug, PartialEq, Eq, Hash, Serialize, JsonSchema)]
#[serde(transparent)]
pub struct TargetReference(#[schemars(regex(pattern = "^@(0|[1-9][0-9]*):[0-9a-f]{64}$"))] String);

impl TargetReference {
    fn observed(ordinal: usize, snapshot: &TargetSnapshot) -> Result<Self, CoreError> {
        let ordinal = u32::try_from(ordinal)
            .map_err(|_| CoreError::InvalidTargetReference("target ordinal overflow".into()))?;
        Ok(Self(format!("@{ordinal}:{}", fingerprint(snapshot)?)))
    }

    /// The generated wire representation; copy it intact into a later operation.
    pub fn as_str(&self) -> &str {
        &self.0
    }

    fn parts(&self) -> (u32, &str) {
        let (ordinal, digest) = self.0[1..].split_once(':').expect("validated reference");
        (ordinal.parse().expect("validated ordinal"), digest)
    }
}

fn fingerprint(snapshot: &TargetSnapshot) -> Result<String, CoreError> {
    let bytes = serde_json::to_vec(snapshot).map_err(|error| {
        CoreError::PatchInvariant(format!("cannot encode observation: {error}"))
    })?;
    Ok(format!("{:x}", Sha256::digest(bytes)))
}

impl std::fmt::Display for TargetReference {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.as_str())
    }
}

impl FromStr for TargetReference {
    type Err = CoreError;

    fn from_str(value: &str) -> Result<Self, Self::Err> {
        let invalid = || {
            CoreError::InvalidTargetReference(
                "expected @ORDINAL:SNAPSHOT_SHA256 with a canonical unsigned ordinal".into(),
            )
        };
        let (ordinal, digest) = value
            .strip_prefix('@')
            .and_then(|rest| rest.split_once(':'))
            .ok_or_else(invalid)?;
        let number: u32 = ordinal.parse().map_err(|_| invalid())?;
        if ordinal != number.to_string()
            || digest.len() != 64
            || !digest
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        {
            return Err(invalid());
        }
        Ok(Self(value.into()))
    }
}

impl<'de> Deserialize<'de> for TargetReference {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        String::deserialize(deserializer)?
            .parse()
            .map_err(serde::de::Error::custom)
    }
}

impl Document {
    /// Query with full-map references on target results only. Search evidence
    /// remains evidence, even when it happens to describe an addressable target.
    pub fn query_with_references(
        &self,
        query: &TargetQuery,
    ) -> Result<Vec<(QueryResult, Option<TargetReference>)>, CoreError> {
        crate::target::validate_query(query)?;
        if matches!(query, TargetQuery::Search { .. }) {
            return Ok(self
                .query(query)?
                .into_iter()
                .map(|result| (result, None))
                .collect());
        }
        Ok(self
            .map_with_references()?
            .into_iter()
            .filter(|(_, snapshot)| crate::target::query_matches(query, snapshot))
            .map(|(reference, target)| (QueryResult::Target { target }, Some(reference)))
            .collect())
    }

    /// Enumerate the complete target map once, pairing each entry with its observation.
    /// Filter the returned entries afterwards so references never use filtered ordinals.
    pub fn map_with_references(&self) -> Result<Vec<(TargetReference, TargetSnapshot)>, CoreError> {
        self.map()?
            .into_iter()
            .enumerate()
            .map(|(ordinal, snapshot)| {
                Ok((TargetReference::observed(ordinal, &snapshot)?, snapshot))
            })
            .collect()
    }

    /// Observe one mapped target. Use its frontmatter container for an absent field.
    pub fn reference(&self, address: &TargetAddress) -> Result<TargetReference, CoreError> {
        let mapped = self.map()?;
        let (ordinal, snapshot) = mapped
            .iter()
            .enumerate()
            .find(|(_, snapshot)| &snapshot.address == address)
            .ok_or_else(|| CoreError::TargetNotFound {
                target: address.to_string(),
            })?;
        TargetReference::observed(ordinal, snapshot)
    }

    /// Verify the complete prior observation before returning the current target.
    /// A mismatch never refreshes evidence or searches another position.
    pub fn resolve_reference(
        &self,
        reference: &TargetReference,
    ) -> Result<ResolvedTarget, CoreError> {
        let (ordinal, expected) = reference.parts();
        let mapped = self.map()?;
        let snapshot = mapped
            .get(ordinal as usize)
            .ok_or(CoreError::TargetReferenceMismatch)?;
        if fingerprint(snapshot)? != expected {
            return Err(CoreError::TargetReferenceMismatch);
        }
        self.resolve(&snapshot.address)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn differing_parse_interpretations_require_identical_snapshot_evidence() {
        let text = "---\ntitle: Example\n---\n# Heading\n\nbody\n";
        let document = Document::parse(text).unwrap();
        let fragment = Document::parse_fragment(text).unwrap();
        assert_eq!(document.revision(), fragment.revision());
        let fragment_map = fragment.map().unwrap();
        let mut accepted = 0;
        let mut rejected = 0;
        for (ordinal, (reference, observed)) in document
            .map_with_references()
            .unwrap()
            .into_iter()
            .enumerate()
        {
            if fragment_map.get(ordinal) == Some(&observed) {
                assert_eq!(
                    fragment.resolve_reference(&reference).unwrap().snapshot(),
                    &observed
                );
                accepted += 1;
            } else {
                assert!(matches!(
                    fragment.resolve_reference(&reference),
                    Err(CoreError::TargetReferenceMismatch)
                ));
                rejected += 1;
            }
        }
        assert!(accepted > 0, "equivalent snapshots must stay usable");
        assert!(
            rejected > 0,
            "same bytes must exercise different parsing interpretations"
        );
    }

    #[test]
    fn reference_commits_every_serialized_snapshot_field() {
        let document = Document::parse("# Heading\n\nbody\n").unwrap();
        for (reference, snapshot) in document.map_with_references().unwrap() {
            let expected = format!(
                "{:x}",
                Sha256::digest(serde_json::to_vec(&snapshot).unwrap())
            );
            assert_eq!(reference.parts().1, expected);
        }
    }
}
