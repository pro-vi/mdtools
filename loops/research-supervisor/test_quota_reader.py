"""The passive quota reader against a stub Codex app-server that the test writes; no real Codex process, home or network.

The stub is a small program behind a ``codex`` shell wrapper. It records, in a journal beside the stub's script, every line it
receives, its arguments, its environment and what its standard streams are, and it replies as each test scripts it. Secret
sentinels sit where a real child could put arbitrary text (error messages, notifications, standard error, banners), so any
output of the reader that carried one would show it. Shapes follow Codex 0.162.0 (tag ``rust-v0.162.0``).
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import control  # noqa: E402
import qualify  # noqa: E402
import quota  # noqa: E402
import quota_reader  # noqa: E402
from bench.process_lifecycle import ControllerStepTimeout, operation_deadline  # noqa: E402
from quota import QuotaReason, QuotaRoute, QuotaVerdict  # noqa: E402
from quota_reader import PassiveQuotaReader, QuotaReadOutcome as Outcome  # noqa: E402
from records import Refusal, Refused  # noqa: E402
from test_quota import NOW, ROUTE, SECRET  # noqa: E402
from test_records import alive, dead  # noqa: E402
from test_quota import read_response, snapshot as shared_snapshot  # noqa: E402

# The answers of the shared decoder tests, with the sentinel in every text the decoder never reads: a child could put arbitrary text there.
snapshot = functools.partial(shared_snapshot, sentinel=SECRET)
read_result = functools.partial(read_response, sentinel=SECRET)

STUB = r'''
import json
import os
import subprocess
import sys
import time

home = os.environ["CODEX_HOME"]
with open(os.path.join(home, "stub.json")) as handle:
    config = json.load(handle)
journal = open(os.path.join(home, "journal.jsonl"), "a", buffering=1)


def note(kind, value):
    journal.write(json.dumps({"kind": kind, "value": value}) + "\n")


def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()


note("pid", os.getpid())
note("argv", sys.argv[1:])
note("env", dict(os.environ))
note("cwd", os.getcwd())
note("session", [os.getsid(0), os.getpgid(0)])
note("stderr_is_null", os.fstat(2).st_rdev == os.stat(os.devnull).st_rdev)


def fill(value, request):
    if isinstance(value, dict) and value.get("id") == "$id":
        return dict(value, id=request["id"])
    return value


def perform(actions, request):
    for action in actions:
        if "send" in action:
            out(json.dumps(fill(action["send"], request)) + "\n")
        elif "send_many" in action:
            out("".join(json.dumps(fill(item, request)) + "\n" for item in action["send_many"]))
        elif "raw" in action:
            out(action["raw"] + "\n")
        elif "bytes" in action:
            out("x" * action["bytes"])
        elif "stderr" in action:
            sys.stderr.write(action["stderr"] + "\n")
            sys.stderr.flush()
        elif "sleep" in action:
            time.sleep(action["sleep"])
        elif "child" in action:
            note("child", subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(600)"]).pid)
        elif "hang" in action:
            while True:
                time.sleep(1)
        elif "exit" in action:
            os._exit(action["exit"])


if config.get("startup_exit") is not None:
    os._exit(config["startup_exit"])
for line in sys.stdin:
    note("received", line)
    try:
        request = json.loads(line)
    except ValueError:
        continue
    perform(config["on"].get(request.get("method"), []), request)
time.sleep(config.get("shutdown_seconds", 0))
note("eof", True)
'''

WATCH: dict = {"homes": (), "events": []}
FILE_EVENTS = ("open", "os.listdir", "os.scandir", "shutil.copyfile", "os.rename", "os.remove", "os.chmod", "os.truncate", "glob.glob")


def _audit(event: str, args: tuple) -> None:
    if not WATCH["homes"]:
        return
    if event == "subprocess.Popen":
        WATCH["events"].append((event, args[0], list(args[1])))
    elif event in FILE_EVENTS and isinstance(args[0], (str, bytes, os.PathLike)):
        path = os.fsdecode(args[0])
        if any(path.startswith(home) for home in WATCH["homes"]):
            WATCH["events"].append((event, path, None))


sys.addaudithook(_audit)


def reply(result) -> dict:
    return {"send": {"id": "$id", "result": result}}


def error_reply(code, message=SECRET) -> dict:
    return {"send": {"id": "$id", "error": {"code": code, "message": message}}}


class World:
    def __init__(self, root: Path, request) -> None:
        self.home = root / "home"
        self.home.mkdir()
        self.codex = root / "bin" / "codex"
        self.codex.parent.mkdir()
        (self.codex.parent / "stub.py").write_text(STUB)
        self.codex.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -B "{self.codex.parent / "stub.py"}" "$@"\n')
        self.codex.chmod(0o755)
        self.script()
        request.addfinalizer(self.reap)

    def script(self, *, initialize=None, read=None, **extra) -> None:
        greeting = {"userAgent": f"stub/0.162.0 {SECRET}", "codexHome": str(self.home), "platformFamily": "unix", "platformOs": "macos"}
        on = {"initialize": [reply(greeting)] if initialize is None else initialize,
              "account/rateLimits/read": [reply(read_result())] if read is None else read}
        (self.home / "stub.json").write_text(json.dumps({"on": on, **extra}))

    def reader(self, *, clock=None, timeout: float = 30.0, environment=None) -> PassiveQuotaReader:
        environment = {"HOME": "/home/stub", "USER": "stub", "LANG": "C"} if environment is None else environment
        return PassiveQuotaReader(codex=str(self.codex), codex_home=self.home, clock=clock or (lambda: float(NOW)), timeout_seconds=timeout,
                                  source_environment=environment)

    def journal(self, kind: str | None = None) -> list:
        path = self.home / "journal.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row["value"] for row in rows if kind is None or row["kind"] == kind]

    def sent(self) -> list[dict]:
        return [json.loads(line) for line in self.journal("received")]

    def methods(self) -> list[str]:
        return [message["method"] for message in self.sent()]

    def pids(self) -> list[int]:
        return [*self.journal("pid"), *self.journal("child")]

    def reap(self) -> None:
        for pid in self.pids():
            if alive(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
def world(tmp_path_factory, request) -> World:
    return World(Path(os.path.realpath(tmp_path_factory.mktemp("quota-reader"))), request)


def admission(observation, *, now: float = NOW + 2, route: QuotaRoute = ROUTE) -> quota.QuotaDecision:
    return quota.quota_admission(observation, now=now, route=route)


def no_observation(world: World, reader: PassiveQuotaReader, outcome: Outcome, **details):
    """The read ends without an observation, for ``outcome``, and the decoder therefore cannot admit."""
    observation = reader(ROUTE)
    assert observation is None and reader.last.outcome is outcome and reader.last.observation is None
    for name, value in details.items():
        assert getattr(reader.last, name) == value
    decision = admission(observation)
    assert not decision.admits and decision.verdict is QuotaVerdict.UNKNOWN and decision.reason is QuotaReason.NO_OBSERVATION
    return reader.last


def test_a_passive_read_sends_initialize_initialized_and_one_rate_limit_read_and_nothing_else(world):
    reader = world.reader()
    observation = reader(ROUTE)
    assert reader.last.outcome is Outcome.OBSERVED and reader.last.observation is observation and reader.last.error_code is None
    sent = world.sent()
    assert [message["method"] for message in sent] == ["initialize", "initialized", "account/rateLimits/read"]
    initialize, initialized, read = sent
    assert initialize == {"id": 1, "method": "initialize", "params": {
        "clientInfo": {"name": "mdtools-quota-reader", "title": None, "version": quota_reader.READER_REVISION},
        "capabilities": {"explicitGatewayOauth": True, "experimentalApi": False, "requestAttestation": False}}}
    assert initialized == {"method": "initialized"}  # a notification: no id, no params
    assert read == {"id": 2, "method": "account/rateLimits/read", "params": dict(quota.RATE_LIMITS_PARAMS)}
    assert all("jsonrpc" not in message for message in sent)  # Codex 0.162.0 neither sends nor expects the member
    assert all(line.endswith("\n") and "\n" not in line[:-1] for line in world.journal("received"))  # one JSON value per line
    assert world.journal("argv") == [["app-server", "--listen", "stdio://"]]


def test_the_client_version_is_a_digest_of_the_reader_source():
    source = Path(quota_reader.__file__).read_bytes()
    assert quota_reader.READER_REVISION == "r" + hashlib.sha256(source).hexdigest()[:12]
    assert re.fullmatch(r"r[0-9a-f]{12}", quota_reader.READER_REVISION)


@pytest.mark.parametrize("method", ["thread/start", "turn/start", "account/login/start", "account/read", "account/logout",
                                    "account/rateLimitResetCredit/consume", "account/sendAddCreditsNudgeEmail", "Initialize", "", None])
def test_no_inference_login_or_other_request_can_be_encoded(method):
    with pytest.raises(ValueError):
        quota_reader._encode({"id": 3, "method": method, "params": {}})
    assert set(quota_reader.SENDABLE_METHODS) == {"initialize", "initialized", "account/rateLimits/read"}
    for allowed in quota_reader.SENDABLE_METHODS:
        assert quota_reader._encode({"method": allowed}).endswith(b"\n")


def test_even_when_the_child_asks_for_a_login_the_reader_sends_nothing_further(world):
    world.script(read=[{"send": {"id": 7, "method": "account/chatgptAuthTokens/refresh", "params": {"reason": "unauthorized"}}}])
    no_observation(world, world.reader(), Outcome.PROTOCOL)
    assert world.methods() == ["initialize", "initialized", "account/rateLimits/read"]


def test_the_only_process_the_reader_starts_is_the_app_server_and_it_opens_nothing_in_the_codex_home(world):
    auth = world.home / "auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": SECRET}}))
    before = (auth.read_bytes(), auth.stat().st_mtime_ns)
    WATCH["homes"], WATCH["events"] = (str(world.home), os.path.realpath(world.home)), []
    try:
        assert world.reader()(ROUTE) is not None
    finally:
        WATCH["homes"] = ()
    assert WATCH["events"] == [("subprocess.Popen", str(world.codex), [str(world.codex), "app-server", "--listen", "stdio://"])]
    assert (auth.read_bytes(), auth.stat().st_mtime_ns) == before


def test_the_child_environment_is_an_allowlist_that_pins_the_codex_home(world):
    source = {"HOME": "/home/stub", "USER": "stub", "LANG": "C", "PATH": "/opt/elsewhere", "OPENAI_API_KEY": SECRET,
              "CODEX_API_KEY": SECRET, "CODEX_HOME": "/somewhere/else", "ANTHROPIC_API_KEY": SECRET, "HTTPS_PROXY": SECRET}
    assert world.reader(environment=source)(ROUTE) is not None
    (env,) = world.journal("env")
    assert env["CODEX_HOME"] == str(world.home) and env["PATH"] == "/usr/bin:/bin"
    assert (env["HOME"], env["USER"], env["LANG"]) == ("/home/stub", "stub", "C")
    assert env[quota_reader.REMOTE_CONTROL_OFF] == "1"
    assert not {"OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "HTTPS_PROXY"} & set(env)
    assert SECRET not in json.dumps(env)


def test_standard_error_is_the_null_device_and_the_child_runs_from_the_filesystem_root_in_a_session_of_its_own(world):
    world.script(initialize=[{"stderr": SECRET}, reply({"codexHome": str(world.home)})])
    assert world.reader()(ROUTE) is not None
    assert world.journal("stderr_is_null") == [True] and world.journal("cwd") == ["/"]
    (pid,), ((session, group),) = world.journal("pid"), world.journal("session")
    assert session == pid == group


def test_a_permitted_read_is_the_observation_the_decoder_makes_of_the_same_answer(world):
    reader = world.reader()
    observation = reader(ROUTE)
    assert observation == quota.parse_rate_limits_response(read_result(), route_id="route-a", requested_at=NOW, received_at=NOW)
    decision = admission(observation)
    assert decision.verdict is QuotaVerdict.ALLOWED and decision.admits and decision.reason is QuotaReason.ORDINARY_USAGE_ALLOWED


def test_the_decoder_receives_only_the_fields_it_admits(world, monkeypatch):
    seen = []
    real = quota_reader.parse_rate_limits_response
    monkeypatch.setattr(quota_reader, "parse_rate_limits_response", lambda response, **kw: seen.append(response) or real(response, **kw))
    assert world.reader()(ROUTE) is not None
    (given,) = seen
    assert SECRET not in json.dumps(given)

    def keys(value):
        if isinstance(value, dict):
            for name, item in value.items():
                yield name
                yield from keys(item)
    assert {name for name in keys(given)} - {"codex", "codex_other"} <= quota_reader.ADMITTED_FIELDS


def test_admitted_fields_keeps_values_unchanged_and_defaults_nothing():
    result = read_result(allowed=None)
    before = json.dumps(result, sort_keys=True)
    kept = quota_reader.admitted_fields(result)
    assert json.dumps(result, sort_keys=True) == before  # the child's answer is not edited in place
    assert kept["ordinaryUsageAllowed"] is None and kept["accountId"] == "account-1"
    assert set(kept) == {"ordinaryUsageAllowed", "accountId", "rateLimits", "rateLimitsByLimitId"}
    assert set(kept["rateLimits"]) == {"limitId", "rateLimitReachedType", "primary", "secondary"}
    assert set(kept["rateLimits"]["primary"]) == {"usedPercent", "windowDurationMins", "resetsAt"}
    assert kept["rateLimitsByLimitId"]["codex_other"]["secondary"] is None
    assert "ordinaryUsageAllowed" not in quota_reader.admitted_fields({"rateLimits": snapshot()})  # absent stays absent
    for odd in ("text", 7, None, ["a"]):
        assert quota_reader.admitted_fields(odd) == odd  # a shape the decoder must refuse is passed on as it is
    assert quota_reader.admitted_fields({"rateLimits": "x", "rateLimitsByLimitId": 3}) == {"rateLimits": "x", "rateLimitsByLimitId": 3}


def test_the_admitted_field_names_are_the_ones_the_decoder_reads():
    source = Path(quota.__file__).read_text()
    read = set(re.findall(r'(?:\.get\(|_optional\(\w+, )"(\w+)"', source))
    assert read == quota_reader.ADMITTED_FIELDS


def test_a_denied_read_denies_and_a_null_or_missing_permission_is_unknown(world):
    world.script(read=[reply(read_result(allowed=False))])
    denied = admission(world.reader()(ROUTE))
    assert denied.verdict is QuotaVerdict.DENIED and not denied.admits and denied.reason is QuotaReason.ORDINARY_USAGE_DENIED
    assert denied.reobserve_at == NOW + 3600
    missing = read_result()
    del missing["ordinaryUsageAllowed"]
    for answer in (read_result(allowed=None), missing):
        world.script(read=[reply(answer)])
        decision = admission(world.reader()(ROUTE))
        assert decision.verdict is QuotaVerdict.UNKNOWN and not decision.admits and decision.reason is QuotaReason.PERMISSION_UNAVAILABLE


def test_a_read_for_another_account_or_none_is_not_admitted(world):
    for account, reason in (("account-2", QuotaReason.ACCOUNT_MISMATCH), (None, QuotaReason.ACCOUNT_UNPROVED)):
        world.script(read=[reply(read_result(account=account))])
        reader = world.reader()
        decision = admission(reader(ROUTE))
        assert decision.verdict is QuotaVerdict.UNKNOWN and not decision.admits and decision.reason is reason
    missing = read_result()
    del missing["accountId"]
    world.script(read=[reply(missing)])
    assert admission(world.reader()(ROUTE)).reason is QuotaReason.ACCOUNT_UNPROVED


def test_a_window_that_reset_before_the_read_or_a_read_gone_stale_is_unknown(world):
    world.script(read=[reply(read_result(main=snapshot(primary=(40, NOW - 10))))])
    reader = world.reader()
    observation = reader(ROUTE)
    decision = admission(observation)
    assert decision.verdict is QuotaVerdict.UNKNOWN and decision.reason is QuotaReason.WINDOW_RESET
    world.script()
    fresh = world.reader()(ROUTE)
    assert admission(fresh, now=NOW + quota.QUOTA_MAX_AGE_SECONDS).admits
    stale = admission(fresh, now=NOW + quota.QUOTA_MAX_AGE_SECONDS + 1)
    assert stale.verdict is QuotaVerdict.UNKNOWN and stale.reason is QuotaReason.STALE_OBSERVATION and not stale.admits


def test_the_request_time_is_read_before_the_request_leaves_and_the_receipt_time_after_the_answer(world):
    ticks = iter((100.0, 101.5))
    observation = world.reader(clock=lambda: next(ticks))(ROUTE)
    assert (observation.requested_at, observation.received_at) == (100.0, 101.5)
    assert next(ticks, None) is None  # the clock is read twice and no more


def test_a_clock_that_steps_back_between_request_and_receipt_gives_no_observation(world):
    ticks = iter((100.0, 99.0))
    no_observation(world, world.reader(clock=lambda: next(ticks)), Outcome.CLOCK)


NEGATIVE = {"rateLimits": {"primary": {"usedPercent": -1, "windowDurationMins": 300, "resetsAt": NOW + 5}}}


@pytest.mark.parametrize("answer", [{}, "text", NEGATIVE, {"rateLimits": {"primary": {"usedPercent": "high"}}}])
def test_an_answer_the_decoder_refuses_gives_no_observation(world, answer):
    world.script(read=[reply(answer)])
    no_observation(world, world.reader(), Outcome.UNDECODABLE)


def test_the_reader_reports_why_a_read_saw_nothing_and_only_then(world, tmp_path):
    """``read_report`` is what ``qualify.admit_command`` shows when a read saw nothing: a fixed outcome and the numeric code, nothing else."""
    reader = world.reader()
    assert isinstance(reader, qualify.ReadReporting) and reader.read_report() is None  # no read yet
    assert reader(ROUTE) is not None and reader.read_report() is None  # a read that observed something says nothing more
    world.script(read=[error_reply(-32601, f"secret {SECRET}")])
    assert reader(ROUTE) is None
    report = reader.read_report()
    assert report == {"outcome": Outcome.REJECTED.value, "error_code": -32601} and SECRET not in json.dumps(report)


def test_a_child_that_cannot_start_gives_a_fixed_reason(world, tmp_path):
    missing = PassiveQuotaReader(codex=str(tmp_path / "absent" / "codex"), codex_home=world.home)
    no_observation(world, missing, Outcome.START_FAILED)
    plain = tmp_path / "not-executable"
    plain.write_text("#!/bin/sh\n")
    no_observation(world, PassiveQuotaReader(codex=str(plain), codex_home=world.home), Outcome.START_FAILED)
    no_observation(world, PassiveQuotaReader(codex=str(tmp_path / "nul\0byte"), codex_home=world.home), Outcome.START_FAILED)
    with pytest.raises(ValueError):
        PassiveQuotaReader(codex="codex", codex_home=world.home)  # a bare name would be looked up on a search path
    with pytest.raises(ValueError):
        PassiveQuotaReader(codex=str(world.codex), codex_home=Path("relative/home"))


@pytest.mark.parametrize("script", [{"startup_exit": 3}, {"initialize": [{"exit": 4}]}, {"read": [{"exit": 5}]},
                                    {"read": [{"bytes": 10}, {"exit": 0}]}])
def test_a_child_that_exits_before_answering_gives_no_observation(world, script):
    world.script(**script)
    no_observation(world, world.reader(), Outcome.CHILD_EXITED)


def test_an_authentication_failure_keeps_its_code_and_none_of_its_text(world, capfd, caplog):
    world.script(read=[error_reply(-32600, "codex account authentication required to read rate limits " + SECRET)])
    reader = world.reader()
    read = no_observation(world, reader, Outcome.REJECTED, error_code=-32600)
    world.script(initialize=[error_reply(-32600)])
    no_observation(world, reader, Outcome.REJECTED, error_code=-32600)
    world.script(read=[error_reply("not a number")])
    no_observation(world, reader, Outcome.REJECTED, error_code=None)
    world.script(read=[{"send": {"id": "$id", "error": "just text " + SECRET}}])
    no_observation(world, reader, Outcome.REJECTED, error_code=None)
    out, err = capfd.readouterr()
    for text in (repr(read), str(read), repr(reader.last), out, err, caplog.text):
        assert SECRET not in text
    assert vars(read).keys() == {"outcome", "observation", "error_code"}


def protocol_cases(home: Path) -> dict:
    greeting = {"codexHome": str(home)}
    return {
        "text": ("read", [{"raw": "not json " + SECRET}]),
        "array": ("read", [{"send": [1, 2, SECRET]}]),
        "result and error": ("read", [{"send": {"id": "$id", "result": {}, "error": {"code": 1, "message": SECRET}}}]),
        "neither": ("read", [{"send": {"id": "$id"}}]),
        "server request": ("read", [{"send": {"id": 7, "method": "account/chatgptAuthTokens/refresh", "params": {"x": SECRET}}}]),
        "deep nesting": ("read", [{"raw": "[" * 5000}]),
        "not finite": ("read", [{"raw": '{"id": 2, "result": NaN}'}]),
        "unknown id": ("read", [{"send": {"id": 99, "result": {}}}]),
        "text id": ("read", [{"send": {"id": "2", "result": {}}}]),
        "float id": ("read", [{"send": {"id": 2.0, "result": {}}}]),
        "null id": ("read", [{"send": {"id": None, "result": {}}}]),
        "bool id for initialize": ("initialize", [{"send": {"id": True, "result": greeting}}]),
        "unknown id for initialize": ("initialize", [{"send": {"id": 99, "result": greeting}}]),
        "greeting is not an object": ("initialize", [{"send": {"id": "$id", "result": "ok"}}]),
        "answer before the request": ("initialize", [{"send_many": [{"id": "$id", "result": greeting},
                                                                    {"id": 2, "result": read_result()}]}]),
        "two answers to one request": ("read", [{"send_many": [{"id": "$id", "result": read_result()},
                                                               {"id": "$id", "result": read_result()}]}]),
        "second greeting": ("initialize", [{"send_many": [{"id": "$id", "result": greeting}, {"id": "$id", "result": greeting}]}]),
        "greeting repeated later": ("initialize", [reply(greeting), reply(greeting)]),
    }


@pytest.mark.parametrize("name", sorted(protocol_cases(Path("/unused"))))
def test_a_protocol_violation_gives_no_observation(world, capfd, caplog, name):
    stage, actions = protocol_cases(world.home)[name]
    world.script(initialize=actions if stage == "initialize" else None, read=actions if stage == "read" else None)
    last = no_observation(world, world.reader(), Outcome.PROTOCOL)
    out, err = capfd.readouterr()
    assert SECRET not in repr(last) + out + err + caplog.text


@pytest.mark.parametrize("case", ["answer before the request", "two answers to one request", "notification"])
@pytest.mark.parametrize("read_bytes", [1, 23], ids=["at_newline", "inside_line"])
def test_the_quota_protocol_is_independent_of_pipe_read_boundaries(world, monkeypatch, case, read_bytes):
    """Use the real child. Limit each read of its output so a write can straddle a read boundary."""
    if case == "notification":
        greeting = {"codexHome": str(world.home)}
        notice = {"method": "configWarning", "params": {"summary": "notice"}}
        world.script(initialize=[{"send_many": [{"id": "$id", "result": greeting}, notice]}],
                     read=[{"send_many": [{"id": "$id", "result": read_result()}, notice]}])
    else:
        phase, actions = protocol_cases(world.home)[case]
        world.script(**{phase: actions})
    original_init, read = quota_reader._Link.__init__, os.read

    def remember_pipe(link, process, deadline):
        original_init(link, process, deadline)

        def chunks(fd, size):
            if fd != link._output:
                return read(fd, size)
            return read(fd, min(read_bytes, size))

        monkeypatch.setattr(os, "read", chunks)

    monkeypatch.setattr(quota_reader._Link, "__init__", remember_pipe)
    if case == "notification":
        assert admission(world.reader()(ROUTE)).admits
    else:
        no_observation(world, world.reader(), Outcome.PROTOCOL)


def test_an_extra_reply_during_shutdown_invalidates_the_observation(world):
    world.script(read=[reply(read_result()), {"sleep": 0.05}, reply(read_result())])
    no_observation(world, world.reader(), Outcome.PROTOCOL)


def test_a_line_or_flood_beyond_the_bounds_ends_the_read(world, monkeypatch):
    monkeypatch.setattr(quota_reader, "MAX_LINE_BYTES", 4096)
    world.script(read=[{"bytes": 10_000}])
    no_observation(world, world.reader(), Outcome.OVERSIZE)
    world.script(read=[{"send": {"id": "$id", "result": {}, "padding": "y" * 5000}}])
    no_observation(world, world.reader(), Outcome.OVERSIZE)
    monkeypatch.setattr(quota_reader, "MAX_LINE_BYTES", 1 << 20)
    monkeypatch.setattr(quota_reader, "MAX_OUTPUT_BYTES", 20_000)
    world.script(read=[{"send": {"method": "noise", "params": {"p": "y" * 100}}}] * 300 + [reply(read_result())])
    no_observation(world, world.reader(), Outcome.OVERSIZE)


def test_notifications_and_standard_error_noise_within_the_bounds_do_not_disturb_the_read(world, capfd, caplog):
    noise = [{"send": {"method": "configWarning", "params": {"summary": SECRET}}}, {"stderr": SECRET}]
    world.script(initialize=[*noise, reply({"userAgent": SECRET, "codexHome": str(world.home)})], read=[*noise * 20, reply(read_result())])
    reader = world.reader()
    observation = reader(ROUTE)
    assert reader.last.outcome is Outcome.OBSERVED and admission(observation).admits
    assert (*capfd.readouterr(), caplog.text) == ("", "", "")


def test_an_answer_from_another_codex_home_gives_no_observation(world, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(world.home.parent)  # a relative "home" would name this home from here, and must not count
    for greeting in ({"codexHome": str(elsewhere)}, {}, {"codexHome": None}, {"codexHome": world.home.name}, {"codexHome": 7}):
        world.script(initialize=[reply(greeting)])
        no_observation(world, world.reader(), Outcome.HOME_MISMATCH)
    assert world.methods().count("account/rateLimits/read") == 0  # nothing was asked of a child that is not bound to this home


def test_the_codex_home_matches_through_a_symbolic_link(world, tmp_path):
    link = tmp_path / "home-link"
    link.symlink_to(world.home)
    world.script(initialize=[reply({"codexHome": os.path.realpath(world.home)})])
    reader = PassiveQuotaReader(codex=str(world.codex), codex_home=link, clock=lambda: float(NOW), source_environment={})
    assert reader(ROUTE) is not None and reader.last.outcome is Outcome.OBSERVED


def test_a_child_that_never_answers_ends_with_the_deadline_and_the_child_and_what_it_started_are_gone(world):
    world.script(read=[{"child": True}, {"hang": True}])
    started = time.monotonic()
    no_observation(world, world.reader(timeout=2.0), Outcome.TIMEOUT)  # the child must be up and have started its own child
    assert time.monotonic() - started < 20
    pids = world.pids()
    assert len(pids) == 2 and all(dead(pid) for pid in pids)
    assert world.methods().count("initialize") <= 1  # no reconnect and no retry


def test_a_child_that_never_greets_ends_with_the_deadline_and_is_gone(world):
    world.script(initialize=[{"hang": True}])
    no_observation(world, world.reader(timeout=1.0), Outcome.TIMEOUT)
    assert world.methods() in ([], ["initialize"]) and all(dead(pid) for pid in world.pids())


def test_the_deadline_covers_startup_and_read_together(world):
    world.script(initialize=[{"sleep": 0.15}, reply({"codexHome": str(world.home)})], read=[{"sleep": 0.95}, reply(read_result())])
    no_observation(world, world.reader(timeout=1.0), Outcome.TIMEOUT)  # each wait alone fits the bound; their sum does not


def test_the_read_is_bounded_by_three_hundred_seconds(world):
    assert quota_reader.READ_TIMEOUT_SECONDS == 300
    for timeout in (0, -1, 301, 10_000):
        with pytest.raises(ValueError):
            world.reader(timeout=timeout)
    assert world.reader(timeout=300)


def test_a_child_that_ignores_the_end_of_its_input_is_stopped_after_an_answer(world, monkeypatch):
    monkeypatch.setattr(quota_reader, "EXIT_GRACE_SECONDS", 0.3)
    world.script(read=[{"child": True}, reply(read_result()), {"hang": True}])
    reader = world.reader()
    assert reader(ROUTE) is not None and reader.last.outcome is Outcome.OBSERVED
    pids = world.pids()
    assert len(pids) == 2 and all(dead(pid) for pid in pids)


def test_after_an_answer_the_child_is_told_its_input_has_ended_and_given_time_to_finish_before_it_is_stopped(world):
    world.script(shutdown_seconds=0.5)
    assert world.reader()(ROUTE) is not None
    assert world.journal("eof") == [True] and all(dead(pid) for pid in world.pids())


def test_each_read_starts_its_own_child(world):
    reader = world.reader()
    assert reader(ROUTE) is not None and reader(ROUTE) is not None
    first, second = world.journal("pid")
    assert first != second and world.methods().count("initialize") == 2 and all(dead(pid) for pid in world.pids())


def test_a_controller_deadline_that_expires_during_a_read_ends_the_child_too(world):
    world.script(read=[{"child": True}, {"hang": True}])
    with pytest.raises(ControllerStepTimeout):
        with operation_deadline("quota read", 2.0):
            world.reader(timeout=60)(ROUTE)
    assert world.pids() and all(dead(pid) for pid in world.pids())


def test_nothing_the_child_writes_reaches_any_output_of_the_reader(world, capfd, caplog):
    leak = [{"send": {"method": "mcpServer/startupStatus/updated", "params": {"detail": SECRET}}}, {"stderr": SECRET}]
    world.script(initialize=[*leak, reply({"userAgent": SECRET, "codexHome": str(world.home), "extra": SECRET})],
                 read=[*leak, reply(read_result())])
    (world.home / "auth.json").write_text(json.dumps({"tokens": {"access_token": SECRET}}))
    reader = world.reader()
    observation = reader(ROUTE)
    projection = json.dumps(observation.projection(now=NOW + 1))
    printed = [repr(reader.last), str(reader.last), repr(reader), projection, repr(observation.buckets)]
    assert SECRET not in "".join(printed)
    assert "account-1" not in repr(reader.last) + str(reader.last) + projection
    out, err = capfd.readouterr()
    assert (out, err, caplog.text) == ("", "", "")


def test_the_controller_admits_on_a_fresh_permitted_read_and_records_only_the_digest_of_the_account(world):
    binding, evidence = SimpleNamespace(quota_route=ROUTE), {}
    ports = SimpleNamespace(quota=world.reader(), clock=lambda: float(NOW + 2))
    decision = control.check_quota(binding, ports, evidence)
    assert decision.admits
    text = json.dumps(evidence)
    assert "account-1" not in text and SECRET not in text and evidence["quota"]["account"] == quota.sha256_text("account-1")[:16]


@pytest.mark.parametrize("script,detail", [
    ({"read": [reply(read_result(allowed=False))]}, "ordinary_usage_denied"),
    ({"read": [error_reply(-32600)]}, "no_observation"),
    ({"read": [reply(read_result(account="account-2"))]}, "account_mismatch"),
    ({"read": [{"raw": "garbage"}]}, "no_observation"),
])
def test_the_controller_refuses_whatever_the_reader_cannot_prove(world, script, detail):
    world.script(**script)
    ports = SimpleNamespace(quota=world.reader(), clock=lambda: float(NOW + 2))
    with pytest.raises(Refused) as refused:
        control.check_quota(SimpleNamespace(quota_route=ROUTE), ports, {})
    assert refused.value.reason is Refusal.QUOTA_UNAVAILABLE and refused.value.detail == (detail,)


def test_a_reader_is_made_for_the_executable_and_home_a_binding_names(world):
    reader = PassiveQuotaReader.for_binding(SimpleNamespace(codex=str(world.codex), codex_home=world.home), clock=lambda: float(NOW),
                                            source_environment={})
    assert reader(ROUTE) is not None
