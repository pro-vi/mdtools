"""Configuration inventory on synthetic files. No Codex process runs and nothing reads a real credential store.

Every secret in a fixture is a sentinel string, so any hash input, output, error or opened file that carried one would
show it. Config shapes and key names are those of Codex 0.162.0.
"""
from __future__ import annotations

import builtins
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import inventory  # noqa: E402
from bench.claude_shell import ContainmentError  # noqa: E402
from inventory import (CODEX_CONFIG_KEYS, CODEX_HASHED_KEYS, ConfigKeyClass, Inventory, InventoryEntry, InventoryKind,  # noqa: E402
                       InventoryReason, InventoryRefused)

try:
    from bench.command_policy import tomllib  # noqa: F401, E402
    TOML_READER = True
except ImportError:
    TOML_READER = False
needs_toml = pytest.mark.skipif(not TOML_READER, reason="no TOML reader is installed")

SECRET = "SECRET-SENTINEL-d41d8cd9"
KEYS, FILE, EXECUTABLE, NAMES, ABSENT = (InventoryKind.KEYS, InventoryKind.FILE, InventoryKind.EXECUTABLE, InventoryKind.NAMES,
                                         InventoryKind.ABSENT)

# The top-level properties of ``codex-rs/core/config.schema.json`` at tag rust-v0.162.0 (102 keys), as listed by
# ``git show rust-v0.162.0:codex-rs/core/config.schema.json``.
CODEX_0_162_0_TOP_LEVEL_KEYS = (
    "agents", "allow_login_shell", "allow_symlinked_codex_home", "analytics", "approval_policy", "approvals_reviewer",
    "apps", "apps_mcp_product_sku", "audio", "auto_review", "background_terminal_max_timeout", "browser_use",
    "chatgpt_base_url", "check_for_update_on_startup", "cli_auth_credentials_store", "cloud", "compact_prompt",
    "computer_use", "daybreak", "default_permissions", "desktop", "developer_instructions", "disable_paste_burst",
    "experimental_compact_prompt_file", "experimental_realtime_start_instructions",
    "experimental_realtime_webrtc_call_base_url", "experimental_realtime_ws_backend_prompt",
    "experimental_realtime_ws_base_url", "experimental_realtime_ws_model", "experimental_realtime_ws_startup_context",
    "experimental_thread_store", "experimental_use_unified_exec_tool", "features", "feedback", "file_opener",
    "forced_chatgpt_workspace_id", "forced_login_method", "ghost_snapshot", "goals", "hide_agent_reasoning", "history",
    "hooks", "include_apps_instructions", "include_collaboration_mode_instructions", "include_environment_context",
    "include_permissions_instructions", "instructions", "log_dir", "marketplaces", "mcp_enterprise_managed_auth",
    "mcp_oauth_callback_port", "mcp_oauth_callback_url", "mcp_oauth_credentials_store", "mcp_optional_startup_grace_ms",
    "mcp_servers", "memories", "model", "model_auto_compact_token_limit", "model_auto_compact_token_limit_scope",
    "model_catalog_json", "model_context_window", "model_instructions_file", "model_post_turn_compact_threshold_percent",
    "model_provider", "model_providers", "model_reasoning_effort", "model_reasoning_summary", "model_verbosity", "notice",
    "notify", "openai_base_url", "orchestrator", "oss_provider", "otel", "permissions", "personality",
    "plan_mode_reasoning_effort", "plugins", "profile", "profiles", "project_doc_fallback_filenames",
    "project_doc_max_bytes", "project_root_markers", "projects", "realtime", "responses_api_metadata", "review_model",
    "sandbox_mode", "sandbox_workspace_write", "service_tier", "shell_environment_policy", "show_raw_agent_reasoning",
    "skills", "sqlite_home", "suppress_unstable_features_warning", "thread_unload_delay_secs", "tool_output_token_limit",
    "tool_suggest", "tools", "tui", "web_search", "windows"
)

CONFIG = ('model = "model-a"\nmodel_reasoning_effort = "high"\napproval_policy = "never"\n\n[features]\nhooks = false\n\n'
          f'[mcp_servers.demo]\ncommand = "demo"\n\n[mcp_servers.demo.env]\nDEMO_TOKEN = "{SECRET}"\n')

