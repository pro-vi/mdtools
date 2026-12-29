"""The run session's launch: the exact Codex argument vector, the configuration it consumes, the pane it starts in, the message it
starts with, and how its session and its relay are then found and started.

The session runs the Codex home the binding names, with that home's native authentication: the user's own home, or one kept for
runs whose login file is a link to the user's, made before admission. Either way this module opens, copies or links no credential
store and creates no home, and no credential value is persisted or output through the projection of the configuration; the
configuration files themselves are parsed whole in memory (``inventory.read_toml_document``), where one can hold an inline value,
and are reduced to settings before anything is kept. Run-specific settings are supplied as ``-c key=TOML-value`` overrides, because
Codex 0.162.0 has no option that loads an arbitrary configuration file for the interactive command (``--profile NAME`` reads
``$CODEX_HOME/NAME.config.toml``) and a profile file would be an edit to the bound home. The configuration inventory also records the
bound-home and system inputs that remain active. The claims below about
Codex name tag ``rust-v0.162.0``:

* An override key is split on every ``.`` with no quoting (``codex-rs/config/src/overrides.rs``), and its value is parsed as TOML
  (``codex-rs/utils/cli/src/config_override.rs``), so names that hold punctuation are given as keys of an inline table.
* Layers merge as tables, recursively; any other value replaces (``codex-rs/config/src/merge.rs``). An empty table therefore
  clears nothing, a table of the same name adds its entries to ours, and a lower layer cannot delete a key. The legacy
  ``managed_config.toml`` is merged above the command line (``codex-rs/config/src/loader/mod.rs``).
* ``notify`` is a separate mechanism from the hooks engine and an empty argument vector turns it off
  (``codex-rs/hooks/src/registry.rs``). Memory has its own switches (``codex-rs/config/src/types.rs``, ``MemoriesToml``).
* ``shell_environment_policy`` builds a command's environment as: ``inherit``, default excludes, ``exclude``, ``set``, then
  ``include_only`` (``codex-rs/protocol/src/shell_environment.rs``), so ``include_only`` filters entries any layer added to ``set``.
* The exec-policy ``allow`` rule that skips the sandbox does not apply while a profile denies any path
  (``codex-rs/core/src/tools/sandboxing.rs``), and this profile always denies the shared temporary directories. Its
  ``forbidden`` and ``prompt`` rules do apply, and are read from ``rules/*.rules`` of the user layer and the system layer
  (``codex-rs/core/src/exec_policy.rs``, ``load_exec_policy``). No setting of the interactive command turns them off (the
  ``--ignore-rules`` option belongs to ``codex exec``, ``codex-rs/exec/src/cli.rs``), so those two directories are inventoried.
* An empty ``project_root_markers`` list ends the walk up from the working directory: no ancestor's project configuration layer,
  ``AGENTS.md`` or repository skills directory is read (``codex-rs/config/src/loader/mod.rs``, ``discover_project_root``;
  ``codex-rs/core/src/agents_md.rs``; ``codex-rs/ext/skills/src/host_roots.rs``). The list is read from the layers below the
  project layers, so the command line sets it and a managed layer could undo it (the check ``faults`` makes).
* ``skills.include_instructions = false`` keeps the skills catalog out of the model's context and ``skills.bundled.enabled =
  false`` turns the bundled skills off (``codex-rs/ext/skills/src/extension.rs``). Neither stops a host skill from being loaded when
  a user message names it as ``$name`` (``codex-rs/skills/src/selection.rs``, ``codex-rs/core/src/session/turn.rs``). The run agent is
  sent one message and nobody types after it, so no skill file is an input as long as that message and the Goal objective hold no
  such token (``containment.mention_token``, which ``start_message`` and the objective refuse on); none is read here. Codex's
  ``debug prompt-input`` builds a request without the turn that loads a mentioned skill, so no offline run of it shows the case.

Nothing here runs a Codex executable. The effective configuration is computed by this module's own merge of the layers that
are files; the live check against Codex itself belongs to the authorized launch. Nothing here calls a provider either: the terminal,
the process table and the relay's own process (``start_relay``) are the only programs it asks or starts, each behind an injectable
port.
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
import getpass
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Callable, Iterable, Mapping, Protocol, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import containment
from bench.candidate_sandbox import real_path
from bench.claude_shell import ContainmentError, ProcessIdentity, ProcessState, process_state
from bench.command_policy import tomllib
from bench.process_lifecycle import PhaseTimings, capture_command, stop_and_reap
from bench.trial_records import RecordIntegrityError
from inventory import (CODEX_HASHED_KEYS, Inventory, InventoryEntry, InventoryKind, InventoryReason, InventoryRefused, configuration_inventory,
                       derived_fact, read_toml_document)
from records import STOP_REASONS, assert_no_symlinks, is_live, json_bytes, load, make, open_regular, process_holder, write_once
from records import digest as record_digest

RULES_DIR = "rules"
PLAN_FILE = "launch.json"
SCRIPT_FILE = "launch.sh"
EFFECTIVE_LABEL = "launch-effective"
PLAN_LABEL = "launch-plan"
MAX_PROMPT_CHARACTERS = 64 * 1024  # chosen: the run packet is some kilobytes
# Settings the launch replaces with their effective projection, so a change nobody launched under does not end a run: the
# trust list of other projects, memory that is switched off, MCP servers that are all switched off, skills that are switched off and
# the project root markers the command line sets.
NEUTRALIZED_KEYS = ("projects", "memories", "mcp_servers", "skills", "project_root_markers")
# Keys whose value is the path of a file Codex reads for the model's instructions or catalog (as of Codex 0.162.0). The inventory
# hashes a path-valued key as the path, so the file is listed as an entry of its own when the effective configuration names one.
FILE_VALUED_KEYS = ("experimental_compact_prompt_file", "model_catalog_json", "model_instructions_file")
# A model, effort, profile or thread name: letters, digits and ``._:-``, starting with a letter or digit.
PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")
# The features Codex 0.162.0 lets be given as a bool or as a table with ``enabled`` (``is_structured_feature_path``, merge.rs).
STRUCTURED_FEATURES = ("code_mode", "multi_agent_v2", "network_proxy", "sleep_tool")


class LaunchReason(str, Enum):
    PROFILE_COLLISION = "launch_profile_collision"  # an inherited layer already defines the profile name
    MANAGED_OVERRIDE = "launch_managed_override"  # a managed layer, above the command line, defeats a required setting
    NOT_EFFECTIVE = "launch_not_effective"  # a required setting is not in effect without any managed layer
    REQUIREMENTS_PRESENT = "launch_requirements_present"  # policy this module does not evaluate is installed
    PLAN_INVALID = "launch_plan_invalid"
    PANE_UNRESOLVED = "launch_pane_unresolved"
    PANE_NOT_EXPECTED = "launch_pane_not_expected"
    PANE_BUSY = "launch_pane_busy"
    PANE_CHANGED = "launch_pane_changed"
    QUIT_TIMEOUT = "launch_quit_timeout"
    SHELL_TIMEOUT = "launch_shell_timeout"
    TERMINAL_FAILED = "launch_terminal_failed"  # the terminal's command line failed or answered in a shape this module does not know
    NOTE_INVALID = "launch_note_invalid"
    MESSAGE_INVALID = "launch_message_invalid"
    SESSION_NOT_FOUND = "launch_session_not_found"
    SESSION_AMBIGUOUS = "launch_session_ambiguous"
    RELAY_FAILED = "launch_relay_failed"


class LaunchRefused(ContainmentError):
    """A launch that would not run as specified. ``detail`` holds fixed setting names, never a configuration value or a
    name the user chose."""

    def __init__(self, reason: LaunchReason, cause: str, detail: Sequence[str] = ()) -> None:
        super().__init__(cause)
        self.reason = reason
        self.reason_code = reason.value
        self.detail = tuple(sorted(set(detail)))


# TOML ------------------------------------------------------------------------------------------------------------------------


def toml_text(value: object) -> str:
    """``value`` as one line of TOML: tables inline with every key quoted, strings with JSON escapes (which are TOML's). Parsed back
    and compared, so a value that cannot be written exactly is refused rather than written approximately."""
    text = _toml_text(value)
    try:
        exact = tomllib.loads("v = " + text)["v"] == value
    except ValueError:
        exact = False
    if not exact:
        raise LaunchRefused(LaunchReason.PLAN_INVALID, "a value cannot be written as TOML")
    return text


def _toml_text(value: object) -> str:
    if value is True or value is False:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if type(value) is str:
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_text(item) for item in value) + "]"
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{_toml_text(str(key))} = {_toml_text(item)}" for key, item in value.items()) + "}"
    raise LaunchRefused(LaunchReason.PLAN_INVALID, "a value has a type the launch does not write")


def _structured_feature(path: tuple[str, ...]) -> bool:
    return (len(path) == 2 and path[0] == "features" and path[1] in STRUCTURED_FEATURES) or (
        len(path) == 4 and path[0] == "profiles" and path[2] == "features" and path[3] in STRUCTURED_FEATURES)


def _merged(base: object, overlay: object, path: tuple[str, ...]) -> object:
    """Codex's table merge as of Codex 0.162.0 (``merge_toml_values_at_path``): tables merge key by key, anything else is replaced by
    the overlay. Three details of the original matter here: an overlay that uses the legacy ``exclude``/``include_only`` shell filters removes
    the base's keyed ``filters`` (and the reverse); a structured feature given as a bool over a table sets that table's
    ``enabled``; and a table over such a bool becomes ``{enabled: bool}`` first. Key aliases are not ported: no setting the
    launch requires has one."""
    if path == ("shell_environment_policy",) and isinstance(base, dict) and isinstance(overlay, dict):
        if "filters" in overlay:
            base.pop("exclude", None)
            base.pop("include_only", None)
        elif "exclude" in overlay or "include_only" in overlay:
            base.pop("filters", None)
    if _structured_feature(path):
        if isinstance(base, bool) and isinstance(overlay, dict):
            base = {"enabled": base}
        elif isinstance(base, dict) and isinstance(overlay, bool):
            base["enabled"] = overlay
            return base
    if isinstance(base, dict) and isinstance(overlay, dict):
        for key, value in overlay.items():
            base[key] = _merged(base[key], value, (*path, key)) if key in base else copy.deepcopy(value)
        return base
    return copy.deepcopy(overlay)


def merge_layers(layers: Iterable[Mapping[str, object]]) -> dict[str, object]:
    """The configuration the given tables yield, lowest first."""
    result: dict[str, object] = {}
    for layer in layers:
        result = _merged(result, layer, ())  # type: ignore[assignment]
    return result


def cli_layer(overrides: Iterable[tuple[str, str]]) -> dict[str, object]:
    """The table ``-c key=value`` overrides build (as of Codex 0.162.0, ``build_cli_overrides_layer``): each key is split on ``.``, each
    value parsed as TOML. Overrides on one structured feature in one layer are not modelled; the launch writes none."""
    root: dict[str, object] = {}
    for key, text in overrides:
        value = tomllib.loads("v = " + text)["v"]
        *parents, last = key.split(".")
        node = root
        for part in parents:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                child = node[part] = {}
            node = child
        node[last] = _merged(node[last], value, ()) if isinstance(node.get(last), dict) and isinstance(value, dict) else value
    return root


# Layers ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Machine:
    """Where the layers other than the user's home live on this host (macOS, Codex 0.162.0): the system configuration and the
    legacy managed configuration under ``/etc/codex``, and the managed requirements and forced preferences this module does not
    evaluate."""

    system_config: Path
    managed_config: Path
    requirements: Path
    managed_preferences: tuple[Path, ...]

    @classmethod
    def system(cls) -> Machine:
        preferences = Path("/Library/Managed Preferences")
        return cls(Path("/etc/codex/config.toml"), Path("/etc/codex/managed_config.toml"), Path("/etc/codex/requirements.toml"),
                   (preferences / "com.openai.codex.plist", preferences / getpass.getuser() / "com.openai.codex.plist"))

    @classmethod
    def rooted(cls, root: Path) -> Machine:
        """The same layout under ``root``, where nothing exists until a caller puts it there."""
        root = Path(root)
        return cls(root / "etc/codex/config.toml", root / "etc/codex/managed_config.toml", root / "etc/codex/requirements.toml",
                   (root / "Library/Managed Preferences/com.openai.codex.plist",))


@dataclass(frozen=True)
class Layers:
    """The configuration tables below the command line (system, user) and above it (legacy managed), and the names of
    installed policy sources that are not evaluated."""

    below: tuple[Mapping[str, object], ...]
    above: tuple[Mapping[str, object], ...]
    unevaluated: tuple[str, ...]


def read_layers(home: Path, machine: Machine) -> Layers:
    """Read the configuration files Codex layers for a session in ``home`` (as of Codex 0.162.0). Each is parsed whole and held in
    memory only; the caller reduces it to settings. A file Codex would reject as TOML is an ``InventoryRefused``."""
    below = [layer for layer in (read_toml_document(machine.system_config, "system-config"),
                                 read_toml_document(Path(home) / "config.toml", "codex-config")) if layer is not None]
    managed = read_toml_document(machine.managed_config, "managed-config")
    unevaluated = tuple(label for label, paths in (("requirements", (machine.requirements,)),
                                                    ("managed-preferences", machine.managed_preferences))
                        if any(os.path.lexists(path) for path in paths))
    return Layers(tuple(below), (managed,) if managed is not None else (), unevaluated)


def effective_configuration(layers: Layers, overrides: Iterable[tuple[str, str]], *, managed: bool = True) -> dict[str, object]:
    """The merged configuration a session with these overrides sees: system, user, the command line, then the managed layer."""
    return merge_layers([*layers.below, cli_layer(overrides), *(layers.above if managed else ())])


# Plan ------------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchPlan:
    """Everything a launch consumes that is not a file the home holds: the executable, the home, the working directory, the model,
    the profile name and the ``-c`` overrides in argument order, with the frozen environment."""

    codex: str
    home: str
    export: str
    model: str
    effort: str
    profile: str
    overrides: tuple[tuple[str, str], ...]
    environment: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        if not os.path.isabs(self.codex) or not os.path.isabs(self.home) or not os.path.isabs(self.export):
            raise LaunchRefused(LaunchReason.PLAN_INVALID, "the executable, home and working directory are absolute paths")
        if any(PLAIN_NAME.fullmatch(value) is None for value in (self.model, self.effort, self.profile)):
            raise LaunchRefused(LaunchReason.PLAN_INVALID, "the model, effort and profile are plain names")

    def argv(self, prompt: str | None = None) -> list[str]:
        """The subprocess argument vector (never a shell string): a fresh dedicated session, strict about unknown configuration,
        in the export, with the overrides in order. ``prompt`` is the one positional argument; it cannot start with ``-`` or be a
        single word, which Codex (as of 0.162.0) could read as an option or a subcommand."""
        argv = [self.codex, "--no-daemon", "--strict-config", "-C", self.export, "-m", self.model]
        for assignment in self.assignments:
            argv += ["-c", assignment]
        if prompt is not None:
            if (not prompt or len(prompt) > MAX_PROMPT_CHARACTERS or prompt.startswith("-") or "\0" in prompt or
                    not any(character.isspace() for character in prompt)):
                raise LaunchRefused(LaunchReason.PLAN_INVALID, "the launch prompt must be several words and cannot start with '-'")
            argv.append(prompt)
        return argv

    def projection(self) -> dict[str, object]:
        return {"codex": self.codex, "home": self.home, "export": self.export, "model": self.model, "effort": self.effort,
                "profile": self.profile, "overrides": [list(item) for item in self.overrides],
                "environment": dict(self.environment)}

    @property
    def assignments(self) -> list[str]:
        """The overrides as the ``key=TOML-value`` texts that follow ``-c``, in order: the one vector a session starts with and a
        probe of the session is made with."""
        return [f"{key}={text}" for key, text in self.overrides]

    @property
    def digest(self) -> str:
        return record_digest(self.projection())

    @property
    def environment_map(self) -> dict[str, str]:
        return dict(self.environment)

    def overlay(self) -> dict[str, object]:
        """The table the overrides build: what this launch asks Codex to apply."""
        return cli_layer(self.overrides)


def _definitions(table: object) -> dict[str, dict]:
    """The MCP servers that have a transport. A name with only ``enabled`` is a fragment, not a server."""
    if not isinstance(table, dict):
        return {}
    return {name: server for name, server in table.items()
            if isinstance(server, dict) and ("command" in server or "url" in server)}


def build_plan(*, codex: Path | str, home: Path, export: Path, model: str, effort: str, config: str, layers: Layers) -> LaunchPlan:
    """The plan for the generated ``config``: its tables as overrides, one for each inherited MCP server (disabled by exact
    name, since an empty ``mcp_servers`` table clears nothing), and the trust of this export."""
    export = real_path(export)
    profile = containment.selected_profile(config)
    document = tomllib.loads(config)
    environment = dict(document["shell_environment_policy"]["set"])
    inherited = merge_layers([*layers.below, *layers.above])
    servers = sorted(_definitions(inherited.get("mcp_servers")))
    overlay: dict[str, object] = dict(document)
    if servers:
        overlay["mcp_servers"] = {name: {"enabled": False} for name in servers}
    overlay["projects"] = {str(export): {"trust_level": "trusted"}}
    overrides = (("model_reasoning_effort", toml_text(effort)), *((key, toml_text(value)) for key, value in sorted(overlay.items())))
    return LaunchPlan(str(codex), str(home), str(export), model, effort, profile, overrides, tuple(sorted(environment.items())))


def load_plan(work: Path) -> LaunchPlan:
    """The plan admission froze. A missing or altered file is an ``InventoryRefused``: the recheck cannot be made."""
    path = Path(work) / PLAN_FILE
    if not path.is_file():
        raise InventoryRefused(InventoryReason.UNREADABLE, f"{PLAN_LABEL}: the launch plan is missing")
    try:
        return make(LaunchPlan, load(path), "launch plan", overrides=lambda raw: tuple((key, text) for key, text in raw),
                    environment=lambda raw: tuple(sorted((key, value) for key, value in raw.items())))
    except (OSError, ValueError, KeyError, TypeError, ContainmentError, AttributeError):
        raise InventoryRefused(InventoryReason.UNPARSEABLE, f"{PLAN_LABEL}: the launch plan cannot be read") from None


# Effective settings ----------------------------------------------------------------------------------------------------------


def _table(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _feature(features: object, name: str) -> bool | None:
    """Whether a feature is on, from either of its two shapes: a bool, or a table whose ``enabled`` is one."""
    value = _table(features).get(name)
    if isinstance(value, dict):
        value = value.get("enabled")
    return value if isinstance(value, bool) else None


def _wild(pattern: str, name: str) -> bool:
    expression = "".join(".*" if character == "*" else "." if character == "?" else re.escape(character) for character in pattern)
    return re.fullmatch(expression, name, re.IGNORECASE | re.DOTALL) is not None


def shell_environment(policy: Mapping[str, object]) -> dict[str, str]:
    """The environment of a command started with ``policy`` from any parent environment, in Codex's order (as of Codex 0.162.0).
    With ``inherit`` set to ``none`` the start is empty, so default excludes and ``exclude`` have nothing to remove, ``set`` adds
    every entry any layer gave, and ``include_only`` (case-insensitive globs) keeps what matches. The native identity variables
    Codex adds afterwards are not included."""
    if policy.get("inherit") != "none":
        raise LaunchRefused(LaunchReason.NOT_EFFECTIVE, "the environment is inherited", ["shell_environment_policy.inherit"])
    environment = {str(key): str(value) for key, value in _table(policy.get("set")).items()}
    include = policy.get("include_only") or []
    if include:
        environment = {key: value for key, value in environment.items() if any(_wild(str(pattern), key) for pattern in include)}
    return environment


def trust_level(projects: object, export: str) -> str | None:
    """The trust of ``export`` in a merged ``projects`` table: its resolved spelling first, then as given. Other projects'
    entries never matter. A repository-root fallback (as of Codex 0.162.0) is not modelled: the launch gives the export its own entry."""
    table = _table(projects)
    for key in dict.fromkeys((os.path.realpath(export), export)):
        entry = table.get(key)
        if isinstance(entry, dict) and isinstance(entry.get("trust_level"), str):
            return entry["trust_level"]
    return None


def faults(effective: Mapping[str, object], plan: LaunchPlan) -> list[str]:
    """The required settings the merged configuration does not have, as fixed names. Every one is checked against its own
    required value, not against the overrides, so a setting the overrides forgot is also found."""
    wrong: list[str] = []
    expected = plan.overlay()
    if effective.get("default_permissions") != plan.profile:
        wrong.append("default_permissions")
    profile = _table(_table(effective.get("permissions")).get(plan.profile))
    if profile != _table(_table(expected.get("permissions")).get(plan.profile)) or "deny" not in _table(profile.get("filesystem")).values():
        wrong.append("permissions")
    if effective.get("approval_policy") != "never":
        wrong.append("approval_policy")
    if effective.get("web_search") != "disabled":
        wrong.append("web_search")
    if effective.get("allow_login_shell") is not False:
        wrong.append("allow_login_shell")
    if effective.get("notify"):
        wrong.append("notify")
    if effective.get("project_root_markers") != []:
        wrong.append("project_root_markers")  # Codex (as of 0.162.0) would look for project files in the ancestors of the export
    skills = _table(effective.get("skills"))
    if skills.get("include_instructions") is not False:
        wrong.append("skills.include_instructions")
    if _table(skills.get("bundled")).get("enabled") is not False:
        wrong.append("skills.bundled")
    wrong += [f"features.{name}" for name in containment.CLOSED_FEATURES if _feature(effective.get("features"), name) is not False]
    memories = _table(effective.get("memories"))
    wrong += [f"memories.{name}" for name in containment.MEMORY_SWITCHES if memories.get(name) is not False]
    if any(server.get("enabled", True) is not False for server in _definitions(effective.get("mcp_servers")).values()):
        wrong.append("mcp_servers")
    policy = _table(effective.get("shell_environment_policy"))
    if policy.get("experimental_use_profile") is not False:
        wrong.append("shell_environment_policy.experimental_use_profile")
    if "filters" in policy:
        wrong.append("shell_environment_policy.filters")
    try:
        if shell_environment(policy) != plan.environment_map or policy.get("include_only") != sorted(plan.environment_map):
            wrong.append("shell_environment_policy.set")
    except LaunchRefused as error:
        wrong += error.detail
    if trust_level(effective.get("projects"), plan.export) != "trusted":
        wrong.append("projects")
    if effective.get("model_reasoning_effort") != plan.effort:
        wrong.append("model_reasoning_effort")
    if effective.get("profile") is not None:
        wrong.append("profile")  # Codex 0.162.0 refuses to start with the legacy profile selector
    return sorted(set(wrong))


def verify(layers: Layers, plan: LaunchPlan) -> None:
    """Refuse a launch whose configuration would not hold. Policy this module cannot evaluate refuses; a profile name an inherited
    layer already defines refuses; a required setting that is not in effect refuses, as managed when it holds without the managed
    layer and fails with it. Nothing is ever widened to make a launch succeed."""
    if layers.unevaluated:
        raise LaunchRefused(LaunchReason.REQUIREMENTS_PRESENT, "managed policy is installed that the launch does not evaluate",
                            layers.unevaluated)
    if any(plan.profile in _table(layer.get("permissions")) for layer in (*layers.below, *layers.above)):
        raise LaunchRefused(LaunchReason.PROFILE_COLLISION, "an inherited configuration defines the profile name", ["permissions"])
    own = faults(effective_configuration(layers, plan.overrides, managed=False), plan)
    if own:
        raise LaunchRefused(LaunchReason.NOT_EFFECTIVE, "a required setting is not in effect", own)
    defeated = faults(effective_configuration(layers, plan.overrides), plan)
    if defeated:
        raise LaunchRefused(LaunchReason.MANAGED_OVERRIDE, "a managed layer defeats a required setting", defeated)


def project(effective: Mapping[str, object], plan: LaunchPlan) -> dict[str, object]:
    """What a session consumes from the merged configuration, reduced to settings: the selected profile, whether each closed
    feature is on, the notify command, the memory switches, which MCP servers are on, this export's trust, and whether the
    environment is the frozen one. Other projects' trust, a memory that is off, a server that is off and a feature outside the
    closed list stay out (the files that set those are inventoried on their own), which is the point."""
    servers = _definitions(effective.get("mcp_servers"))
    memories = _table(effective.get("memories"))
    environment = _safe_environment(effective)
    return {
        "profile": effective.get("default_permissions"), "permissions": _table(effective.get("permissions")).get(plan.profile),
        "approval_policy": effective.get("approval_policy"), "web_search": effective.get("web_search"),
        "allow_login_shell": effective.get("allow_login_shell"), "notify": effective.get("notify"),
        "project_root_markers": effective.get("project_root_markers"),
        "skills": {"include_instructions": _table(effective.get("skills")).get("include_instructions"),
                   "bundled": _table(_table(effective.get("skills")).get("bundled")).get("enabled")},
        "closed_features": {name: _feature(effective.get("features"), name) for name in containment.CLOSED_FEATURES},
        "memories": {name: memories.get(name) for name in containment.MEMORY_SWITCHES},
        "mcp_servers_on": sorted(name for name, server in servers.items() if server.get("enabled", True) is not False),
        "trust": trust_level(effective.get("projects"), plan.export), "effort": effective.get("model_reasoning_effort"),
        "environment_names": None if environment is None else sorted(environment),
        "environment_is_frozen": environment == plan.environment_map,
    }


def _safe_environment(effective: Mapping[str, object]) -> dict[str, str] | None:
    try:
        return shell_environment(_table(effective.get("shell_environment_policy")))
    except LaunchRefused:
        return None


# Inventory -------------------------------------------------------------------------------------------------------------------


def launch_entries(*, codex: Path, home: Path, plan_file: Path, plan: LaunchPlan, machine: Machine) -> tuple[InventoryEntry, ...]:
    """The files a launch under this plan consumes. Unlike a whole-file inventory it leaves out what the plan neutralizes
    (``NEUTRALIZED_KEYS``: other projects' trust, memory, MCP definitions, the skills switches and the project root markers: see
    ``project``), and it reads the contents of the instruction files and the execution-policy rules, not those of skills."""
    home = Path(home)
    kept = tuple(key for key in CODEX_HASHED_KEYS if key not in NEUTRALIZED_KEYS)
    return (
        InventoryEntry("codex-executable", Path(codex), InventoryKind.EXECUTABLE),
        InventoryEntry("codex-config", home / "config.toml", InventoryKind.KEYS, kept),
        InventoryEntry("codex-hooks", home / "hooks.json", InventoryKind.KEYS, ("hooks",)),
        InventoryEntry("agents-md", home / "AGENTS.md", InventoryKind.FILE),
        InventoryEntry("agents-override-md", home / "AGENTS.override.md", InventoryKind.FILE),
        # Skills are not inputs: the plan sets ``skills.include_instructions`` and ``skills.bundled.enabled`` off, the effective
        # projection records both, and no input of the run holds a skill mention (``containment.mention_token``), so no skill file,
        # in the home, the user's agents directory or the administrator's directory, reaches the run agent; reading a skills tree,
        # which can hold thousands of files, before every spawn would only be cost.
        # Execution-policy rules are: Codex 0.162.0 reads the direct ``*.rules`` files of ``rules/`` in the user layer and the system
        # layer (``codex-rs/core/src/exec_policy.rs``, ``load_exec_policy``, ``collect_policy_files``), and a ``forbidden`` or
        # ``prompt`` rule there changes which commands the agent may run. Only those files are listed, by name and bytes. A project
        # layer's rules are in the export's ``.codex``, which is listed below.
        InventoryEntry("user-rules", home / RULES_DIR, InventoryKind.RULES),
        InventoryEntry("system-rules", machine.system_config.parent / RULES_DIR, InventoryKind.RULES),
        InventoryEntry("dotenv", home / ".env", InventoryKind.ABSENT),
        InventoryEntry("system-config", machine.system_config, InventoryKind.KEYS, kept),
        InventoryEntry("managed-config", machine.managed_config, InventoryKind.KEYS, kept),
        InventoryEntry("managed-requirements", machine.requirements, InventoryKind.ABSENT),
        *(InventoryEntry(f"managed-preferences-{index}", path, InventoryKind.ABSENT) for index, path in enumerate(machine.managed_preferences)),
        InventoryEntry("export-project-config", Path(plan.export) / ".codex", InventoryKind.ABSENT),
        InventoryEntry(PLAN_LABEL, plan_file, InventoryKind.FILE),
    )


def referenced_files(effective: Mapping[str, object], home: Path) -> tuple[InventoryEntry, ...]:
    """An entry for each instruction or catalog file the effective configuration names. A relative path is read from the home, where
    Codex (as of 0.162.0) resolves paths of its own configuration file."""
    found = []
    for key in FILE_VALUED_KEYS:
        value = effective.get(key)
        if type(value) is str and value:
            found.append(InventoryEntry(f"config-file-{key}", Path(value) if os.path.isabs(value) else Path(home) / value, InventoryKind.FILE))
    return tuple(found)


@dataclass(frozen=True)
class Launcher:
    """Admission's two uses of the launch: build and check the plan once, and read the launch inventory again at every recheck
    from the plan that was frozen."""

    machine: Machine

    def prepare(self, *, codex: Path | str, home: Path, work: Path, export: Path, model: str, effort: str, config: str) -> LaunchPlan:
        """Build the plan for ``config``, verify the configuration it yields, and save it in ``work`` once."""
        layers = read_layers(home, self.machine)
        plan = build_plan(codex=codex, home=home, export=export, model=model, effort=effort, config=config, layers=layers)
        verify(layers, plan)
        write_once(Path(work) / PLAN_FILE, json_bytes(plan.projection()))
        return plan

    def inventory(self, *, codex: Path, home: Path, work: Path) -> Inventory:
        """The inventory of what the frozen plan consumes, with the effective projection computed from the files as they are now."""
        plan = load_plan(work)
        layers = read_layers(home, self.machine)
        effective = effective_configuration(layers, plan.overrides)
        projection = project(effective, plan)
        entries = launch_entries(codex=Path(codex), home=home, plan_file=Path(work) / PLAN_FILE, plan=plan, machine=self.machine)
        return configuration_inventory((*entries, *referenced_files(effective, Path(home))),
                                       derived=[derived_fact(EFFECTIVE_LABEL, projection)])


# Launch script ---------------------------------------------------------------------------------------------------------------


def launch_script(plan: LaunchPlan, prompt: str, *, stop_paths: Sequence[Path],
                  pins: Sequence[tuple[str, str]]) -> str:
    """A script that replaces itself with the session: ``CODEX_HOME`` is the bound home, every other variable is the pane's own.
    Typing this file's path into the pane keeps a long, multi-line prompt out of the shell's input."""
    command = ["/usr/bin/env", f"CODEX_HOME={plan.home}", *plan.argv(prompt)]
    # A pasted command can wait in the terminal. Check its pinned inputs there,
    # then check cancellation again after hashing the executables.
    checks = []
    for name, expected in pins:
        file = shlex.quote(name)
        if name == plan.codex:
            checks.append(f"[ -x {file} ] || exit 1\n")
        checks.append(f"[ -f {file} ] && [ ! -L {file} ] || exit 1\n")
        checks.append(f"actual=$(/usr/bin/shasum -a 256 < {file}) || exit 1\n")
        checks.append(f'[ "$actual" = {shlex.quote(expected + "  -")} ] || exit 1\n')
    for path in stop_paths:
        quoted = shlex.quote(str(path))
        checks.append(f"if [ -e {quoted} ] || [ -L {quoted} ]; then exit 1; fi\n")
    return "#!/bin/sh\n" + "".join(checks) + "exec " + " ".join(shlex.quote(part) for part in command) + "\n"


def write_launch_script(work: Path, plan: LaunchPlan, prompt: str, *, stop_paths: Sequence[Path],
                        pins: Sequence[tuple[str, str]]) -> Path:
    path = Path(work) / SCRIPT_FILE
    write_once(path, launch_script(plan, prompt, stop_paths=stop_paths, pins=pins).encode(), mode=0o700)
    return path


# The pane --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Pane:
    """One terminal pane as the terminal reports it now: its tab, its place in the layout in cells, its tty and the process
    in the foreground of that tty."""

    pane_id: str
    tab_id: str
    left: int
    top: int
    tty: str
    process: ProcessIdentity | None


class Terminal(Protocol):
    """The terminal the launcher types into. Nothing is cached: every call asks the terminal."""

    def panes(self) -> Sequence[Pane]: ...

    def idle(self, pane: Pane) -> bool:
        """True only when no model turn is running, no dialog is open and the input is empty."""

    def shell_ready(self, pane: Pane) -> bool:
        """True when a shell prompt is showing and accepts a command."""

    def send_line(self, pane: Pane, text: str) -> None: ...


def bottom_left(panes: Iterable[Pane], tab_id: str) -> Pane:
    """The pane at the bottom of the leftmost column of a tab, found from the layout as it is now. Fewer or more than one candidate
    is a refusal: the launcher never guesses between panes."""
    candidates = [pane for pane in panes if pane.tab_id == tab_id]
    if not candidates:
        raise LaunchRefused(LaunchReason.PANE_UNRESOLVED, "the tab has no pane")
    leftmost = min(pane.left for pane in candidates)
    column = [pane for pane in candidates if pane.left == leftmost]
    lowest = max(pane.top for pane in column)
    chosen = [pane for pane in column if pane.top == lowest]
    if len(chosen) != 1:
        raise LaunchRefused(LaunchReason.PANE_UNRESOLVED, "the layout does not name one bottom-left pane")
    return chosen[0]


@dataclass(frozen=True)
class Relaunched:
    pane_id: str
    tty: str
    previous: ProcessIdentity


def relaunch(terminal: Terminal, *, tab_id: str, expect: ProcessIdentity, script: Path, wait_seconds: float = 60.0,
             poll_seconds: float = 0.5, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
             reader: Callable[[int], ProcessState | None] = process_state,
             holder: Callable[[int], ProcessIdentity | None] = process_holder) -> Relaunched:
    """Replace the idle session in the bottom-left pane of ``tab_id`` with the launch in ``script``.

    The pane is resolved from the live layout; its foreground process must be exactly ``expect`` (the idle session the
    supervisor was told about) and the terminal must report it idle. Then ``/quit`` is sent once, which Codex 0.162.0
    handles locally without a model turn (``codex-rs/tui/src/chatwidget/slash_dispatch.rs``, ``SlashCommand::Quit``), the exact
    process is waited out, a shell is waited for, and the script is run in the same pane. A pane that is busy, changed, ambiguous
    or slow is left alone: nothing is killed, nothing is sent twice, and every refusal from the first send on carries ``quit_sent``,
    because a terminal that fails a send may already have delivered part of it.
    """
    pane = bottom_left(terminal.panes(), tab_id)
    if pane.process != expect:
        raise LaunchRefused(LaunchReason.PANE_NOT_EXPECTED, "the pane's foreground process is not the stated session")
    if not terminal.idle(pane):
        raise LaunchRefused(LaunchReason.PANE_BUSY, "the session in the pane is not idle")
    if bottom_left(terminal.panes(), tab_id) != pane:
        raise LaunchRefused(LaunchReason.PANE_CHANGED, "the layout changed while the pane was checked")
    try:
        terminal.send_line(pane, "/quit")
        deadline = clock() + wait_seconds
        while is_live(expect, reader, holder):
            if clock() > deadline:
                raise LaunchRefused(LaunchReason.QUIT_TIMEOUT, "the session did not exit")
            sleep(poll_seconds)
        while not terminal.shell_ready(pane):
            if clock() > deadline:
                raise LaunchRefused(LaunchReason.SHELL_TIMEOUT, "no shell returned after the session exited")
            sleep(poll_seconds)
        terminal.send_line(pane, f"/bin/sh {shlex.quote(str(script))}")
    except LaunchRefused as error:  # from the first send on, typing may have happened, whatever the terminal reports afterwards
        raise LaunchRefused(error.reason, str(error), ("quit_sent", *error.detail)) from None
    return Relaunched(pane.pane_id, pane.tty, expect)


# The real terminal -----------------------------------------------------------------------------------------------------------

SHELLS = frozenset(("sh", "bash", "zsh", "fish"))
TERMINAL_TIMEOUT_SECONDS = 30.0  # chosen: how long one terminal or process-table command may take
PASTE_SETTLE_SECONDS = 1.5  # chosen: the pause after pasted text before the Enter key, as the supervisor's own procedure waits
# What a Codex 0.162.0 screen shows when it is idle, busy or asking: the markers the supervisor's watcher (``wait-codex.py``) reads.
IDLE_MARKER = "Ask Codex to do anything"
BUSY_MARKERS = ("Working", "Pursuing goal", "esc to interrupt")
MENU = re.compile(r"› 1\.")


def screen_is_idle(lines: Sequence[str]) -> bool:
    """True when the screen shows the empty input of an idle session: the placeholder, no sign of work and no numbered choice."""
    screen = "\n".join(lines)
    return IDLE_MARKER in screen and not any(marker.casefold() in screen.casefold() for marker in BUSY_MARKERS) and MENU.search(screen) is None


def terminal_environment() -> dict[str, str]:
    """This process's environment with the terminal socket that takes changes. A WezTerm server can keep the socket its panes inherit
    for questions and refuse to type there; it then has a second socket beside it, whose name ends in ``.control`` and which answers
    questions as well. It is looked for at each command, because the server can restart with or without one."""
    environment = dict(os.environ)
    inherited = environment.get("WEZTERM_UNIX_SOCKET")
    if inherited and os.path.exists(inherited + ".control"):
        environment["WEZTERM_UNIX_SOCKET"] = inherited + ".control"
    return environment


def _terminal_run(argv: Sequence[str], input: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return capture_command(list(argv), timeout_seconds=TERMINAL_TIMEOUT_SECONDS, env={**terminal_environment(), "LC_ALL": "C"}, input=input,
                           output_limit=4 * 1024 * 1024)


class WezTermTerminal:
    """The ``Terminal`` the launcher types into, through WezTerm's command line (``wezterm cli list|get-text|send-text``; the list
    fields are those of ``CliListResultItem`` in the WezTerm source at commit 4fbd6b8e90e2; WezTerm 20260905-195314-b99b1ca2 lists,
    reads and types as this class expects). Nothing is cached. The foreground process of a pane is the
    leader of its tty's foreground process group, from the process table, never from the screen. Every command is bounded and
    reaped; any failure, or any answer of a shape not expected, is a ``LaunchRefused`` and nothing is typed."""

    def __init__(self, *, wezterm: str = "wezterm", run: Callable[..., subprocess.CompletedProcess[bytes]] = _terminal_run,
                 reader: Callable[[int], ProcessState | None] = process_state, sleep: Callable[[float], None] = time.sleep) -> None:
        self._wezterm, self._run, self._reader, self._sleep = wezterm, run, reader, sleep

    def _ask(self, argv: Sequence[str], input: bytes | None = None) -> str:
        try:
            done = self._run(argv, input=input)
        except (OSError, ValueError, ContainmentError, subprocess.SubprocessError):
            raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "a terminal command could not be run") from None
        if done.returncode != 0:
            raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "a terminal command failed")
        try:
            return done.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "a terminal command answered in an unknown encoding") from None

    def _leader(self, tty: str) -> int | None:
        """The pid leading the foreground process group of ``tty``, when exactly that process is in the table. ``ps -t TTY -o pid=,tpgid=``
        lists a row for each process on the tty, every row with the id of the tty's foreground group (checked on macOS 26.7.1, Darwin 25.6.0)."""
        if not re.fullmatch(r"/dev/tty[A-Za-z0-9]+", tty):
            return None
        rows = []
        for line in self._ask(["ps", "-t", tty[len("/dev/"):], "-o", "pid=,tpgid="]).splitlines():
            columns = line.split()
            if len(columns) != 2 or not all(column.lstrip("-").isdigit() for column in columns):
                raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "the process table answered in an unknown shape")
            rows.append((int(columns[0]), int(columns[1])))
        groups = {group for _, group in rows}
        if len(groups) != 1 or not rows:
            return None
        (group,) = groups
        return group if group > 1 and any(pid == group for pid, _ in rows) else None

    def _identity(self, tty: str) -> ProcessIdentity | None:
        leader = self._leader(tty)
        try:
            state = self._reader(leader) if leader is not None else None
        except ContainmentError:
            return None
        return state.identity if state is not None else None

    def panes(self) -> list[Pane]:
        try:
            listed = json.loads(self._ask([self._wezterm, "cli", "list", "--format", "json"]))
        except ValueError:
            raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "the pane list is not JSON") from None
        if type(listed) is not list:
            raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "the pane list is not a list")
        found = []
        for item in listed:
            numbers = [item.get(name) if type(item) is dict else None for name in ("pane_id", "tab_id", "left_col", "top_row")]
            if any(type(number) is not int or isinstance(number, bool) for number in numbers):
                raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "a listed pane lacks its place")
            tty = item.get("tty_name")
            tty = tty if type(tty) is str else ""
            found.append(Pane(str(numbers[0]), str(numbers[1]), numbers[2], numbers[3], tty, self._identity(tty) if tty else None))
        return found

    def screen(self, pane: Pane) -> list[str]:
        return [line for line in self._ask([self._wezterm, "cli", "get-text", "--pane-id", pane.pane_id]).splitlines() if line.strip()][-8:]

    def idle(self, pane: Pane) -> bool:
        return screen_is_idle(self.screen(pane))

    def shell_ready(self, pane: Pane) -> bool:
        leader = self._leader(pane.tty)
        if leader is None:
            return False
        name = self._ask(["ps", "-p", str(leader), "-o", "comm="]).strip().lstrip("-")
        return Path(name).name in SHELLS

    def send_line(self, pane: Pane, text: str) -> None:
        """Paste ``text`` and, after a pause, press Enter once. A newline in ``text`` would press it early."""
        if not text or "\n" in text or "\r" in text or "\0" in text:
            raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "a line sent to a pane is one line")
        self._ask([self._wezterm, "cli", "send-text", "--pane-id", pane.pane_id], input=text.encode())
        self._sleep(PASTE_SETTLE_SECONDS)
        self._ask([self._wezterm, "cli", "send-text", "--pane-id", pane.pane_id, "--no-paste", "\r"])


