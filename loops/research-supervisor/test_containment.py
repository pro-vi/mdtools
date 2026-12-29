"""The run agent's product export and Codex permission profile.

The planted answer and receipts are synthetic. Only the real-HEAD export test reads
this repository: it checks what an actual export of HEAD contains. The kernel-denial
tests for candidate code are in ``bench/test_candidate_sandbox.py``.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import containment  # noqa: E402
from bench.candidate_sandbox import Reason, SandboxRefused  # noqa: E402
from bench.command_policy import tomllib  # noqa: E402

GOLD = "GOLD-ANSWER-7d3f91"
CARGO = Path.home() / ".cargo/bin/cargo"
GIT_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid"}
needs_codex = pytest.mark.skipif(shutil.which("codex") is None, reason="codex is not installed")


@dataclass
class World:
    root: Path
    original: Path
    gold: Path
    receipts: Path
    export: Path


def git(*arguments: str, cwd: Path) -> bytes:
    return subprocess.run(["git", *arguments], cwd=cwd, env={**GIT_ENV, "HOME": str(cwd)}, check=True,
                          capture_output=True).stdout


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = Path(os.path.realpath(tmp_path))
    original = root / "original"
    files = {name: "x\n" for name in containment.PRODUCT_ALLOWLIST if "." in Path(name).name}
    files.update({"LICENSE": "x\n", "src/lib.rs": "pub fn f() {}\n", "tests/smoke.rs": "#[test] fn t() {}\n", "benches/core.rs": "fn main() {}\n",
                  "bench/expected/t1.json": GOLD + "\n", "bench/results/run.json": GOLD + "\n", ".loop/notes.md": "private\n",
                  "CLAUDE.local.md": "private\n", "docs/plans/plan.md": "private\n"})
    for name, text in files.items():
        (original / name).parent.mkdir(parents=True, exist_ok=True)
        (original / name).write_text(text)
    git("init", "-q", cwd=original)
    git("add", "-A", cwd=original)
    git("commit", "-q", "-m", "synthetic", cwd=original)
    revision = git("rev-parse", "HEAD", cwd=original).decode().strip()
    receipts = root / "receipts"
    receipts.mkdir()
    export = root / "export"
    containment.export_product(git(*containment.product_archive_argv(revision)[1:], cwd=original), export)
    return World(root, original, original / "bench/expected/t1.json", receipts, export)


def archive_of(members: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        for info, data in members:
            bundle.addfile(info, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


def member(name: str, kind: bytes = tarfile.REGTYPE, data: bytes = b"x", link: str = "") -> tuple[tarfile.TarInfo, bytes | None]:
    info = tarfile.TarInfo(name)
    info.type, info.linkname, info.mode = kind, link, 0o644
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    return info, data if kind == tarfile.REGTYPE else None


def test_export_has_no_git_data_and_no_answer(world: World) -> None:
    names = {path.name for path in world.export.rglob("*")}
    assert not names & {".git", ".gitignore", "expected", "results", ".loop", "CLAUDE.local.md", "plans"}
    assert all(GOLD.encode() not in path.read_bytes() for path in world.export.rglob("*") if path.is_file())
    manifest = containment.verify_export(world.export)
    assert set(manifest) == {"Cargo.toml", "Cargo.lock", "README.crate.md", "CHANGELOG.md", "LICENSE", "src/lib.rs",
                             "tests/smoke.rs", "benches/core.rs", "bench/inputs/t5_progress.md", "bench/inputs/t19_scale.md",
                             "bench/inputs/t21_frontmatter.md"}


def test_export_verification_rejects_a_hardlink_to_the_answer(world: World) -> None:
    os.link(world.gold, world.export / "src" / "hard")
    with pytest.raises(SandboxRefused) as refusal:
        containment.verify_export(world.export)
    assert refusal.value.reason is Reason.EXPORT_INVALID


@pytest.mark.parametrize("entries", [
    [member("src/link", tarfile.SYMTYPE, link="/etc/passwd")],
    [member("src/hard", tarfile.LNKTYPE, link="src/lib.rs")],
    [member(".git/config")],
    [member("src/.git/config")],
    [member("bench/expected/t1.json")],
    [member("bench/inputs/other.md")],
    [member("CLAUDE.local.md")],
    [member("/etc/passwd")],
    [member("src/../../escape")],
    [member("src/fifo", tarfile.FIFOTYPE)],
    [member("src/device", tarfile.CHRTYPE)],
], ids=["symlink", "hardlink", "git", "nested-git", "answers", "other-input", "private-notes", "absolute", "dotdot", "fifo", "device"])
def test_export_refuses_unsafe_or_unlisted_entries(tmp_path: Path, entries) -> None:
    with pytest.raises(SandboxRefused) as caught:
        containment.export_product(archive_of([member("src/lib.rs"), *entries]), tmp_path / "export")
    assert caught.value.reason is Reason.EXPORT_INVALID and caught.value.reason_code == "export_invalid"
    assert not (tmp_path / "export").exists()  # no partial tree is left for the run agent


def test_export_files_are_new_ordinary_files(world: World) -> None:
    for path in world.export.rglob("*"):
        info = path.lstat()
        assert not path.is_symlink() and (path.is_dir() or info.st_nlink == 1)
        assert path.is_dir() or info.st_ino != (world.original / path.relative_to(world.export)).stat().st_ino


def test_export_requires_a_fresh_destination_and_a_full_revision(world: World) -> None:
    with pytest.raises(FileExistsError):
        containment.export_product(b"", world.export)
    with pytest.raises(SandboxRefused):
        containment.product_archive_argv("main")


def test_allowlist_is_the_package_include_list() -> None:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    include = tomllib.loads((REPO / "Cargo.toml").read_text())["package"]["include"]
    assert {entry.removesuffix("/**") for entry in include} == set(containment.PRODUCT_ALLOWLIST)


def test_real_product_export_has_no_answers_or_git_data(tmp_path: Path) -> None:
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=True).stdout.strip()
    archive = subprocess.run(containment.product_archive_argv(head), cwd=REPO, capture_output=True, check=True).stdout
    manifest = containment.export_product(archive, tmp_path / "export")
    assert "Cargo.toml" in manifest and "src/lib.rs" in manifest
    assert not any(name.startswith(("bench/expected", "bench/results", "bench/runs", ".git", "docs", "probes")) for name in manifest)
    assert {name for name in manifest if name.startswith("bench/")} == {
        "bench/inputs/t5_progress.md", "bench/inputs/t19_scale.md", "bench/inputs/t21_frontmatter.md"}


@pytest.fixture
def agent(world: World) -> dict:
    if not CARGO.exists():
        pytest.skip("no cargo")
    scratch = world.root / "agent-scratch"
    scratch.mkdir()
    runtime, toolchain_bin = containment.rust_agent_runtime(CARGO)
    environment = {"PATH": f"{toolchain_bin}:/usr/bin:/bin", "TMPDIR": str(scratch), "HOME": str(scratch), "LC_ALL": "C",
                   "CARGO_HOME": str(Path.home() / ".cargo"), "CARGO_TARGET_DIR": str(scratch / "target"), "CARGO_BUILD_JOBS": "1"}
    config = containment.run_agent_config(export=world.export, scratch=scratch, runtime=runtime,
                                          protected=(world.original, world.receipts), environment=environment,
                                          profile=containment.PROFILE_NAME)
    return {"scratch": scratch, "config": config, "runtime": runtime}


def test_codex_config_is_restricted_not_workspace_write(world: World, agent: dict) -> None:
    config = agent["config"]
    assert 'default_permissions = "mdtools-run"' in config and 'approval_policy = "never"' in config
    assert "sandbox_mode" not in config and "workspace-write" not in config and ":workspace" not in config
    assert f'"{world.export}" = "write"' in config and f'"{agent["scratch"]}" = "write"' in config
    assert f'"{world.original}" = "deny"' in config and f'"{world.receipts}" = "deny"' in config
    assert '"/private/tmp" = "deny"' in config and "enabled = false" in config and 'inherit = "none"' in config
    assert config.count('= "write"') == 2
    assert all(f"{name} = false" in config for name in containment.CLOSED_FEATURES)
    # Routes that reach files, processes or the network outside the profile, or ask for more permission.
    assert {"apps", "plugins", "hooks", "multi_agent", "browser_use", "computer_use", "image_generation",
            "request_permissions_tool", "exec_permission_approvals", "network_proxy"} <= set(containment.CLOSED_FEATURES)


@pytest.mark.parametrize("build", [
    lambda w, a: dict(export=w.export, scratch=w.export / "inside"),
    lambda w, a: dict(export=Path("/private/tmp/mdtools-export"), scratch=a["scratch"]),
    lambda w, a: dict(export=w.export, scratch=a["scratch"], protected=(w.root,)),
    lambda w, a: dict(export=w.export, scratch=a["scratch"], runtime=(w.original,), protected=(w.original / "bench",)),
], ids=["nested", "shared-temp", "allowance-inside-protected", "runtime-contains-protected"])
def test_codex_config_refuses_overlapping_or_shared_locations(world: World, agent: dict, build) -> None:
    with pytest.raises(SandboxRefused) as caught:
        containment.run_agent_config(**build(world, agent), environment={"PATH": "/usr/bin"}, profile=containment.PROFILE_NAME)
    assert caught.value.reason is Reason.POLICY_INVALID and "environment" not in str(caught.value)  # refused for the location it names


def qualify(world: World, agent: dict, config: str | None = None) -> dict:
    return containment.qualify_run_agent_config(config or agent["config"], export=world.export, scratch=agent["scratch"],
                                                protected_probe=world.gold)


@needs_codex
def test_codex_enforces_the_profile_without_a_model(world: World, agent: dict) -> None:
    observed = qualify(world, agent)
    assert all(observed.values()), observed
    assert observed["network_reachable_without_profile"] and observed["network_not_reachable"]


@needs_codex
@pytest.mark.parametrize("weaken, failing", [
    (lambda c, w, a: c.replace('"/private/tmp" = "deny"\n', ""), "shared_tmp_not_writable"),
    (lambda c, w, a: c.replace(f'"{w.original}" = "deny"', f'"{w.original}" = "read"'), "protected_not_readable"),
    (lambda c, w, a: c.replace("enabled = false", "enabled = true"), "network_not_reachable"),
    (lambda c, w, a: c.replace(f'"{a["scratch"]}" = "write"', f'"{w.root}" = "write"'), "outside_not_writable"),
    (lambda c, w, a: c.replace("plugins = false", "plugin_typo = false"), "features_closed"),
], ids=["shared-temp-open", "protected-readable", "network-on", "wide-write", "misspelled-feature"])
def test_weakened_codex_profiles_are_refused(world: World, agent: dict, weaken, failing: str) -> None:
    config = weaken(agent["config"], world, agent)
    assert config != agent["config"]
    with pytest.raises(SandboxRefused) as caught:
        qualify(world, agent, config)
    assert caught.value.reason is Reason.CODEX_UNQUALIFIED and failing in str(caught.value)


@needs_codex
def test_codex_version_mismatch_is_refused(world: World, agent: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(containment, "CODEX_VERSION", "0.0.1")
    with pytest.raises(SandboxRefused) as caught:
        qualify(world, agent)
    assert caught.value.reason is Reason.CODEX_UNQUALIFIED


@needs_codex
def test_run_agent_can_build_a_crate_in_its_export_with_the_profile(world: World, agent: dict) -> None:
    (world.export / "Cargo.toml").write_text('[package]\nname = "agent"\nversion = "0.1.0"\nedition = "2021"\n')
    # Cargo.lock version 4 is the format of cargo 1.94.1, the version this fixture was checked with.
    (world.export / "Cargo.lock").write_text('version = 4\n\n[[package]]\nname = "agent"\nversion = "0.1.0"\n')
    (world.export / "src" / "main.rs").write_text('fn main() { println!("built"); }\n')
    with tempfile.TemporaryDirectory(prefix="mdtools-codex-") as home:
        (Path(home) / "config.toml").write_text(agent["config"])
        build = subprocess.run([shutil.which("codex"), "sandbox", "-P", "mdtools-run", "-C", str(world.export), "--",
                                "cargo", "build", "--locked", "--offline"], cwd=world.export,
                               env={"PATH": "/usr/bin:/bin", "HOME": home, "CODEX_HOME": home}, capture_output=True, text=True, timeout=300)
    assert build.returncode == 0, build.stderr[-2000:]
    assert (agent["scratch"] / "target/debug/agent").exists() and not (world.export / "target").exists()


@pytest.mark.parametrize("name", ["src/lib.rs", "Cargo.toml", "tests/cli.rs", "LICENSE", "CHANGELOG.md", "bench/inputs/t5_progress.md",
                                  "src/cli/read.rs"])
def test_a_product_path_inside_the_allowlist_is_accepted(name: str) -> None:
    containment.check_product_path(name)


@pytest.mark.parametrize("name", ["", "/etc/passwd", "../src/lib.rs", "src/../Cargo.toml", "src//lib.rs", "./src/lib.rs", ".git/config",
                                  "src/.git/x", "bench/expected/t1.json", "target/debug/x", "docs/plan.md", "src/results/a",
                                  "bench", "bench/inputs"])
def test_a_path_outside_the_product_allowlist_is_refused_by_name(name: str) -> None:
    with pytest.raises(SandboxRefused) as error:
        containment.check_product_path(name)
    assert error.value.reason is Reason.EXPORT_INVALID


def test_a_directory_that_only_leads_to_the_allowlist_is_a_directory_not_a_file() -> None:
    containment.check_product_path("bench", directory=True)
    containment.check_product_path("bench/inputs", directory=True)
    with pytest.raises(SandboxRefused):
        containment.check_product_path("bench/expected", directory=True)


def test_the_generated_configuration_turns_notify_memory_and_the_inherited_environment_off(world: World, agent: dict) -> None:
    parsed = tomllib.loads(agent["config"])
    assert parsed["notify"] == [] and parsed["features"]["memories"] is False and parsed["features"]["hooks"] is False
    assert parsed["memories"] == {"generate_memories": False, "use_memories": False, "dedicated_tools": False}
    policy = parsed["shell_environment_policy"]
    assert policy["inherit"] == "none" and policy["experimental_use_profile"] is False
    assert policy["include_only"] and policy["include_only"] == sorted(policy["set"])  # include_only runs after every layer's set


def test_the_generated_configuration_ends_the_walk_up_to_the_ancestors_and_hides_the_skills_catalog(world: World, agent: dict) -> None:
    """With no root markers Codex 0.162.0 looks for project configuration, instruction files and skills in the working directory only,
    and with the catalog and the bundled skills off no skill is listed to the model. That is not a disable of every skill: a host
    skill that a message names as ``$name`` is still loaded, which ``mention_token`` keeps out of the run's inputs."""
    parsed = tomllib.loads(agent["config"])
    assert parsed["project_root_markers"] == []
    assert parsed["skills"] == {"include_instructions": False, "bundled": {"enabled": False}}


