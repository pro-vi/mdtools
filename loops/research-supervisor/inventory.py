"""Digest of the nonsecret files and keys that shape a Codex session.

This module is the secret-handling boundary of the research loop. Only listed paths are opened (for a rules entry,
its direct ``*.rules`` files); a credential store is refused even when listed, a value under a secret-named key
never reaches a hash input, and nothing but digests, labels and counts leaves it. The one exception is
``read_toml_document``, the only function that hands a whole parsed configuration file to a caller: the caller
must reduce it to nonsecret settings before it keeps or prints anything. File layouts and key names are those of
Codex 0.162.0 (tag ``rust-v0.162.0``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from enum import Enum
from functools import partial
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from typing import Iterable, Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bench.claude_shell import ContainmentError
from bench.manifest import canonical_json
from bench.trial_records import require_text

MAX_FILE_BYTES = 8 * 1024 * 1024
CHUNK_BYTES = 1 << 20
MAX_RULES_FILES = 256  # chosen: a rules directory holds a few small files
RULES_EXTENSION = ".rules"
EXCLUDED = "<excluded>"  # stands in the hashed structure for a value that must not be hashed


class ConfigKeyClass(str, Enum):
    HASHED = "hashed"
    SECRET = "secret_excluded"
    COSMETIC = "cosmetic_excluded"


# Every top-level key of the Codex 0.162.0 config schema (``codex-rs/core/config.schema.json``), in one table.
# Hashed keys shape what a session does: model and route, tools, MCP servers, hooks, permissions, instructions,
# memory, limits and compaction. A hashed table that can carry credentials (``mcp_servers``, ``model_providers``,
# ``shell_environment_policy``) is hashed through ``_hashable``, which withholds secret values. A path-valued key
# hashes the path, not the file: list the file as its own entry. ``profiles`` is hashed whole, because the
# selected profile can also come from the command line, which a file cannot show.
_HASHED = (
    "agents", "allow_login_shell", "allow_symlinked_codex_home", "approval_policy", "approvals_reviewer", "apps",
    "apps_mcp_product_sku", "auto_review", "background_terminal_max_timeout", "browser_use", "chatgpt_base_url",
    "cli_auth_credentials_store", "cloud", "compact_prompt", "computer_use", "daybreak", "default_permissions",
    "developer_instructions", "experimental_compact_prompt_file", "experimental_use_unified_exec_tool", "features",
    "forced_chatgpt_workspace_id", "forced_login_method", "goals", "hooks", "include_apps_instructions",
    "include_collaboration_mode_instructions", "include_environment_context", "include_permissions_instructions",
    "instructions", "mcp_enterprise_managed_auth", "mcp_oauth_credentials_store", "mcp_optional_startup_grace_ms",
    "mcp_servers", "memories", "model", "model_auto_compact_token_limit", "model_auto_compact_token_limit_scope",
    "model_catalog_json", "model_context_window", "model_instructions_file", "model_post_turn_compact_threshold_percent",
    "model_provider", "model_providers", "model_reasoning_effort", "model_reasoning_summary", "model_verbosity",
    "notify", "openai_base_url", "orchestrator", "oss_provider", "permissions", "personality", "plan_mode_reasoning_effort",
    "plugins", "profile", "profiles", "project_doc_fallback_filenames", "project_doc_max_bytes", "project_root_markers",
    "projects", "review_model", "sandbox_mode", "sandbox_workspace_write", "service_tier", "shell_environment_policy",
    "skills", "tool_output_token_limit", "tool_suggest", "tools", "web_search",
)
# Never hashed because the subtree can carry credentials the name rule cannot see: exporter headers (``otel``),
# and marketplace source URLs, which may embed them (not checked in the source).
_SECRET = ("marketplaces", "otel")
# Never hashed because, by their 0.162.0 schema descriptions, they change nothing a model turn sees or may do:
# display, telemetry, update checks, local storage locations, notices Codex rewrites itself, the login callback,
# realtime voice sessions, which the research loop never starts, and Windows-only settings.
_COSMETIC = (
    "analytics", "audio", "check_for_update_on_startup", "desktop", "disable_paste_burst",
    "experimental_realtime_start_instructions", "experimental_realtime_webrtc_call_base_url",
    "experimental_realtime_ws_backend_prompt", "experimental_realtime_ws_base_url", "experimental_realtime_ws_model",
    "experimental_realtime_ws_startup_context", "experimental_thread_store", "feedback", "file_opener", "ghost_snapshot",
    "hide_agent_reasoning", "history", "log_dir", "mcp_oauth_callback_port", "mcp_oauth_callback_url", "notice", "realtime",
    "responses_api_metadata", "show_raw_agent_reasoning", "sqlite_home", "suppress_unstable_features_warning",
    "thread_unload_delay_secs", "tui", "windows",
)
CODEX_CONFIG_KEYS: Mapping[str, ConfigKeyClass] = {
    **dict.fromkeys(_HASHED, ConfigKeyClass.HASHED),
    **dict.fromkeys(_SECRET, ConfigKeyClass.SECRET),
    **dict.fromkeys(_COSMETIC, ConfigKeyClass.COSMETIC),
}
CODEX_HASHED_KEYS = tuple(sorted(_HASHED))

# A key whose last word names a credential. The ending is what carries the meaning: ``token_url`` and
# ``bearer_token_env_var`` name a place and ``cli_auth_credentials_store`` is a mode, so none of them matches. Only
# a text value under such a key is withheld. In the Codex 0.162.0 config schema the keys that hold a credential
# (``experimental_bearer_token``, ``bearer_token``, ``client_secret``) are strings, while ``limit_tokens`` and
# ``max_context_tokens`` are integers; a rule on the name alone would refuse them.
_SECRET_NAME = re.compile(r"(?:secret|token|passw(?:or)?d|passphrase|credentials?|bearer|cookie|authorization"
                          r"|(?:api|private|secret|access|signing|encryption)[_-]?key)s?$", re.IGNORECASE)
# Tables of strings that the Codex 0.162.0 config schema fills from the user's environment or a service (MCP and
# provider ``env``, ``http_headers``, ``env_http_headers`` and ``query_params``, ``shell_environment_policy.set`` and
# network-hook ``headers``): only their names are hashed.
_VALUE_TABLES = frozenset(("env", "set", "headers", "http_headers", "env_http_headers", "query_params"))
_LABEL = re.compile(r"[A-Za-z0-9_.:-]+")
_KEY_PATH = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")

# Where Codex 0.162.0 keeps credentials: ``auth.json`` (login), ``.credentials.json`` (MCP OAuth fallback),
# ``secrets/*.age`` (encrypted stores), ``.env`` (process environment) and the OS keychain, plus the usual
# user credential files. These are refused when listed, whatever the caller allowed; the allowlist is the
# caller's, this list is the tripwire for a mistake in it.
_CREDENTIAL_FILES = frozenset(("auth.json", ".credentials.json", ".netrc", ".npmrc", ".pypirc", "credentials", "credentials.json",
                               "secrets.json", "secrets.toml", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
_CREDENTIAL_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".kdbx", ".env", ".age", ".keychain", ".keychain-db")
_CREDENTIAL_DIRECTORIES = frozenset((".ssh", ".aws", ".gnupg", ".kube", ".docker", "keychains", "secrets"))


class InventoryKind(str, Enum):
    FILE = "file"  # hash a small nonsecret file whole
    KEYS = "keys"  # hash the named dotted keys of a TOML or JSON file, secret values withheld
    EXECUTABLE = "executable"  # hash a program's bytes
    NAMES = "names"  # hash a directory's file names without reading any file
    ABSENT = "absent"  # record whether a path exists, never reading it
    RULES = "rules"  # hash the names and bytes of the files in a directory that Codex loads as execution-policy rules
    VALUE = "value"  # a fact the caller computed from nonsecret data, never read from a path


class InventoryReason(str, Enum):
    CREDENTIAL_PATH = "inventory_credential_path"
    UNREADABLE = "inventory_unreadable"
    TOO_LARGE = "inventory_too_large"
    NOT_EXECUTABLE = "inventory_not_executable"
    UNSUPPORTED_FORMAT = "inventory_unsupported_format"
    UNPARSEABLE = "inventory_unparseable"
    NO_TOML_READER = "inventory_no_toml_reader"


class InventoryRefused(ContainmentError):
    """The inventory would read something it must not, or could not read what it must. Messages carry the
    entry label, never a path's contents. Faults in the caller's own arguments raise ``ValueError``."""

    def __init__(self, reason: InventoryReason, cause: str) -> None:
        super().__init__(cause)
        self.reason = reason
        self.reason_code = reason.value


@dataclass(frozen=True)
class InventoryEntry:
    """One allowlisted item. ``keys`` is for ``KEYS`` entries only and names dotted keys such as ``features.hooks``."""

    label: str
    path: Path
    kind: InventoryKind
    keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path))
        object.__setattr__(self, "kind", InventoryKind(self.kind))
        object.__setattr__(self, "keys", tuple(self.keys))
        require_text(self.label, "inventory label")
        if _LABEL.fullmatch(self.label) is None:
            raise ValueError("an inventory label uses letters, digits and _.:-")
        if self.kind is InventoryKind.VALUE:
            raise ValueError("a value fact is computed by the caller, not read from a path: use derived_fact")
        if not self.path.is_absolute():
            raise ValueError("an inventory path must be absolute, so the digest does not depend on the working directory")
        if (self.kind is InventoryKind.KEYS) != bool(self.keys):
            raise ValueError("only a keys entry names keys, and it must name at least one")
        if any(_KEY_PATH.fullmatch(key) is None for key in self.keys):
            raise ValueError("a selected key is a dotted path of letters, digits, _ and -")


@dataclass(frozen=True)
class InventoryFact:
    label: str
    kind: InventoryKind
    present: bool
    digest: str | None  # over the allowlisted content only; None when absent or never read
    keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class Inventory:
    facts: tuple[InventoryFact, ...]
    digest: str

    def projection(self) -> dict[str, object]:
        return {"digest": self.digest,
                "entries": [{"label": fact.label, "kind": fact.kind.value, "present": fact.present, "digest": fact.digest,
                             "keys": list(fact.keys)} for fact in self.facts]}


@dataclass(frozen=True)
class InventoryChange:
    changed: tuple[str, ...] = ()  # present in both, content differs
    appeared: tuple[str, ...] = ()  # was absent, is present: includes a file that was expected to stay absent
    disappeared: tuple[str, ...] = ()
    unmatched: tuple[str, ...] = ()  # listed in only one of the two inventories

    @property
    def ok(self) -> bool:
        return not (self.changed or self.appeared or self.disappeared or self.unmatched)

    def projection(self) -> dict[str, object]:
        return {"ok": self.ok, "changed": list(self.changed), "appeared": list(self.appeared),
                "disappeared": list(self.disappeared), "unmatched": list(self.unmatched)}


def _digest(chunks: Iterable[bytes]) -> str:
    """The only place bytes are hashed: plain SHA-256, so a test can see every hash input."""
    hasher = hashlib.sha256()
    for chunk in chunks:
        hasher.update(chunk)
    return hasher.hexdigest()


def _credential_path(path: str) -> bool:
    parts = Path(path).parts
    name = parts[-1].lower() if parts else ""
    return (name in _CREDENTIAL_FILES or name.startswith(".env") or name.endswith(_CREDENTIAL_SUFFIXES)
            or any(part.lower() in _CREDENTIAL_DIRECTORIES for part in parts))


def _guard(entry: InventoryEntry) -> str:
    """The resolved path of an entry that will be read, after refusing credential stores."""
    resolved = os.path.realpath(entry.path)
    if _credential_path(str(entry.path)) or _credential_path(resolved):
        raise InventoryRefused(InventoryReason.CREDENTIAL_PATH, f"{entry.label}: the path names a credential store")
    return resolved


def _secret_named(key: str) -> bool:
    return "/" not in key and _SECRET_NAME.search(key) is not None  # a key holding a path names a location


def _holds_text(value: object) -> bool:
    return isinstance(value, str) or (isinstance(value, list) and any(isinstance(item, str) for item in value))


def _hashable(value: object, name: str = "") -> object:
    """A copy of a TOML or JSON value that is safe to hash. ``name`` is the key the value sits under. Text under
    a secret-named key and every value of an environment-like table become ``EXCLUDED``, so the digest still
    shows that the key exists. TOML dates become strings and non-finite floats text, which canonical JSON
    cannot encode."""
    if isinstance(value, Mapping):
        hide = name in _VALUE_TABLES
        return {str(key): EXCLUDED if hide or (_secret_named(str(key)) and _holds_text(item)) else _hashable(item, str(key))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_hashable(item, name) for item in value]
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    return value


def _read_small(entry: InventoryEntry, path: str) -> bytes:
    with open(path, "rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise InventoryRefused(InventoryReason.TOO_LARGE, f"{entry.label}: the file is too large for a nonsecret file")
    return data


def _load_document(entry: InventoryEntry, data: bytes) -> Mapping:
    """Parse a TOML or JSON file. The failure is raised after the handler so that no parser error, which can hold
    part of the document, stays attached to the refusal."""
    suffix = entry.path.suffix.lower()
    if suffix not in (".json", ".toml"):
        raise InventoryRefused(InventoryReason.UNSUPPORTED_FORMAT, f"{entry.label}: key selection reads .toml and .json files only")
    problem = document = None
    try:
        if suffix == ".json":
            document = json.loads(data.decode())
        else:
            from bench.command_policy import tomllib
            document = tomllib.loads(data.decode())
    except ImportError:
        problem = InventoryReason.NO_TOML_READER
    except (ValueError, RecursionError):
        problem = InventoryReason.UNPARSEABLE
    if problem is None and not isinstance(document, Mapping):
        problem = InventoryReason.UNPARSEABLE
    if problem is not None:
        raise InventoryRefused(problem, f"{entry.label}: the file cannot be read as a table of keys")
    return document


_MISSING = object()


def _selected(entry: InventoryEntry, document: Mapping) -> list[list[object]]:
    chosen = []
    for key in entry.keys:
        parts = key.split(".")
        value: object = document
        for part in parts:
            if not isinstance(value, Mapping) or part not in value:
                value = _MISSING
                break
            value = value[part]
        parent = parts[-2] if len(parts) > 1 else ""
        chosen.append([key, None if value is _MISSING else {"value": _hashable({parts[-1]: value}, parent)[parts[-1]]}])
    return chosen


def _file_digest(entry: InventoryEntry, path: str) -> str:
    return _digest([_read_small(entry, path)])


def _keys_digest(entry: InventoryEntry, path: str) -> str:
    return _digest([canonical_json(_selected(entry, _load_document(entry, _read_small(entry, path)))).encode()])


def _names_digest(entry: InventoryEntry, path: str) -> str:
    return _digest([canonical_json(sorted(os.listdir(path))).encode()])


def _executable_digest(entry: InventoryEntry, path: str) -> str:
    """Plain SHA-256 of the program's bytes, equal to ``shasum -a 256``, read in chunks."""
    with open(path, "rb") as handle:
        if not os.access(path, os.X_OK):
            raise InventoryRefused(InventoryReason.NOT_EXECUTABLE, f"{entry.label}: the program is not executable")
        return _digest(iter(partial(handle.read, CHUNK_BYTES), b""))


