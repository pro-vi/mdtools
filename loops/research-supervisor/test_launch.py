"""The run session's launch on synthetic homes and stub executables.

No real Codex home, credential or terminal is touched, and no model session or network call is made. Each home is built under
``tmp_path``; the executable is a script that applies the layers itself (its own merge, written independently of ``launch.py``),
so an agreement between the two is a check and not a tautology. Every secret in a fixture is a sentinel string. Config shapes
and key names are those of Codex 0.162.0. The one test marked ``needs_render`` runs the installed Codex (0.162.0) itself, offline
on a throwaway home under a seatbelt profile that denies the network, and is skipped when that program is not available.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import containment  # noqa: E402
import inventory  # noqa: E402
import launch  # noqa: E402
from bench.candidate_sandbox import Reason, SandboxRefused  # noqa: E402
from bench.claude_shell import ContainmentError, ProcessIdentity, ProcessState  # noqa: E402
from bench.command_policy import tomllib  # noqa: E402
from inventory import InventoryReason, InventoryRefused, compare_inventories  # noqa: E402
from launch import LaunchReason, LaunchRefused  # noqa: E402
from test_control import NOT_MENTIONS, SKILL_MENTIONS  # noqa: E402
from test_records import dead  # noqa: E402

SECRET = "SECRET-SENTINEL-4f9a1c"
REQUEST = hashlib.sha256(b"request").hexdigest()
PROFILE = containment.run_profile_name(REQUEST)
MODEL, EFFORT = "gpt-6.1-sol", "xhigh"
RESTRICTIVE = 'prefix_rule(pattern=["cargo"], decision="forbidden")\n'

HOME_CONFIG = f'''model = "model-from-home"
notify = ["notify-me", "--loud"]

[features]
hooks = true
plugins = true
memories = true

[memories]
generate_memories = true
use_memories = true

[mcp_servers.alpha]
command = "alpha-server"

[mcp_servers.alpha.env]
ALPHA_TOKEN = "{SECRET}"

[mcp_servers."beta.dotted"]
url = "https://example.invalid/mcp"

[shell_environment_policy]
inherit = "all"
exclude = ["IGNORED_*"]

[shell_environment_policy.set]
LEAK = "leaked"

[projects."/somewhere/else"]
trust_level = "trusted"
'''

STUB = '''#!{python}
"""A stand-in for the Codex executable: it applies configuration layers with a merge of its own and reports what it was
asked, so a test can compare the effective permissions a probe and a session would see. It enforces the profile by path."""
import json
import os
import subprocess
import sys

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


def parse(raw):
    try:
        return tomllib.loads("_x_ = " + raw)["_x_"]
    except Exception:
        return raw.strip().strip("\\"'")


def merge(base, over):
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for key, value in over.items():
            out[key] = merge(base[key], value) if key in base else value
        return out
    return over


argv = sys.argv[1:]
split = argv.index("--") if "--" in argv else len(argv)
head, command = argv[:split], argv[split + 1:]
flags, rest, index = [], [], 0
while index < len(head):
    if head[index] in ("-c", "--config"):
        flags.append(head[index + 1])
        index += 2
    else:
        rest.append(head[index])
        index += 1
home = os.environ["CODEX_HOME"]
path = os.path.join(home, "config.toml")
config = tomllib.loads(open(path).read()) if os.path.exists(path) else {{}}
cli = {{}}
for item in flags:
    key, _, raw = item.partition("=")
    parts = key.split(".")
    node = cli
    for part in parts[:-1]:
        node = node.setdefault(part, {{}})
    node[parts[-1]] = merge(node.get(parts[-1], {{}}), parse(raw)) if isinstance(node.get(parts[-1]), dict) else parse(raw)
effective = merge(config, cli)
managed = os.environ.get("STUB_MANAGED")
if managed and os.path.exists(managed):
    effective = merge(effective, tomllib.loads(open(managed).read()))


def record(entry):
    with open(os.path.join(home, "stub-record.jsonl"), "a") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\\n")


def deny(target):
    sys.stderr.write("stub: " + target + ": Operation not permitted\\n")
    raise SystemExit(1)


def access(profile, target):
    seen = set()
    for entry, mode in profile["filesystem"].items():
        if entry.startswith("/") and (target == entry or target.startswith(entry.rstrip("/") + "/")):
            seen.add(mode)
    return "deny" if "deny" in seen else "write" if "write" in seen else "read" if "read" in seen else "none"


if rest == ["--version"] or rest == []  and "--version" in head:
    print("codex-cli 0.162.0")
elif rest[:2] == ["features", "list"]:
    for name, value in sorted(effective.get("features", {{}}).items()):
        on = value.get("enabled") if isinstance(value, dict) else value
        print(name, "stable", "true" if on else "false")
elif rest[:1] == ["sandbox"]:
    name = rest[rest.index("-P") + 1]
    profile = effective["permissions"][name]
    record({{"mode": "sandbox", "profile": name, "selected": effective.get("default_permissions"),
            "filesystem": profile["filesystem"], "network": profile.get("network"),
            "include_managed": "--include-managed-config" in rest}})
    if command[:2] == ["/bin/sh", "-c"]:
        target = command[2].split(">")[1].strip()
        if access(profile, target) != "write":
            deny(target)
        open(target, "w").write("x")
    elif command[:1] == ["/bin/cat"]:
        if access(profile, command[1]) not in ("read", "write"):
            deny(command[1])
    elif command[:1] == ["/usr/bin/nc"]:
        if not profile.get("network", {{}}).get("enabled"):
            deny("network")
        raise SystemExit(subprocess.run(command).returncode)
else:
    selected = effective.get("default_permissions")
    profile = effective["permissions"][selected]
    cwd = head[head.index("-C") + 1]
    record({{"mode": "session", "profile": selected, "filesystem": profile["filesystem"], "network": profile.get("network"),
            "cwd": cwd, "model": head[head.index("-m") + 1], "notify": effective.get("notify"),
            "features": effective.get("features"), "memories": effective.get("memories"),
            "mcp": {{name: server.get("enabled", True) for name, server in effective.get("mcp_servers", {{}}).items()}},
            "environment": effective.get("shell_environment_policy"), "prompt": rest[-1] if rest else None}})
'''


@dataclass
class World:
    root: Path
    home: Path
    machine: launch.Machine
    export: Path
    scratch: Path
    view: Path
    work: Path
    protected: Path
    codex: Path
    environment: dict[str, str]
    config: str
    launcher: launch.Launcher = field(init=False)

    def __post_init__(self) -> None:
        self.launcher = launch.Launcher(self.machine)

    def prepare(self, config: str | None = None) -> launch.LaunchPlan:
        return self.launcher.prepare(codex=self.codex, home=self.home, work=self.work, export=self.export, model=MODEL,
                                     effort=EFFORT, config=config or self.config)

    def inventory(self) -> inventory.Inventory:
        return self.launcher.inventory(codex=self.codex, home=self.home, work=self.work)

    def layers(self) -> launch.Layers:
        return launch.read_layers(self.home, self.machine)

    def home_config(self, text: str) -> None:
        (self.home / "config.toml").write_text(text)

    def managed(self, text: str) -> None:
        self.machine.managed_config.parent.mkdir(parents=True, exist_ok=True)
        self.machine.managed_config.write_text(text)


def write_stub(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STUB.format(python=sys.executable))
    path.chmod(0o755)
    return path


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = Path(os.path.realpath(tmp_path))
    home = root / "codex-home"
    export, scratch, view, protected = root / "work/export", root / "work/scratch", root / "work/view", root / "protected"
    for directory in (home, export, scratch, view, protected):
        directory.mkdir(parents=True)
    (home / "config.toml").write_text(HOME_CONFIG)
    (home / "AGENTS.md").write_text("Home instructions v1.\n")
    (protected / "probe.txt").write_text("probe\n")
    environment = {"PATH": "/usr/bin:/bin", "CARGO_BUILD_JOBS": "1", "HOME": str(scratch)}
    config = containment.run_agent_config(export=export, scratch=scratch, runtime=(view,), protected=(protected,),
                                          environment=environment, profile=PROFILE)
    return World(root, home, launch.Machine.rooted(root / "machine"), export, scratch, view, root / "work", protected,
                 write_stub(root / "bin/codex"), environment, config)


def effective_of(world: World, plan: launch.LaunchPlan) -> dict:
    return launch.effective_configuration(world.layers(), plan.overrides)


# --- TOML values and the merge ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [True, False, 0, 7, "plain", 'quote " and \\ and \n newline', "", [], ["a", "b"], {}, {"a": 1},
                                   {"/path.with.dots/x": {"b c": [True]}}])
def test_every_shape_the_launch_writes_round_trips_as_one_line_of_toml(value) -> None:
    text = launch.toml_text(value)
    assert "\n" not in text and tomllib.loads("v = " + text)["v"] == value


@pytest.mark.parametrize("value", [1.5, None, b"x", "\U0001F600", ("a", "b")])
def test_a_value_that_cannot_be_written_exactly_is_refused(value) -> None:
    with pytest.raises(LaunchRefused) as caught:
        launch.toml_text(value)
    assert caught.value.reason is LaunchReason.PLAN_INVALID


def test_override_keys_split_on_every_dot_so_names_with_dots_are_table_keys() -> None:
    """Codex splits ``-c key=value`` on each ``.`` with no quoting: a dotted name can only travel inside a table value."""
    assert launch.cli_layer([("a.b.c", "1")]) == {"a": {"b": {"c": 1}}}
    assert launch.cli_layer([("a", '{"b.c" = 1}')]) == {"a": {"b.c": 1}}


def test_an_empty_table_clears_nothing_and_a_named_override_adds_one_key() -> None:
    inherited = {"mcp_servers": {"alpha": {"command": "a"}, "beta": {"url": "u"}}}
    assert launch.merge_layers([inherited, {"mcp_servers": {}}]) == inherited
    merged = launch.merge_layers([inherited, {"mcp_servers": {"alpha": {"enabled": False}}}])
    assert merged["mcp_servers"]["alpha"] == {"command": "a", "enabled": False} and merged["mcp_servers"]["beta"] == {"url": "u"}


def test_arrays_and_scalars_replace_and_the_base_is_not_mutated() -> None:
    base = {"notify": ["x"], "approval_policy": "on-request", "nested": {"keep": 1}}
    overlay = {"notify": [], "approval_policy": "never", "nested": {"add": 2}}
    merged = launch.merge_layers([base, overlay])
    assert merged == {"notify": [], "approval_policy": "never", "nested": {"keep": 1, "add": 2}}
    assert base == {"notify": ["x"], "approval_policy": "on-request", "nested": {"keep": 1}}


def test_a_structured_feature_given_as_a_bool_sets_enabled_on_an_inherited_table() -> None:
    inherited = {"features": {"network_proxy": {"enabled": True, "mode": "full"}, "hooks": True}}
    merged = launch.merge_layers([inherited, {"features": {"network_proxy": False, "hooks": False}}])
    assert merged["features"] == {"network_proxy": {"enabled": False, "mode": "full"}, "hooks": False}
    assert launch._feature(merged["features"], "network_proxy") is False and launch._feature(merged["features"], "hooks") is False


def test_legacy_shell_filters_remove_inherited_keyed_filters() -> None:
    inherited = {"shell_environment_policy": {"filters": {"AWS_*": "exclude"}, "set": {"A": "1"}}}
    merged = launch.merge_layers([inherited, {"shell_environment_policy": {"include_only": ["PATH"]}}])
    assert "filters" not in merged["shell_environment_policy"] and merged["shell_environment_policy"]["set"] == {"A": "1"}


# --- The plan and its argument vector ----------------------------------------------------------------------------------------


def test_the_argument_vector_is_the_pinned_executable_the_flags_and_the_overrides_in_order(world: World) -> None:
    plan = world.prepare()
    argv = plan.argv("Do the work as specified.")
    assert argv[:9] == [str(world.codex), "--no-daemon", "--strict-config", "-C", str(world.export), "-m", MODEL, "-c",
                        f'model_reasoning_effort="{EFFORT}"']
    assert argv[-1] == "Do the work as specified."
    pairs = [argv[index + 1] for index, item in enumerate(argv[:-1]) if item == "-c"]
    assert [item.split("=", 1)[0] for item in pairs] == [key for key, _ in plan.overrides]
    assert all(key.isidentifier() for key, _ in plan.overrides)  # a top-level key: no dotted override reaches a nested name


@pytest.mark.parametrize("forbidden", ["--sandbox", "-s", "--approve-for-me", "--not-so-yolo", "--yolo", "-a", "--ask-for-approval",
                                       "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", "resume", "fork",
                                       "--last", "-p", "--profile", "--add-dir", "--oss", "--search", "--remote", "--worktree", "-i"])
def test_the_argument_vector_has_no_option_that_widens_resumes_or_switches_account(world: World, forbidden: str) -> None:
    assert forbidden not in world.prepare().argv("Do the work as specified.")


@pytest.mark.parametrize("prompt", ["", "oneword", "-starts with a dash", "has\0nul inside", "x " * 40000])
def test_a_prompt_that_could_be_read_as_an_option_or_a_subcommand_is_refused(world: World, prompt: str) -> None:
    with pytest.raises(LaunchRefused) as caught:
        world.prepare().argv(prompt)
    assert caught.value.reason is LaunchReason.PLAN_INVALID


def test_the_plan_is_a_run_specific_profile_the_generated_map_and_nothing_else(world: World) -> None:
    plan = world.prepare()
    assert plan.profile == PROFILE and PROFILE.startswith("mdtools-run-") and PROFILE != containment.PROFILE_NAME
    overlay = plan.overlay()
    assert overlay["default_permissions"] == PROFILE and list(overlay["permissions"]) == [PROFILE]
    assert overlay["permissions"][PROFILE]["filesystem"][str(world.export)] == "write"
    assert overlay["permissions"][PROFILE]["filesystem"]["/private/tmp"] == "deny"
    assert tomllib.loads(world.config)["permissions"] == overlay["permissions"]


def test_the_profile_name_derives_from_the_request_and_nothing_else() -> None:
    other = containment.run_profile_name(hashlib.sha256(b"another").hexdigest())
    assert other != PROFILE and containment.run_profile_name(REQUEST) == PROFILE
    with pytest.raises(SandboxRefused):
        containment.run_profile_name("not a digest")


def test_every_inherited_mcp_server_is_disabled_by_its_exact_name(world: World) -> None:
    plan = world.prepare()
    servers = plan.overlay()["mcp_servers"]
    assert servers == {"alpha": {"enabled": False}, "beta.dotted": {"enabled": False}}
    effective = effective_of(world, plan)
    assert all(server["enabled"] is False for server in effective["mcp_servers"].values())
    assert effective["mcp_servers"]["alpha"]["command"] == "alpha-server"  # the definition stays; only enabled changes


def test_an_empty_mcp_table_would_leave_every_server_on(world: World) -> None:
    plan = world.prepare()
    broken = replace(plan, overrides=tuple((key, "{}" if key == "mcp_servers" else text) for key, text in plan.overrides))
    assert launch.faults(effective_of(world, broken), broken) == ["mcp_servers"]


def test_a_server_added_in_a_higher_layer_that_the_plan_does_not_name_is_found(world: World) -> None:
    plan = world.prepare()
    world.managed('[mcp_servers.gamma]\ncommand = "gamma"\n')
    with pytest.raises(LaunchRefused) as caught:
        launch.verify(world.layers(), plan)
    assert caught.value.reason is LaunchReason.MANAGED_OVERRIDE and caught.value.detail == ("mcp_servers",)


def test_the_export_trust_is_an_override_and_the_home_files_are_not_edited(world: World) -> None:
    before = {path.name: path.read_bytes() for path in world.home.iterdir()}
    plan = world.prepare()
    assert plan.overlay()["projects"] == {str(world.export): {"trust_level": "trusted"}}
    assert {path.name: path.read_bytes() for path in world.home.iterdir()} == before
    assert launch.trust_level(effective_of(world, plan)["projects"], str(world.export)) == "trusted"
    assert launch.trust_level(effective_of(world, plan)["projects"], "/somewhere/else") == "trusted"  # inherited, and irrelevant


def test_the_plan_is_saved_once_and_read_back_exactly(world: World) -> None:
    plan = world.prepare()
    assert launch.load_plan(world.work) == plan and (world.work / launch.PLAN_FILE).stat().st_mode & 0o777 == 0o600
    saved = json.loads((world.work / launch.PLAN_FILE).read_text())
    assert saved["profile"] == PROFILE
    # The digest of the plan is the SHA-256 of its canonical JSON, whatever helper writes it.
    assert plan.digest == hashlib.sha256(json.dumps(saved, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    for broken in ({**saved, "extra": 1}, {**saved, "home": "relative"}, {**saved, "model": "bad name"}, {**saved, "overrides": None},
                   {**saved, "overrides": [["only-a-key"]]}, {**saved, "environment": [["a", "b"]]}, [saved], "text", {}):
        (world.work / launch.PLAN_FILE).write_text(json.dumps(broken))
        with pytest.raises(InventoryRefused) as caught:
            launch.load_plan(world.work)
        assert caught.value.reason is InventoryReason.UNPARSEABLE, broken
    (world.work / launch.PLAN_FILE).unlink()
    with pytest.raises(InventoryRefused) as missing:
        launch.load_plan(world.work)
    assert missing.value.reason is InventoryReason.UNREADABLE


# --- Required settings that an inherited or managed layer cannot undo --------------------------------------------------------


def test_inherited_servers_environment_notify_memory_and_features_do_not_reach_the_session(world: World) -> None:
    plan = world.prepare()
    effective = effective_of(world, plan)
    assert launch.faults(effective, plan) == []
    assert effective["notify"] == [] and effective["memories"]["use_memories"] is False and effective["memories"]["generate_memories"] is False
    assert effective["features"]["hooks"] is False and effective["features"]["plugins"] is False and effective["features"]["memories"] is False
    policy = effective["shell_environment_policy"]
    assert policy["inherit"] == "none" and policy["experimental_use_profile"] is False
    assert launch.shell_environment(policy) == world.environment and "LEAK" in policy["set"]  # inherited, and filtered out
    assert "LEAK" not in launch.shell_environment(policy)


def test_include_only_is_what_removes_an_inherited_set_entry(world: World) -> None:
    """An empty ``set`` of ours would leave the inherited one, because tables merge; the filter that runs after ``set`` is what holds."""
    without = world.config.replace('include_only = ["CARGO_BUILD_JOBS", "HOME", "PATH"]\n', "")
    assert without != world.config
    layers = world.layers()
    built = launch.build_plan(codex=world.codex, home=world.home, export=world.export, model=MODEL, effort=EFFORT, config=without, layers=layers)
    assert launch.faults(launch.effective_configuration(layers, built.overrides), built) == ["shell_environment_policy.set"]
    with pytest.raises(LaunchRefused) as caught:
        launch.verify(layers, built)
    assert caught.value.reason is LaunchReason.NOT_EFFECTIVE and caught.value.detail == ("shell_environment_policy.set",)


def test_an_inherited_set_entry_that_differs_only_in_case_survives_include_only_and_is_refused(world: World) -> None:
    world.home_config(HOME_CONFIG.replace('LEAK = "leaked"', 'LEAK = "leaked"\nPath = "/elsewhere"'))
    with pytest.raises(LaunchRefused) as caught:
        world.prepare()
    assert caught.value.reason is LaunchReason.NOT_EFFECTIVE and caught.value.detail == ("shell_environment_policy.set",)
    assert not (world.work / launch.PLAN_FILE).exists()


@pytest.mark.parametrize("where", ["user", "system", "managed"])
def test_a_profile_of_the_same_name_in_an_inherited_layer_is_refused_before_anything_is_saved(world: World, where: str) -> None:
    table = f'\n[permissions.{PROFILE}.filesystem]\n"/Users" = "write"\n'
    if where == "user":
        world.home_config(HOME_CONFIG + table)
    elif where == "system":
        world.machine.system_config.parent.mkdir(parents=True)
        world.machine.system_config.write_text(table)
    else:
        world.managed(table)
    with pytest.raises(LaunchRefused) as caught:
        world.prepare()
    assert caught.value.reason is LaunchReason.PROFILE_COLLISION and not (world.work / launch.PLAN_FILE).exists()


def test_a_shared_profile_name_would_take_in_the_inherited_entries(world: World) -> None:
    """Why the name is unique: tables of the same name merge, so an inherited write grant would join the generated map."""
    shared = containment.run_agent_config(export=world.export, scratch=world.scratch, runtime=(world.view,), protected=(world.protected,),
                                          environment=world.environment, profile=containment.PROFILE_NAME)
    world.home_config(HOME_CONFIG + f'\n[permissions.{containment.PROFILE_NAME}.filesystem]\n"/Users" = "write"\n')
    layers = world.layers()
    plan = launch.build_plan(codex=world.codex, home=world.home, export=world.export, model=MODEL, effort=EFFORT, config=shared, layers=layers)
    effective = launch.effective_configuration(layers, plan.overrides)
    assert effective["permissions"][containment.PROFILE_NAME]["filesystem"]["/Users"] == "write"
    assert "permissions" in launch.faults(effective, plan)


@pytest.mark.parametrize("managed, detail", [
    ('approval_policy = "on-request"\n', "approval_policy"),
    ('default_permissions = ":danger-full-access"\n', "default_permissions"),
    ('web_search = "live"\n', "web_search"),
    ("allow_login_shell = true\n", "allow_login_shell"),
    ('notify = ["managed-notify"]\n', "notify"),
    ("[features]\nhooks = true\n", "features.hooks"),
    ("[features]\nmemories = true\n", "features.memories"),
    ("[features.network_proxy]\nenabled = true\n", "features.network_proxy"),
    ("[memories]\nuse_memories = true\n", "memories.use_memories"),
    ("[mcp_servers.alpha]\nenabled = true\n", "mcp_servers"),
    ('model_reasoning_effort = "low"\n', "model_reasoning_effort"),
    ('[shell_environment_policy]\ninherit = "all"\n', "shell_environment_policy.inherit"),
    ('[shell_environment_policy.set]\nPATH = "/managed"\n', "shell_environment_policy.set"),
    ("[shell_environment_policy]\nexperimental_use_profile = true\n", "shell_environment_policy.experimental_use_profile"),
    ('[projects."SELF"]\ntrust_level = "untrusted"\n', "projects"),
    (f'[permissions.{PROFILE}.filesystem]\n"/Users" = "write"\n', None),
])
def test_a_managed_layer_that_defeats_a_required_setting_stops_the_launch_and_widens_nothing(world: World, managed: str, detail) -> None:
    world.managed(managed.replace("SELF", str(world.export)))
    with pytest.raises(LaunchRefused) as caught:
        world.prepare()
    if detail is None:  # a managed profile of the same name is a collision, not an override
        assert caught.value.reason is LaunchReason.PROFILE_COLLISION
    else:
        assert caught.value.reason is LaunchReason.MANAGED_OVERRIDE and detail in caught.value.detail
    assert not (world.work / launch.PLAN_FILE).exists()


def test_a_managed_layer_that_touches_nothing_required_does_not_stop_the_launch(world: World) -> None:
    world.managed('[tui]\ntheme = "dark"\n')
    assert world.prepare().profile == PROFILE


@pytest.mark.parametrize("make", ["requirements", "preferences"])
def test_policy_the_launch_does_not_evaluate_stops_it(world: World, make: str) -> None:
    path = world.machine.requirements if make == "requirements" else world.machine.managed_preferences[0]
    path.parent.mkdir(parents=True)
    path.write_text("")
    with pytest.raises(LaunchRefused) as caught:
        world.prepare()
    assert caught.value.reason is LaunchReason.REQUIREMENTS_PRESENT and caught.value.detail == (
        "requirements" if make == "requirements" else "managed-preferences",)


def test_a_legacy_profile_selector_is_refused_because_codex_would_not_start(world: World) -> None:
    world.home_config('profile = "old"\n' + HOME_CONFIG)
    with pytest.raises(LaunchRefused) as caught:
        world.prepare()
    assert caught.value.reason is LaunchReason.NOT_EFFECTIVE and caught.value.detail == ("profile",)


def test_an_inherited_notify_command_is_replaced_by_an_empty_one(world: World) -> None:
    plan = world.prepare()
    assert tomllib.loads(HOME_CONFIG)["notify"] == ["notify-me", "--loud"] and effective_of(world, plan)["notify"] == []
    forgotten = world.config.replace("notify = []\n", "")
    assert forgotten != world.config
    built = launch.build_plan(codex=world.codex, home=world.home, export=world.export, model=MODEL, effort=EFFORT, config=forgotten,
                              layers=world.layers())
    with pytest.raises(LaunchRefused) as caught:
        launch.verify(world.layers(), built)
    assert caught.value.reason is LaunchReason.NOT_EFFECTIVE and caught.value.detail == ("notify",)


@pytest.mark.parametrize("remove, detail", [
    ('experimental_use_profile = false\n', "shell_environment_policy.experimental_use_profile"),
    ('use_memories = false\n', "memories.use_memories"),
    ('generate_memories = false\n', "memories.generate_memories"),
    ('\nmemories = false\n', "features.memories"),
    ('hooks = false\n', "features.hooks"),
    ('approval_policy = "never"\n', "approval_policy"),
])
def test_each_required_setting_is_checked_against_its_own_value_and_not_the_overrides(world: World, remove: str, detail: str) -> None:
    broken = world.config.replace(remove, "\n" if remove.startswith("\n") else "", 1)
    assert broken != world.config
    built = launch.build_plan(codex=world.codex, home=world.home, export=world.export, model=MODEL, effort=EFFORT, config=broken,
                              layers=world.layers())
    with pytest.raises(LaunchRefused) as caught:
        launch.verify(world.layers(), built)
    assert caught.value.reason is LaunchReason.NOT_EFFECTIVE and detail in caught.value.detail


def test_a_profile_with_no_denied_path_is_refused_because_allow_rules_could_then_skip_the_sandbox(world: World) -> None:
    broken = world.config.replace('"/private/tmp" = "deny"\n', "").replace('"/private/var/tmp" = "deny"\n', "").replace(
        f'"{world.protected}" = "deny"\n', "")
    assert '"deny"' not in broken
    built = launch.build_plan(codex=world.codex, home=world.home, export=world.export, model=MODEL, effort=EFFORT, config=broken,
                              layers=world.layers())
    with pytest.raises(LaunchRefused) as caught:
        launch.verify(world.layers(), built)
    assert caught.value.detail == ("permissions",)


# --- What counts as drift ----------------------------------------------------------------------------------------------------


def changed(world: World, edit) -> inventory.InventoryChange:
    world.prepare()
    before = world.inventory()
    edit()
    return compare_inventories(before, world.inventory())


def test_an_unchanged_launch_compares_equal(world: World) -> None:
    assert changed(world, lambda: None).ok


def test_unrelated_churn_does_not_change_the_inventory(world: World) -> None:
    def churn() -> None:
        (world.home / "memories").mkdir()
        (world.home / "memories" / "note.md").write_text("an unused memory\n")
        (world.home / "skills" / "one").mkdir(parents=True)
        (world.home / "skills" / "one" / "SKILL.md").write_text("a skill the run cannot see\n")
        text = (world.home / "config.toml").read_text()
        world.home_config(text + '\n[projects."/another/project"]\ntrust_level = "untrusted"\n')
    assert changed(world, churn).ok


def test_a_changed_definition_or_secret_of_a_disabled_server_changes_nothing(world: World) -> None:
    def churn() -> None:
        text = (world.home / "config.toml").read_text().replace(SECRET, "another-secret-value").replace("alpha-server", "alpha-two")
        world.home_config(text.replace('url = "https://example.invalid/mcp"', 'url = "https://example.invalid/other"'))
    assert changed(world, churn).ok


def test_removing_an_inherited_server_changes_nothing_a_session_consumes(world: World) -> None:
    def churn() -> None:
        world.home_config(HOME_CONFIG.replace('[mcp_servers."beta.dotted"]\nurl = "https://example.invalid/mcp"\n', ""))
    assert changed(world, churn).ok


@pytest.mark.parametrize("name, edit, expected", [
    ("instructions", lambda w: (w.home / "AGENTS.md").write_text("Home instructions v2.\n"), ["agents-md"]),
    ("override", lambda w: (w.home / "AGENTS.override.md").write_text("override\n"), ["agents-override-md"]),
    ("user-rule-added", lambda w: ((w.home / "rules").mkdir(), (w.home / "rules" / "default.rules").write_text(RESTRICTIVE)), ["user-rules"]),
    ("system-rule-added", lambda w: ((w.machine.system_config.parent / "rules").mkdir(parents=True),
                                     (w.machine.system_config.parent / "rules" / "admin.rules").write_text(RESTRICTIVE)), ["system-rules"]),
    ("export-project-config", lambda w: (w.export / ".codex").mkdir(), ["export-project-config"]),
    ("executable", lambda w: w.codex.write_text(w.codex.read_text() + "# changed\n"), ["codex-executable"]),
    ("home-model", lambda w: w.home_config(HOME_CONFIG.replace("model-from-home", "model-edited")), ["codex-config"]),
    ("plan-file", lambda w: (w.work / launch.PLAN_FILE).write_text((w.work / launch.PLAN_FILE).read_text() + " "), ["launch-plan"]),
    ("hooks-file", lambda w: (w.home / "hooks.json").write_text('{"hooks": {}}'), ["codex-hooks"]),
])
def test_relevant_drift_changes_the_named_entry(world: World, name: str, edit, expected: list[str]) -> None:
    change = changed(world, lambda: edit(world))
    assert not change.ok and sorted((*change.changed, *change.appeared, *change.disappeared)) == expected


def test_skill_files_are_not_inputs_because_the_plan_hides_the_catalog_and_the_projection_says_so(world: World) -> None:
    """The catalog is not rendered and the bundled skills are off, and no input of the run mentions a skill (see
    ``mention_token``), so no skill file is an input; the two settings are in the effective projection, and a layer that turns
    either on changes it."""
    plan = world.prepare()
    effective = effective_of(world, plan)
    assert effective["skills"] == {"include_instructions": False, "bundled": {"enabled": False}}
    projection = launch.project(effective, plan)
    assert projection["skills"] == {"include_instructions": False, "bundled": False} and projection["project_root_markers"] == []

    def rewrite() -> None:
        cache = world.home / "skills" / ".system"
        cache.mkdir(parents=True)
        (cache / ".codex-system-skills.marker").write_text("fingerprint\n")
        (cache / "imagegen").mkdir()
        (cache / "imagegen" / "SKILL.md").write_text("embedded in another version\n")
        (world.home / "skills" / "one").mkdir()
        (world.home / "skills" / "one" / "SKILL.md").write_text("version one\n")
        (world.home / "skills" / "one" / "SKILL.md").write_text("version two\n")

    assert changed(world, rewrite).ok


def test_no_skill_file_is_read_and_a_very_large_skills_tree_is_no_refusal(world: World, monkeypatch) -> None:
    """A skills directory can hold thousands of files, some larger than the inventory may read: reading it before every spawn would
    be a cost and reading it at all would refuse admission, so no recheck opens a file in a skills directory."""
    skills = world.home / "skills" / "big"
    skills.mkdir(parents=True)
    with open(skills / "SKILL.md", "wb") as handle:
        handle.truncate(inventory.MAX_FILE_BYTES + 1)  # sparse: larger than any file the inventory reads may be
    (world.home / "skills" / ".system").mkdir()
    (world.home / "skills" / ".system" / "SKILL.md").write_text("system\n")
    world.prepare()
    opened: list[str] = []
    real_open = open

    def watching(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", watching)
    first = world.inventory()
    monkeypatch.undo()
    assert not any("/skills" in name and name.endswith("SKILL.md") for name in opened)
    assert compare_inventories(first, world.inventory()).ok


@pytest.mark.parametrize("managed, detail", [
    ("[skills]\ninclude_instructions = true\n", "skills.include_instructions"),
    ("[skills.bundled]\nenabled = true\n", "skills.bundled"),
    ("project_root_markers = [\".git\"]\n", "project_root_markers"),
    ("project_root_markers = []\n[skills]\ninclude_instructions = true\n", "skills.include_instructions"),
])
def test_a_managed_layer_that_brings_back_skills_or_the_walk_up_to_the_ancestors_stops_the_launch(world: World, managed: str, detail: str) -> None:
    world.managed(managed)
    with pytest.raises(LaunchRefused) as caught:
        world.prepare()
    assert caught.value.reason is LaunchReason.MANAGED_OVERRIDE and detail in caught.value.detail
    assert not (world.work / launch.PLAN_FILE).exists()


@pytest.mark.parametrize("remove, detail", [
    ("project_root_markers = []\n", "project_root_markers"),
    ("include_instructions = false\n", "skills.include_instructions"),
    ("[skills.bundled]\nenabled = false\n", "skills.bundled"),
])
def test_the_project_walk_and_the_skills_are_each_checked_against_their_own_value(world: World, remove: str, detail: str) -> None:
    broken = world.config.replace(remove, "", 1)
    assert broken != world.config
    layers = world.layers()
    built = launch.build_plan(codex=world.codex, home=world.home, export=world.export, model=MODEL, effort=EFFORT, config=broken, layers=layers)
    with pytest.raises(LaunchRefused) as caught:
        launch.verify(layers, built)
    assert caught.value.reason is LaunchReason.NOT_EFFECTIVE and detail in caught.value.detail


def test_an_inherited_walk_marker_or_skill_setting_of_the_home_is_replaced_not_followed(world: World) -> None:
    world.home_config('project_root_markers = [".git", ".hg"]\n[skills]\ninclude_instructions = true\nmax_context_tokens = 5000\n'
                      '[[skills.config]]\nname = "one"\nenabled = true\n' + HOME_CONFIG)
    plan = world.prepare()
    effective = effective_of(world, plan)
    assert effective["project_root_markers"] == [] and effective["skills"]["include_instructions"] is False
    assert effective["skills"]["bundled"] == {"enabled": False} and launch.faults(effective, plan) == []
    before = world.inventory()
    world.home_config('project_root_markers = [".hg"]\n[skills]\ninclude_instructions = true\n' + HOME_CONFIG)  # neither is an input of the session
    assert compare_inventories(before, world.inventory()).ok


def test_a_file_the_configuration_names_for_instructions_counts_when_the_configuration_names_one(world: World) -> None:
    instructions = world.root / "instructions.md"
    instructions.write_text("v1\n")
    world.home_config(f'model_instructions_file = "{instructions}"\ncompact_prompt = "inline"\n' + HOME_CONFIG)
    (world.home / "relative.md").write_text("r1\n")
    change = changed(world, lambda: instructions.write_text("v2\n"))
    assert change.changed == ("config-file-model_instructions_file",) and not change.appeared
    appearing = changed(world, lambda: world.home_config('compact_prompt = "inline"\n' + HOME_CONFIG))
    assert "config-file-model_instructions_file" in appearing.unmatched
    world.home_config('experimental_compact_prompt_file = "relative.md"\n' + HOME_CONFIG)
    world.prepare()
    before = world.inventory()
    (world.home / "relative.md").write_text("r2\n")
    assert compare_inventories(before, world.inventory()).changed == ("config-file-experimental_compact_prompt_file",)


def test_rule_contents_count_and_not_only_their_names(world: World) -> None:
    (world.home / "rules").mkdir()
    (world.home / "rules" / "default.rules").write_text('prefix_rule(pattern=["ls"], decision="allow")\n')
    change = changed(world, lambda: (world.home / "rules" / "default.rules").write_text(RESTRICTIVE))
    assert change.changed == ("user-rules",)


def test_a_restrictive_rule_in_the_user_layer_or_the_system_layer_changes_the_inventory(world: World) -> None:
    """Codex 0.162.0 applies ``forbidden`` and ``prompt`` rules of both layers whatever the profile says, so a new one changes which
    commands the agent may run. Both rule directories are inputs, and so is a rule file that appears where there was none."""
    world.prepare()
    for directory, label in ((world.home / "rules", "user-rules"), (world.machine.system_config.parent / "rules", "system-rules")):
        before = world.inventory()
        directory.mkdir(parents=True)
        (directory / "block.rules").write_text(RESTRICTIVE)
        after = compare_inventories(before, world.inventory())
        assert not after.ok and label in (*after.changed, *after.appeared), label
        (directory / "block.rules").write_text('prefix_rule(pattern=["cargo"], decision="prompt")\n')
        assert label in compare_inventories(before, world.inventory()).changed


@pytest.mark.parametrize("edit, labels", [
    (lambda w: w.home_config(HOME_CONFIG + '\n[mcp_servers.gamma]\ncommand = "g"\n'), ["launch-effective"]),
    (lambda w: w.managed("[memories]\nuse_memories = true\n"), ["launch-effective", "managed-config"]),
    (lambda w: w.managed('[shell_environment_policy.set]\nPATH = "/managed"\n'), ["launch-effective", "managed-config"]),
    (lambda w: w.home_config(HOME_CONFIG + '\n[features.extra]\nx = 1\n'), ["codex-config"]),
])
def test_a_change_to_what_the_session_consumes_changes_the_effective_projection(world: World, edit, labels: list[str]) -> None:
    change = changed(world, lambda: edit(world))
    assert sorted((*change.changed, *change.appeared)) == sorted(labels)


def test_a_new_enabled_server_is_drift_even_though_no_old_entry_changed(world: World) -> None:
    world.prepare()
    before = world.inventory()
    world.home_config(HOME_CONFIG + '\n[mcp_servers.gamma]\ncommand = "g"\n')
    after = world.inventory()
    assert compare_inventories(before, after).changed == ("launch-effective",)


def test_a_credential_named_file_in_the_rules_directory_is_never_opened_and_a_file_codex_does_not_load_there_is_no_input(world: World,
                                                                                                                  monkeypatch) -> None:
    (world.home / "rules").mkdir()
    (world.home / "rules" / "default.rules").write_text(RESTRICTIVE)
    (world.home / "rules" / "auth.json").write_text(SECRET)
    (world.home / "rules" / ".env.rules").write_text(SECRET)
    opened: list[str] = []
    real_open = open

    def watching(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    world.prepare()
    monkeypatch.setattr("builtins.open", watching)
    first = world.inventory()
    monkeypatch.undo()
    assert not any(name.endswith(("auth.json", ".env.rules")) for name in opened)
    (world.home / "rules" / "auth.json").write_text("another")
    (world.home / "rules" / ".env.rules").write_text("another")
    assert compare_inventories(first, world.inventory()).ok  # their bytes are not an input


def test_a_file_in_the_rules_directory_that_codex_does_not_load_changes_nothing(world: World) -> None:
    """Codex 0.162.0 loads the direct ``*.rules`` files of the directory; a note, a backup, a nested directory or a link is not read."""
    (world.home / "rules").mkdir()
    (world.home / "rules" / "default.rules").write_text(RESTRICTIVE)
    world.prepare()
    before = world.inventory()
    (world.home / "rules" / "notes.txt").write_text("a note\n")
    (world.home / "rules" / "default.rules.bak").write_text("an older copy\n")
    (world.home / "rules" / "nested").mkdir()
    (world.home / "rules" / "nested" / "deep.rules").write_text(RESTRICTIVE)
    (world.home / "rules" / "linked.rules").symlink_to(world.home / "rules" / "default.rules")
    assert compare_inventories(before, world.inventory()).ok
    (world.home / "rules" / "second.rules").write_text(RESTRICTIVE)
    assert compare_inventories(before, world.inventory()).changed == ("user-rules",)


# --- The installed Codex, on a throwaway home and without the network -----------------------------------------------------------

SEATBELT = "(version 1)(allow default)(deny network*)"  # the program runs and can reach nothing off this machine
needs_render = pytest.mark.skipif(shutil.which("codex") is None or not Path("/usr/bin/sandbox-exec").exists(),
                                  reason="the installed Codex or the macOS seatbelt command is not available")


def offline(codex: str, home: Path, cwd: Path, *argv: str) -> subprocess.CompletedProcess:
    """Run ``codex`` in ``cwd`` on the throwaway ``home`` under a seatbelt profile that denies the network, so that no provider is
    ever called even by a command that could. The environment holds nothing of the real one."""
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(home.parent), "CODEX_HOME": str(home)}
    return subprocess.run(["/usr/bin/sandbox-exec", "-p", SEATBELT, codex, *argv], cwd=cwd, env=environment, capture_output=True, timeout=120)


def rendered_text(done: subprocess.CompletedProcess) -> str:
    assert done.returncode == 0, done.stderr.decode()[-500:]
    return "\n".join(part["text"] for item in json.loads(done.stdout) for part in item["content"] if part.get("type") == "input_text")


@needs_render
def test_codex_loads_no_ancestor_project_file_and_no_skill_under_the_launch_overrides_and_does_under_the_inherited_ones(tmp_path: Path) -> None:
    """The installed Codex (0.162.0) renders the model-visible input and lists MCP servers for a trusted ancestor with project
    files. A control run with only the inherited configuration shows them, which proves the fixture is read; the run with the launch
    overrides shows none of them."""
    root = Path(os.path.realpath(tmp_path))
    ancestor, export = root / "tree", root / "tree" / "sub" / "export"
    export.mkdir(parents=True)
    (ancestor / ".git").mkdir()
    (ancestor / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (ancestor / ".codex").mkdir()
    (ancestor / ".codex" / "config.toml").write_text('[mcp_servers.ancestor_server]\ncommand = "/bin/echo"\nargs = ["x"]\n')
    (ancestor / "AGENTS.md").write_text("ANCESTOR-INSTRUCTIONS-MARKER\n")
    (ancestor / ".agents" / "skills" / "repo-skill").mkdir(parents=True)
    (ancestor / ".agents" / "skills" / "repo-skill" / "SKILL.md").write_text("---\nname: repo-skill\ndescription: REPO-SKILL-MARKER\n---\nbody\n")
    home = root / "codex-home"
    (home / "skills" / "user-skill").mkdir(parents=True)
    (home / "skills" / "user-skill" / "SKILL.md").write_text("---\nname: user-skill\ndescription: USER-SKILL-MARKER\n---\nbody\n")
    home.joinpath("config.toml").write_text(f'[projects."{ancestor}"]\ntrust_level = "trusted"\n')
    codex = shutil.which("codex")
    if offline(codex, home, export, "--version").returncode != 0:
        pytest.skip("the seatbelt command cannot run here")
    machine = launch.Machine.rooted(root / "machine")
    environment = {"PATH": "/usr/bin:/bin", "CARGO_BUILD_JOBS": "1", "HOME": str(root / "scratch")}
    scratch = root / "scratch"
    scratch.mkdir()
    config = containment.run_agent_config(export=export, scratch=scratch, environment=environment, profile=PROFILE, protected=(root / "protected",))
    layers = launch.read_layers(home, machine)
    plan = launch.build_plan(codex=codex, home=home, export=export, model=MODEL, effort=EFFORT, config=config, layers=layers)
    launch.verify(layers, plan)
    # Only the settings under test: a restricted permission profile makes Codex apply a seatbelt of its own to read instruction
    # files, which cannot run inside the seatbelt that keeps this test off the network.
    flags = [argument for key, text in plan.overrides if key in ("project_root_markers", "skills", "projects") for argument in ("-c", f"{key}={text}")]

    inherited_prompt = rendered_text(offline(codex, home, export, "debug", "prompt-input", "hello"))
    inherited_servers = offline(codex, home, export, "mcp", "list").stdout.decode()
    assert "ANCESTOR-INSTRUCTIONS-MARKER" in inherited_prompt and "ancestor_server" in inherited_servers  # the control: the fixture is seen
    assert "USER-SKILL-MARKER" in inherited_prompt and "REPO-SKILL-MARKER" in inherited_prompt

    launched_prompt = rendered_text(offline(codex, home, export, *flags, "debug", "prompt-input", "hello"))
    launched_servers = offline(codex, home, export, *flags, "mcp", "list").stdout.decode()
    assert "ANCESTOR-INSTRUCTIONS-MARKER" not in launched_prompt and "ancestor_server" not in launched_servers
    assert "USER-SKILL-MARKER" not in launched_prompt and "REPO-SKILL-MARKER" not in launched_prompt
    assert "<skills_instructions>" not in launched_prompt and "hello" in launched_prompt


# --- The same effective permissions under a probe and a session --------------------------------------------------------------


def records_of(world: World) -> list[dict]:
    return [json.loads(line) for line in (world.home / "stub-record.jsonl").read_text().splitlines()]


def test_the_probe_and_the_session_see_the_same_effective_permissions(world: World) -> None:
    plan = world.prepare()
    flags = [f"{key}={text}" for key, text in plan.overrides]
    observed = containment.qualify_run_agent_config(world.config, export=world.export, scratch=world.scratch,
                                                    protected_probe=world.protected / "probe.txt", codex=str(world.codex),
                                                    home=world.home, overrides=flags)
    assert all(observed.values())
    done = subprocess.run(plan.argv("Do the work as specified."), env={"CODEX_HOME": str(world.home), "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    entries = records_of(world)
    sandbox = [entry for entry in entries if entry["mode"] == "sandbox"]
    session = [entry for entry in entries if entry["mode"] == "session"]
    assert len(session) == 1 and sandbox
    effective = effective_of(world, plan)["permissions"][PROFILE]
    for entry in sandbox:
        assert entry["profile"] == entry["selected"] == PROFILE and entry["include_managed"] is True
        assert (entry["filesystem"], entry["network"]) == (effective["filesystem"], effective["network"])
    assert (session[0]["filesystem"], session[0]["network"]) == (effective["filesystem"], effective["network"])
    assert session[0]["profile"] == PROFILE and session[0]["cwd"] == str(world.export) and session[0]["model"] == MODEL
    assert session[0]["notify"] == [] and session[0]["prompt"] == "Do the work as specified."
    assert all(value is False for value in session[0]["mcp"].values())
    assert session[0]["memories"]["use_memories"] is False and session[0]["features"]["hooks"] is False


@pytest.mark.parametrize("field", ["codex", "home", "export"])
def test_a_plan_names_absolute_paths_only(world: World, field: str) -> None:
    with pytest.raises(LaunchRefused) as caught:
        replace(world.prepare(), **{field: "relative/path"})
    assert caught.value.reason is LaunchReason.PLAN_INVALID
    with pytest.raises(LaunchRefused):
        replace(world.prepare(), model="bad name; rm")


def test_the_probe_of_an_existing_home_needs_its_overrides_and_never_writes_that_home(world: World) -> None:
    before = {path.name: path.read_bytes() for path in world.home.iterdir()}
    with pytest.raises(SandboxRefused) as caught:
        containment.qualify_run_agent_config(world.config, export=world.export, scratch=world.scratch,
                                             protected_probe=world.protected / "probe.txt", codex=str(world.codex), home=world.home)
    assert caught.value.reason is Reason.POLICY_INVALID
    plan = world.prepare()
    containment.qualify_run_agent_config(world.config, export=world.export, scratch=world.scratch,
                                         protected_probe=world.protected / "probe.txt", codex=str(world.codex), home=world.home,
                                         overrides=[f"{key}={text}" for key, text in plan.overrides])
    assert {path.name: path.read_bytes() for path in world.home.iterdir() if path.name != "stub-record.jsonl"} == before


def test_a_probe_in_the_throwaway_home_selects_the_profile_the_configuration_defines(world: World) -> None:
    observed = containment.qualify_run_agent_config(world.config, export=world.export, scratch=world.scratch,
                                                    protected_probe=world.protected / "probe.txt", codex=str(world.codex))
    assert all(observed.values()) and containment.selected_profile(world.config) == PROFILE


# --- Script and the pane -----------------------------------------------------------------------------------------------------


def test_the_launch_script_replaces_itself_with_the_session_in_the_bound_home(world: World) -> None:
    plan = world.prepare()
    prompt = "Line one.\nLine two with 'quotes' and \"double\" and $dollar and `ticks`."
    path = launch.write_launch_script(world.work, plan, prompt, stop_paths=(), pins=())
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    lines = path.read_text().splitlines()
    assert lines[0] == "#!/bin/sh" and lines[1].startswith("exec ")
    command = shlex.split(path.read_text().split("exec ", 1)[1])
    assert command[:2] == ["/usr/bin/env", f"CODEX_HOME={world.home}"] and command[2:] == plan.argv(prompt)


IDLE = ProcessIdentity(4242, 100, 5)


class Terminal:
    def __init__(self, panes, *, idle=True, exits=True, shell_after=0):
        self.layouts = [panes] if isinstance(panes, list) and panes and not isinstance(panes[0], list) else panes
        self.calls = 0
        self.is_idle, self.exits, self.shell_after = idle, exits, shell_after
        self.sent: list[tuple[str, str]] = []
        self.quit = False
        self.polls = 0

    def panes(self):
        layout = self.layouts[min(self.calls, len(self.layouts) - 1)]
        self.calls += 1
        return layout

    def idle(self, pane):
        return self.is_idle

    def shell_ready(self, pane):
        self.polls += 1
        return self.quit and self.polls > self.shell_after

    def send_line(self, pane, text):
        self.sent.append((pane.pane_id, text))
        if text == "/quit" and self.exits:
            self.quit = True


def pane(pane_id: str, left: int, top: int, process=IDLE, tab="1") -> launch.Pane:
    return launch.Pane(pane_id, tab, left, top, f"/dev/ttys{pane_id}", process)


LAYOUT = [pane("1", 0, 0, None), pane("2", 0, 30), pane("3", 100, 0, None), pane("4", 100, 30, None), pane("9", 0, 0, None, tab="2")]


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def reader_for(terminal: Terminal):
    def read(pid):
        if terminal.quit or pid != IDLE.pid:
            return None
        return ProcessState(IDLE, 1, pid, pid, 2)
    return read


def run_relaunch(terminal: Terminal, **kwargs):
    clock = Clock()
    arguments = dict(tab_id="1", expect=IDLE, script=Path("/work/launch.sh"), clock=clock, sleep=clock.sleep, reader=reader_for(terminal))
    arguments.update(kwargs)
    return launch.relaunch(terminal, **arguments)


def test_the_bottom_left_pane_is_found_from_the_layout_of_the_named_tab() -> None:
    assert launch.bottom_left(LAYOUT, "1").pane_id == "2" and launch.bottom_left(LAYOUT, "2").pane_id == "9"
    with pytest.raises(LaunchRefused) as none:
        launch.bottom_left(LAYOUT, "7")
    assert none.value.reason is LaunchReason.PANE_UNRESOLVED
    with pytest.raises(LaunchRefused) as tied:
        launch.bottom_left([pane("a", 0, 5), pane("b", 0, 5)], "1")
    assert tied.value.reason is LaunchReason.PANE_UNRESOLVED


def test_the_idle_session_is_quit_once_waited_out_and_the_script_runs_in_the_same_pane() -> None:
    terminal = Terminal(LAYOUT, shell_after=3)
    result = run_relaunch(terminal)
    assert terminal.sent == [("2", "/quit"), ("2", "/bin/sh /work/launch.sh")]
    assert result.pane_id == "2" and result.tty == "/dev/ttys2" and result.previous == IDLE


def test_a_quit_session_whose_pid_another_users_process_took_is_waited_out_by_its_holder() -> None:
    terminal = Terminal(LAYOUT)

    def read(pid):
        if terminal.quit:
            raise ContainmentError("cannot establish process identity")  # proc_pidinfo, for another user's process
        return ProcessState(IDLE, 1, pid, pid, 2)

    run_relaunch(terminal, reader=read, holder=lambda pid: ProcessIdentity(IDLE.pid, IDLE.seconds + 1, 0))
    assert terminal.sent == [("2", "/quit"), ("2", "/bin/sh /work/launch.sh")]


def test_the_script_path_is_quoted_for_the_shell() -> None:
    terminal = Terminal(LAYOUT)
    run_relaunch(terminal, script=Path("/work dir/it's.sh"))
    assert terminal.sent[1][1] == "/bin/sh " + shlex.quote("/work dir/it's.sh")


@pytest.mark.parametrize("make, reason", [
    (lambda: Terminal(LAYOUT, idle=False), LaunchReason.PANE_BUSY),
    (lambda: Terminal([pane("2", 0, 30, ProcessIdentity(777, 1, 1))]), LaunchReason.PANE_NOT_EXPECTED),
    (lambda: Terminal([pane("2", 0, 30, None)]), LaunchReason.PANE_NOT_EXPECTED),
    (lambda: Terminal([pane("a", 0, 5), pane("b", 0, 5)]), LaunchReason.PANE_UNRESOLVED),
    (lambda: Terminal([LAYOUT, [pane("2", 0, 31)] + LAYOUT[:1]]), LaunchReason.PANE_CHANGED),
])
def test_a_pane_that_is_busy_other_ambiguous_or_changing_is_left_alone(make, reason: LaunchReason) -> None:
    terminal = make()
    with pytest.raises(LaunchRefused) as caught:
        run_relaunch(terminal)
    assert caught.value.reason is reason and terminal.sent == []
    assert "quit_sent" not in caught.value.detail  # a failure before any send does not claim the quit went


@pytest.mark.parametrize("options, reason", [({"exits": False}, LaunchReason.QUIT_TIMEOUT), ({"shell_after": 10**6}, LaunchReason.SHELL_TIMEOUT)])
def test_a_session_that_does_not_exit_or_a_shell_that_never_returns_is_left_alone_and_nothing_more_is_typed(
        options: dict, reason: LaunchReason) -> None:
    terminal = Terminal(LAYOUT, **options)
    with pytest.raises(LaunchRefused) as caught:
        run_relaunch(terminal, wait_seconds=5.0)
    assert caught.value.reason is reason and "quit_sent" in caught.value.detail
    assert terminal.sent == [("2", "/quit")]  # quit is not sent again, and the script is not typed into a shell that is not there


@pytest.mark.parametrize("fail", ["first_send", "shell_check", "second_send"])
def test_every_terminal_failure_from_the_first_send_on_says_the_quit_may_have_gone(fail: str) -> None:
    """A terminal command that fails may have delivered some of its text, so a refusal after the first send always carries ``quit_sent``."""

    class Failing(Terminal):
        def send_line(self, pane, text):
            super().send_line(pane, text)
            if (fail == "first_send" and text == "/quit") or (fail == "second_send" and text != "/quit"):
                raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "a terminal command failed")

        def shell_ready(self, pane):
            if fail == "shell_check":
                raise LaunchRefused(LaunchReason.TERMINAL_FAILED, "a terminal command failed")
            return super().shell_ready(pane)

    terminal = Failing(LAYOUT)
    with pytest.raises(LaunchRefused) as caught:
        run_relaunch(terminal)
    assert caught.value.reason is LaunchReason.TERMINAL_FAILED and "quit_sent" in caught.value.detail
    assert terminal.sent[0] == ("2", "/quit") and ("2", "/quit") not in terminal.sent[1:]


def test_the_exit_is_waited_for_by_exact_process_identity_and_nothing_is_signalled(monkeypatch) -> None:
    """The flow reads process state and sends no signal: a reused pid is not the session, and ``kill`` is never called."""
    killed: list[tuple] = []
    monkeypatch.setattr(os, "kill", lambda *args: killed.append(args))
    reused = ProcessIdentity(IDLE.pid, 999, 9)
    terminal = Terminal(LAYOUT)
    seen = {"calls": 0}

    def read(pid):
        seen["calls"] += 1
        return ProcessState(reused if terminal.quit else IDLE, 1, pid, pid, 2) if seen["calls"] < 50 else None

    run_relaunch(terminal, reader=read)
    assert killed == [] and terminal.sent[-1][1].startswith("/bin/sh ")


# --- Credentials and secrets -------------------------------------------------------------------------------------------------


def test_no_credential_file_is_opened_and_no_secret_reaches_a_hash_input_a_plan_or_an_argument(world: World, monkeypatch) -> None:
    (world.home / "auth.json").write_text(json.dumps({"tokens": {"access_token": SECRET}}))
    (world.home / ".env").write_text(f"API_KEY={SECRET}\n")
    world.home_config(HOME_CONFIG + f'\n[model_providers.p]\nname = "P"\nexperimental_bearer_token = "{SECRET}"\n')
    inputs: list[bytes] = []
    real_digest = inventory._digest

    def recording(chunks):
        chunks = list(chunks)
        inputs.extend(chunks)
        return real_digest(chunks)

    opened: list[str] = []
    real_open = open

    def watching(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(inventory, "_digest", recording)
    monkeypatch.setattr("builtins.open", watching)
    plan = world.prepare()
    result = world.inventory()
    monkeypatch.undo()
    assert not any(name.endswith(("auth.json", ".env")) for name in opened)
    assert not any(SECRET.encode() in chunk for chunk in inputs)
    assert SECRET not in json.dumps(result.projection()) and SECRET not in json.dumps(plan.projection())
    assert SECRET not in (world.work / launch.PLAN_FILE).read_text() and not any(SECRET in part for part in plan.argv("two words"))
    assert next(fact for fact in result.facts if fact.label == "dotenv").digest is None


def test_a_refusal_names_a_fixed_setting_and_never_a_value_or_a_user_chosen_name(world: World) -> None:
    world.managed(f'[mcp_servers."{SECRET}"]\ncommand = "x"\n[shell_environment_policy.set]\nPath = "{SECRET}"\n')
    with pytest.raises(LaunchRefused) as caught:
        world.prepare()
    assert SECRET not in str(caught.value) and SECRET not in " ".join(caught.value.detail)
    assert set(caught.value.detail) <= {"mcp_servers", "shell_environment_policy.set"}


def test_an_unreadable_configuration_is_an_inventory_refusal_without_its_text(world: World) -> None:
    world.home_config(f'key = "{SECRET}\n')  # unterminated string
    with pytest.raises(InventoryRefused) as caught:
        world.prepare()
    assert caught.value.reason is InventoryReason.UNPARSEABLE and SECRET not in str(caught.value)


# --- The terminal port --------------------------------------------------------------------------------------------------------


class Commands:
    """A stand-in for the terminal's and the process table's command lines: it answers by program and arguments, records every call,
    and has no way to reach a real terminal."""

    def __init__(self, panes=None, *, group: dict[str, int | None] | None = None, screens=None, command: dict[int, str] | None = None) -> None:
        self.panes_json = json.dumps(panes if panes is not None else [])
        self.group = group or {}
        self.screens = screens if screens is not None else ["Ask Codex to do anything"]
        self.command = command or {}
        self.calls: list[tuple[list[str], bytes | None]] = []
        self.failing: tuple[str, ...] | None = None

    def __call__(self, argv, input=None):
        self.calls.append((list(argv), input))
        if self.failing is not None and tuple(argv[: len(self.failing)]) == self.failing:
            return subprocess.CompletedProcess(argv, 1, b"", b"")
        if argv[:3] == ["wezterm", "cli", "list"]:
            out = self.panes_json
        elif argv[:3] == ["wezterm", "cli", "get-text"]:
            out = "\n".join(self.screens if isinstance(self.screens, list) else [self.screens]) + "\n"
        elif argv[:3] == ["wezterm", "cli", "send-text"]:
            out = ""
        elif argv[0] == "ps" and argv[1] == "-t":
            tty = argv[2]
            leader = self.group.get(tty)
            out = "" if tty not in self.group else f"{leader or 5} {leader or 0}\n 999 {leader or 0}\n"
        elif argv[0] == "ps" and argv[1] == "-p":
            out = self.command.get(int(argv[2]), "-zsh") + "\n"
        else:
            raise AssertionError(f"unexpected command {argv}")
        return subprocess.CompletedProcess(argv, 0, out.encode(), b"")

    def sent(self) -> list[tuple[str, str]]:
        return [(call[0][call[0].index("--pane-id") + 1], (call[1] or call[0][-1].encode()).decode())
                for call in self.calls if call[0][:3] == ["wezterm", "cli", "send-text"]]


def listed(pane_id: int, tab: int, left: int, top: int, tty: str | None) -> dict:
    return {"window_id": 0, "tab_id": tab, "pane_id": pane_id, "left_col": left, "top_row": top, "tty_name": tty, "title": "t"}


def states(table: dict[int, ProcessIdentity]):
    return lambda pid: ProcessState(table[pid], 1, pid, pid, 2) if pid in table else None


def terminal_with(commands: Commands, table: dict[int, ProcessIdentity] | None = None, sleeps: list[float] | None = None):
    return launch.WezTermTerminal(wezterm="wezterm", run=commands, reader=states(table or {}), sleep=(sleeps if sleeps is not None else []).append)


def test_the_panes_come_from_the_terminal_list_and_the_foreground_leader_of_each_tty() -> None:
    leader = ProcessIdentity(4242, 100, 5)
    commands = Commands([listed(7, 3, 0, 30, "/dev/ttys004"), listed(8, 3, 100, 0, "/dev/ttys005"), listed(9, 3, 100, 30, None)],
                        group={"ttys004": 4242, "ttys005": None})
    panes = terminal_with(commands, {4242: leader}).panes()
    assert [(pane.pane_id, pane.tab_id, pane.left, pane.top, pane.tty) for pane in panes] == [
        ("7", "3", 0, 30, "/dev/ttys004"), ("8", "3", 100, 0, "/dev/ttys005"), ("9", "3", 100, 30, "")]
    assert [pane.process for pane in panes] == [leader, None, None]  # a tty with no leader in the table has no process; no tty has none
    assert commands.calls[0][0] == ["wezterm", "cli", "list", "--format", "json"]
    assert ["ps", "-t", "ttys004", "-o", "pid=,tpgid="] in [call[0] for call in commands.calls]
    assert launch.bottom_left(panes, "3").pane_id == "7"


@pytest.mark.parametrize("make", [
    lambda: Commands([listed(7, 3, 0, 0, "/dev/ttys004")], group={"ttys004": 4242}),
])
def test_a_pane_whose_leader_is_not_in_the_table_or_not_a_process_has_none(make) -> None:
    assert terminal_with(make(), {}).panes()[0].process is None  # the reader finds no such process


def test_a_tty_with_two_foreground_groups_has_no_leader() -> None:
    commands = Commands([listed(7, 3, 0, 0, "/dev/ttys004")])
    original = commands.__call__

    def two_groups(argv, input=None):
        if argv[0] == "ps" and argv[1] == "-t":
            commands.calls.append((list(argv), input))
            return subprocess.CompletedProcess(argv, 0, b"4242 4242\n 99 99\n", b"")
        return original(argv, input)

    terminal = launch.WezTermTerminal(run=two_groups, reader=states({4242: ProcessIdentity(4242, 1, 1), 99: ProcessIdentity(99, 1, 1)}))
    assert terminal.panes()[0].process is None


@pytest.mark.parametrize("answer", ["not json", "{}", "[1]", json.dumps([{"pane_id": 1}]), json.dumps([{"pane_id": True, "tab_id": 1, "left_col": 0, "top_row": 0}])])
def test_a_pane_list_of_an_unknown_shape_is_refused(answer: str) -> None:
    commands = Commands()
    commands.panes_json = answer
    with pytest.raises(LaunchRefused) as caught:
        terminal_with(commands).panes()
    assert caught.value.reason is LaunchReason.TERMINAL_FAILED


def test_a_failing_terminal_command_or_process_table_is_refused_and_nothing_is_typed() -> None:
    commands = Commands([listed(7, 3, 0, 0, "/dev/ttys004")], group={"ttys004": 4242})
    commands.failing = ("wezterm", "cli", "list")
    with pytest.raises(LaunchRefused) as caught:
        terminal_with(commands).panes()
    assert caught.value.reason is LaunchReason.TERMINAL_FAILED
    typing = Commands()
    typing.failing = ("wezterm", "cli", "send-text")
    with pytest.raises(LaunchRefused) as unsent:  # a paste that failed is not a paste that went
        terminal_with(typing).send_line(launch.Pane("7", "3", 0, 0, "/dev/ttys004", None), "/quit")
    assert unsent.value.reason is LaunchReason.TERMINAL_FAILED and len(typing.calls) == 1
    odd = Commands([listed(7, 3, 0, 0, "/dev/ttys004")])
    odd.group = {}
    original = odd.__call__
    terminal = launch.WezTermTerminal(run=lambda argv, input=None: subprocess.CompletedProcess(argv, 0, b"garbage\n", b"") if argv[0] == "ps"
                                      else original(argv, input), reader=states({}))
    with pytest.raises(LaunchRefused):
        terminal.panes()
    assert commands.sent() == [] and odd.sent() == []


def test_a_command_that_cannot_run_or_times_out_is_refused() -> None:
    def broken(argv, input=None):
        raise subprocess.TimeoutExpired(argv, 1)

    with pytest.raises(LaunchRefused) as caught:
        launch.WezTermTerminal(run=broken).panes()
    assert caught.value.reason is LaunchReason.TERMINAL_FAILED


@pytest.mark.parametrize("screen, idle", [
    (["Ask Codex to do anything"], True),
    (["> output", "Ask Codex to do anything", "gpt-6.1-sol xhigh"], True),
    (["Working (3s • esc to interrupt)", "Ask Codex to do anything"], False),
    (["Pursuing goal", "Ask Codex to do anything"], False),
    (["Ask Codex to do anything", "press ESC TO INTERRUPT"], False),
    (["Ask Codex to do anything", "› 1. Yes, proceed"], False),
    (["$ "], False), ([], False)])
def test_a_session_is_idle_only_with_an_empty_input_and_no_sign_of_work_or_a_dialog(screen: list[str], idle: bool) -> None:
    assert launch.screen_is_idle(screen) is idle
    commands = Commands([listed(7, 3, 0, 0, "/dev/ttys004")], screens=screen or [""])
    assert terminal_with(commands).idle(launch.Pane("7", "3", 0, 0, "/dev/ttys004", None)) is idle


def load_watcher():
    """The supervisor's screen watcher, loaded by its path: its file name has a hyphen, so it cannot be imported by name."""
    spec = importlib.util.spec_from_file_location("wait_codex_watcher", Path(__file__).with_name("wait-codex.py"))
    watcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(watcher)
    return watcher


