import json
from pathlib import Path
from typing import cast

from pydantic import JsonValue

from kinby.contracts import methods
from kinby.contracts.schema import checkout_schema_path, contract_schema, main


def _object(value: JsonValue) -> dict[str, JsonValue]:
    assert isinstance(value, dict)
    return value


def test_checked_in_contract_schema_is_current() -> None:
    checked_in_schema = json.loads(checkout_schema_path().read_text(encoding="utf-8"))

    assert checked_in_schema == contract_schema(), (
        "regenerate it with `uv run python -m kinby.contracts.schema`"
    )


def test_schema_module_rewrites_the_schema_file(tmp_path: Path) -> None:
    schema_path = tmp_path / "docs" / "schema" / "contract.schema.json"
    schema_path.parent.mkdir(parents=True)
    schema_path.write_text('{"stale": true}\n', encoding="utf-8")

    main(schema_path)

    assert json.loads(schema_path.read_text(encoding="utf-8")) == contract_schema()


def test_the_schema_names_every_frame_a_client_and_the_server_send() -> None:
    definitions = _object(contract_schema()["$defs"])

    assert _object(definitions["ClientFrame"])["oneOf"] == [
        {"$ref": "#/$defs/CallFrame"},
        {"$ref": "#/$defs/SubscribeFrame"},
        {"$ref": "#/$defs/CancelFrame"},
    ]
    assert _object(definitions["ServerFrame"])["oneOf"] == [
        {"$ref": "#/$defs/ResultFrame"},
        {"$ref": "#/$defs/ErrorFrame"},
        {"$ref": "#/$defs/SubscribedFrame"},
        {"$ref": "#/$defs/ItemFrame"},
        {"$ref": "#/$defs/EndFrame"},
    ]


def test_the_schema_ties_every_method_name_to_its_command_and_result() -> None:
    schema = contract_schema()
    declared = vars(methods).values()
    method_schemas = _object(_object(_object(schema["properties"])["methods"])["properties"])
    subscription_schemas = _object(
        _object(_object(schema["properties"])["subscriptions"])["properties"]
    )

    assert set(method_schemas) == {
        value.name for value in declared if isinstance(value, methods.Method)
    }
    assert set(subscription_schemas) == {
        value.name for value in declared if isinstance(value, methods.Subscription)
    }
    assert _object(method_schemas["instance.list"])["properties"] == {
        "command": {"$ref": "#/$defs/InstanceListCommand"},
        "result": {"$ref": "#/$defs/InstanceListResult"},
    }
    assert _object(subscription_schemas["thread.subscribe"])["properties"] == {
        "command": {"$ref": "#/$defs/ThreadSubscribeCommand"},
        "item": {"anyOf": [{"$ref": "#/$defs/Event"}, {"$ref": "#/$defs/StreamUpdate"}]},
    }


def test_every_const_discriminant_is_required_so_a_union_narrows_on_it() -> None:
    definitions = _object(contract_schema()["$defs"])
    discriminated = 0

    for definition in definitions.values():
        properties = _object(definition).get("properties", {})
        required = _object(definition).get("required", [])
        assert isinstance(properties, dict)
        assert isinstance(required, list)
        for name, field in properties.items():
            if "const" in _object(field):
                discriminated += 1
                assert name in required

    assert discriminated > 0


def test_no_reference_carries_a_default_so_a_shared_enum_is_declared_once() -> None:
    definitions = _object(contract_schema()["$defs"])

    for definition in definitions.values():
        for field in _object(_object(definition).get("properties", {})).values():
            assert "$ref" not in _object(field) or "default" not in _object(field)


def test_a_thread_summary_carries_its_status_and_last_activity() -> None:
    definitions = _object(contract_schema()["$defs"])
    summary = _object(definitions["ThreadSummary"])

    assert {"status", "last_activity_at"} <= set(_object(summary["properties"]))
    assert {"status", "last_activity_at"} <= set(cast(list[str], summary["required"]))
    assert _object(definitions["ThreadStatus"])["enum"] == [
        "idle",
        "running",
        "awaiting_approval",
        "awaiting_takeover",
        "awaiting_reply",
        "failed",
    ]


def test_a_thread_summary_carries_its_mode_and_the_list_its_ceiling() -> None:
    definitions = _object(contract_schema()["$defs"])
    summary = _object(definitions["ThreadSummary"])
    listed = _object(definitions["ThreadListResult"])

    assert {"mode", "mode_pinned"} <= set(cast(list[str], summary["required"]))
    assert "ceiling" in cast(list[str], listed["required"])