BEHAVIOUR = '''model = "model-a"
openai_base_url = "https://one.example.invalid/v1"
review_model = "review-a"
notify = ["notify-one"]
tool_output_token_limit = 4000
model_auto_compact_token_limit = 9000
model_auto_compact_token_limit_scope = "full"
cli_auth_credentials_store = "file"

[features]
hooks = false
token_budget = 1000
secret_auth_storage = true

[features.rollout_budget]
limit_tokens = 5000

[goals]
max_goal_token_budget = 200000

[skills]
max_context_tokens = 8000

[sandbox_workspace_write]
network_access = false

[mcp_servers.demo]
command = "demo"
args = ["--serve"]
bearer_token_env_var = "DEMO_BEARER_ENV"

[mcp_servers.demo.env]
DEMO_TOKEN = "{0}"
PLAIN_NAME = "{1}"

[mcp_servers.demo.http_headers]
X-Custom = "{2}"
Authorization = "{3}"

[mcp_servers.demo.oauth]
client_id = "client-1"
client_secret = "{4}"

[model_providers.p]
name = "Provider P"
base_url = "https://p.example.invalid"
env_key = "P_API_KEY"
experimental_bearer_token = "{5}"

[model_providers.p.query_params]
api-version = "{6}"

[model_providers.p.http_headers]
X-Api-Key = "{7}"

[shell_environment_policy]
inherit = "none"

[shell_environment_policy.set]
CUSTOM = "{8}"

[profiles.fast]
model = "model-fast"

[otel.exporter.otlp-http.headers]
authorization = "{9}"
'''
SECRETS = tuple(f"SECRET-SENTINEL-{number}-d41d8c" for number in range(10))


def behaviour(secrets: tuple[str, ...] = SECRETS) -> str:
    return BEHAVIOUR.format(*secrets)


def edited(old: str, new: str) -> str:
    text = behaviour()
    assert old in text
    return text.replace(old, new)


def spy_digests(monkeypatch) -> list[bytes]:
    """Every byte string that reaches the hash function."""
    hashed: list[bytes] = []
    real = inventory._digest

    def spy(chunks):
        chunks = list(chunks)
        hashed.extend(chunks)
        return real(chunks)

    monkeypatch.setattr(inventory, "_digest", spy)
    return hashed


class OpenedFile:
    def __init__(self, handle, sizes: list[int]) -> None:
        self.handle, self.sizes = handle, sizes

    def __enter__(self) -> OpenedFile:
        return self

    def __exit__(self, *error: object) -> None:
        self.handle.close()

    def read(self, size: int = -1) -> bytes:
        self.sizes.append(size)
        return self.handle.read(size)


def spy_opens(monkeypatch) -> tuple[list[str], list[int]]:
    """The paths the module opens and the size of every read it makes."""
    opened: list[str] = []
    sizes: list[int] = []
    real_open = builtins.open

    def open_spy(path, *args, **kwargs):
        opened.append(str(path))
        return OpenedFile(real_open(path, *args, **kwargs), sizes)

    monkeypatch.setattr(inventory, "open", open_spy, raising=False)
    return opened, sizes


def config_digest(tmp_path: Path, text: str, keys: tuple[str, ...] = CODEX_HASHED_KEYS) -> str:
    (tmp_path / "config.toml").write_text(text)
    return inventory.configuration_inventory([InventoryEntry("config", tmp_path / "config.toml", KEYS, keys)]).facts[0].digest


@pytest.fixture
def home(tmp_path: Path) -> Path:
    root = tmp_path / "agent-home"
    root.mkdir()
    (root / "config.toml").write_text(CONFIG)
    (root / "AGENTS.md").write_text("instructions v1\n")
    (root / "hooks.json").write_text(json.dumps({"hooks": {"stop": [{"command": "/bin/true"}]}, "note": SECRET}))
    (root / "auth.json").write_text(json.dumps({"tokens": {"access_token": SECRET}}))
    (root / ".env").write_text(f"API_KEY={SECRET}\n")
    program = root / "agent-bin"
    program.write_bytes(b"#!/bin/sh\necho v1\n")
    program.chmod(0o755)
    (root / "memories").mkdir()
    (root / "memories" / "notes.md").write_text("memory v1\n")
    return root


def entries(root: Path) -> list[InventoryEntry]:
    return [
        InventoryEntry("instructions", root / "AGENTS.md", FILE),
        InventoryEntry("config", root / "config.toml", KEYS,
                       ("model", "model_reasoning_effort", "approval_policy", "features", "mcp_servers.demo.command")),
        InventoryEntry("hooks", root / "hooks.json", KEYS, ("hooks",)),
        InventoryEntry("program", root / "agent-bin", EXECUTABLE),
        InventoryEntry("memories", root / "memories", NAMES),
        InventoryEntry("instruction-override", root / "AGENTS.override.md", ABSENT),
    ]


def changes(root: Path, edit) -> inventory.InventoryChange:
    before = inventory.configuration_inventory(entries(root))
    edit()
    return inventory.compare_inventories(before, inventory.configuration_inventory(entries(root)))


@needs_toml
def test_an_unchanged_configuration_compares_equal(home):
    first, second = inventory.configuration_inventory(entries(home)), inventory.configuration_inventory(entries(home))
    assert first.digest == second.digest and inventory.compare_inventories(first, second).ok
    assert inventory.compare_inventories(first, second).projection() == {"ok": True, "changed": [], "appeared": [], "disappeared": [],
                                                                         "unmatched": []}


@needs_toml
def test_a_changed_instruction_file_fails_the_comparison(home):
    change = changes(home, lambda: (home / "AGENTS.md").write_text("instructions v2\n"))
    assert not change.ok and change.changed == ("instructions",)