@pytest.mark.parametrize("text", ["$user-skill", "use $skill now", "/work/$user-skill/export", "[$user-skill](skill:///x/SKILL.md)",
                                  "$a", "$Z", "$9", "$_x", "$-x", "$a:b", "path/$user-skill", "x$y", "$HOME", "$$a"])
def test_a_token_codex_reads_as_a_skill_mention_is_found_wherever_it_stands(text: str) -> None:
    assert containment.mention_token(text)


@pytest.mark.parametrize("text", ["", "plain text", "$", "cost $ 5", "$(id)", "$/x", "$.", "$ x", "a$", "$$", "${x}", "$@", "$é", "$\n",
                                  "/work/ab/export", "[link](skill:///x)"])
def test_text_with_no_dollar_name_is_not_a_skill_mention(text: str) -> None:
    assert not containment.mention_token(text)


@pytest.mark.parametrize("environment, profile", [
    *((environment, containment.PROFILE_NAME)  # the environment must name plain variables, and at least one
      for environment in (None, {}, {"A*": "1"}, {"a b": "1"}, {"": "x"}, {"1A": "x"}, {"A?": "x"}, {"OK": "1", "B-C": "2"})),
    *(({"PATH": "/usr/bin"}, profile)  # the profile is a plain name
      for profile in ("", ":workspace", "has space", "a.b", "x" * 65, "run\nagent", "-leading"))])
