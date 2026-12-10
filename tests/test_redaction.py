"""Secret redaction: every known secret, in each form it is written in, and the tokens of the
vendors whose shape is certain, read [REDACTED] in what leaves an instance or a workbench, and
never in its workspace (ADR 0139)."""

import asyncio
import base64
import json
import logging
from pathlib import Path
from urllib.parse import quote, quote_plus
from uuid import UUID, uuid4

import pytest

from kinby.contracts import (
    CodeStepRun,
    CommandStepRun,
    FactoryRunTranscript,
    FactoryRunTranscriptCommand,
    StepEnding,
    ToolResult,
    TurnCompleted,
)
from kinby.core.redaction import REDACTED, RedactingFormatter, SecretRegistry, container_secrets
from tests.test_hub_factories import write_factory
from tests.test_routines import signal_runtime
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


def test_a_command_steps_output_reaches_the_hub_redacted(tmp_path, monkeypatch):
    monkeypatch.setenv("ACME_API_KEY", SECRET)
    workbench = _workbench(tmp_path, None)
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
