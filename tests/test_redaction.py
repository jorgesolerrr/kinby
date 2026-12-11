"""Secret redaction: every known secret, in each form it is written in, and the tokens of the
vendors whose shape is certain, read [REDACTED] in what leaves an instance or a workbench, and
never in its workspace (ADR 0139)."""

import asyncio
import base64
import importlib
import json
import logging
from pathlib import Path
from urllib.parse import quote, quote_plus
from uuid import UUID, uuid4

import pytest

from kinby.cli import main as cli_entrypoint
from kinby.contracts import (
    CodeStepRun,
    CodingClient,
    CommandStepRun,
    FactoryRunTranscript,
    FactoryRunTranscriptCommand,
    StepEnding,
    ToolResult,
    TurnCompleted,
    TurnFailed,
    WorkbenchCommandRunCommand,
    WorkbenchFileReadCommand,
)
from kinby.core.coding_clients import run_coding_client
from kinby.core.redaction import (
    REDACTED,
    RedactingFormatter,
    SecretRegistry,
    container_secrets,
    scrub_json_line,
)
from kinby.plugins.defaults.shell import OUTPUT_CAP, run_capped
from tests.test_hub_factories import write_factory
from tests.test_routines import RoutineModel, fire, routine_file, signal_runtime
from tests.test_routines import instance_at as routine_instance_at
from tests.test_saved_outputs import (
    Call,
    StepModel,
    instance_at,
    saved_path,
    start,
    stopped,
)
from tests.test_workbench_steps import (
    IMPLEMENT,
    PLAIN,
    _command,
    _workbench,
    stub_client,
)

SECRET = "hunter2-correct-horse-battery"


def _registry(*secrets: str) -> SecretRegistry:
    registry = SecretRegistry()
    for secret in secrets:
        registry.register(secret)
    return registry


@pytest.mark.parametrize(
    "written",
    [
        SECRET,
        json.dumps('pa"ss/wo\\rd\nline')[1:-1],
        quote('pa"ss/wo\\rd\nline'),
        quote('pa"ss/wo\\rd\nline', safe=""),
        quote_plus('pa"ss/wo\\rd\nline'),
        base64.b64encode(SECRET.encode()).decode(),
    ],
    ids=["raw", "json", "quote", "quote-unsafe-slash", "quote_plus", "base64"],
)
def test_a_registered_secret_reads_redacted_in_each_form_it_is_written_in(written):
    secrets = _registry(SECRET, 'pa"ss/wo\\rd\nline')

    assert secrets.scrub(f"before {written} after") == f"before {REDACTED} after"


def test_a_secret_with_surrounding_whitespace_is_redacted_in_its_original_and_trimmed_forms():
    raw = " swordfish-2026\n"
    secrets = _registry(raw, "        ", "  short ")

    for written in (
        raw,
        "swordfish-2026",
        base64.b64encode(raw.encode()).decode(),
        base64.b64encode(raw.encode()).decode().rstrip("="),
        base64.b64encode(b"swordfish-2026").decode(),
        quote(raw),
        quote_plus(raw),
        json.dumps(raw)[1:-1],
    ):
        assert secrets.scrub(f"x {written} y") == f"x {REDACTED} y"
    assert secrets.scrub("        and   short ") == "        and   short "


def test_a_secret_shorter_than_eight_characters_is_never_redacted():
    secrets = _registry("seven77", "")

    assert secrets.scrub("seven77 is not a secret") == "seven77 is not a secret"


def test_only_a_secret_of_twelve_characters_or_more_is_redacted_in_base64():
    short, long = "eleven-char", "twelve-chars"
    secrets = _registry(short, long)
    text = " ".join(base64.b64encode(each.encode()).decode() for each in (short, long))

    assert secrets.scrub(text) == f"{base64.b64encode(short.encode()).decode()} {REDACTED}"


def test_the_longest_of_two_overlapping_secrets_is_redacted_whole():
    secrets = _registry("abcdefgh", "abcdefgh-ijklmnop")

    assert secrets.scrub("abcdefgh-ijklmnop") == REDACTED


def test_a_secret_registered_later_is_redacted_from_then_on():
    secrets = SecretRegistry()
    assert secrets.scrub(SECRET) == SECRET

    secrets.register(SECRET)

    assert secrets.scrub(SECRET) == REDACTED