@needs_toml
@pytest.mark.parametrize("old,new", [
    ('model = "model-a"', 'model = "model-b"'), ('approval_policy = "never"', 'approval_policy = "on-request"'),
    ("hooks = false", "hooks = true"), ('command = "demo"', 'command = "other"'),
])
def test_a_changed_allowlisted_config_key_fails_the_comparison(home, old, new):
    change = changes(home, lambda: (home / "config.toml").write_text(CONFIG.replace(old, new)))
    assert not change.ok and change.changed == ("config",)


@needs_toml
def test_a_removed_allowlisted_key_fails_the_comparison(home):
    change = changes(home, lambda: (home / "config.toml").write_text(CONFIG.replace('approval_policy = "never"\n', "")))
    assert change.changed == ("config",)


@needs_toml
def test_a_new_key_outside_the_allowlist_is_not_a_change(home):
    assert changes(home, lambda: (home / "config.toml").write_text('sandbox_mode = "read-only"\n' + CONFIG)).ok


@needs_toml
def test_a_changed_hook_definition_fails_the_comparison(home):
    change = changes(home, lambda: (home / "hooks.json").write_text(json.dumps({"hooks": {"stop": [{"command": "/bin/false"}]}})))
    assert change.changed == ("hooks",)


@needs_toml
def test_a_newly_present_expected_absent_file_fails_the_comparison(home):
    change = changes(home, lambda: (home / "AGENTS.override.md").write_text("override\n"))
    assert not change.ok and change.appeared == ("instruction-override",)


@needs_toml
def test_a_new_file_in_a_listed_directory_fails_the_comparison(home):
    change = changes(home, lambda: (home / "memories" / "extra.md").write_text("new\n"))
    assert change.changed == ("memories",)


@needs_toml
def test_a_file_that_disappears_or_a_different_entry_set_fails_the_comparison(home):
    assert changes(home, lambda: (home / "AGENTS.md").unlink()).disappeared == ("instructions",)
    before = inventory.configuration_inventory(entries(home))
    change = inventory.compare_inventories(before, inventory.configuration_inventory(entries(home)[:-1]))
    assert not change.ok and change.unmatched == ("instruction-override",)


@needs_toml
def test_the_digest_does_not_depend_on_keys_outside_the_allowlist(home):
    first = inventory.configuration_inventory(entries(home)).digest
    (home / "config.toml").write_text(CONFIG.replace(SECRET, "another-value"))
    assert inventory.configuration_inventory(entries(home)).digest == first


@needs_toml
def test_no_secret_reaches_a_hash_input_an_output_or_an_open_file(home, monkeypatch, capsys):
    hashed = spy_digests(monkeypatch)
    opened, _ = spy_opens(monkeypatch)
    (home / "AGENTS.override.md").write_text(f"{SECRET}\n")  # present, but expected to stay absent
    result = inventory.configuration_inventory(entries(home))
    text = json.dumps(result.projection()) + repr(result) + b"".join(hashed).decode(errors="replace")
    assert SECRET not in text
    assert any(Path(path).name == "AGENTS.md" for path in opened)  # the spy sees the files that are read
    assert not [path for path in opened if Path(path).name in ("auth.json", ".env", "AGENTS.override.md")]
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err


@needs_toml
def test_no_planted_secret_in_a_credential_bearing_table_reaches_a_hash_input_or_an_output(tmp_path, monkeypatch, capsys):
    hashed = spy_digests(monkeypatch)
    (tmp_path / "config.toml").write_text(behaviour())
    result = inventory.configuration_inventory([
        InventoryEntry("config", tmp_path / "config.toml", KEYS, CODEX_HASHED_KEYS),
        InventoryEntry("otel", tmp_path / "config.toml", KEYS, ("otel", "otel.exporter.otlp-http.headers.authorization")),
        InventoryEntry("one-env-value", tmp_path / "config.toml", KEYS, ("mcp_servers.demo.env.PLAIN_NAME",))])
    text = json.dumps(result.projection()) + repr(result) + b"".join(hashed).decode(errors="replace")
    captured = capsys.readouterr()
    for secret in SECRETS:
        assert secret not in text + captured.out + captured.err
    assert len(hashed) >= 4  # the spy sees the digests of the selected keys and the digest over them