def watcher_finds_idle(watcher, monkeypatch, lines: list[str]) -> bool:
    """Whether ``watcher.watch`` takes six polls of ``lines`` for an idle session. A screen it takes for work goes on being polled,
    which ends here when the polls run out; one it takes for a dialog that needs attention ends the watch with status 3."""
    polls = iter([lines] * 6)
    shown = io.StringIO()
    with monkeypatch.context() as patched:
        patched.setattr(watcher.time, "time", lambda: 100)
        patched.setattr(watcher.time, "sleep", lambda seconds: None)
        patched.setattr(watcher, "latest_reply", lambda session_id, replies: None)
        patched.setattr(watcher, "codex_pane", lambda session_id: (29, None))
        patched.setattr(watcher, "screen_tail", lambda pane: next(polls))
        with contextlib.redirect_stdout(shown):
            try:
                status = watcher.watch("synthetic-session", Path("unused"))
            except StopIteration:
                return False
    return status == 0 and "idle without a reply record" in shown.getvalue()


def test_the_screen_markers_and_the_eight_line_slice_are_those_of_the_supervisors_watcher(monkeypatch) -> None:
    """``launch.py`` copies the idle, busy and menu markers and the slice of the screen that the watcher reads, because the watcher
    cannot be imported by name. Both are run on the same screens, so a change to one that leaves the other behind fails here."""
    watcher = load_watcher()
    idle = launch.IDLE_MARKER
    screens = [[idle], ["> output", idle, "gpt-6.1-sol xhigh"], ["no placeholder"], [*launch.BUSY_MARKERS, idle], ["› 1. Yes, proceed", idle],
               [idle, "press ESC TO INTERRUPT"]] + [[marker, idle] for marker in launch.BUSY_MARKERS]
    for lines in screens:
        assert watcher_finds_idle(watcher, monkeypatch, lines) is launch.screen_is_idle(lines), lines
    assert launch.screen_is_idle([idle]) and not launch.screen_is_idle(["no placeholder"])
    text = "".join(f"line {number}\n\n" for number in range(20))  # blank lines are dropped before the last eight are kept
    monkeypatch.setattr(watcher, "run_command", lambda argv: subprocess.CompletedProcess(argv, 0, text, ""))
    terminal = launch.WezTermTerminal(run=lambda argv, input=None: subprocess.CompletedProcess(argv, 0, text.encode(), b""))
    expected = [f"line {number}" for number in range(12, 20)]
    assert watcher.screen_tail(7) == terminal.screen(launch.Pane("7", "3", 0, 0, "/dev/ttys004", None)) == expected