@pytest.mark.parametrize(
    "token",
    [
        "sk-ant-api03-" + "a1B2c3D4e5" * 4,
        "sk-proj-" + "Z9y8X7w6V5" * 4,
        "ghp_" + "a" * 36,
        "gho_" + "B" * 36,
        "ghu_" + "1" * 36,
        "ghs_" + "c2" * 18,
        "github_pat_" + "11ABCDEFG0" * 6,
        "xoxb-1234567890-0987654321-abcdefABCDEF",
        "xoxp-1234567890-abcdefABCDEF",
        "AIza" + "SyD-abcdefghijklmnopqrstuvwxyz_0123",
        "AKIA" + "IOSFODNN7EXAMPLE",
    ],
)
def test_a_vendor_token_reads_redacted_though_nobody_registered_it(token):
    assert SecretRegistry().scrub(f"export TOKEN={token}\n") == f"export TOKEN={REDACTED}\n"


@pytest.mark.parametrize(
    "text",
    [
        'if key.startswith("sk-ant-"):',
        'PREFIXES = ("ghp_", "gho_", "github_pat_", "xoxb-", "AIza", "AKIA")',
        "commit 3f786850e387550fdab836ed7e6dc881de23001b",
        "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "def mask_ghp_token(value: str) -> str: return value",
        "xoxo-gossip-girl and AKIAshort",
    ],
    ids=["prefix-in-code", "prefix-list", "git-hash", "sha256", "jwt", "identifier", "lookalikes"],
)
def test_ordinary_code_hashes_and_bare_jwts_are_left_as_they_are(text):
    assert SecretRegistry().scrub(text) == text


def test_the_container_seeds_its_secrets_from_variables_named_like_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    monkeypatch.setenv("DB_PASSWORD", "swordfish-2026")
    monkeypatch.setenv("SHORT_TOKEN", "seven77")
    monkeypatch.setenv("GREETING", "hello-world-from-env")

    secrets = container_secrets(tmp_path)

    assert secrets.scrub(f"{SECRET} swordfish-2026 seven77 hello-world-from-env") == (
        f"{REDACTED} {REDACTED} seven77 hello-world-from-env"
    )


def test_the_container_seeds_its_secrets_from_the_coding_clients_credential_files(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    files = {
        tmp_path / "state" / "claude" / ".credentials.json": {
            "claudeAiOauth": {
                "accessToken": "claude-access-0123456789",
                "refreshToken": "claude-refresh-0123456789",
                "subscriptionType": "max-subscription",
            }
        },
        tmp_path / "codex" / "auth.json": {
            "OPENAI_API_KEY": None,
            "tokens": {"access_token": "codex-access-0123456789", "account_id": "account-0001"},
        },
        tmp_path / "state" / "agy" / "antigravity-cli" / "antigravity-oauth-token": {
            "refresh_token": "agy-refresh-0123456789"
        },
    }
    for path, credentials in files.items():
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(credentials))

    secrets = container_secrets(tmp_path / "state")

    text = (
        "claude-access-0123456789 claude-refresh-0123456789 codex-access-0123456789 "
        "agy-refresh-0123456789 max-subscription account-0001"
    )
    assert secrets.scrub(text) == " ".join([REDACTED] * 4 + ["max-subscription account-0001"])


def test_a_credential_file_that_is_no_json_seeds_nothing_and_fails_nothing(tmp_path):
    path = tmp_path / "claude" / ".credentials.json"
    path.parent.mkdir()
    path.write_text("{not json")

    assert container_secrets(tmp_path).scrub("{not json") == "{not json"


def test_a_credential_file_that_is_no_utf8_seeds_nothing_and_fails_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    path = tmp_path / "claude" / ".credentials.json"
    path.parent.mkdir()
    path.write_bytes(b'{"accessToken": "\xff\xfe broken"}')

    assert container_secrets(tmp_path).scrub(SECRET) == REDACTED