def describe_pane(terminal: Terminal, tab_id: str) -> dict[str, object]:
    """What the launcher sees in the bottom-left pane of ``tab_id`` now, as plain data. It types nothing; the supervisor reads the
    process identity here to state the session it expects to replace."""
    pane = bottom_left(terminal.panes(), tab_id)
    return {"pane_id": pane.pane_id, "tab_id": pane.tab_id, "tty": pane.tty, "idle": terminal.idle(pane),
            "process": None if pane.process is None else asdict(pane.process)}


# The start message and the evidence note ---------------------------------------------------------------------------------------

# The interpreter the run agent runs the relay client with. The system's ``/usr/bin/python3`` is a shim that asks the developer-tools
# selector for the real one. Observed on macOS 26.7.1 (Darwin 25.6.0) with the command line tools package 26.6.0.0.1781586589
# (Python 3.9.6), under a profile this module's configuration generates and Codex 0.162.0's ``sandbox`` command: the shim ran and
# wrote ``couldn't create cache file ... (errno=Operation not permitted)`` to standard error, which would break the client's rule
# that its output is one JSON object; the command line tools' own interpreter wrote nothing. A later macOS or tools version may
# differ. Its framework sits under ``AGENT_PYTHON_ROOT``, which the binding must list among the runtime roots.
AGENT_PYTHON = "/Library/Developer/CommandLineTools/usr/bin/python3"
AGENT_PYTHON_ROOT = "/Library/Developer/CommandLineTools"
XCODE_SHIM = "/usr/bin/python3"
# The shim as a whole path: the tools' own interpreter (``AGENT_PYTHON``) ends in the same words after its root.
_SHIM_NAMED = re.compile(r"(?<![A-Za-z0-9_./-])" + re.escape(XCODE_SHIM) + r"(?![A-Za-z0-9_.-])")
NOTE_FILE = "brief-evidence-note.md"
MAX_NOTE_BYTES = 32 * 1024  # chosen: a summary of earlier runs, read by a model in its first turn
NOTE_HEADER = """# Evidence note for the frozen brief

This note sits beside the brief in your read-only view and is never changed. The brief cites files under `.loop/` as the
evidence for its mechanism. Those paths are references that the trusted controller keeps outside your sandbox: you cannot read
them, and you must not search for them or try to. The brief is unchanged and is the only instruction you follow. What comes
below summarizes what those references show, with no task transcript and no expected output.

"""