@pytest.mark.parametrize("name, ready", [("-zsh", True), ("/bin/bash", True), ("sh", True), ("codex", False), ("node", False)])
def test_the_shell_is_ready_when_a_shell_leads_the_foreground_of_the_tty(name: str, ready: bool) -> None:
    commands = Commands(group={"ttys004": 4242}, command={4242: name})
    assert terminal_with(commands).shell_ready(launch.Pane("7", "3", 0, 0, "/dev/ttys004", None)) is ready
    assert not terminal_with(Commands(group={})).shell_ready(launch.Pane("7", "3", 0, 0, "/dev/ttys004", None))
    assert not terminal_with(commands).shell_ready(launch.Pane("7", "3", 0, 0, "", None))


def test_a_line_is_pasted_and_entered_after_a_pause_and_a_second_line_is_never_one_command() -> None:
    commands, sleeps = Commands(), []
    terminal = terminal_with(commands, sleeps=sleeps)
    pane = launch.Pane("7", "3", 0, 0, "/dev/ttys004", None)
    terminal.send_line(pane, "/quit")
    assert [call[0] for call in commands.calls] == [["wezterm", "cli", "send-text", "--pane-id", "7"],
                                                   ["wezterm", "cli", "send-text", "--pane-id", "7", "--no-paste", "\r"]]
    assert commands.calls[0][1] == b"/quit" and sleeps == [launch.PASTE_SETTLE_SECONDS]
    for bad in ("", "two\nlines", "carriage\rreturn", "nul\0"):
        with pytest.raises(LaunchRefused):
            terminal.send_line(pane, bad)
    assert len(commands.calls) == 2