@needs_toml
@pytest.mark.parametrize("old,new", [
    ("https://one.example.invalid/v1", "https://two.example.invalid/v1"), ('review_model = "review-a"', 'review_model = "review-b"'),
    ('notify = ["notify-one"]', 'notify = ["notify-two"]'), ("tool_output_token_limit = 4000", "tool_output_token_limit = 4001"),
    ("model_auto_compact_token_limit = 9000", "model_auto_compact_token_limit = 9001"),
    ('model_auto_compact_token_limit_scope = "full"', 'model_auto_compact_token_limit_scope = "after_prefix"'),
    ('cli_auth_credentials_store = "file"', 'cli_auth_credentials_store = "keyring"'),
    ("token_budget = 1000", "token_budget = 1001"), ("limit_tokens = 5000", "limit_tokens = 5001"),
    ("secret_auth_storage = true", "secret_auth_storage = false"), ("max_goal_token_budget = 200000", "max_goal_token_budget = 200001"),
    ("max_context_tokens = 8000", "max_context_tokens = 8001"), ("network_access = false", "network_access = true"),
    ('command = "demo"', 'command = "other"'), ('args = ["--serve"]', 'args = ["--other"]'),
    ('bearer_token_env_var = "DEMO_BEARER_ENV"', 'bearer_token_env_var = "OTHER_ENV"'),
    ('client_id = "client-1"', 'client_id = "client-2"'),
    ('base_url = "https://p.example.invalid"', 'base_url = "https://q.example.invalid"'),
    ('env_key = "P_API_KEY"', 'env_key = "Q_API_KEY"'),
    ('model = "model-fast"', 'model = "model-slow"'), ("PLAIN_NAME = ", "OTHER_NAME = "), ("CUSTOM = ", "OTHER = "),
])
def test_a_change_to_a_behaviour_shaping_key_changes_the_digest(tmp_path, old, new):
    assert config_digest(tmp_path, behaviour()) != config_digest(tmp_path, edited(old, new))


@needs_toml
def test_a_changed_secret_value_does_not_change_the_digest_but_a_new_secret_key_does(tmp_path):
    first = config_digest(tmp_path, behaviour())
    assert config_digest(tmp_path, behaviour(tuple(f"another-{number}" for number in range(10)))) == first
    assert config_digest(tmp_path, edited("PLAIN_NAME", 'EXTRA_TOKEN = "x"\nPLAIN_NAME')) != first


@needs_toml
@pytest.mark.parametrize("key,text,changed", [
    ("features", "[features]\ntoken_budget = 7\n", "[features]\ntoken_budget = 8\n"),
    ("features", "[features.rollout_budget]\nlimit_tokens = 7\n", "[features.rollout_budget]\nlimit_tokens = 8\n"),
    ("features", "[features]\nsecret_auth_storage = true\n", "[features]\nsecret_auth_storage = false\n"),
    ("goals", "[goals]\nmax_goal_token_budget = 7\n", "[goals]\nmax_goal_token_budget = 8\n"),
    ("skills", "[skills]\nmax_context_tokens = 7\n", "[skills]\nmax_context_tokens = 8\n"),
])
def test_a_secret_named_key_holding_a_count_or_flag_is_hashed_not_refused(tmp_path, key, text, changed):
    assert config_digest(tmp_path, text, (key,)) != config_digest(tmp_path, changed, (key,))


@needs_toml
def test_only_text_under_a_secret_named_key_is_withheld(tmp_path):
    text = ('[mcp_servers.demo.oauth]\nclient_secret = "{}"\nclient_id = "a"\n'
            '[mcp_servers.demo]\naccess_tokens = ["{}", "{}"]\nlimit_tokens = 5\n')

    def digest(*values: str, edit: tuple[str, str] = ("", "")) -> str:
        return config_digest(tmp_path, text.replace(*edit).format(*values), ("mcp_servers",))

    base = digest("one", "two", "three")
    assert digest("other", "two", "three") == base
    assert digest("one", "x", "y") == base  # a list of text under such a key
    assert digest("one", "two", "three", edit=("limit_tokens = 5", "limit_tokens = 6")) != base
    assert digest("one", "two", "three", edit=('client_id = "a"', 'client_id = "b"')) != base


@needs_toml
def test_toml_dates_and_non_finite_numbers_are_hashable(tmp_path):
    text = "[agents]\nwhen = {}\nday = 2026-10-14\nat = 01:02:03\nratio = inf\nother = nan\n"
    first = config_digest(tmp_path, text.format("2026-10-14T01:02:03Z"), ("agents",))
    assert first != config_digest(tmp_path, text.format("2026-10-15T01:02:03Z"), ("agents",))


@needs_toml
def test_a_table_keyed_by_paths_is_not_mistaken_for_a_secret(tmp_path):
    text = '[permissions.p.filesystem]\n"/data/credentials" = "{}"\n":minimal" = "read"\n'
    assert config_digest(tmp_path, text.format("deny"), ("permissions",)) != config_digest(tmp_path, text.format("read"), ("permissions",))


@needs_toml
def test_excluded_and_cosmetic_keys_do_not_change_the_config_digest_and_hashed_keys_do(tmp_path):
    text = 'model = "{}"\n[tui]\ntheme = "{}"\n[otel]\nenvironment = "{}"\n[marketplaces.m]\nsource = "{}"\n'
    first = config_digest(tmp_path, text.format("m", "a", "dev", "a"))
    assert config_digest(tmp_path, text.format("m", "b", "prod", "b")) == first
    assert config_digest(tmp_path, text.format("n", "a", "dev", "a")) != first