def evidence_note(body: str) -> bytes:
    """The note as bytes: the fixed header and the supervisor's summary, which must be bounded printable text."""
    if (type(body) is not str or not body.strip() or "\0" in body or not all(character.isprintable() or character in "\n\t" for character in body)):
        raise LaunchRefused(LaunchReason.NOTE_INVALID, "the evidence note is printable text")
    data = (NOTE_HEADER + body.strip() + "\n").encode("utf-8")
    if len(data) > MAX_NOTE_BYTES:
        raise LaunchRefused(LaunchReason.NOTE_INVALID, "the evidence note is too long")
    return data


def write_evidence_note(view: Path, body: str) -> tuple[Path, str]:
    """Put the note in the agent's read-only view once, read-only for everyone; returns its path and SHA-256. The brief file beside it
    is not touched."""
    data = evidence_note(body)
    path = Path(view) / NOTE_FILE
    return path, write_once(path, data, mode=0o444).sha256


# The ``exec`` programs of the long-request recipe. The run agent is told to write them and the check of the rollout
# (``control.BenchResearch.qualification_collected``) accepts them, so this is the one place that writes them. As of Codex 0.162.0 the
# ``exec`` tool is a freeform tool (grammar in ``codex-rs/core/src/tools/code_mode/execute_spec.rs``): the model's call is a
# ``custom_tool_call`` whose ``input`` is the whole text, the ``// @exec:`` first line included. Only the execution takes that line off
# (``parse_exec_source``, ``codex-rs/code-mode-protocol/src/description.rs``); ``handle_output_item_done``
# (``codex-rs/core/src/stream_events_utils.rs``) records the item it also dispatches, and the rollout keeps a ``CustomToolCall`` as it is
# (``should_persist_response_item``, ``codex-rs/rollout/src/policy.rs``). The first call's cell yields later than the wait of the
# ``exec_command`` it makes, because a cell yields a second after its time (``resolve_yield_timeout``,
# ``codex-rs/code-mode-runtime/src/service.rs``) and one that yielded first would show no running process; the polling call is built alike.
START_CELL_MS = 20000  # chosen: twice the wait below
START_WAIT_MS = 10000  # chosen: how long the first call waits for the client before it returns with the client still running
POLL_CELL_MS = 330000  # chosen: the wait below and half a minute
POLL_WAIT_MS = 300000  # chosen: the qualification answer is held about half a minute, and one poll waits up to five minutes for it
MAX_SESSION_NUMBER = 2**53 - 1  # the largest integer a JavaScript number holds exactly