def _rules_digest(entry: InventoryEntry, path: str) -> str:
    """SHA-256 over the names and exact bytes of the files that Codex 0.162.0 loads as execution-policy rules from a directory
    (``collect_policy_files``, codex-rs/core/src/exec_policy.rs), in name order: its direct children that are regular files, a link
    not followed, and whose extension is ``rules``. A nested file, another extension or a link is no input of Codex's and none of
    this one's. A missing directory holds none. A file with a credential-store name is listed by name and never opened."""
    items: list[list[str]] = []
    if os.path.exists(path):  # a missing directory holds no file, which is what an empty one holds
        if not os.path.isdir(path):
            raise NotADirectoryError(path)
        try:
            for name in sorted(os.listdir(path)):
                full = os.path.join(path, name)
                if not name.endswith(RULES_EXTENSION) or name == RULES_EXTENSION or not stat.S_ISREG(os.lstat(full).st_mode):
                    continue
                if len(items) >= MAX_RULES_FILES:
                    raise InventoryRefused(InventoryReason.TOO_LARGE, f"{entry.label}: the directory holds too many rules files")
                items.append([name, "credential-name" if _credential_path(name) else _digest([_read_small(entry, full)])])
        except OSError:
            raise InventoryRefused(InventoryReason.UNREADABLE, f"{entry.label}: the directory could not be read") from None
    return _digest([canonical_json(items).encode()])