def test_the_schema_declares_thread_rename() -> None:
    schema = contract_schema()
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])
    rename = _object(_object(methods_schema["thread.rename"])["properties"])
    title = _object(_object(_object(schema["$defs"])["ThreadRenameCommand"])["properties"])["title"]

    assert rename["result"] == {"$ref": "#/$defs/ThreadSummary"}
    assert {"minLength": 1, "maxLength": 200}.items() <= _object(title).items()


def test_an_approval_answer_is_a_decision_with_an_optional_reason() -> None:
    definitions = _object(contract_schema()["$defs"])
    respond = _object(definitions["ThreadApprovalRespondCommand"])
    gated = _object(definitions["ToolGated"])

    assert set(_object(respond["properties"])) == {"thread_id", "approval_id", "decision", "reason"}
    assert "decision" in cast(list[str], respond["required"])
    assert _object(definitions["ApprovalDecision"])["enum"] == [
        "approve",
        "deny",
        "allow_in_routine",
        "mark_read_only",
    ]
    assert "reason" in _object(gated["properties"])


def test_the_schema_declares_the_prompt_and_config_history_calls() -> None:
    schema = contract_schema()
    definitions = _object(schema["$defs"])
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])

    assert {
        name: _object(methods_schema[name])["properties"]
        for name in ("prompt.get", "prompt.set", "config.history")
    } == {
        "prompt.get": {
            "command": {"$ref": "#/$defs/PromptGetCommand"},
            "result": {"$ref": "#/$defs/PromptResult"},
        },
        "prompt.set": {
            "command": {"$ref": "#/$defs/PromptSetCommand"},
            "result": {"$ref": "#/$defs/PromptResult"},
        },
        "config.history": {
            "command": {"$ref": "#/$defs/ConfigHistoryCommand"},
            "result": {"$ref": "#/$defs/ConfigHistoryResult"},
        },
    }
    assert set(cast(list[str], _object(definitions["PromptResult"])["required"])) == {
        "content",
        "hash",
        "default",
    }
    assert set(cast(list[str], _object(definitions["ConfigChange"])["required"])) == {
        "at",
        "file",
        "actor",
        "diff",
    }
    assert _object(definitions["ConfigActor"])["enum"] == ["app", "agent", "failure_policy"]
    assert "STALE" in cast(list[str], _object(definitions["ErrorCode"])["enum"])


def test_the_schema_declares_the_routine_config_calls() -> None:
    schema = contract_schema()
    definitions = _object(schema["$defs"])
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])

    assert {
        name: _object(methods_schema[name])["properties"]
        for name in (
            "routine.read",
            "routine.write",
            "routine.set_enabled",
            "routine.delete",
            "routine.rename",
        )
    } == {
        "routine.read": {
            "command": {"$ref": "#/$defs/RoutineReadCommand"},
            "result": {"$ref": "#/$defs/RoutineFile"},
        },
        "routine.write": {
            "command": {"$ref": "#/$defs/RoutineWriteCommand"},
            "result": {"$ref": "#/$defs/RoutineFile"},
        },
        "routine.set_enabled": {
            "command": {"$ref": "#/$defs/RoutineSetEnabledCommand"},
            "result": {"$ref": "#/$defs/RoutineFile"},
        },
        "routine.delete": {
            "command": {"$ref": "#/$defs/RoutineDeleteCommand"},
            "result": {"$ref": "#/$defs/RoutineDeleteResult"},
        },
        "routine.rename": {
            "command": {"$ref": "#/$defs/RoutineRenameCommand"},
            "result": {"$ref": "#/$defs/RoutineFile"},
        },
    }
    assert set(cast(list[str], _object(definitions["RoutineRenameCommand"])["required"])) == {
        "name",
        "new_name",
        "hash",
    }
    assert set(cast(list[str], _object(definitions["RoutineFile"])["required"])) == {
        "name",
        "content",
        "hash",
    }
    assert set(cast(list[str], _object(definitions["RoutineWriteCommand"])["required"])) == {
        "name",
        "content",
        "hash",
    }
    assert "ROUTINE_PENDING" in cast(list[str], _object(definitions["ErrorCode"])["enum"])


def test_the_schema_declares_the_manifest_calls() -> None:
    schema = contract_schema()
    definitions = _object(schema["$defs"])
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])

    assert {
        name: _object(methods_schema[name])["properties"]
        for name in ("manifest.get", "manifest.set")
    } == {
        "manifest.get": {
            "command": {"$ref": "#/$defs/ManifestGetCommand"},
            "result": {"$ref": "#/$defs/ManifestResult"},
        },
        "manifest.set": {
            "command": {"$ref": "#/$defs/ManifestSetCommand"},
            "result": {"$ref": "#/$defs/ManifestResult"},
        },
    }
    assert set(cast(list[str], _object(definitions["ManifestResult"])["required"])) == {
        "values",
        "model_choices",
        "hash",
    }
    assert set(cast(list[str], _object(definitions["ManifestSetCommand"])["required"])) == {
        "values",
        "hash",
    }
    assert set(cast(list[str], _object(definitions["ManifestValues"])["required"])) == {
        "persona_name",
        "models",
        "budgets",
        "routines",
        "tools",
        "memory",
        "feedback",
        "compaction",
    }
    assert _object(definitions["PriceSource"])["enum"] == ["shipped", "manifest"]