def client_command(client: str) -> str:
    """The command that runs the relay client at ``client``, with the interpreter the agent runs it with. The exec tool hands the
    command to a shell, so each argument is shell-quoted: a work root may hold a space or an apostrophe."""
    return shlex.join([AGENT_PYTHON, "-I", "-B", str(client)])


def start_program(command: str) -> str:
    """The ``exec`` source that starts ``command`` and prints the result of that one call, unchanged. The result names a ``session_id``
    when the process is still running as the call returns."""
    return (f'// @exec: {{"yield_time_ms": {START_CELL_MS}}}\n'
            f'const r = await tools.exec_command({{cmd: {json.dumps(command)}, yield_time_ms: {START_WAIT_MS}}});\n'
            "text(JSON.stringify(r));")


def poll_program(session: int) -> str:
    """The ``exec`` source that polls the process of ``session`` and prints the result of that one call, unchanged. The session is
    written as digits: no other form of a number tells a reader of the program which process it polls."""
    if type(session) is not int or not 0 <= session <= MAX_SESSION_NUMBER:
        raise ValueError("a session number is a non-negative integer that a JavaScript literal holds exactly")
    return (f'// @exec: {{"yield_time_ms": {POLL_CELL_MS}}}\n'
            f'const r = await tools.write_stdin({{session_id: {session}, chars: "", yield_time_ms: {POLL_WAIT_MS}}});\n'
            "text(JSON.stringify(r));")