def test_every_top_level_key_of_the_codex_0_162_0_schema_is_classified_exactly_once():
    assert len(CODEX_0_162_0_TOP_LEVEL_KEYS) == len(set(CODEX_0_162_0_TOP_LEVEL_KEYS)) == 102
    assert set(CODEX_CONFIG_KEYS) == set(CODEX_0_162_0_TOP_LEVEL_KEYS)
    classes = {name: {key for key, item in CODEX_CONFIG_KEYS.items() if item is name} for name in ConfigKeyClass}
    assert sum(len(keys) for keys in classes.values()) == len(CODEX_CONFIG_KEYS) == 102
    assert all(classes.values())  # each class is used
    assert CODEX_HASHED_KEYS == tuple(sorted(classes[ConfigKeyClass.HASHED]))


def test_the_behaviour_shaping_keys_are_hashed_and_the_credential_bearing_ones_are_not():
    assert {"profiles", "mcp_servers", "model_providers", "openai_base_url", "chatgpt_base_url", "review_model", "notify",
            "sandbox_workspace_write", "tool_output_token_limit", "model_auto_compact_token_limit", "model_context_window",
            "shell_environment_policy", "permissions", "hooks", "features", "model", "sandbox_mode"} <= set(CODEX_HASHED_KEYS)
    assert CODEX_CONFIG_KEYS["otel"] is ConfigKeyClass.SECRET and CODEX_CONFIG_KEYS["marketplaces"] is ConfigKeyClass.SECRET
    assert CODEX_CONFIG_KEYS["tui"] is ConfigKeyClass.COSMETIC
    InventoryEntry("config", Path("/synthetic/config.toml"), KEYS, CODEX_HASHED_KEYS)


@pytest.mark.parametrize("name", ["auth.json", ".credentials.json", ".env", ".env.local", "prod.env", "id_rsa", "server.pem", "local.age",
                                  "login.keychain-db", "secrets/mcp_oauth.age", ".ssh/config", "Keychains/login", "secrets/notes.md"])
def test_a_credential_store_is_refused_even_when_listed(tmp_path, name):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SECRET)
    for kind in (FILE, EXECUTABLE):
        with pytest.raises(InventoryRefused) as error:
            inventory.configuration_inventory([InventoryEntry("listed", path, kind)])
        assert error.value.reason is InventoryReason.CREDENTIAL_PATH and error.value.reason_code == "inventory_credential_path"
        assert SECRET not in str(error.value) and str(tmp_path) not in str(error.value)


def test_a_link_to_a_credential_store_is_refused(tmp_path):
    (tmp_path / "auth.json").write_text(SECRET)
    (tmp_path / "notes.md").symlink_to(tmp_path / "auth.json")
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("innocent-name", tmp_path / "notes.md", FILE)])
    assert error.value.reason is InventoryReason.CREDENTIAL_PATH


@pytest.mark.parametrize("name", ["token-notes.md", "api-secrets.txt", "secret-santa.md", "credentials-policy.md", "tokenizer.py"])
def test_a_file_whose_name_merely_contains_a_credential_word_is_read(tmp_path, name):
    (tmp_path / name).write_text("plain notes\n")
    fact = inventory.configuration_inventory([InventoryEntry("listed", tmp_path / name, FILE)]).facts[0]
    assert fact.present and fact.digest == hashlib.sha256(b"plain notes\n").hexdigest()


def test_an_absent_entry_records_existence_without_opening_a_credential_store(tmp_path, monkeypatch):
    (tmp_path / "auth.json").write_text(SECRET)
    opened, _ = spy_opens(monkeypatch)
    fact = inventory.configuration_inventory([InventoryEntry("auth", tmp_path / "auth.json", ABSENT),
                                              InventoryEntry("missing", tmp_path / "nope", ABSENT)]).facts
    assert [item.present for item in fact] == [True, False] and not opened


def make_program(path: Path, size: int) -> bytes:
    data = bytes(range(256)) * (size // 256) + b"tail"
    path.write_bytes(data)
    path.chmod(0o755)
    return data


def test_the_executable_digest_is_the_plain_sha256_of_its_bytes(tmp_path):
    program = tmp_path / "program"
    data = make_program(program, 2 * inventory.CHUNK_BYTES + 12_345)
    (fact,) = inventory.configuration_inventory([InventoryEntry("program", program, EXECUTABLE)]).facts
    assert fact.digest == hashlib.sha256(data).hexdigest()
    if shutil.which("shasum"):
        output = subprocess.run(["shasum", "-a", "256", str(program)], capture_output=True, check=True).stdout
        assert fact.digest == output.split()[0].decode()


def test_the_executable_is_read_in_bounded_chunks(tmp_path, monkeypatch):
    program = tmp_path / "program"
    make_program(program, 2 * inventory.CHUNK_BYTES + 12_345)
    _, sizes = spy_opens(monkeypatch)
    inventory.configuration_inventory([InventoryEntry("program", program, EXECUTABLE)])
    assert len(sizes) >= 3 and all(0 < size <= inventory.CHUNK_BYTES for size in sizes)


def test_a_program_that_is_not_executable_is_refused_and_a_missing_one_is_absent(tmp_path):
    program = tmp_path / "program"
    make_program(program, 100)
    program.chmod(0o644)
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("program", program, EXECUTABLE)])
    assert error.value.reason is InventoryReason.NOT_EXECUTABLE
    (fact,) = inventory.configuration_inventory([InventoryEntry("program", tmp_path / "missing", EXECUTABLE)]).facts
    assert fact.present is False and fact.digest is None