_DIGESTS = {InventoryKind.FILE: _file_digest, InventoryKind.KEYS: _keys_digest, InventoryKind.NAMES: _names_digest,
            InventoryKind.EXECUTABLE: _executable_digest, InventoryKind.RULES: _rules_digest}


def _fact(entry: InventoryEntry) -> InventoryFact:
    if entry.kind is InventoryKind.ABSENT:
        return InventoryFact(entry.label, entry.kind, os.path.lexists(entry.path), None)
    try:
        digest = _DIGESTS[entry.kind](entry, _guard(entry))
    except FileNotFoundError:
        return InventoryFact(entry.label, entry.kind, False, None, entry.keys)
    except OSError:
        raise InventoryRefused(InventoryReason.UNREADABLE, f"{entry.label}: the path could not be read") from None
    return InventoryFact(entry.label, entry.kind, True, digest, entry.keys)


def read_toml_document(path: Path, label: str) -> dict | None:
    """A whole TOML configuration file as a table, or ``None`` when it is absent. The caller reduces it to nonsecret
    settings (``derived_fact`` withholds the rest) and must not keep, print or log it. A credential store is refused, a file over
    the nonsecret size limit is refused, and a parse failure is raised without the parser's message, which can hold text
    of the document."""
    entry = InventoryEntry(label, path, InventoryKind.FILE)
    try:
        data = _read_small(entry, _guard(entry))
    except FileNotFoundError:
        return None
    except OSError:
        raise InventoryRefused(InventoryReason.UNREADABLE, f"{label}: the path could not be read") from None
    if entry.path.suffix.lower() != ".toml":
        raise InventoryRefused(InventoryReason.UNSUPPORTED_FORMAT, f"{label}: a configuration table is read from a .toml file")
    return dict(_load_document(entry, data))