def qualification_start_program(client: str) -> str:
    """The ``exec`` source that starts the qualification request of the relay client at ``client``."""
    return start_program(f"{client_command(client)} qualify_session")


def is_recorded_program(recorded: object, program: str) -> bool:
    """Whether the ``input`` the rollout recorded for an ``exec`` call is ``program``, the whole of it. Space, tab and line breaks after
    the last statement are the one difference allowed: they do nothing, and the tool's grammar lets the text end in them."""
    return type(recorded) is str and recorded.rstrip(" \t\r\n") == program


def _fenced(program: str) -> str:
    return f"```\n{program}\n```"


def session_marker(run_id: str) -> str:
    """The first line of the start message, which a rollout of the launched session is recognized by."""
    return f"mdtools run {run_id}"


def start_message(*, run_id: str, objective: str, brief_view: str, note: str, note_sha256: str, export: str, scratch: str,
                  client: str, frozen_files: Sequence[str] = ()) -> str:
    """The run agent's first and only message. It carries the objective verbatim, where everything is, and the exact protocol of the
    relay client; nobody types to the session after it. The client is run with ``AGENT_PYTHON`` and never with the system shim.

    The recipe for collecting a long answer is written from Codex 0.162.0's code-mode and unified-exec tool descriptions
    (``codex-rs/code-mode-protocol/src/description.rs``: the ``exec`` tool runs JavaScript, a ``// @exec:`` first line sets its yield
    time, ``wait`` returns a cell's completion as the output of its own call; ``codex-rs/core/src/tools/handlers/shell_spec.rs``:
    ``exec_command`` and ``write_stdin`` return ``exit_code`` or ``session_id``). Its programs are the ones above, so the agent is told
    exactly the text the relay's check compares the recorded source with; for ``qualify_session`` the whole start program is given. It
    has not been run against a live session: the relay's qualification request is the check, and it stops the run before anything is
    submitted or spent when the rollout does not show that start program leaving the client running and a later call, with the poll
    program of that session, printing the answer in the form the native proof reads."""
    stops = "|".join(STOP_REASONS)
    run = client_command(client)
    if frozen_files:
        if any(not re.fullmatch(r"[a-zA-Z0-9_./-]+", name) or name.startswith(("-", "/")) or ".." in name.split("/")
               for name in frozen_files):
            raise LaunchRefused(LaunchReason.MESSAGE_INVALID, "invalid checkpoint paths")
        location = "with the frozen candidate already applied"
        work = ("The exact candidate is already in the export. Do not edit any file. Run the brief's acceptance tests "
                "and the product checks with one Cargo job at a time.")
        submit = "Send submit once with these unchanged files in this order: " + " ".join(frozen_files)
    else:
        location = "where you edit the files the brief allows"
        work = ("Implement the brief in the export. Edit only the files it allows. Run its acceptance tests and the "
                "product's checks with one Cargo job at a time.")
        submit = "Send submit once, naming every file you changed."
    message = f"""{session_marker(run_id)}

You are the run agent for one frozen research brief. Apply that brief to the product export and do nothing else. A trusted controller outside your sandbox checks and evaluates what you submit; you reach it only through the relay client below. No one will type to you after this message.

Files
  Brief (read only): {brief_view}
  Evidence note for the brief (read only, SHA-256 {note_sha256}): {note}
    The brief and the note name files under .loop/. Those are the controller's own references. Your sandbox cannot read them; do not look for them.
  Product export, {location}: {export}
  Scratch, where you may write: {scratch}

The Goal
  Create the native Goal with create_goal. Its objective is exactly this text, one line, with no token budget:
{objective}
  Then call get_goal. Its response, a JSON object {{"goal": {{...}}}} whose threadId is this thread, is a Goal reading.

The relay client
  Every request to the controller is one run of the client, with this interpreter and no other:
    {run} preflight_start --reading <file>
    {run} preflight_finish --reading <file>
    {run} qualify_session
    {run} register --reading <file>
    {run} advance --reading <file>
    {run} finish_evaluation --reading <file>
    {run} submit --root {export} <repository-relative file>...
    {run} stop --reason {stops}
  <file> holds a Goal reading saved unchanged in scratch. Take a fresh reading and save it in a new file, in a step of its own, before each request that needs one.
  For every request:
  - Send one request at a time. After a request has printed its final output, never send it again.
  - Never read, list or write the relay's inbox or replies directories by hand.
  - If a request is refused, do not send it again and do not work around it. Send stop with the closest reason, then end your work.
  The output is one JSON object. In it, detail.finished says whether the evaluation schedule is complete.

How to run the client
  The controller reads each answer from the output of an `exec` call and from nothing else. Run every request in `exec` calls, as follows. A `wait` call's output is not read: never collect an answer with `wait` alone, and never start the client again to get an answer again.
  Each `exec` source below is the text between its fences, written with no indentation and with no other text before or after it, not even a comment.
  1. Start the request with one `exec` call whose source is this, with the client command for the request in place of the text in angle brackets:
{_fenced(start_program("<the client command>"))}
     Do not pipe, redirect, wrap or echo the client command, and print nothing else in the call.
  2. If the printed result has an exit_code, that is the final output. If it has a session_id instead, the client is still running: collect the same process with another `exec` call, whose source is this, with that session_id written as digits in place of the number 0:
{_fenced(poll_program(0))}
     Repeat that call until the printed result has an exit_code. The last one holds the final output.
  3. The controller checks the `exec` calls of qualify_session against their programs, character for character. Start qualify_session with exactly this source, and collect it with the source of step 2:
{_fenced(qualification_start_program(client))}

Order of work
  1. Create the Goal and save a Goal reading. While this first turn is still running, send preflight_start with that reading. Then end the turn with the Goal active and send nothing else: Codex re-enters the active Goal by itself.
  2. In the automatic turn that follows, save a fresh reading and send preflight_finish.
  3. Send qualify_session once. It runs a fixed list of operations in your sandbox and answers about half a minute later, so its answer arrives after the first `exec` call has returned with a session_id: start and collect it as step 3 of "How to run the client" says. The controller refuses everything that follows, and stops the run, unless the first `exec` call had exactly that start source and showed the client still running, and a later `exec` call had exactly the step 2 source for that same session_id and printed the answer.
  4. {work}
  5. {submit}
     Then send register once with a fresh reading. Collect its registration receipt through exec in this same automatic turn. Do not start product checks or trials until you have this receipt.
  6. Send advance once, with a fresh reading.
  7. While finished is false, send finish_evaluation with a fresh reading.
  8. When finished is true, send nothing more and end your work.
  If the brief cannot be applied exactly, send stop with the closest reason instead of changing its wording.
"""
    if _SHIM_NAMED.search(message) or "\0" in message or len(message) > MAX_PROMPT_CHARACTERS:
        raise LaunchRefused(LaunchReason.MESSAGE_INVALID, "the start message names the system interpreter shim or is out of bounds")
    if containment.mention_token(message):  # the objective, the note and every path in it are checked here, as one text
        raise LaunchRefused(LaunchReason.MESSAGE_INVALID, "the start message holds a token Codex reads as a skill mention")
    return message