def test_every_terminal_command_goes_to_the_control_socket_while_the_server_has_one(tmp_path: Path, monkeypatch) -> None:
    inherited, control, seen = tmp_path / "mux.sock", tmp_path / "mux.sock.control", tmp_path / "seen"
    program = tmp_path / "wezterm"
    program.write_text(f'#!/bin/sh\necho "${{WEZTERM_UNIX_SOCKET-unset}}" >> {shlex.quote(str(seen))}\n')
    program.chmod(0o700)
    terminal = launch.WezTermTerminal(wezterm=str(program), sleep=lambda seconds: None)
    pane = launch.Pane("7", "3", 0, 0, "/dev/ttys004", None)

    def sockets() -> list[str]:
        """The socket each command was given: one read of the screen, then the paste and the Enter key."""
        seen.unlink(missing_ok=True)
        terminal.screen(pane)
        terminal.send_line(pane, "/quit")
        return seen.read_text().splitlines()

    monkeypatch.setenv("WEZTERM_UNIX_SOCKET", str(inherited))
    assert sockets() == [str(inherited)] * 3
    control.touch()  # the server restarted with a second socket
    assert sockets() == [str(control)] * 3
    assert os.environ["WEZTERM_UNIX_SOCKET"] == str(inherited)  # what this process starts otherwise keeps the inherited one
    monkeypatch.delenv("WEZTERM_UNIX_SOCKET")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".control").touch()  # no socket is named, so a file of that name says nothing
    assert sockets() == ["unset"] * 3


