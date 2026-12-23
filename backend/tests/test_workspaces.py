"""End-to-end tests for multi-workspace binding, model key inheritance, 7-dimension context isolation, and unbind/rebind recovery."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from backend.app.agent.config import AstraConfig
from backend.app.agent.host import AstraRuntime
from backend.app.infra.llm import ScriptedChatModel
from backend.app.main import create_app


def test_multi_workspace_binding_model_inheritance_strict_isolation_and_persistence(tmp_path: Path) -> None:
    ws_default = tmp_path / "ws_default"
    ws_alpha = tmp_path / "projects" / "alpha_repo"
    ws_default.mkdir(parents=True)
    ws_alpha.mkdir(parents=True)
    (ws_alpha / ".git").mkdir()
    (ws_default / "README.md").write_text("# Default Workspace\n", encoding="utf-8")
    (ws_alpha / "README.md").write_text("# Alpha Project\n", encoding="utf-8")

    registry_dir = tmp_path / "astraops_home"
    workspaces_file = registry_dir / "workspaces.json"
    global_conn_file = registry_dir / "model-connections.json"
    global_skills_dir = registry_dir / "global_skills"

    def make_runtime(cfg: AstraConfig) -> AstraRuntime:
        tag = cfg.workspace.resolve().name
        return AstraRuntime(
            cfg,
            worker_model=ScriptedChatModel(
                responses=[
                    AIMessage(content=f"Reply from {tag} turn 1"),
                    AIMessage(content=f"Reply from {tag} turn 2"),
                ]
            ),
        )

    # Start WITHOUT an API key first to verify saving model connection once makes future bound workspaces work out-of-the-box!
    initial_cfg = AstraConfig(workspace=ws_default, global_skills_dir=global_skills_dir)
    app = create_app(
        initial_cfg,
        runtime_factory=make_runtime,
        workspaces_file=workspaces_file,
        global_connections_file=global_conn_file,
    )

    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/v1/health").json()["status"] == "setup_required"

        # 1. Configure model & API key once on default workspace
        save_conn = client.post(
            "/api/v1/model-connection",
            json={
                "provider": "deepseek",
                "model_id": "deepseek-chat",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-test-shared-key",
                "auth_mode": "api_key",
            },
        )
        assert save_conn.status_code == 200
        assert global_conn_file.is_file()
        assert client.get("/api/v1/health").json()["status"] == "ok"

        # Create session, chat, memory, context setting, workspace skill, and cron in Default workspace
        t_def = client.post("/api/v1/sessions", json={}).json()["thread_id"]
        chat_def = client.post("/api/v1/chat", json={"thread_id": t_def, "prompt": "我们在默认工作区聊架构"})
        assert chat_def.status_code == 200
        assert "Reply from ws_default" in chat_def.json()["outcome"]["reply_text"]

        app.state.chat.runtime.memory.write_record(
            "Default Rule", "project", "Only for default", "Default workspace memory body."
        )
        client.post(
            "/api/v1/skills",
            json={
                "source": "workspace",
                "name": "default-only-skill",
                "description": "Scoped to default workspace",
                "body": "# Default Skill",
                "overwrite": True,
            },
        )
        client.post(
            "/api/v1/skills",
            json={
                "source": "global",
                "name": "shared-global-skill",
                "description": "Shared across all workspaces",
                "body": "# Global Skill",
                "overwrite": True,
            },
        )
        client.post(
            "/api/v1/crons",
            json={"cron": "*/15 * * * *", "prompt": "默认工作区巡检", "recurring": True, "thread_id": t_def},
        )

        # 2. Browse local directories and mkdir a new subfolder via API
        browse_res = client.get("/api/v1/workspaces/browse", params={"path": str(tmp_path / "projects")})
        assert browse_res.status_code == 200
        dirs = browse_res.json()["directories"]
        assert any(d["name"] == "alpha_repo" and d["is_git"] is True for d in dirs)

        mkdir_res = client.post(
            "/api/v1/workspaces/mkdir",
            json={"parent_path": str(tmp_path / "projects"), "folder_name": "beta_created"},
        )
        assert mkdir_res.status_code == 200
        assert (tmp_path / "projects" / "beta_created").is_dir()

        # 3. Bind `alpha_repo` workspace -> inherits API key immediately without setup_required!
        bind_res = client.post(
            "/api/v1/workspaces",
            json={"path": str(ws_alpha), "name": "Alpha 核心服务", "activate": True},
        )
        assert bind_res.status_code == 200
        alpha_id = bind_res.json()["bound_id"]
        assert alpha_id.startswith("ws_")
        assert bind_res.json()["active_id"] == alpha_id

        health_alpha = client.get("/api/v1/health").json()
        assert health_alpha["status"] == "ok"
        assert health_alpha["workspace"] == "Alpha 核心服务"
        assert health_alpha["workspace_id"] == alpha_id
        assert Path(health_alpha["workspace_path"]) == ws_alpha.resolve()

        # 4. Verify 100% context isolation inside Alpha workspace!
        assert client.get("/api/v1/sessions").json()["sessions"] == []
        assert client.get("/api/v1/memory/records").json()["records"] == []
        assert client.get("/api/v1/crons").json()["jobs"] == []

        alpha_skills = client.get("/api/v1/skills").json()["skills"]
        alpha_skill_names = {(s["source"], s["name"]) for s in alpha_skills}
        assert ("workspace", "default-only-skill") not in alpha_skill_names
        assert ("global", "shared-global-skill") in alpha_skill_names

        # Customize Alpha's context settings to `keyword` memory mode while Default stays `hybrid`
        ctx_alpha = client.get("/api/v1/context-settings").json()["settings"]
        ctx_alpha["memory"]["mode"] = "keyword"
        assert client.post("/api/v1/context-settings", json=ctx_alpha).status_code == 200

        # Chat inside Alpha workspace and verify runtime workspace root is strictly `ws_alpha`
        t_alpha = client.post("/api/v1/sessions", json={}).json()["thread_id"]
        chat_alpha = client.post("/api/v1/chat", json={"thread_id": t_alpha, "prompt": "我们在 Alpha 工作区写代码"})
        assert chat_alpha.status_code == 200
        assert "Reply from alpha_repo" in chat_alpha.json()["outcome"]["reply_text"]
        assert app.state.chat.runtime.workspace == ws_alpha.resolve()

        # 5. Header-based concurrent routing (`X-AstraOps-Workspace`) works without switching global active_id!
        def_sessions = client.get("/api/v1/sessions", headers={"X-AstraOps-Workspace": "default"}).json()["sessions"]
        assert [s["thread_id"] for s in def_sessions] == [t_def]
        def_mem = client.get("/api/v1/memory/records", headers={"X-AstraOps-Workspace": "default"}).json()["records"]
        assert [r["name"] for r in def_mem] == ["Default Rule"]
        def_ctx = client.get("/api/v1/context-settings", headers={"X-AstraOps-Workspace": "default"}).json()["settings"]
        assert def_ctx["memory"]["mode"] == "hybrid"
        def_crons = client.get("/api/v1/crons", headers={"X-AstraOps-Workspace": "default"}).json()["jobs"]
        assert len(def_crons) == 1 and def_crons[0]["prompt"] == "默认工作区巡检"

        # 6. Default workspace cannot be unbound; unbinding Alpha releases lock but preserves disk sessions!
        prot_res = client.post("/api/v1/workspaces/unbind", json={"workspace_id": "default"})
        assert prot_res.status_code == 422
        assert prot_res.json()["code"] == "DEFAULT_WORKSPACE_PROTECTED"

        unbind_res = client.post("/api/v1/workspaces/unbind", json={"workspace_id": alpha_id})
        assert unbind_res.status_code == 200
        assert unbind_res.json()["active_id"] == "default"
        assert (ws_alpha / ".agent" / "checkpoints.sqlite").is_file()

        # Re-binding the exact same directory recovers Alpha's historical conversation & context settings!
        rebind_res = client.post(
            "/api/v1/workspaces",
            json={"path": str(ws_alpha), "name": "Alpha 重新挂载", "activate": True},
        )
        assert rebind_res.status_code == 200
        rebound_id = rebind_res.json()["bound_id"]
        recovered_sessions = client.get("/api/v1/sessions").json()["sessions"]
        assert [s["thread_id"] for s in recovered_sessions] == [t_alpha]
        assert client.get("/api/v1/context-settings").json()["settings"]["memory"]["mode"] == "keyword"

    # 7. Restart a fresh FastAPI application -> `workspaces.json` restores bound workspaces & active workspace!
    app_restarted = create_app(
        initial_cfg,
        runtime_factory=make_runtime,
        workspaces_file=workspaces_file,
        global_connections_file=global_conn_file,
    )
    with TestClient(app_restarted, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000)) as client2:
        ws_list = client2.get("/api/v1/workspaces").json()
        assert ws_list["active_id"] == rebound_id
        assert len(ws_list["workspaces"]) == 2
        assert client2.get("/api/v1/health").json()["workspace"] == "Alpha 重新挂载"
        assert [s["thread_id"] for s in client2.get("/api/v1/sessions").json()["sessions"]] == [t_alpha]