def test_a_changed_executable_fails_the_comparison(home):
    assert changes(home, lambda: (home / "agent-bin").write_bytes(b"#!/bin/sh\necho v2\n")).changed == ("program",)


def test_the_default_run_session_entries_include_the_codex_executable(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "model-a"\n')
    (codex_home / "AGENTS.md").write_text("instructions\n")
    (codex_home / "auth.json").write_text(SECRET)
    codex = tmp_path / "codex"
    data = make_program(codex, 1000)
    opened, _ = spy_opens(monkeypatch)
    entries_ = inventory.run_session_entries(codex_home=codex_home, codex=codex)
    assert [entry.label for entry in entries_] == ["codex-executable", "codex-config", "codex-hooks", "agents-md", "agents-override-md",
                                                   "memories", "skills", "dotenv"]
    assert {entry.label: entry.kind for entry in entries_}["codex-executable"] is EXECUTABLE
    facts = {fact.label: fact for fact in inventory.configuration_inventory(entries_).facts}
    assert facts["codex-executable"].digest == hashlib.sha256(data).hexdigest()
    assert facts["codex-config"].present and not facts["codex-hooks"].present and not facts["dotenv"].present
    before = inventory.configuration_inventory(entries_)
    (codex_home / ".env").write_text(SECRET)
    after = inventory.configuration_inventory(entries_)
    assert inventory.compare_inventories(before, after).appeared == ("dotenv",)
    assert not [path for path in opened if Path(path).name in ("auth.json", ".env")]


def test_a_refusal_carries_a_reason_and_is_not_a_caller_fault(tmp_path, monkeypatch):
    (tmp_path / "AGENTS.md").write_text("x" * 100)
    monkeypatch.setattr(inventory, "MAX_FILE_BYTES", 50)
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("instructions", tmp_path / "AGENTS.md", FILE)])
    assert error.value.reason is InventoryReason.TOO_LARGE and error.value.reason_code == "inventory_too_large"
    assert isinstance(error.value, ContainmentError) and not isinstance(error.value, ValueError)


def test_a_path_that_cannot_be_read_is_refused_without_its_location(tmp_path):
    (tmp_path / "directory.md").mkdir()
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("listed", tmp_path / "directory.md", FILE)])
    assert error.value.reason is InventoryReason.UNREADABLE and str(tmp_path) not in str(error.value)
    (tmp_path / "plain.txt").write_text("x")
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("listed", tmp_path / "plain.txt", NAMES)])
    assert error.value.reason is InventoryReason.UNREADABLE


def test_key_selection_reads_toml_and_json_only(tmp_path):
    (tmp_path / "config.yaml").write_text('model = "a"\n')  # valid TOML, but not a format the inventory reads by name
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("config", tmp_path / "config.yaml", KEYS, ("model",))])
    assert error.value.reason is InventoryReason.UNSUPPORTED_FORMAT


def test_a_file_that_does_not_parse_is_refused_without_its_content_or_the_parser_error(tmp_path):
    (tmp_path / "broken.json").write_text('{"model": ' + SECRET)
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("config", tmp_path / "broken.json", KEYS, ("model",))])
    assert error.value.reason is InventoryReason.UNPARSEABLE and SECRET not in str(error.value)
    assert error.value.__context__ is None and error.value.__cause__ is None  # a parser error would hold the document
    (tmp_path / "list.json").write_text("[1, 2]")
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("config", tmp_path / "list.json", KEYS, ("model",))])
    assert error.value.reason is InventoryReason.UNPARSEABLE


def test_a_missing_toml_reader_refuses_instead_of_hashing_the_whole_file(home, monkeypatch):
    from bench import command_policy
    monkeypatch.delattr(command_policy, "tomllib")
    with pytest.raises(InventoryRefused) as error:
        inventory.configuration_inventory([InventoryEntry("config", home / "config.toml", KEYS, ("model",))])
    assert error.value.reason is InventoryReason.NO_TOML_READER
    (home / "plain.json").write_text('{"model": "a"}')
    assert inventory.configuration_inventory([InventoryEntry("config", home / "plain.json", KEYS, ("model",))]).facts[0].present