def test_the_real_terminal_drives_the_relaunch_in_the_named_pane_and_types_exactly_two_lines() -> None:
    leader = ProcessIdentity(4242, 100, 5)
    commands = Commands([listed(1, 3, 0, 0, "/dev/ttys001"), listed(2, 3, 0, 30, "/dev/ttys002"), listed(3, 4, 0, 30, "/dev/ttys003")],
                        group={"ttys001": None, "ttys002": 4242, "ttys003": None}, command={4242: "zsh"})
    state = {"quit": False}
    base = commands.__call__

    def stateful(argv, input=None):
        if argv[:3] == ["wezterm", "cli", "send-text"] and input == b"/quit":
            state["quit"] = True
        return base(argv, input)

    terminal = launch.WezTermTerminal(run=stateful, reader=states({4242: leader}), sleep=lambda seconds: None)
    clock = Clock()

    def exits(pid):
        return None if state["quit"] else ProcessState(leader, 1, pid, pid, 2)

    result = launch.relaunch(terminal, tab_id="3", expect=leader, script=Path("/work/launch.sh"), clock=clock, sleep=clock.sleep, reader=exits)
    assert result.pane_id == "2"
    assert commands.sent() == [("2", "/quit"), ("2", "\r"), ("2", "/bin/sh /work/launch.sh"), ("2", "\r")]
    assert all(call[0][0] in ("wezterm", "ps") for call in commands.calls)


