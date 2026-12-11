"""Three-tier skill registry, live graph permissions and unlocked settings API."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import pytest

from backend.app.agent.config import AstraConfig
from backend.app.agent.engines.skills import MAX_SKILL_BODY, SkillEngine
from backend.app.agent.host import AstraRuntime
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