def test_a_missing_listed_file_is_recorded_absent_and_a_later_file_is_a_change(tmp_path):
    entry = InventoryEntry("instructions", tmp_path / "AGENTS.md", FILE)
    before = inventory.configuration_inventory([entry])
    assert [fact.present for fact in before.facts] == [False]
    (tmp_path / "AGENTS.md").write_text("now present\n")
    assert inventory.compare_inventories(before, inventory.configuration_inventory([entry])).appeared == ("instructions",)


def test_a_fault_in_the_callers_entries_is_a_plain_value_error(tmp_path):
    with pytest.raises(ValueError):
        InventoryEntry("bad label", tmp_path, FILE)
    with pytest.raises(ValueError):
        InventoryEntry("relative", Path("AGENTS.md"), FILE)  # the digest must not depend on the working directory
    with pytest.raises(ValueError):
        InventoryEntry("x", tmp_path, "directory")
    with pytest.raises(ValueError):
        InventoryEntry("x", tmp_path, KEYS)  # a keys entry must name keys
    with pytest.raises(ValueError):
        InventoryEntry("x", tmp_path, FILE, ("model",))
    for key in ("bad key", "a..b", ".model", "model."):
        with pytest.raises(ValueError):
            InventoryEntry("x", tmp_path, KEYS, (key,))
    entry = InventoryEntry("x", tmp_path / "a", ABSENT)
    with pytest.raises(ValueError):
        inventory.configuration_inventory([entry, InventoryEntry("x", tmp_path / "b", ABSENT)])


def test_the_kinds_are_a_string_enum():
    assert InventoryKind("file") is FILE and FILE == "file"
    assert [kind.value for kind in InventoryKind] == ["file", "keys", "executable", "names", "absent", "rules", "value"]


def test_the_inventory_projection_holds_labels_kinds_and_digests_only(home):
    result = inventory.configuration_inventory([InventoryEntry("instructions", home / "AGENTS.md", FILE),
                                                InventoryEntry("override", home / "AGENTS.override.md", ABSENT)])
    assert isinstance(result, Inventory)
    projection = result.projection()
    assert set(projection) == {"digest", "entries"}
    assert all(set(item) == {"label", "kind", "present", "digest", "keys"} for item in projection["entries"])
    assert str(home) not in json.dumps(projection)


# --- Rules directories, derived facts and whole configuration tables ----------------------------------------------------------

RULES, VALUE = InventoryKind.RULES, InventoryKind.VALUE


def rules_digest(root: Path) -> str:
    return inventory.configuration_inventory([InventoryEntry("rules", root, RULES)]).facts[0].digest


def test_a_rules_digest_covers_the_names_and_bytes_of_the_direct_rules_files(tmp_path):
    root = tmp_path / "rules"
    root.mkdir()
    (root / "default.rules").write_text('prefix_rule(pattern=["a"], decision="allow")\n')
    first = rules_digest(root)
    assert first == rules_digest(root)
    (root / "default.rules").write_text('prefix_rule(pattern=["a"], decision="forbidden")\n')
    second = rules_digest(root)
    (root / "default.rules").rename(root / "other.rules")
    third = rules_digest(root)
    (root / "extra.rules").write_text("x")
    assert len({first, second, third, rules_digest(root)}) == 4


def test_a_rules_entry_has_no_way_to_leave_a_name_out(tmp_path):
    with pytest.raises(TypeError):
        InventoryEntry("t", tmp_path, RULES, skip=("default.rules",))


def test_only_a_file_codex_loads_as_a_rules_file_is_an_input(tmp_path):
    """Codex 0.162.0 loads the direct children of ``rules/`` that are regular files (a link is not one) with the extension ``rules``."""
    root = tmp_path / "rules"
    root.mkdir()
    (root / "default.rules").write_text("one")
    before = rules_digest(root)
    for name in ("notes.txt", "default.rules.bak", "UPPER.RULES", ".rules", ".DS_Store", "rules"):
        (root / name).write_text("x")
    (root / "nested").mkdir()
    (root / "nested" / "deep.rules").write_text("x")
    (root / "directory.rules").mkdir()
    (root / "link.rules").symlink_to(root / "default.rules")
    (root / "dangling.rules").symlink_to(tmp_path / "gone")
    assert rules_digest(root) == before
    (root / "default.rules").write_text("two")
    assert rules_digest(root) != before


def test_a_rules_directory_that_is_missing_holds_what_an_empty_one_holds_and_one_that_is_a_file_is_unreadable(tmp_path):
    missing = inventory.configuration_inventory([InventoryEntry("rules", tmp_path / "none", RULES)]).facts[0]
    (tmp_path / "empty").mkdir()
    empty = inventory.configuration_inventory([InventoryEntry("rules", tmp_path / "empty", RULES)]).facts[0]
    assert missing == empty and missing.present and missing.digest is not None
    (tmp_path / "file").write_text("x")
    with pytest.raises(InventoryRefused) as caught:
        rules_digest(tmp_path / "file")
    assert caught.value.reason is InventoryReason.UNREADABLE