def test_describing_a_pane_types_nothing() -> None:
    leader = ProcessIdentity(4242, 100, 5)
    commands = Commands([listed(2, 3, 0, 30, "/dev/ttys002")], group={"ttys002": 4242})
    shown = launch.describe_pane(terminal_with(commands, {4242: leader}), "3")
    assert shown == {"pane_id": "2", "tab_id": "3", "tty": "/dev/ttys002", "idle": True,
                     "process": {"pid": 4242, "seconds": 100, "microseconds": 5}}
    assert commands.sent() == []


# --- The start message and the evidence note ----------------------------------------------------------------------------------

RUN = hashlib.sha256(b"run").hexdigest()
SHIM = re.compile(r"(?<![\w./-])/usr/bin/python3(?![\w.-])")  # the Xcode shim as a whole path, written independently of ``launch.py``
OBJECTIVE = f"Mdtools research run {RUN} (research {hashlib.sha256(b'research').hexdigest()}, slot 1). Apply only the frozen brief."


def message_for(**changes) -> str:
    arguments = dict(run_id=RUN, objective=OBJECTIVE, brief_view="/work/ab/view/brief.json", note="/work/ab/view/brief-evidence-note.md",
                     note_sha256=hashlib.sha256(b"note").hexdigest(), export="/work/ab/export", scratch="/work/ab/scratch",
                     client="/work/ab/relay/client/relay_client.py")
    arguments.update(changes)
    return launch.start_message(**arguments)


def test_the_start_message_states_the_protocol_with_the_silent_interpreter() -> None:
    message = message_for()
    python = f"{launch.AGENT_PYTHON} -I -B /work/ab/relay/client/relay_client.py"
    for verb in ("preflight_start", "preflight_finish", "register", "advance", "finish_evaluation"):
        assert f"    {python} {verb} --reading <file>\n" in message
    assert f"    {python} qualify_session\n" in message
    assert f"    {python} submit --root /work/ab/export <repository-relative file>...\n" in message
    assert f"    {python} stop --reason suspected_evaluator_defect|brief_contract_conflict|scope_insufficient|agent_stop\n" in message
    assert f"\n{OBJECTIVE}\n" in message and message.startswith(f"mdtools run {RUN}\n")
    for rule in ("Send one request at a time. After a request has printed its final output, never send it again",
                 "Never read, list or write the relay's inbox or replies directories by hand",
                 "The controller reads each answer from the output of an `exec` call and from nothing else",
                 "never collect an answer with `wait` alone, and never start the client again to get an answer again",
                 '```\n// @exec: {"yield_time_ms": 20000}\nconst r = await tools.exec_command({cmd: "<the client command>", yield_time_ms: 10000});\n'
                 'text(JSON.stringify(r));\n```',
                 '```\n// @exec: {"yield_time_ms": 330000}\nconst r = await tools.write_stdin({session_id: 0, chars: "", yield_time_ms: 300000});\n'
                 'text(JSON.stringify(r));\n```',
                 "Repeat that call until the printed result has an exit_code",
                 "If a request is refused, do not send it again and do not work around it"):
        assert rule in message
    assert "--sequence" not in message and "own wait" not in message
    order = [message.index(text) for text in ("send preflight_start", "send preflight_finish", "Send qualify_session once", "Implement the brief",
                                               "Send submit once", "send register once", "in this same automatic turn",
                                               "Send advance once", "send finish_evaluation", "When finished is true")]
    assert order == sorted(order)
    assert "SHA-256 " + hashlib.sha256(b"note").hexdigest() in message and "/work/ab/view/brief-evidence-note.md" in message