def test_the_schema_declares_the_permissions_calls() -> None:
    schema = contract_schema()
    definitions = _object(schema["$defs"])
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])

    assert {
        name: _object(methods_schema[name])["properties"]
        for name in ("permissions.get", "permissions.set")
    } == {
        "permissions.get": {
            "command": {"$ref": "#/$defs/PermissionsGetCommand"},
            "result": {"$ref": "#/$defs/PermissionsResult"},
        },
        "permissions.set": {
            "command": {"$ref": "#/$defs/PermissionsSetCommand"},
            "result": {"$ref": "#/$defs/PermissionsResult"},
        },
    }
    assert set(cast(list[str], _object(definitions["PermissionsResult"])["required"])) == {
        "mode",
        "ceiling",
        "tools",
        "bash",
        "hash",
    }
    assert set(cast(list[str], _object(definitions["DenyPattern"])["required"])) == {
        "pattern",
        "shipped",
    }
    assert _object(definitions["GateAction"])["enum"] == ["allow", "ask", "deny"]


def test_the_schema_declares_the_memory_write_calls() -> None:
    schema = contract_schema()
    definitions = _object(schema["$defs"])
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])

    assert {
        name: _object(methods_schema[name])["properties"]
        for name in ("memory.add", "memory.correct", "memory.forget")
    } == {
        "memory.add": {
            "command": {"$ref": "#/$defs/MemoryAddCommand"},
            "result": {"$ref": "#/$defs/MemoryWriteResult"},
        },
        "memory.correct": {
            "command": {"$ref": "#/$defs/MemoryCorrectCommand"},
            "result": {"$ref": "#/$defs/MemoryWriteResult"},
        },
        "memory.forget": {
            "command": {"$ref": "#/$defs/MemoryForgetCommand"},
            "result": {"$ref": "#/$defs/MemoryForgetResult"},
        },
    }
    assert {
        name: set(cast(list[str], _object(definitions[name]).get("required", [])))
        for name in (
            "MemoryAddCommand",
            "MemoryCorrectCommand",
            "MemoryWriteResult",
            "MemoryForgetCommand",
            "MemoryForgetResult",
        )
    } == {
        "MemoryAddCommand": {"description", "subjects", "body"},
        "MemoryCorrectCommand": {"node", "description", "subjects", "body"},
        "MemoryWriteResult": {"node"},
        "MemoryForgetCommand": {"node"},
        "MemoryForgetResult": set(),
    }


def test_the_schema_declares_the_profile_calls() -> None:
    schema = contract_schema()
    definitions = _object(schema["$defs"])
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])

    assert {
        name: _object(methods_schema[name])["properties"] for name in ("profile.get", "profile.set")
    } == {
        "profile.get": {
            "command": {"$ref": "#/$defs/ProfileGetCommand"},
            "result": {"$ref": "#/$defs/ProfileResult"},
        },
        "profile.set": {
            "command": {"$ref": "#/$defs/ProfileSetCommand"},
            "result": {"$ref": "#/$defs/ProfileResult"},
        },
    }
    assert {
        name: set(cast(list[str], _object(definitions[name]).get("required", [])))
        for name in ("ProfileGetCommand", "ProfileSetCommand", "ProfileResult")
    } == {
        "ProfileGetCommand": set(),
        "ProfileSetCommand": {"text", "hash"},
        "ProfileResult": {"text", "hash", "tokens"},
    }


def test_an_instance_summary_carries_its_notices() -> None:
    definitions = _object(contract_schema()["$defs"])
    summary = _object(definitions["InstanceSummary"])

    assert "notices" in cast(list[str], summary["required"])
    notice = _object(_object(summary["properties"])["notices"])["items"]
    assert _object(notice)["oneOf"] == [
        {"$ref": "#/$defs/RevisionBehind"},
        {"$ref": "#/$defs/HubRouteMissing"},
        {"$ref": "#/$defs/McpServerFailed"},
        {"$ref": "#/$defs/ZeroRecall"},
    ]
    assert set(cast(list[str], _object(definitions["RevisionBehind"])["required"])) == {
        "code",
        "message",
        "instance_revision",
        "hub_revision",
    }
    assert set(cast(list[str], _object(definitions["HubRouteMissing"])["required"])) == {
        "code",
        "message",
    }