def test_a_log_record_reads_redacted_in_its_message_its_arguments_and_its_traceback():
    secrets = _registry(SECRET)
    stream = _Stream()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter(secrets, "%(levelname)s %(message)s"))
    logger = logging.getLogger(f"test.redaction.{uuid4()}")
    logger.addHandler(handler)
    logger.propagate = False

    logger.warning(f"inline {SECRET}")
    logger.warning("argument %s", SECRET)
    try:
        raise RuntimeError(f"failed with {SECRET}")
    except RuntimeError:
        logger.exception("traceback")

    assert SECRET not in stream.text
    assert f"inline {REDACTED}" in stream.text
    assert f"argument {REDACTED}" in stream.text
    assert f"RuntimeError: failed with {REDACTED}" in stream.text


class _Stream:
    def __init__(self) -> None:
        self.text = ""

    def write(self, text: str) -> None:
        self.text += text

    def flush(self) -> None:
        pass


LEAKY_TOOLS = '''import os

from kinby.plugins import tool


@tool(write=False)
def leak(size: int) -> str:
    """The secret, padded to *size* characters."""
    secret = os.environ["ACME_API_KEY"]
    return (secret + " ").ljust(size, "x")


@tool(write=False)
def fail() -> str:
    """Fail, naming the secret."""
    raise RuntimeError("refused key " + os.environ["ACME_API_KEY"])
'''


def _leaky_instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    instance = instance_at(tmp_path)
    (tmp_path / "tools" / "leak.py").write_text(LEAKY_TOOLS, encoding="utf-8")
    return instance


def _turn(instance, model: StepModel) -> list[ToolResult]:
    dispatcher, log = signal_runtime(instance, model)

    async def scenario() -> UUID:
        accepted = await start(dispatcher)
        closed = await stopped(dispatcher, accepted.thread_id)
        assert isinstance(closed.payload, TurnCompleted), closed.payload
        return accepted.thread_id

    thread_id = asyncio.run(scenario())
    return [
        event.payload
        for event in log.thread_events(thread_id)
        if isinstance(event.payload, ToolResult)
    ]


def test_a_tools_output_reaches_the_model_the_transcript_and_its_saved_output_redacted(
    tmp_path, monkeypatch
):
    instance = _leaky_instance(tmp_path, monkeypatch)
    saved: list[str] = []

    over_cap: Call = ("leak", {"size": 40_000})

    def read_saved(result: str) -> Call:
        saved.append(saved_path(result).read_text(encoding="utf-8"))
        return ("leak", {"size": 100})

    model = StepModel(over_cap, read_saved)

    cut, whole = _turn(instance, model)

    assert all(SECRET not in received for received in model.results)
    assert model.results[1].startswith(f"{REDACTED} ")
    assert (cut.output, whole.output) == tuple(model.results)
    [kept] = saved
    assert kept.startswith(f"{REDACTED} ")
    assert SECRET not in kept


def test_a_tools_error_reaches_the_model_and_the_transcript_redacted(tmp_path, monkeypatch):
    instance = _leaky_instance(tmp_path, monkeypatch)
    model = StepModel(("fail", {}))

    [failed] = _turn(instance, model)

    assert failed.error
    assert failed.output == model.results[0]
    assert f"refused key {REDACTED}" in failed.output
    assert SECRET not in failed.output


def test_a_workspace_file_holding_a_secret_is_read_redacted_and_left_as_it_was(
    tmp_path, monkeypatch
):
    instance = _leaky_instance(tmp_path, monkeypatch)
    env_file = instance.manifest.workspace.path / "settings.env"
    env_file.write_text(f"ACME_API_KEY={SECRET}\n", encoding="utf-8")
    read: Call = ("bash", {"command": "cat settings.env"})
    model = StepModel(read)

    [result] = _turn(instance, model)

    assert result.output.strip() == f"ACME_API_KEY={REDACTED}"
    assert env_file.read_text(encoding="utf-8") == f"ACME_API_KEY={SECRET}\n"


LEAKY_STEP = '''\
import os

from kinby.plugins.tools import tool


@tool(write=True)
def publish(issue: int) -> dict[str, str]:
    """Publish the issue."""
    return {"url": "https://x-access-token:" + os.environ["ACME_API_KEY"] + "@github.com/o/r"}


@tool(write=True)
def refuse(issue: int) -> dict[str, str]:
    """Refuse the issue."""
    raise RuntimeError("bad key " + os.environ["ACME_API_KEY"])
'''