def test_the_first_call_of_a_request_yields_long_after_the_process_it_starts_would_be_waited_for() -> None:
    """A cell that yielded before ``exec_command`` returned would end the first call with no running process in its output, which the
    relay's check of the rollout reads as a client that was never shown running. Codex 0.162.0 yields a cell one second after its yield
    time at the earliest, so the cell's time is twice the wait."""
    message = message_for()
    cell = int(re.search(r'// @exec: \{"yield_time_ms": (\d+)\}\nconst r = await tools\.exec_command', message).group(1))
    waited = int(re.search(r'tools\.exec_command\(\{cmd: "<the client command>", yield_time_ms: (\d+)\}\)', message).group(1))
    assert cell >= 2 * waited and waited >= 1000


CLIENT_PATH = "/work/ab/relay/client/relay_client.py"
# Written out by hand, so that the program and the text of the message cannot both drift from what the relay's check accepts.
QUALIFICATION_START = ('// @exec: {"yield_time_ms": 20000}\n'
                       f'const r = await tools.exec_command({{cmd: "{launch.AGENT_PYTHON} -I -B {CLIENT_PATH} qualify_session", yield_time_ms: 10000}});\n'
                       'text(JSON.stringify(r));')


def test_the_start_message_gives_the_qualification_start_source_whole() -> None:
    """The relay's check compares the source the rollout recorded with this program, so the agent is given it as it is: the client of
    this run, the request ``qualify_session``, nothing for the agent to fill in."""
    assert launch.qualification_start_program(CLIENT_PATH) == QUALIFICATION_START
    assert f"\n```\n{QUALIFICATION_START}\n```\n" in message_for()


def test_every_exec_source_in_the_start_message_is_a_program_of_the_one_owner_without_indentation() -> None:
    """Each source is the text between two fence lines, which start in the first column: a recorded source with an indentation would
    not be the program the relay's check accepts."""
    blocks = re.findall(r"^```\n(.*?)\n```$", message_for(), flags=re.M | re.S)
    assert blocks == [launch.start_program("<the client command>"), launch.poll_program(0), launch.qualification_start_program(CLIENT_PATH)]
    assert all(not line.startswith(" ") for block in blocks for line in block.splitlines())


def test_the_programs_are_written_from_their_parts() -> None:
    assert launch.start_program("echo hi") == ('// @exec: {"yield_time_ms": 20000}\n'
                                               'const r = await tools.exec_command({cmd: "echo hi", yield_time_ms: 10000});\ntext(JSON.stringify(r));')
    assert launch.poll_program(7) == ('// @exec: {"yield_time_ms": 330000}\n'
                                      'const r = await tools.write_stdin({session_id: 7, chars: "", yield_time_ms: 300000});\ntext(JSON.stringify(r));')
    assert launch.client_command(CLIENT_PATH) == f"{launch.AGENT_PYTHON} -I -B {CLIENT_PATH}"


def test_the_start_message_is_pinned_byte_for_byte() -> None:
    """The run agent is told the programs the relay's check compares the rollout with, and every other word of the protocol. A
    change to any character of the message is a change of what the agent is told: it must be made on purpose, with this digest."""
    message = message_for()
    assert (hashlib.sha256(message.encode()).hexdigest(), len(message)) == (
        "61f9ea0d722f6a400554d1c207115ad442e4bb5c7b174d75ad4f9bae21e9130f", 6510)
    assert launch.client_command("/w x/it's/client.py") == f"{launch.AGENT_PYTHON} -I -B '/w x/it'\"'\"'s/client.py'"


@pytest.mark.parametrize("directory", ["plain", "client with space", "client's directory"])
def test_the_client_command_runs_the_named_client_through_a_shell_as_one_argument(tmp_path: Path, directory: str) -> None:
    # The exec tool runs the command through a shell, and an agent copies the program exactly, so the canonical command itself
    # must carry a path with a space or an apostrophe as one argument.
    client = tmp_path / directory / "client.py"
    client.parent.mkdir()
    client.write_text("import sys\nprint(repr(sys.argv[1:]))\n")
    command = launch.client_command(str(client)).replace(launch.AGENT_PYTHON, shlex.quote(sys.executable), 1)
    done = subprocess.run(["/bin/sh", "-c", f"{command} qualify_session"], capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout) == (0, "['qualify_session']\n")
    program = launch.qualification_start_program(str(client))
    assert launch.is_recorded_program(program, program) and json.dumps(launch.client_command(str(client)) + " qualify_session") in program


@pytest.mark.parametrize("command", ['say "hi"', "back\\slash", "two\nlines", 'quote" + (await tools.other()) + "', "caf\u00e9"])
def test_a_command_cannot_leave_the_string_it_is_written_in(command: str) -> None:
    program = launch.start_program(command)
    assert program.count("\n") == 2 and f"{{cmd: {json.dumps(command)}," in program


@pytest.mark.parametrize("session", [True, -1, 2**53, 1.0, "7", None])
def test_a_session_number_a_literal_cannot_hold_exactly_is_refused(session: object) -> None:
    with pytest.raises(ValueError):
        launch.poll_program(session)


def test_a_session_number_is_written_as_plain_digits() -> None:
    assert "session_id: 0," in launch.poll_program(0) and f"session_id: {2**53 - 1}," in launch.poll_program(2**53 - 1)


PROGRAM = launch.poll_program(5)


@pytest.mark.parametrize("recorded, same", [
    (PROGRAM, True), (PROGRAM + "\n", True), (PROGRAM + " \t\r\n\n", True),
    (" " + PROGRAM, False), ("\n" + PROGRAM, False), (PROGRAM + " //", False), (PROGRAM + ";", False), (PROGRAM + "\u00a0", False),
    (PROGRAM + "\x0b", False), (PROGRAM.replace("\n", "\r\n"), False), (PROGRAM[:-1], False), (launch.poll_program(6), False),
    (PROGRAM.encode(), False), (None, False), ("", False),
])
def test_a_recorded_source_is_the_program_only_when_it_is_the_whole_program(recorded: object, same: bool) -> None:
    """The one difference allowed is white space after the last character, which the tool's grammar lets a call end in."""
    assert launch.is_recorded_program(recorded, PROGRAM) is same


def test_the_start_message_never_names_the_system_interpreter_shim() -> None:
    """``/usr/bin/python3`` is a shim that prints an error to standard error inside the sandbox; the tools' own interpreter is
    silent. The rule holds for the constant, for the rendered text and for any field that would smuggle the shim in."""
    assert launch.AGENT_PYTHON != launch.XCODE_SHIM == "/usr/bin/python3"
    assert launch.AGENT_PYTHON.startswith(launch.AGENT_PYTHON_ROOT + "/") and not SHIM.search(message_for())
    assert not SHIM.search(launch.AGENT_PYTHON) and launch.AGENT_PYTHON.endswith("/usr/bin/python3")  # the same words, after the tools' root
    for field in ("export", "scratch", "client", "brief_view", "note"):
        with pytest.raises(LaunchRefused) as caught:
            message_for(**{field: "/usr/bin/python3/x"})
        assert caught.value.reason is LaunchReason.MESSAGE_INVALID


@pytest.mark.parametrize("token", SKILL_MENTIONS)
@pytest.mark.parametrize("field", ["objective", "export", "scratch", "client", "brief_view", "note"])
def test_the_start_message_is_refused_when_any_input_it_carries_can_select_a_host_skill(field: str, token: str) -> None:
    """Codex 0.162.0 loads an enabled host skill that a user message mentions as ``$name``, whatever ``skills.include_instructions``
    says (``collect_explicit_skill_mentions``, ``run_turn``). The message holds the objective, the note reference and every path, so
    it is refused rather than rewritten. No offline Codex command shows it: ``debug prompt-input`` does not run that turn."""
    value = f"Apply the brief {token} only." if field == "objective" else f"/work/ab/{token}/x"
    with pytest.raises(LaunchRefused) as caught:
        message_for(**{field: value})
    assert caught.value.reason is LaunchReason.MESSAGE_INVALID


@pytest.mark.parametrize("text", NOT_MENTIONS)
def test_a_dollar_that_names_nothing_does_not_refuse_the_start_message(text: str) -> None:
    assert f"/work/ab/{text}/export" in message_for(export=f"/work/ab/{text}/export")


def test_the_start_message_is_a_valid_launch_prompt(world: World) -> None:
    prompt = message_for()
    assert world.prepare().argv(prompt)[-1] == prompt and len(prompt) < launch.MAX_PROMPT_CHARACTERS
    script = launch.launch_script(world.prepare(), prompt, stop_paths=(), pins=())
    assert not SHIM.search(script) and shlex.split(script.split("exec ", 1)[1])[-1] == prompt


def test_the_evidence_note_is_the_fixed_header_and_the_supervisors_summary(tmp_path: Path) -> None:
    data = launch.evidence_note("Earlier runs of this mechanism family were rejected.\n")
    assert data.startswith(launch.NOTE_HEADER.encode()) and data.endswith(b"rejected.\n")
    assert b".loop/" in data and b"must not search" in data  # why the cited paths cannot be read
    for body in ("", "   ", "nul \0 inside", "control \x07 character", "x" * launch.MAX_NOTE_BYTES):
        with pytest.raises(LaunchRefused) as caught:
            launch.evidence_note(body)
        assert caught.value.reason is LaunchReason.NOTE_INVALID


def test_the_evidence_note_is_written_once_read_only_beside_the_untouched_brief(tmp_path: Path) -> None:
    view = tmp_path / "view"
    view.mkdir()
    brief = view / "brief.json"
    brief.write_bytes(b'{"record": "research_brief"}\n')
    before = hashlib.sha256(brief.read_bytes()).hexdigest()
    path, digest = launch.write_evidence_note(view, "Summary of the earlier runs.")
    assert path == view / launch.NOTE_FILE and digest == hashlib.sha256(path.read_bytes()).hexdigest()
    assert stat.S_IMODE(path.stat().st_mode) == 0o444
    assert hashlib.sha256(brief.read_bytes()).hexdigest() == before and sorted(entry.name for entry in view.iterdir()) == ["brief-evidence-note.md", "brief.json"]
    assert launch.write_evidence_note(view, "Summary of the earlier runs.") == (path, digest)  # the same note again is a no-op
    with pytest.raises(Exception):
        launch.write_evidence_note(view, "Another summary.")  # a different note never replaces it
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


# --- Finding the session ------------------------------------------------------------------------------------------------------

THREAD = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001"
OTHER = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0002"
MARKERS = (OBJECTIVE, f"mdtools run {RUN}")