def test_the_status_lists_the_recreate_reasons_it_always_carries() -> None:
    definitions = _object(contract_schema()["$defs"])
    status = _object(definitions["InstanceStatusResult"])

    assert _object(_object(status["properties"])["recreate_reasons"])["items"] == {
        "$ref": "#/$defs/RecreateReason"
    }
    assert "recreate_reasons" in cast(list[str], status["required"])


def test_the_schema_declares_the_skill_and_tool_calls() -> None:
    schema = contract_schema()
    definitions = _object(schema["$defs"])
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])

    assert {
        name: _object(methods_schema[name])["properties"]
        for name in (
            "skill.list",
            "skill.read",
            "skill.write",
            "skill.customize",
            "skill.delete",
            "tool.list",
        )
    } == {
        "skill.list": {
            "command": {"$ref": "#/$defs/SkillListCommand"},
            "result": {"$ref": "#/$defs/SkillListResult"},
        },
        "skill.read": {
            "command": {"$ref": "#/$defs/SkillReadCommand"},
            "result": {"$ref": "#/$defs/SkillResult"},
        },
        "skill.write": {
            "command": {"$ref": "#/$defs/SkillWriteCommand"},
            "result": {"$ref": "#/$defs/SkillResult"},
        },
        "skill.customize": {
            "command": {"$ref": "#/$defs/SkillCustomizeCommand"},
            "result": {"$ref": "#/$defs/SkillResult"},
        },
        "skill.delete": {
            "command": {"$ref": "#/$defs/SkillDeleteCommand"},
            "result": {"$ref": "#/$defs/SkillListResult"},
        },
        "tool.list": {
            "command": {"$ref": "#/$defs/ToolListCommand"},
            "result": {"$ref": "#/$defs/ToolListResult"},
        },
    }
    assert set(cast(list[str], _object(definitions["SkillSummary"])["required"])) == {
        "name",
        "tier",
        "description",
        "shadowed_by",
    }
    assert set(cast(list[str], _object(definitions["SkillWriteCommand"])["required"])) == {
        "name",
        "content",
        "hash",
    }
    assert _object(definitions["SkillTier"])["enum"] == ["instance", "kinby", "workspace"]
    assert _object(definitions["ToolRule"])["enum"] == ["allow", "ask", "deny", "mode"]


def test_the_schema_exports_a_view_as_a_page_and_its_data() -> None:
    definitions = _object(contract_schema()["$defs"])

    assert {"page", "data"} <= _object(_object(definitions["View"])["properties"]).keys()
    assert "ViewComponent" not in definitions


def test_the_schema_declares_the_upload_calls_and_the_uploads_a_turn_names() -> None:
    schema = contract_schema()
    definitions = _object(schema["$defs"])
    methods_schema = _object(_object(_object(schema["properties"])["methods"])["properties"])
    upload_path = {"items": {"type": "string"}, "type": "array"}

    assert _object(methods_schema["upload.put"])["properties"] == {
        "command": {"$ref": "#/$defs/UploadPutCommand"},
        "result": {"$ref": "#/$defs/UploadPutResult"},
    }
    put = _object(definitions["UploadPutCommand"])
    assert set(cast(list[str], put["required"])) == {"name", "content"}
    assert _object(_object(put["properties"])["content"])["format"] == "base64"
    assert cast(list[str], _object(definitions["UploadPutResult"])["required"]) == ["path"]
    assert _object(methods_schema["upload.get"])["properties"] == {
        "command": {"$ref": "#/$defs/UploadGetCommand"},
        "result": {"$ref": "#/$defs/UploadGetResult"},
    }
    assert cast(list[str], _object(definitions["UploadGetCommand"])["required"]) == ["path"]
    assert cast(list[str], _object(definitions["UploadGetResult"])["required"]) == ["content"]
    for command in ("ThreadTurnStartCommand", "TurnStarted"):
        definition = _object(definitions[command])
        assert upload_path.items() <= _object(_object(definition["properties"])["uploads"]).items()
        assert "uploads" not in cast(list[str], definition["required"])


def test_an_event_can_be_a_completed_message_with_its_id_text_and_status() -> None:
    definitions = _object(contract_schema()["$defs"])
    payloads = _object(_object(definitions["Event"])["properties"])["payload"]
    completed = _object(definitions["MessageCompleted"])

    assert {"$ref": "#/$defs/MessageCompleted"} in cast(list[JsonValue], _object(payloads)["oneOf"])
    assert {"$ref": "#/$defs/MessageDelta"} in cast(list[JsonValue], _object(payloads)["oneOf"])
    assert set(cast(list[str], completed["required"])) == {"type", "message_id", "text", "status"}
    assert _object(definitions["MessageStatus"])["enum"] == ["completed", "interrupted", "failed"]
