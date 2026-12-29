"""One verified producer pair for the explicit benchmark test session."""
from __future__ import annotations

import json
from dataclasses import replace
import os
from pathlib import Path
import shutil

import pytest

from bench.command_policy import CliCondition, ConditionPin, build_pinned_condition, verify_condition
from bench.manifest import canonical_json, sha256_text

# Preserved controller exports are evidence, not this checkout's test sources.
collect_ignore = ["results"]


@pytest.fixture(scope="session")
def development_pins(tmp_path_factory: pytest.TempPathFactory, redesigned_pin, flag_pins) -> dict[str, ConditionPin]:
    """Independent role receipts over two already verified native producers."""
    from bench.command_policy import tomllib
    root = tmp_path_factory.mktemp("development-producers")
    pins = {}
    for role, original in (("baseline", redesigned_pin), ("candidate", flag_pins["long-flags"])):
        directory = root / role
        directory.mkdir()
        evidence = Path(original.schema_path)
        build = json.loads(evidence.with_name("build.json").read_bytes())
        package = tomllib.loads((evidence.parent / "source/Cargo.toml").read_text())["package"]
        build["package_version"] = package["version"]
        (directory / "build.json").write_text(canonical_json(build))
        shutil.copyfile(evidence, directory / "schema.json")
        pins[role] = replace(original, condition=CliCondition(role), schema_path=str(directory / "schema.json"),
                             build_sha256=sha256_text(canonical_json(build)))
    sources = {role: pin.source_commit for role, pin in pins.items()}
    for pin in pins.values():
        verify_condition(pin, producer_commits=sources)
    return pins


@pytest.fixture(scope="session")
def original_pin(tmp_path_factory: pytest.TempPathFactory) -> ConditionPin:
    root = os.environ.get("MDTOOLS_ORIGINAL_PIN_ROOT")
    if root:
        payload = json.loads((Path(root) / "original/pin.json").read_bytes())
        payload["condition"] = CliCondition(payload["condition"])
        pin = ConditionPin(**payload)
        verify_condition(pin)
        return pin
    repo = Path(__file__).resolve().parent.parent
    cargo = shutil.which("cargo") or str(Path.home() / ".cargo/bin/cargo")
    return build_pinned_condition(repo, CliCondition("original-md"),
        tmp_path_factory.mktemp("original-cli") / "original", cargo=Path(cargo))


@pytest.fixture(scope="session")
def candidate_pin(tmp_path_factory: pytest.TempPathFactory) -> ConditionPin:
    """An explicitly selected current source build, never an installed binary."""
    root = os.environ.get("MDTOOLS_EDIT_PIN_ROOT")
    source = os.environ.get("MDTOOLS_EDIT_SOURCE_COMMIT")
    if root or source:
        if not root or not source:
            pytest.fail("cached candidate needs both pin root and explicit source commit")
        payload = json.loads((Path(root) / "current/pin.json").read_bytes())
        payload["condition"] = CliCondition(payload["condition"])
        pin = ConditionPin(**payload)
        verify_condition(pin, compact_source_commit=source)
        return pin
    repo = Path(__file__).resolve().parent.parent
    source = "b8f691c99e5d291ee581a0762f68d4cfc236c8e3"
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.fail("candidate source build requires cargo")
    return build_pinned_condition(repo, CliCondition.CURRENT_COMPACT,
        tmp_path_factory.mktemp("candidate-cli") / "current", cargo=Path(cargo), compact_source_commit=source)


@pytest.fixture(scope="session")
def flag_pins(tmp_path_factory: pytest.TempPathFactory) -> dict[str, ConditionPin]:
    root = os.environ.get("MDTOOLS_FLAG_PIN_ROOT")
    if root:
        payload = json.loads((Path(root) / "long-flags/pin.json").read_bytes())
        payload["condition"] = CliCondition(payload["condition"])
        pin = ConditionPin(**payload)
        assert pin.condition == CliCondition.LONG_FLAGS
    else:
        cargo = shutil.which("cargo")
        if cargo is None:
            pytest.fail("flag source build requires cargo")
        pin = build_pinned_condition(Path(__file__).resolve().parent.parent, CliCondition.LONG_FLAGS,
            tmp_path_factory.mktemp("flag-cli") / "long-flags", cargo=Path(cargo))
    verify_condition(pin)
    short = replace(pin, condition=CliCondition.SHORT_FLAGS)
    verify_condition(short)
    return {pin.condition.value: pin, short.condition.value: short}


@pytest.fixture(scope="session")
def keyword_pin(tmp_path_factory: pytest.TempPathFactory) -> ConditionPin:
    root = os.environ.get("MDTOOLS_KEYWORD_PIN_ROOT")
    if root:
        payload = json.loads((Path(root) / "keyword/pin.json").read_bytes())
        payload["condition"] = CliCondition(payload["condition"])
        pin = ConditionPin(**payload)
        assert pin.condition == CliCondition.KEYWORD
        verify_condition(pin)
        return pin
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.fail("keyword source build requires cargo")
    return build_pinned_condition(Path(__file__).resolve().parent.parent, CliCondition.KEYWORD,
        tmp_path_factory.mktemp("keyword-cli") / "keyword", cargo=Path(cargo))


@pytest.fixture(scope="session")
def redesigned_pin(tmp_path_factory: pytest.TempPathFactory) -> ConditionPin:
    root = os.environ.get("MDTOOLS_REDESIGNED_PIN_ROOT")
    if root:
        payload = json.loads((Path(root) / "redesigned/pin.json").read_bytes())
        payload["condition"] = CliCondition(payload["condition"])
        pin = ConditionPin(**payload)
        assert pin.condition == CliCondition.REDESIGNED
        verify_condition(pin)
        return pin
    repo = Path(__file__).resolve().parent.parent
    cargo = shutil.which("cargo")
    if cargo is None:
        pytest.fail("redesign source build requires cargo")
    return build_pinned_condition(repo, CliCondition.REDESIGNED,
        tmp_path_factory.mktemp("redesigned-cli") / "redesigned", cargo=Path(cargo))


@pytest.fixture(scope="session")
def cli_pins(tmp_path_factory: pytest.TempPathFactory) -> dict[CliCondition, ConditionPin]:
    root = os.environ.get("MDTOOLS_U3_PIN_ROOT")
    if root:
        pins = {}
        for condition, name in ((CliCondition.LEGACY, "legacy"), (CliCondition.CURRENT_COMPACT, "current")):
            payload = json.loads((Path(root) / name / "pin.json").read_bytes())
            payload["condition"] = CliCondition(payload["condition"])
            pins[condition] = ConditionPin(**payload)
            verify_condition(pins[condition])
        return pins
    cargo = shutil.which("cargo")
    if cargo is None and (Path.home() / ".cargo/bin/cargo").is_file():
        cargo = str(Path.home() / ".cargo/bin/cargo")
    if cargo is None:
        pytest.fail("pinned CLI integration requires cargo; no installed md fallback")
    output = tmp_path_factory.mktemp("pinned-cli").resolve()
    repo = Path(__file__).resolve().parent.parent
    return {condition: build_pinned_condition(repo, condition, output / condition.value, cargo=Path(cargo))
            for condition in (CliCondition.LEGACY, CliCondition.CURRENT_COMPACT)}