def test_a_configuration_needs_an_environment_of_plain_variables_and_a_plain_profile_name(
        world: World, agent: dict, environment, profile: str) -> None:
    with pytest.raises(SandboxRefused) as caught:
        containment.run_agent_config(export=world.export, scratch=agent["scratch"], environment=environment, profile=profile)
    assert caught.value.reason is Reason.POLICY_INVALID


def test_the_configuration_selects_the_profile_it_defines_and_no_other(world: World, agent: dict) -> None:
    name = containment.run_profile_name("a" * 64)
    config = containment.run_agent_config(export=world.export, scratch=agent["scratch"], runtime=agent["runtime"],
                                          protected=(world.original,), environment={"PATH": "/usr/bin"}, profile=name)
    parsed = tomllib.loads(config)
    assert containment.selected_profile(config) == name and list(parsed["permissions"]) == [name]
    assert containment.selected_profile(agent["config"]) == containment.PROFILE_NAME
    for broken in (config.replace(f'default_permissions = "{name}"', 'default_permissions = "other"'),
                   config.replace(f'default_permissions = "{name}"\n', ""), "not [toml"):
        with pytest.raises(SandboxRefused) as caught:
            containment.selected_profile(broken)
        assert caught.value.reason is Reason.POLICY_INVALID


@needs_codex
def test_codex_enforces_a_request_specific_profile_name_without_a_model(world: World, agent: dict) -> None:
    config = agent["config"].replace(containment.PROFILE_NAME, containment.run_profile_name("b" * 64))
    assert containment.run_profile_name("b" * 64) in config and containment.PROFILE_NAME + '"' not in config
    observed = qualify(world, agent, config)
    assert all(observed.values()), observed