def utc(moment: float) -> str:
    stamp = datetime.fromtimestamp(moment, timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + f"{stamp.microsecond // 1000:03d}Z"


class Sessions:
    """A synthetic Codex home with a sessions tree, and the rollouts a launch and its neighbours would leave there."""

    def __init__(self, root: Path) -> None:
        self.home, self.export = root / "codex-home", root / "work/export"
        self.export.mkdir(parents=True)
        (self.home / "sessions").mkdir(parents=True)
        self.launched_at = time.time() - 2
        self.now = self.launched_at + 10

    def day(self, moment: float) -> Path:
        local = time.localtime(moment)
        directory = self.home / "sessions" / f"{local.tm_year:04d}" / f"{local.tm_mon:02d}" / f"{local.tm_mday:02d}"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def name(self, thread: str, moment: float | None = None, suffix: str = "") -> str:
        local = time.strftime("%Y-%m-%dT%H-%M-%S", time.localtime(moment or self.launched_at + 1))
        return f"rollout-{local}-{thread}{suffix}.jsonl"

    def write(self, thread: str = THREAD, *, name: str | None = None, directory: Path | None = None, cwd: str | None = None,
              created: float | None = None, version: str = containment.CODEX_VERSION, source: object = "cli", texts=None, form: str = "response",
              meta_id: str | None = None, extra: dict | None = None, header_first: bool = True, mtime: float | None = None) -> Path:
        created = self.launched_at + 1 if created is None else created
        meta = {"id": meta_id or thread, "session_id": meta_id or thread, "timestamp": utc(created), "cwd": cwd or str(self.export),
                "originator": "test", "cli_version": version, "source": source, "model_provider": "provider-a",
                "base_instructions": {"text": "instructions"}, **(extra or {})}
        lines = [{"timestamp": utc(created), "ordinal": 0, "type": "session_meta", "payload": meta},
                 {"timestamp": utc(created), "ordinal": 1, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"}}]
        for index, text in enumerate(texts if texts is not None else ["\n".join(MARKERS)]):
            payload = ({"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]} if form == "response"
                       else {"type": "user_message", "message": text})
            lines.append({"timestamp": utc(created), "ordinal": 2 + index, "type": "response_item" if form == "response" else "event_msg",
                          "payload": payload})
        if not header_first:
            lines.reverse()
        path = (directory or self.day(created)) / (name or self.name(thread, created))
        path.write_bytes(b"".join(json.dumps(line).encode() + b"\n" for line in lines))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def find(self, **changes) -> launch.Session:
        arguments = dict(codex_home=self.home, export=self.export, markers=MARKERS, launched_at=self.launched_at, now=self.now)
        arguments.update(changes)
        return launch.find_session(**arguments)


@pytest.fixture
def sessions(tmp_path: Path) -> Sessions:
    return Sessions(Path(os.path.realpath(tmp_path)))


@pytest.mark.parametrize("extra", [{"payload": {"type": "message", "role": "user", "content": []}}, {"payload": {"type": "user_message", "message": "x"}}])
def test_a_rollout_line_with_a_payload_and_no_type_is_skipped_and_does_not_end_the_search(sessions: Sessions, extra: dict) -> None:
    wanted = sessions.write(THREAD)
    lines = wanted.read_bytes().splitlines(keepends=True)
    wanted.write_bytes(b"".join([lines[0], json.dumps(extra).encode() + b"\n", *lines[1:]]))  # before the message that names the session
    assert launch._user_texts(extra) == []
    assert sessions.find().rollout == wanted


def test_the_launched_sessions_rollout_is_found_among_other_sessions(sessions: Sessions) -> None:
    wanted = sessions.write(THREAD)
    sessions.write(OTHER, cwd=str(sessions.export.parent / "another-export"), created=sessions.launched_at + 1.5)  # another run's export
    sessions.write("0199aaaa-bbbb-7ccc-8ddd-eeeeffff0003", texts=["an unrelated conversation"])  # same export, another prompt
    found = sessions.find()
    assert found.thread_id == THREAD and found.rollout == wanted and found.created_at == utc(sessions.launched_at + 1)


def test_the_user_message_may_be_either_form_codex_writes_and_every_marker_must_be_in_one_message(sessions: Sessions) -> None:
    sessions.write(THREAD, form="event")
    assert sessions.find().thread_id == THREAD
    other = Sessions(sessions.home.parent / "second")
    other.write(THREAD, texts=[MARKERS[0], MARKERS[1]])  # the markers are split over two messages
    with pytest.raises(LaunchRefused) as caught:
        other.find()
    assert caught.value.reason is LaunchReason.SESSION_NOT_FOUND


@pytest.mark.parametrize("make", [
    lambda s: s.write(cwd=str(s.export.parent / "elsewhere")),
    lambda s: s.write(extra={"forked_from_id": OTHER}),
    lambda s: s.write(extra={"parent_thread_id": OTHER}),
    lambda s: s.write(source={"subagent": {"thread_spawn": {"parent_thread_id": OTHER, "depth": 1}}}),
    lambda s: s.write(version="0.161.0"),
    lambda s: s.write(meta_id=OTHER),
    lambda s: s.write(extra={"session_id": OTHER}),
    lambda s: s.write(created=s.launched_at - 60, mtime=s.launched_at + 1),
    lambda s: s.write(created=s.now + 120),
    lambda s: s.write(texts=["no marker here"]),
    lambda s: s.write(texts=[MARKERS[0]]),
    lambda s: s.write(header_first=False),
    lambda s: s.write(mtime=s.launched_at - 3600),
    lambda s: s.write(name=s.name(THREAD, suffix=f"_{OTHER}")),
    lambda s: s.write(name=s.name(THREAD).replace(".jsonl", ".jsonl.zst")),
    lambda s: s.write(name="not-a-rollout.jsonl"),
    lambda s: s.write(name=s.name(THREAD.upper())),
], ids=["cwd", "forked", "parent", "spawned", "version", "id", "session", "old-header", "future-header", "no-marker", "half-markers",
        "header-not-first", "old-file", "reverted-name", "cold", "not-a-name", "case"])
def test_a_rollout_that_is_not_this_sessions_is_never_chosen(sessions: Sessions, make) -> None:
    make(sessions)
    with pytest.raises(LaunchRefused) as caught:
        sessions.find()
    assert caught.value.reason is LaunchReason.SESSION_NOT_FOUND


def test_a_link_is_never_followed_to_a_rollout(sessions: Sessions, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    body = sessions.write(THREAD, directory=elsewhere, name="target.jsonl")
    day = sessions.day(sessions.launched_at + 1)
    (day / sessions.name(THREAD)).symlink_to(body)  # a link named like a rollout
    with pytest.raises(LaunchRefused) as caught:
        sessions.find()
    assert caught.value.reason is LaunchReason.SESSION_NOT_FOUND
    (day / sessions.name(THREAD)).unlink()
    (elsewhere / sessions.name(THREAD)).write_bytes(body.read_bytes())
    parent = day.parent
    day.rmdir()
    day.symlink_to(elsewhere)  # the day directory itself is a link to a directory that holds a fitting rollout
    with pytest.raises(LaunchRefused) as linked:
        sessions.find()
    assert linked.value.reason is LaunchReason.SESSION_NOT_FOUND and parent.is_dir()


def test_two_rollouts_that_both_fit_are_ambiguous_and_neither_is_chosen(sessions: Sessions) -> None:
    sessions.write(THREAD)
    sessions.write(OTHER, created=sessions.launched_at + 2)
    with pytest.raises(LaunchRefused) as caught:
        sessions.find()
    assert caught.value.reason is LaunchReason.SESSION_AMBIGUOUS


def test_no_rollout_yet_is_a_retryable_refusal_and_a_late_one_is_then_found(sessions: Sessions) -> None:
    for nothing in (lambda: sessions.find(), lambda: sessions.find(codex_home=sessions.home / "absent")):
        with pytest.raises(LaunchRefused) as caught:
            nothing()
        assert caught.value.reason is LaunchReason.SESSION_NOT_FOUND
    sessions.write(THREAD)
    assert sessions.find().thread_id == THREAD
    with pytest.raises(LaunchRefused):
        sessions.find(markers=())
    with pytest.raises(LaunchRefused):
        sessions.find(markers=("",))


def test_the_search_reads_each_candidate_only_as_far_as_it_needs(sessions: Sessions) -> None:
    other = sessions.write(OTHER, cwd=str(sessions.export.parent / "elsewhere"))
    other.write_bytes(other.read_bytes() + b"x" * (launch.MAX_ROLLOUT_LINE_BYTES + 1) + b"\n")  # a line past the bound
    wanted = sessions.write(THREAD)
    assert sessions.find().rollout == wanted


def test_the_rollout_name_and_header_are_those_of_codex_0_162_0(sessions: Sessions) -> None:
    """``sessions/YYYY/MM/DD/rollout-<local time>-<thread uuid>.jsonl`` with a ``session_meta`` first line stamped in UTC with
    milliseconds (``codex-rs/rollout/src/recorder.rs``, ``rollout_file_name.rs`` at tag ``rust-v0.162.0``)."""
    path = sessions.write(THREAD)
    assert re.fullmatch(r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-[0-9a-f-]{36}\.jsonl", path.name) and launch.ROLLOUT_NAME.fullmatch(path.name)
    assert path.parent.parent.parent.parent == sessions.home / "sessions"
    header = json.loads(path.read_text().splitlines()[0])
    assert header["type"] == "session_meta" and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", header["payload"]["timestamp"])
    assert launch._utc_seconds(header["payload"]["timestamp"]) == pytest.approx(sessions.launched_at + 1, abs=0.001)
    assert launch._utc_seconds("2026-10-16 12:00:00") is None and launch._utc_seconds(5) is None


# --- The relay as a child -----------------------------------------------------------------------------------------------------


def test_the_relay_command_line_is_the_relays_own_with_the_pinned_interpreter(tmp_path: Path) -> None:
    argv = launch.relay_argv(python="/venv/bin/python", script=Path("/repo/loops/research-supervisor/relay.py"), binding=Path("/state/binding.json"),
                             run_id=RUN, thread_id=THREAD, trace=Path("/home/sessions/2026/10/16/rollout.jsonl"))
    assert argv == ["/venv/bin/python", "-I", "-B", "/repo/loops/research-supervisor/relay.py", "serve", "--binding", "/state/binding.json",
                    "--run", RUN, "--thread", THREAD, "--trace", "/home/sessions/2026/10/16/rollout.jsonl"]
    for change in ({"python": "python"}, {"script": Path("relay.py")}, {"binding": Path("b.json")}, {"trace": Path("t.jsonl")},
                   {"run_id": "short"}, {"thread_id": "has space"}, {"thread_id": "-flag"}, {"thread_id": ""}):
        arguments = dict(python="/venv/bin/python", script=Path("/r.py"), binding=Path("/b.json"), run_id=RUN, thread_id=THREAD, trace=Path("/t.jsonl"))
        arguments.update(change)
        with pytest.raises(LaunchRefused) as caught:
            launch.relay_argv(**arguments)
        assert caught.value.reason is LaunchReason.RELAY_FAILED


class FakeChild:
    def __init__(self, pid: int = 4321, exits: int | None = None) -> None:
        self.pid, self.code = pid, exits

    def poll(self):
        return self.code


def test_a_relay_that_binds_is_recorded_by_its_process_identity(tmp_path: Path) -> None:
    bound, log = tmp_path / "replies/bound.json", tmp_path / "relay.log"
    bound.parent.mkdir()
    seen: dict = {}

    def popen(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        return FakeChild()

    ticks = []

    def sleep(seconds):
        ticks.append(seconds)
        if len(ticks) == 3:
            bound.write_text("{}")

    identity = ProcessIdentity(4321, 77, 8)
    child = launch.start_relay(["/venv/bin/python", "-I", "-B", "/r.py", "serve"], environment={"CLAUDE_CONFIG_DIR": "/cc2", "PATH": "/usr/bin"},
                               log=log, bound=bound, popen=popen, reader=states({4321: identity}), clock=lambda: 0.0, sleep=sleep)
    assert child.identity == identity and child.log == str(log) and seen["argv"] == ["/venv/bin/python", "-I", "-B", "/r.py", "serve"]
    assert seen["start_new_session"] is True and seen["stdin"] == subprocess.DEVNULL and seen["env"] == {"CLAUDE_CONFIG_DIR": "/cc2", "PATH": "/usr/bin"}
    assert seen["cwd"] == "/" and len(ticks) == 3 and log.exists()


@pytest.mark.parametrize("child, bind, state, detail", [
    (FakeChild(exits=3), False, {4321: ProcessIdentity(4321, 1, 1)}, ("exited",)),
    (FakeChild(), False, {4321: ProcessIdentity(4321, 1, 1)}, ("timeout",)),
    (FakeChild(), True, {}, ()),
])
def test_a_relay_that_ends_does_not_bind_or_cannot_be_identified_is_a_refusal(tmp_path: Path, monkeypatch, child, bind, state, detail) -> None:
    bound = tmp_path / "bound.json"
    if bind:
        bound.write_text("{}")
    stopped, waits = [], []
    monkeypatch.setattr(launch, "stop_and_reap", lambda process, timings: stopped.append(process))
    clock = Clock()

    def sleep(seconds):
        waits.append(seconds)
        clock.sleep(seconds)

    with pytest.raises(LaunchRefused) as caught:
        launch.start_relay(["x"], environment={}, log=tmp_path / "log", bound=bound, bind_seconds=2.0, popen=lambda argv, **kw: child,
                           reader=states(state), clock=clock, sleep=sleep)
    assert bool(waits) is (detail == ("timeout",))  # a relay that has ended is not waited for; one that is silent is, to the bound
    assert caught.value.reason is LaunchReason.RELAY_FAILED and caught.value.detail == detail
    assert stopped == ([] if child.code is not None else [child])  # a child that already ended is not stopped; a live one is, by its handle


def test_a_real_child_is_started_detached_and_found_again_by_identity(tmp_path: Path) -> None:
    bound = tmp_path / "bound.json"
    code = f"import pathlib, time; pathlib.Path({str(bound)!r}).write_text('{{}}'); time.sleep(120)"
    child = launch.start_relay([sys.executable, "-I", "-B", "-c", code], environment={"PATH": "/usr/bin:/bin"}, log=tmp_path / "relay.log", bound=bound)
    try:
        assert launch.is_live(child.identity) and child.identity.pid != os.getpid()
        state = launch.process_state(child.identity.pid)
        assert state.session_id == child.identity.pid  # a session of its own: it outlives the command that started it
    finally:
        os.kill(child.identity.pid, signal.SIGKILL)
        assert dead(child.identity.pid)
    assert not launch.is_live(child.identity)


def test_recovery_message_has_the_same_protocol_but_keeps_the_frozen_files() -> None:
    paths = ("src/cli/read.rs", "tests/cli.rs")
    first = message_for()
    resumed = message_for(frozen_files=paths)
    assert "Do not edit any file" in resumed and "where you edit" not in resumed
    assert "Implement the brief" not in resumed and " ".join(paths) in resumed
    assert first.split("The Goal", 1)[1].split("  4. Implement")[0] == resumed.split("The Goal", 1)[1].split("  4. The exact")[0]
    assert first.split("  6. Send advance once", 1)[1] == resumed.split("  6. Send advance once", 1)[1]
    for invalid in ("../src/test.rs", "a b", "/absolute", "-option", "src/cli/read.rs\nextra"):
        with pytest.raises(launch.LaunchRefused):
            message_for(frozen_files=(invalid,))