def test_a_rules_file_with_a_credential_store_name_is_listed_by_name_and_never_opened(tmp_path, monkeypatch):
    root = tmp_path / "rules"
    root.mkdir()
    (root / "ok.rules").write_text("fine\n")
    (root / ".env.rules").write_text(SECRET)
    opened: list[str] = []
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda path, *args, **kwargs: (opened.append(str(path)), real_open(path, *args, **kwargs))[1])
    first = rules_digest(root)
    monkeypatch.undo()
    assert not any(path.endswith(".env.rules") for path in opened)
    (root / ".env.rules").write_text("another secret")
    assert rules_digest(root) == first  # the name is an input; the bytes are not
    (root / ".env.rules").unlink()
    assert rules_digest(root) != first


def test_a_rules_directory_over_its_bounds_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "rules"
    root.mkdir()
    for index in range(3):
        (root / f"f{index}.rules").write_text("x")
    monkeypatch.setattr(inventory, "MAX_RULES_FILES", 2)
    with pytest.raises(InventoryRefused) as many:
        rules_digest(root)
    assert many.value.reason is InventoryReason.TOO_LARGE
    monkeypatch.setattr(inventory, "MAX_RULES_FILES", 10)
    monkeypatch.setattr(inventory, "MAX_FILE_BYTES", 5)
    (root / "big.rules").write_text("x" * 10)
    with pytest.raises(InventoryRefused) as big:
        rules_digest(root)
    assert big.value.reason is InventoryReason.TOO_LARGE


def test_a_derived_fact_withholds_secret_values_and_joins_the_sorted_roster(tmp_path):
    value = {"servers": {"a": True}, "api_key": SECRET, "set": {"PATH": SECRET}, "nested": [{"token": SECRET, "n": 3}]}
    fact = inventory.derived_fact("effective", value)
    assert fact.kind is VALUE and fact.present and fact.keys == ()
    seen: list[bytes] = []
    real = inventory._digest
    inventory._digest = lambda chunks: real([seen.append(chunk) or chunk for chunk in chunks])
    try:
        again = inventory.derived_fact("effective", value)
    finally:
        inventory._digest = real
    assert again == fact and not any(SECRET.encode() in chunk for chunk in seen)
    assert inventory.derived_fact("effective", {**value, "api_key": "other"}) == fact  # a withheld value is not an input
    assert inventory.derived_fact("effective", {**value, "servers": {"a": False}}) != fact
    (tmp_path / "AGENTS.md").write_text("x")
    result = inventory.configuration_inventory([InventoryEntry("z", tmp_path / "AGENTS.md", FILE)], derived=[fact])
    assert [item.label for item in result.facts] == ["effective", "z"] and SECRET not in json.dumps(result.projection())


def test_derived_labels_are_distinct_from_entries_and_a_value_is_not_an_entry(tmp_path):
    fact = inventory.derived_fact("same", {"a": 1})
    with pytest.raises(ValueError):
        inventory.configuration_inventory([InventoryEntry("same", tmp_path / "a", ABSENT)], derived=[fact])
    with pytest.raises(ValueError):
        inventory.configuration_inventory([], derived=[fact, fact])
    with pytest.raises(ValueError):
        InventoryEntry("v", tmp_path / "a", VALUE)
    with pytest.raises(ValueError):
        inventory.derived_fact("bad label", {})


def test_a_whole_configuration_table_is_read_without_its_text_leaking_and_a_credential_store_is_refused(tmp_path):
    assert inventory.read_toml_document(tmp_path / "absent.toml", "x") is None
    (tmp_path / "config.toml").write_text(f'model = "m"\n[a]\nb = "{SECRET}"\n')
    assert inventory.read_toml_document(tmp_path / "config.toml", "x") == {"model": "m", "a": {"b": SECRET}}
    (tmp_path / "bad.toml").write_text(f'key = "{SECRET}\n')
    with pytest.raises(InventoryRefused) as bad:
        inventory.read_toml_document(tmp_path / "bad.toml", "x")
    assert bad.value.reason is InventoryReason.UNPARSEABLE and SECRET not in str(bad.value)
    (tmp_path / "auth.json").write_text("{}")
    with pytest.raises(InventoryRefused) as credential:
        inventory.read_toml_document(tmp_path / "auth.json", "x")
    assert credential.value.reason is InventoryReason.CREDENTIAL_PATH
    (tmp_path / "notes.json").write_text("{}")
    with pytest.raises(InventoryRefused) as wrong_format:
        inventory.read_toml_document(tmp_path / "notes.json", "x")
    assert wrong_format.value.reason is InventoryReason.UNSUPPORTED_FORMAT
    (tmp_path / "huge.toml").write_text("x" * (inventory.MAX_FILE_BYTES + 1))
    with pytest.raises(InventoryRefused) as huge:
        inventory.read_toml_document(tmp_path / "huge.toml", "x")
    assert huge.value.reason is InventoryReason.TOO_LARGE