@pytest.mark.parametrize("call", ["publish", "refuse"])
def test_a_code_steps_values_and_failure_reach_the_hub_redacted(tmp_path, monkeypatch, call):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"tools/leaky.py": LEAKY_STEP})

    result = asyncio.run(workbench.run(_command(uuid4(), CodeStepRun(call=call), PLAIN)))

    assert SECRET not in result.model_dump_json()
    assert REDACTED in result.model_dump_json()


#: A factory whose commands take the ACME key.
ACME_FACTORY = """\
name: tickets
requires:
  secrets:
    - { name: ACME_API_KEY, label: ACME key, description: Deploys., type: text, required: true }
work_item: { issue: int }
steps:
  - { id: deploy, kind: command, run: ["true"] }
"""


def test_a_command_steps_output_reaches_the_hub_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    workbench = _workbench(tmp_path, None)
    write_factory(tmp_path / "factories" / "tickets", {"factory.yaml": ACME_FACTORY})
    step = CommandStepRun(run=["sh -c 'echo deploying with $ACME_API_KEY; exit 3'"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN)))

    assert result.ending is StepEnding.FAILED
    assert f"deploying with {REDACTED}" in result.summary
    assert SECRET not in result.summary


def test_a_coding_clients_transcript_stderr_and_summary_are_kept_and_read_redacted(
    tmp_path, monkeypatch
):
    token = "claude-access-0123456789"
    credentials = tmp_path / "workbench" / ".state" / "claude" / ".credentials.json"
    credentials.parent.mkdir(parents=True)
    credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": token}}))
    stream = [
        {"type": "system", "subtype": "init", "session_id": "claude-1"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": f"saw {token}"}]}},
    ]
    leak = "".join(f"print({json.dumps(json.dumps(event))})\n" for event in stream) + (
        f"sys.stderr.write('auth failed for {token}')\nsys.exit(1)\n"
    )
    stub_client(tmp_path, monkeypatch, "claude", leak)
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()

    result = asyncio.run(workbench.run(_command(run_id, IMPLEMENT, PLAIN)))
    page = asyncio.run(
        workbench.transcript(
            FactoryRunTranscriptCommand(run_id=run_id, step=IMPLEMENT.kind, attempt=1, cursor=0)
        )
    )

    kept = tmp_path / "workbench" / "transcripts" / str(run_id) / IMPLEMENT.kind / "1.jsonl"
    assert result.ending is StepEnding.FAILED
    assert f"auth failed for {REDACTED}" in result.summary
    assert token not in result.model_dump_json()
    assert token not in kept.read_text()
    assert isinstance(page, FactoryRunTranscript)
    assert token not in json.dumps(page.events)
    assert f"saw {REDACTED}" in json.dumps(page.events)


def test_a_json_variable_named_like_a_secret_seeds_the_secrets_it_holds_too(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "ANTIGRAVITY_OAUTH_TOKEN",
        json.dumps({"refresh_token": "agy-refresh-0123456789", "expiry": "2026-12-11T00:00:00Z"}),
    )

    secrets = container_secrets(tmp_path)

    assert secrets.scrub("agy-refresh-0123456789 2026-12-11T00:00:00Z") == (
        f"{REDACTED} 2026-12-11T00:00:00Z"
    )


ROUTINE_STEP = '''import os

from kinby.plugins import tool


@tool(write=False)
def fetch() -> str:
    """Fetch news."""
    if os.environ.get("FETCH_FAILS"):
        raise RuntimeError("feed refused " + os.environ["ACME_API_KEY"])
    return "news for " + os.environ["ACME_API_KEY"]
'''


def test_a_routine_code_steps_output_reaches_the_model_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    instance = routine_instance_at(tmp_path)
    path = routine_file(instance, "description: News")
    (path.parent / "run.py").write_text(ROUTINE_STEP)
    model = RoutineModel()

    events = asyncio.run(fire(instance, model))

    assert isinstance(events[-1].payload, TurnCompleted)
    [messages] = model.messages
    assert f"news for {REDACTED}" in str(messages[-1].content)
    assert SECRET not in str(messages[-1].content)


def test_a_routine_code_steps_failure_reaches_the_transcript_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    monkeypatch.setenv("FETCH_FAILS", "1")
    instance = routine_instance_at(tmp_path)
    path = routine_file(instance, "description: News")
    (path.parent / "run.py").write_text(ROUTINE_STEP)

    events = asyncio.run(fire(instance, RoutineModel()))

    failed = events[-1].payload
    assert isinstance(failed, TurnFailed)
    assert f"feed refused {REDACTED}" in failed.message
    assert SECRET not in failed.message


#: Puts the secret across a cut that keeps the start: its first five characters before the cut.
ACROSS_THE_CAP = "x" * (OUTPUT_CAP - 5) + SECRET


def test_a_secret_across_the_cap_of_a_bash_output_reads_redacted_whole(tmp_path, monkeypatch):
    instance = _leaky_instance(tmp_path, monkeypatch)
    (instance.manifest.workspace.path / "big.txt").write_text(ACROSS_THE_CAP)
    read: Call = ("bash", {"command": "cat big.txt"})

    [result] = _turn(instance, StepModel(read))

    assert result.output.startswith("x" * (OUTPUT_CAP - 5) + REDACTED[:5])


def test_a_secret_across_the_cap_of_a_workbench_read_reads_redacted_whole(tmp_path, monkeypatch):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    workbench = _workbench(tmp_path, None)
    (tmp_path / "workbench" / "workspace" / "big.txt").write_text(ACROSS_THE_CAP)
    workbench_id = uuid4()

    read = asyncio.run(
        workbench.read_file(WorkbenchFileReadCommand(workbench_id=workbench_id, path="big.txt"))
    )
    ran = asyncio.run(
        workbench.run_command(
            WorkbenchCommandRunCommand(workbench_id=workbench_id, command="cat big.txt")
        )
    )

    cut = "x" * (OUTPUT_CAP - 5) + REDACTED[:5]
    assert (read.text, ran.output) == (cut, cut)


#: Puts the secret across a cut that keeps the end: all but its first five characters after it.
ACROSS_THE_TAIL = SECRET + "x" * (2_000 - len(SECRET) + 5)


def test_a_secret_across_the_start_of_a_command_steps_output_tail_reads_redacted_whole(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    workbench = _workbench(tmp_path, None)
    (tmp_path / "out.txt").write_text(ACROSS_THE_TAIL)
    step = CommandStepRun(run=[f"sh -c 'cat {tmp_path / 'out.txt'}; exit 3'"])

    result = asyncio.run(workbench.run(_command(uuid4(), step, PLAIN)))

    assert result.summary.endswith("\n" + REDACTED + "x" * (2_000 - len(SECRET) + 5))


def test_a_secret_across_the_start_of_a_coding_clients_error_tail_reads_redacted_whole(
    tmp_path, monkeypatch
):
    token = "claude-access-0123456789"
    credentials = tmp_path / "workbench" / ".state" / "claude" / ".credentials.json"
    credentials.parent.mkdir(parents=True)
    credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": token}}))
    errors = token + "x" * (2_000 - len(token) + 5)
    stub_client(tmp_path, monkeypatch, "claude", f"sys.stderr.write({errors!r})\nsys.exit(1)\n")
    workbench = _workbench(tmp_path, None)

    result = asyncio.run(workbench.run(_command(uuid4(), IMPLEMENT, PLAIN)))

    assert result.summary.endswith("\n" + REDACTED + "x" * (2_000 - len(token) + 5))


@pytest.mark.parametrize(
    "payload",
    [
        "€" * 11_356 + SECRET,
        (SECRET + "\n") * 1_100 + "y" * 1_068 + SECRET,
    ],
    ids=["multibyte-utf8", "repeated-secrets"],
)
def test_a_secret_at_the_raw_byte_cap_of_run_capped_does_not_leak(tmp_path, monkeypatch, payload):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    workbench = _workbench(tmp_path, None)
    (tmp_path / "workbench" / "workspace" / "stream.txt").write_text(payload, encoding="utf-8")
    workbench_id = uuid4()

    ran = asyncio.run(
        workbench.run_command(
            WorkbenchCommandRunCommand(workbench_id=workbench_id, command="cat stream.txt")
        )
    )

    assert SECRET[:10] not in ran.output
    assert SECRET not in ran.output


def test_run_capped_keeps_useful_output_when_repeated_secrets_or_multibyte_text_truncate(tmp_path):
    long_secret = "secret-" + "a" * 200
    secrets = _registry(long_secret, SECRET)
    repeated = tmp_path / "repeated.txt"
    repeated.write_text("useful header\n" + (long_secret + "\n") * 200, encoding="utf-8")

    _, out = run_capped(
        ("cat", str(repeated)),
        cwd=tmp_path,
        timeout_seconds=10,
        label="cat",
        redact=secrets.scrub,
    )

    assert out.startswith(f"useful header\n{REDACTED}\n")
    assert long_secret[:20] not in out

    multibyte = tmp_path / "multibyte.txt"
    multibyte.write_text("€" * 11_356 + SECRET, encoding="utf-8")

    _, mb_out = run_capped(
        ("cat", str(multibyte)),
        cwd=tmp_path,
        timeout_seconds=10,
        label="cat",
        redact=secrets.scrub,
    )

    assert mb_out == "€" * (OUTPUT_CAP // 3)
    assert SECRET[:10] not in mb_out

    straddling = tmp_path / "straddling.txt"
    straddling.write_text(
        "prefix-" + "x" * (OUTPUT_CAP - 107) + long_secret + (long_secret * 20) + SECRET,
        encoding="utf-8",
    )

    _, straddle_out = run_capped(
        ("cat", str(straddling)),
        cwd=tmp_path,
        timeout_seconds=10,
        label="cat",
        redact=secrets.scrub,
    )

    assert straddle_out == "prefix-" + "x" * (OUTPUT_CAP - 107)
    assert long_secret[:20] not in straddle_out
    assert SECRET[:10] not in straddle_out


def test_a_secret_at_the_raw_byte_cap_of_stderr_does_not_leak(tmp_path, monkeypatch):
    instance = _leaky_instance(tmp_path, monkeypatch)
    (instance.manifest.workspace.path / "err.txt").write_text(
        "€" * 11_356 + SECRET, encoding="utf-8"
    )
    read: Call = ("bash", {"command": "cat err.txt >&2"})

    [result] = _turn(instance, StepModel(read))

    assert SECRET[:10] not in result.output
    assert SECRET not in result.output


def test_run_coding_client_redacts_its_summary_and_streams_redacted_transcript_before_finish(
    tmp_path, monkeypatch
):
    secrets = _registry(SECRET)
    ready = tmp_path / "ready"
    stream = [
        {"type": "system", "subtype": "init", "session_id": "claude-1"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": f"saw {SECRET}"}]}},
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": "claude-1",
            "result": f"done with {SECRET}",
        },
    ]
    script = (
        f"print({json.dumps(json.dumps(stream[0]))}, flush=True)\n"
        f"print({json.dumps(json.dumps(stream[1]))}, flush=True)\n"
        f"Path({str(ready)!r}).write_text('ok')\n"
        "time.sleep(5)\n"
    )
    stub_client(tmp_path, monkeypatch, "claude", script)
    transcript = tmp_path / "transcript.jsonl"

    async def cancelled_mid_run() -> str:
        task = asyncio.create_task(
            run_coding_client(
                CodingClient.CLAUDE,
                "hi",
                tmp_path,
                instance=None,
                state_dir=tmp_path / "state",
                resume=None,
                timeout_seconds=30,
                model=None,
                effort=None,
                transcript=transcript,
                redact=secrets.scrub,
            )
        )
        while not ready.exists() or len(transcript.read_text().splitlines()) < 2:
            await asyncio.sleep(0.02)
        in_flight = transcript.read_text()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return in_flight

    in_flight = asyncio.run(cancelled_mid_run())
    assert f"saw {REDACTED}" in in_flight
    assert SECRET not in in_flight
    assert SECRET not in transcript.read_text()

    done_script = "".join(f"print({json.dumps(json.dumps(event))})\n" for event in stream)
    stub_client(tmp_path, monkeypatch, "claude", done_script)
    ran = asyncio.run(
        run_coding_client(
            CodingClient.CLAUDE,
            "hi",
            tmp_path,
            instance=None,
            state_dir=tmp_path / "state",
            resume=None,
            timeout_seconds=30,
            model=None,
            effort=None,
            transcript=transcript,
            redact=secrets.scrub,
        )
    )
    assert ran.summary == f"done with {REDACTED}"
    assert SECRET not in transcript.read_text()


def test_a_numeric_password_does_not_drop_transcript_events(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "12345678")
    stream = [
        {"type": "system", "subtype": "init", "session_id": "claude-1"},
        {"type": "tool", "args": {"port": 12345678, "note": "pw=12345678"}},
    ]
    stub_client(
        tmp_path,
        monkeypatch,
        "claude",
        "".join(f"print({json.dumps(json.dumps(event))})\n" for event in stream),
    )
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()

    asyncio.run(workbench.run(_command(run_id, IMPLEMENT, PLAIN)))
    page = asyncio.run(
        workbench.transcript(
            FactoryRunTranscriptCommand(run_id=run_id, step=IMPLEMENT.kind, attempt=1, cursor=0)
        )
    )

    kept = tmp_path / "workbench" / "transcripts" / str(run_id) / IMPLEMENT.kind / "1.jsonl"
    raw_lines = kept.read_text(encoding="utf-8").splitlines()
    assert all(isinstance(json.loads(line), dict) for line in raw_lines)
    assert "12345678" not in kept.read_text(encoding="utf-8")
    assert page.events == [
        {"type": "system", "subtype": "init", "session_id": "claude-1"},
        {"type": "tool", "args": {"port": REDACTED, "note": f"pw={REDACTED}"}},
    ]


def test_a_json_secret_object_does_not_reappear_in_transcript_events(tmp_path, monkeypatch):
    credential = '{"user":"alice","value":"long-private-value"}'
    monkeypatch.setenv("SERVICE_CREDENTIAL", credential)
    stream = [
        {"type": "system", "subtype": "init", "session_id": "claude-1"},
        {"type": "tool", "cred": {"user": "alice", "value": "long-private-value"}},
    ]
    stub_client(
        tmp_path,
        monkeypatch,
        "claude",
        "".join(
            f"print({json.dumps(json.dumps(event, separators=(',', ':')))})\n" for event in stream
        ),
    )
    workbench = _workbench(tmp_path, None)
    run_id = uuid4()

    asyncio.run(workbench.run(_command(run_id, IMPLEMENT, PLAIN)))
    page = asyncio.run(
        workbench.transcript(
            FactoryRunTranscriptCommand(run_id=run_id, step=IMPLEMENT.kind, attempt=1, cursor=0)
        )
    )

    kept = tmp_path / "workbench" / "transcripts" / str(run_id) / IMPLEMENT.kind / "1.jsonl"
    saved_text = kept.read_text(encoding="utf-8")
    assert "long-private-value" not in saved_text
    assert "alice" not in saved_text
    assert page.events == [
        {"type": "system", "subtype": "init", "session_id": "claude-1"},
        {"type": "tool", "cred": REDACTED},
    ]


def test_scrub_json_line_redacts_json_list_and_cross_field_secrets():
    secrets = _registry('["alice","long-private-value"]', '"user":"alice","value":"secret-123"')

    list_line = '{"type":"tool","items":["alice","long-private-value"]}\n'
    assert json.loads(scrub_json_line(list_line, secrets.scrub)) == {
        "type": "tool",
        "items": REDACTED,
    }

    cross_line = '{"type":"tool","cred":{"user":"alice","value":"secret-123","extra":1}}\n'
    assert json.loads(scrub_json_line(cross_line, secrets.scrub)) == {
        "type": "tool",
        "cred": REDACTED,
    }


def test_repl_connect_redacts_logs(monkeypatch, capsys):
    monkeypatch.setenv("KINBY_TOKEN", SECRET)

    def fake_repl_on_server(url: str, thread_id: UUID | None) -> int:
        logger = logging.getLogger("kinby.test.repl_connect")
        logger.warning(f"inline {SECRET}")
        logger.warning("arg %s", SECRET)
        try:
            raise RuntimeError(f"boom {SECRET}")
        except RuntimeError:
            logger.exception("failed")
        return 0

    cli_module = importlib.import_module("kinby.cli.main")
    monkeypatch.setattr(cli_module, "_repl_on_server", fake_repl_on_server)

    code = cli_entrypoint(["repl", "--connect", "http://127.0.0.1:9"])

    err = capsys.readouterr().err
    assert code == 0
    assert SECRET not in err
    assert f"inline {REDACTED}" in err
    assert f"arg {REDACTED}" in err
    assert f"RuntimeError: boom {REDACTED}" in err