def derived_fact(label: str, value: object) -> InventoryFact:
    """A fact over data the caller computed, such as a merged configuration reduced to the settings a launch consumes. The
    value passes through the same withholding as a read file: text under a secret-named key and every value of an
    environment-like table become ``EXCLUDED``. Lists, not tuples, so the withholding reaches every table."""
    require_text(label, "inventory label")
    if _LABEL.fullmatch(label) is None:
        raise ValueError("an inventory label uses letters, digits and _.:-")
    return InventoryFact(label, InventoryKind.VALUE, True, _digest([canonical_json(_hashable(value)).encode()]))


def configuration_inventory(entries: Iterable[InventoryEntry], *, derived: Iterable[InventoryFact] = ()) -> Inventory:
    """Digest the allowlisted nonsecret configuration. Only the listed paths and keys are opened; a credential
    store is refused even if listed, a value under a secret-named key is never hashed, and nothing is kept
    beyond digests. Credentials are recognised by key name and by table, so one written into a free-form string
    under a neutral name (a command line, a URL, instruction text) is hashed as written. ``derived`` facts come from
    ``derived_fact`` and join the same sorted roster."""
    roster = tuple(entries)
    computed = tuple(derived)
    if len({entry.label for entry in roster} | {fact.label for fact in computed}) != len(roster) + len(computed):
        raise ValueError("inventory entries must have distinct labels")
    facts = tuple(sorted((*(_fact(entry) for entry in roster), *computed), key=lambda fact: fact.label))
    digest = _digest([canonical_json([[fact.label, fact.kind.value, fact.present, fact.digest, list(fact.keys)]
                                      for fact in facts]).encode()])
    return Inventory(facts, digest)


