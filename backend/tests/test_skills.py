"""Three-tier skill registry, live graph permissions and unlocked settings API."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import pytest

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.skills import MAX_SKILL_BODY, SkillEngine
from backend.app.agent.host import AstraRuntime
from backend.app.core.paths import bundled_skills_dir
from backend.app.infra.llm import ScriptedChatModel
from backend.app.main import create_app


def seed(root, name, body="original"):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test skill\n---\n{body}\n", encoding="utf8")


def test_registry_merge_hot_reload_and_reserved_names(tmp_path):
    builtin, global_dir = tmp_path / "builtin", tmp_path / "global"
    workspace = tmp_path / "workspace"
    seed(builtin, "reserved")
    seed(global_dir, "shared", "global")
    seed(workspace / "skills", "shared", "workspace")
    seed(workspace / "skills", "reserved", "override")
    engine = SkillEngine(workspace, fallback_dir=builtin, global_dir=global_dir)
    assert set(engine.scan()) == {"reserved", "shared"}
    assert "[builtin]" in engine.format_catalog()
    assert "workspace" in engine.load_skill("shared")
    assert engine.get_listing("global", "shared").shadowed_by == "workspace"
    assert engine.get_listing("workspace", "reserved").shadowed_by == "builtin"
    with pytest.raises(ValueError):
        engine.save("global", "reserved", "description", "body")
    seed(global_dir, "new-skill", "new body")
    assert "new body" in engine.load_skill("new-skill")
    seed(global_dir, "new-skill", "changed and longer")
    assert "changed and longer" in engine.load_skill("new-skill")
    engine.delete("workspace", "shared")
    assert "global" in engine.load_skill("shared")


def test_enabled_state_persists_with_source_and_fallback(tmp_path):
    builtin, shared = tmp_path / "builtin", tmp_path / "shared"
    seed(builtin, "fixed", "built-in guidance")
    seed(shared, "fixed", "invalid override")
    first = SkillEngine(tmp_path / "one", fallback_dir=builtin, global_dir=shared)
    second = SkillEngine(tmp_path / "two", fallback_dir=builtin, global_dir=shared)
    first.set_enabled("builtin", "fixed", False)
    assert "disabled" in first.load_skill("fixed")
    assert "fixed" not in first.format_catalog()
    assert first.get_listing("global", "fixed").shadowed_by == "builtin"
    assert "built-in guidance" in second.load_skill("fixed")
    with pytest.raises(ValueError):
        first.save("workspace", "fixed", "desc", "forbidden")

    first.save("global", "check", "shared", "shared steps")
    first.save("workspace", "check", "local", "local steps")
    assert "shared steps" in second.load_skill("check")
    assert "local steps" in first.load_skill("check")
    first.set_enabled("workspace", "check", False)
    assert "shared steps" in first.load_skill("check")
    second.set_enabled("global", "check", False)
    assert "disabled" in first.load_skill("check")
    first.save("workspace", "check", "updated", "updated steps")
    restored = SkillEngine(first.workspace, fallback_dir=builtin, global_dir=shared)
    assert not restored.get_listing("workspace", "check").enabled
    assert "disabled" in restored.load_skill("fixed")
    restored.set_enabled("workspace", "check", True)
    assert "updated steps" in first.load_skill("check")
    first.set_enabled("workspace", "check", False)
    assert first.delete("workspace", "check")
    first.save("workspace", "check", "new", "new steps")
    assert "new steps" in first.load_skill("check")


def test_toggle_api_and_disabled_details(tmp_path):
    cfg = AstraConfig(workspace=tmp_path, skills_fallback_dir=bundled_skills_dir(), api_key="test")
    app = create_app(cfg, runtime_factory=lambda c: AstraRuntime(c, worker_model=ScriptedChatModel()))
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234)) as client:
        url = "/api/v1/skills"
        identity = dict(source="builtin", name="skill-loader")
        for enabled in (False, False, True):
            response = client.post(url + "/enabled", json={**identity, "enabled": enabled})
            assert response.status_code == 200
            assert response.json()["effective"] == enabled
            detail = client.get(url + "/detail", params=identity).json()
            assert detail["enabled"] == enabled and "load_skill" in detail["body"]
            assert ("skill-loader" in app.state.chat.runtime.skills.format_catalog()) == enabled
        assert client.post(url + "/enabled", json={**identity, "enabled": "false"}).status_code == 422
        assert client.post(url + "/enabled", json={**identity, "name": "../x", "enabled": False}).status_code == 422
        assert client.post(url + "/enabled", json={**identity, "name": "absent", "enabled": True}).status_code == 404


@pytest.mark.parametrize("mode", ["auto", "auto_review", "read_only"])
async def test_lead_management_approval_and_teammate_loading(tmp_path, mode):
    def call(tool, key, **args):
        return AIMessage(content="", tool_calls=[dict(id=key, name=tool, args=args)])

    target = dict(name="demo", source="workspace", intent="manage demo")
    model = ScriptedChatModel(responses=[
        call("load_skill", "guide", name="skill-creator"),
        call("save_skill", "create", name="demo", description="example", body="test procedure", intent="save demo"),
        call("load_skill", "loader", name="skill-loader"),
        call("load_skill", "read", name="demo"),
        AIMessage(content="created"),
        call("set_skill_enabled", "disable", enabled=False, **target),
        call("load_skill", "blocked", name="demo"),
        AIMessage(content="disabled"),
        call("list_skills", "list"),
        call("set_skill_enabled", "enable", enabled=True, **target),
        AIMessage(content="enabled"),
        call("delete_skill", "cancel", **target), AIMessage(content="cancelled"),
        call("delete_skill", "remove", **target), AIMessage(content="deleted"),
    ])
    rt = AstraRuntime(AstraConfig(workspace=tmp_path, skills_fallback_dir=bundled_skills_dir()),
                      worker_model=model, permission_mode=mode,
                      reviewer_model=ScriptedChatModel(responses=[AIMessage(content='{"verdict":"allow","reason":"ok"}')]))
    try:
        turn = await rt.submit("create and read demo")
        if turn.status == "interrupted":
            assert turn.pending_interrupts[0]["value"]["tool"] == "save_skill"
            turn = await rt.resume_interrupt(True)
        assert turn.reply_text == "created"
        assert "test procedure" in model.calls[-1][-1].content
        rt.team.model = ScriptedChatModel(responses=[AIMessage(content="ready")])
        rt.team.spawn_teammate("helper", "stand by")
        worker = rt.team._workers[(rt.default_thread_id, "helper")]
        tools = {tool.name: tool for tool in rt.team._build_teammate_tools(worker)}
        assert not {"delete_skill", "set_skill_enabled", "save_skill"}.intersection(tools)
        for action, approved in [("disable", True), ("enable", True), ("cancel", False), ("remove", True)]:
            turn = await rt.submit(action)
            card = turn.pending_interrupts[0]["value"]
            assert card["tool"] == ("set_skill_enabled" if action in ("disable", "enable") else "delete_skill")
            assert not card["grantable"]
            assert (await rt.resume_interrupt(approved)).status == "allow"
            loaded = await tools["load_skill"].ainvoke({"name": "demo"})
            if action == "disable":
                assert "disabled" in loaded
                assert any(getattr(msg, "tool_call_id", None) == "blocked" and "disabled" in msg.content
                           for msg in model.calls[-1])
                assert "demo [workspace]" not in model.calls[-1][0].content
            elif action == "remove":
                assert "Unknown skill" in loaded
            else:
                assert "test procedure" in loaded
    finally:
        await rt.aclose()


@pytest.mark.parametrize("name", ["../escape", "Upper", "", "a/b"])
def test_invalid_names(tmp_path, name):
    with pytest.raises(ValueError):
        SkillEngine(tmp_path).save("workspace", name, "desc", "body")


def test_bytes_frontmatter_and_concurrent_access(tmp_path):
    engine = SkillEngine(tmp_path)
    with pytest.raises(ValueError):
        engine.save("workspace", "large", "desc", "中" * (MAX_SKILL_BODY // 2))
    body = "# Header\n\n---\nbody"
    engine.save("workspace", "roundtrip", "text\n---\nname: other", body)
    assert engine.get_record("workspace", "roundtrip").body == body
    assert engine.get_record("workspace", "roundtrip").name == "roundtrip"
    def change(i):
        engine.save("workspace", f"skill-{i}", "desc", str(i))
        engine.format_catalog()
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(change, range(15)))
    assert len(engine.list_all()) == 16
    with pytest.raises(FileExistsError):
        engine.save("workspace", "roundtrip", "desc", "different", overwrite=False)


def test_symlink_and_builtin_overlap(tmp_path):
    builtin = tmp_path / "builtin"
    seed(builtin, "reserved")
    engine = SkillEngine(tmp_path, fallback_dir=builtin, global_dir=builtin)
    with pytest.raises(ValueError):
        engine.save("global", "new", "desc", "body")
    root = tmp_path / "skills"
    root.mkdir()
    try:
        (root / "alias").symlink_to(builtin / "reserved", target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks unavailable for this Windows account")
    assert not engine.get_record("workspace", "alias")
    with pytest.raises(ValueError):
        engine.delete("workspace", "alias")
    assert (builtin / "reserved/SKILL.md").exists()


@pytest.mark.parametrize(("mode", "scope", "review", "approved", "exists"), [
    ("auto", "workspace", None, None, True),
    ("auto", "global", None, True, True),
    ("auto", "global", None, False, False),
    ("read_only", "workspace", None, True, True),
    ("read_only", "workspace", None, False, False),
    ("auto_review", "workspace", "allow", None, True),
    ("auto_review", "workspace", "deny", None, False),
    ("auto_review", "global", "allow", True, True),
])
async def test_save_skill_live_graph_matrix(tmp_path, mode, scope, review, approved, exists):
    reviewer = ScriptedChatModel(responses=[AIMessage(content='{"verdict":"' + (review or "deny") + '","reason":"checked"}')])
    worker = ScriptedChatModel(responses=[
        AIMessage(content="save procedure", tool_calls=[dict(id="save", name="save_skill",
            args=dict(name="routine", description="reusable checks", body="# Steps", scope=scope, intent="save a reusable procedure"))]),
        AIMessage(content="done"),
    ])
    rt = AstraRuntime(AstraConfig(workspace=tmp_path, global_skills_dir=tmp_path / "global"),
                      worker_model=worker, reviewer_model=reviewer, permission_mode=mode)
    try:
        out = await rt.submit("Save these steps")
        if approved is not None:
            assert out.status == "interrupted"
            assert out.pending_interrupts[0]["value"]["tool"] == "save_skill"
            assert not rt.skills.get_record(scope, "routine")
            out = await rt.resume_interrupt(approved)
        assert out.status == "allow"
        assert bool(rt.skills.get_record(scope, "routine")) == exists
        assert len(reviewer.calls) == (1 if mode == "auto_review" and scope == "workspace" else 0)
    finally:
        await rt.aclose()


async def test_builtin_deny_and_teammate_tools(tmp_path):
    builtin = tmp_path / "builtin"
    seed(builtin, "reserved")
    rt = AstraRuntime(AstraConfig(workspace=tmp_path, skills_fallback_dir=builtin),
        worker_model=ScriptedChatModel(responses=[
            AIMessage(content="", tool_calls=[dict(id="blocked", name="save_skill",
                args=dict(name="reserved", description="desc", body="changed"))]),
            AIMessage(content="done")]))
    try:
        assert (await rt.submit("save")).status == "allow"
        assert "original" in rt.skills.load_skill("reserved")
        from backend.app.agent.graphs.team_graph import _Teammate
        worker = _Teammate("helper", "default", "instance", False)
        names = {t.name for t in rt.team._build_teammate_tools(worker)}
        assert "load_skill" in names and "save_skill" not in names
    finally:
        await rt.aclose()


def test_settings_crud_without_chat_lock(tmp_path):
    builtin = tmp_path / "builtin"
    seed(builtin, "reserved")
    cfg = AstraConfig(workspace=tmp_path / "workspace", global_skills_dir=tmp_path / "global",
                      skills_fallback_dir=builtin, api_key="test")
    app = create_app(cfg, runtime_factory=lambda c: AstraRuntime(c, worker_model=ScriptedChatModel()))
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1234)) as client:
        service = app.state.chat
        service.set_worker_paused(True)
        client.portal.call(service._operation.acquire)
        try:
            url = "/api/v1/skills"
            data = dict(source="workspace", name="routine", description="test", body="# Steps", overwrite=False)
            assert client.post(url, json=data).status_code == 200
            assert client.post(url, json=data).status_code == 409
            assert client.get(url + "/detail", params=dict(source="workspace", name="routine")).json()["body"] == "# Steps"
            assert client.post(url + "/copy", json=dict(name="routine", from_source="workspace", to_source="global")).status_code == 200
            listings = client.get(url).json()["skills"]
            assert next(s for s in listings if s["source"] == "global")["shadowed_by"] == "workspace"
            for source in ("builtin", "workspace", "global"):
                assert client.post(url, json={**data, "source": source, "name": "reserved"}).status_code == 422
            assert client.post(url + "/delete", json=dict(source="builtin", name="reserved")).status_code == 422
            assert client.post(url + "/delete", json=dict(source="workspace", name="routine")).status_code == 200
            assert "global" in service.runtime.skills.load_skill("routine")
            assert client.post(url + "/delete", json=dict(source="global", name="routine")).status_code == 200
            assert client.get(url + "/detail", params=dict(source="global", name="routine")).status_code == 404
        finally:
            client.portal.call(service._operation.release)


async def test_teammate_refreshes_catalog_between_mailbox_turns(tmp_path):
    import asyncio
    model = ScriptedChatModel(responses=[AIMessage(content="first")])
    rt = AstraRuntime(AstraConfig(workspace=tmp_path), worker_model=model)
    def next_turn(messages):
        assert "new-procedure [workspace]" in messages[0].content
        return AIMessage(content="refreshed")
    try:
        rt.team.spawn_teammate("helper", "first task")
        for _ in range(200):
            if rt.team.list_teammates().get("helper") == "idle":
                break
            await asyncio.sleep(.01)
        else:
            pytest.fail("Teammate did not finish")
        rt.skills.save("workspace", "new-procedure", "new guidance", "# New procedure")
        rt.team.model = ScriptedChatModel(responses=[next_turn])
        rt.team._send_message("helper", "next task")
        for _ in range(200):
            if rt.team.model.calls:
                break
            await asyncio.sleep(.01)
        assert rt.team.model.calls
        assert "new-procedure [workspace]" in rt.team.model.calls[0][0].content
    finally:
        await rt.aclose()