# Finding the session --------------------------------------------------------------------------------------------------------

SESSION_SKEW_SECONDS = 5.0  # chosen: the gap a clock reading and a file's own stamps may have
MAX_ROLLOUT_LINE_BYTES = 4 << 20  # chosen: a session's header carries the base instructions, some tens of kilobytes
MAX_ROLLOUT_SCAN_BYTES = 16 << 20  # chosen: how far into a candidate the first user message is looked for
MAX_SESSION_DAYS = 8  # chosen: days of the sessions tree one search looks into
# As of Codex 0.162.0 (``codex-rs/rollout/src/rollout_file_name.rs``, ``recorder.rs``): ``sessions/YYYY/MM/DD/rollout-<local time>-
# <thread uuid>.jsonl``, the directory and the name stamped from the local clock; the first line is a ``session_meta`` whose own stamp
# is UTC. A name with a second id after an underscore is a reverted thread's, and a ``.zst`` suffix a cold one: neither is fresh.
ROLLOUT_NAME = re.compile(r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl")


@dataclass(frozen=True)
class Session:
    thread_id: str
    rollout: Path
    created_at: str
    cli_version: str


def _utc_seconds(text: object) -> float | None:
    if type(text) is not str:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _local_days(first: float, last: float) -> list[tuple[str, str, str]]:
    days: list[tuple[str, str, str]] = []
    moment = first
    while len(days) < MAX_SESSION_DAYS:
        local = time.localtime(moment)
        day = (f"{local.tm_year:04d}", f"{local.tm_mon:02d}", f"{local.tm_mday:02d}")
        if day not in days:
            days.append(day)
        if moment >= last:
            break
        moment = min(moment + 86400, last)
    return days


def _user_texts(line: object) -> list[str]:
    """The text of a user message in a rollout line, from either of the two forms Codex 0.162.0 writes for it."""
    payload = line.get("payload") if type(line) is dict else None
    if type(payload) is not dict:
        return []
    kind = line.get("type")
    if kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
        content = payload.get("content")
        return [part["text"] for part in content if type(part) is dict and type(part.get("text")) is str] if type(content) is list else []
    if kind == "event_msg" and payload.get("type") == "user_message" and type(payload.get("message")) is str:
        return [payload["message"]]
    return []


def _owned_by(path: Path, thread: str, export: str, markers: Sequence[str], launched_at: float, now: float, version: str) -> str | None:
    """The session's creation stamp when ``path`` is the rollout of the session launched for ``export``: its first line is the
    ``session_meta`` of exactly this thread, a root thread (no fork, no parent, no spawned-child source) written by this Codex
    version for this working directory after the launch began, and a user message of the session holds every marker. None otherwise."""
    try:
        descriptor, _ = open_regular(path)
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            seen, created = 0, None
            while raw := handle.readline(MAX_ROLLOUT_LINE_BYTES + 1):  # a line is read no further than one byte past its bound
                seen += len(raw)
                if len(raw) > MAX_ROLLOUT_LINE_BYTES or seen > MAX_ROLLOUT_SCAN_BYTES:
                    return None
                if not raw.strip():
                    continue
                try:
                    line = json.loads(raw)
                except (ValueError, RecursionError):
                    return None
                if created is None:
                    payload = line.get("payload") if type(line) is dict and line.get("type") == "session_meta" else None
                    if type(payload) is not dict or payload.get("id") != thread or payload.get("session_id", thread) != thread:
                        return None
                    stamped, cwd = _utc_seconds(payload.get("timestamp")), payload.get("cwd")
                    if (payload.get("forked_from_id") is not None or payload.get("parent_thread_id") is not None or
                            type(payload.get("source")) is not str or payload.get("cli_version") != version or
                            type(cwd) is not str or os.path.realpath(cwd) != export or stamped is None or
                            not launched_at - SESSION_SKEW_SECONDS <= stamped <= now + SESSION_SKEW_SECONDS):
                        return None
                    created = payload["timestamp"]
                elif type(line) is dict and any(all(marker in text for marker in markers) for text in _user_texts(line)):
                    return created
    except (OSError, ValueError):
        return None
    return None


def find_session(*, codex_home: Path, export: Path, markers: Sequence[str], launched_at: float, now: float,
                 version: str = containment.CODEX_VERSION) -> Session:
    """The one fresh rollout under ``codex_home`` that belongs to the session launched for ``export``, or a refusal.

    Another session's rollout cannot be taken for it: a candidate must lie in a real (not linked) day directory of the home's own
    ``sessions`` tree, carry a plain current-format name, have been written since the launch began, name this thread in its
    ``session_meta`` as a root thread of this Codex version and of this export, and hold the launch message's markers in a user
    message. Two candidates are ambiguous and none is chosen. No candidate yet is ``SESSION_NOT_FOUND``, which a caller may retry.
    """
    home, export_real = Path(os.path.realpath(codex_home)), os.path.realpath(export)
    sessions = home / "sessions"
    if not markers or any(not marker for marker in markers):
        raise LaunchRefused(LaunchReason.SESSION_NOT_FOUND, "no marker names the session")
    found: dict[str, Session] = {}
    for year, month, day in _local_days(launched_at - SESSION_SKEW_SECONDS, now + SESSION_SKEW_SECONDS):
        directory = sessions / year / month / day
        try:
            assert_no_symlinks(directory)
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except (OSError, RecordIntegrityError):  # a missing day is an empty day, and a day reached through a link is not searched
            continue
        for entry in entries:
            named = ROLLOUT_NAME.fullmatch(entry.name)
            try:
                plain = named is not None and entry.is_file(follow_symlinks=False)
                recent = plain and launched_at - SESSION_SKEW_SECONDS <= entry.stat(follow_symlinks=False).st_mtime <= now + SESSION_SKEW_SECONDS
            except OSError:
                continue
            if not recent:
                continue
            path = Path(entry.path)
            created = _owned_by(path, named.group(1), export_real, markers, launched_at, now, version)
            if created is not None:
                found[named.group(1)] = Session(named.group(1), path, created, version)
    if len(found) > 1:
        raise LaunchRefused(LaunchReason.SESSION_AMBIGUOUS, "more than one rollout fits the launched session")
    if not found:
        raise LaunchRefused(LaunchReason.SESSION_NOT_FOUND, "no rollout fits the launched session yet")
    (session,) = found.values()
    return session


# The relay as a child --------------------------------------------------------------------------------------------------------

BIND_SECONDS = 30.0  # chosen: how long a started relay may take to publish its binding; it does nothing slow before it


@dataclass(frozen=True)
class RelayChild:
    identity: ProcessIdentity
    log: str


def relay_argv(*, python: str, script: Path, binding: Path, run_id: str, thread_id: str, trace: Path) -> list[str]:
    """The relay's command line, as the relay documents it: the pinned interpreter in isolated mode, no bytecode."""
    for path in (python, script, binding, trace):
        if not os.path.isabs(path):
            raise LaunchRefused(LaunchReason.RELAY_FAILED, "the relay is started with absolute paths")
    if PLAIN_NAME.fullmatch(thread_id) is None or re.fullmatch(r"[0-9a-f]{64}", run_id) is None:
        raise LaunchRefused(LaunchReason.RELAY_FAILED, "the relay is bound to a run id and a plain thread id")
    return [str(python), "-I", "-B", str(script), "serve", "--binding", str(binding), "--run", run_id, "--thread", thread_id,
            "--trace", str(trace)]


def start_relay(argv: Sequence[str], *, environment: Mapping[str, str], log: Path, bound: Path, bind_seconds: float = BIND_SECONDS,
                popen: Callable[..., subprocess.Popen] = subprocess.Popen, reader: Callable[[int], ProcessState | None] = process_state,
                clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> RelayChild:
    """Start the relay detached, in a session of its own and outside the agent's sandbox, and wait until it has published its binding
    (``bound``). Its process identity is read from the process table at once, so a later check can tell this process from a reused
    pid. A relay that exits or does not bind in time is a refusal; a child this call started and could not confirm is stopped by
    its own handle and by nothing else."""
    log = Path(log)
    try:
        output = open(log, "ab")
    except OSError as error:
        raise LaunchRefused(LaunchReason.RELAY_FAILED, "could not open the relay log", ["log_unavailable"]) from error
    with output:
        try:
            process = popen(list(argv), cwd=os.sep, env=dict(environment), stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                            start_new_session=True)
        except (FileNotFoundError, PermissionError) as error:
            raise LaunchRefused(LaunchReason.RELAY_FAILED, "could not start the relay", ["start_refused"]) from error
    try:
        state = reader(process.pid)
        deadline = clock() + bind_seconds
        while not Path(bound).is_file():
            if process.poll() is not None or clock() > deadline:
                raise LaunchRefused(LaunchReason.RELAY_FAILED, "the relay ended or did not bind", ["exited" if process.poll() is not None else "timeout"])
            sleep(0.1)
        if state is None:
            raise LaunchRefused(LaunchReason.RELAY_FAILED, "the relay's process identity could not be read")
    except BaseException:
        if process.poll() is None:
            stop_and_reap(process, PhaseTimings())
        raise
    return RelayChild(state.identity, str(log))