def compare_inventories(before: Inventory, after: Inventory) -> InventoryChange:
    """What differs between the admission and a later inventory. A change in content, a file that
    appeared (including one expected to stay absent) or went missing, or a different set of entries,
    is a difference."""
    first = {fact.label: fact for fact in before.facts}
    second = {fact.label: fact for fact in after.facts}
    changed, appeared, disappeared = [], [], []
    for label in sorted(first.keys() & second.keys()):
        old, new = first[label], second[label]
        if old == new:
            continue
        if not old.present and new.present:
            appeared.append(label)
        elif old.present and not new.present:
            disappeared.append(label)
        else:
            changed.append(label)
    return InventoryChange(tuple(changed), tuple(appeared), tuple(disappeared), tuple(sorted(first.keys() ^ second.keys())))


def run_session_entries(*, codex_home: Path, codex: Path) -> tuple[InventoryEntry, ...]:
    """The entries every run-session inventory carries, for Codex 0.162.0's layout: the executable that will run,
    the hashed config keys, hooks, the instruction files, the memory and skill file names, and whether a ``.env``
    exists. Add entries for files that a hashed key names by path. The memory and skill entries cover names only,
    not file contents. This is the inventory taken before a launch plan exists; the claim freezes the inventory of
    ``launch.Launcher.inventory``, which reads what that plan consumes."""
    home = Path(codex_home)
    return (
        InventoryEntry("codex-executable", Path(codex), InventoryKind.EXECUTABLE),
        InventoryEntry("codex-config", home / "config.toml", InventoryKind.KEYS, CODEX_HASHED_KEYS),
        InventoryEntry("codex-hooks", home / "hooks.json", InventoryKind.KEYS, ("hooks",)),
        InventoryEntry("agents-md", home / "AGENTS.md", InventoryKind.FILE),
        InventoryEntry("agents-override-md", home / "AGENTS.override.md", InventoryKind.FILE),
        InventoryEntry("memories", home / "memories", InventoryKind.NAMES),
        InventoryEntry("skills", home / "skills", InventoryKind.NAMES),
        InventoryEntry("dotenv", home / ".env", InventoryKind.ABSENT),
    )
