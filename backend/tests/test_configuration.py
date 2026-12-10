"""Check shared configuration resolution without reading the checkout's real .env."""
from pathlib import Path

from backend.app.agent.config import AstraConfig
from backend.app.core import paths
from backend.app.core.config import load_runtime_config


def make_checkout(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "checkout"
    app = root / "backend" / "app"
    app.mkdir(parents=True)
    (root / "pyproject.toml").touch()
    (root / "main.py").touch()
    monkeypatch.setattr(paths, "APP_DIR", app)
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("MODEL_ID", "gpt-process")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-process-key")
    return root


def test_runtime_preserves_environment_and_explicit_file_precedence(tmp_path, monkeypatch):
    root = make_checkout(tmp_path, monkeypatch)
    default = root / ".env"
    default.write_text("MODEL_ID=gpt-checkout\nOPENAI_API_KEY=fixture-checkout-key\n", encoding="utf-8")
    explicit = tmp_path / "other.env"
    explicit.write_text("MODEL_ID=gpt-explicit\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert paths.default_env_file() == default
    assert AstraConfig.from_env().model_id == "gpt-process"
    config = AstraConfig.from_env(env_file=explicit)
    assert config.model_id == "gpt-explicit"
    assert config.api_key == "fixture-process-key"


def test_web_loads_checkout_file_with_workspace_override(tmp_path, monkeypatch):
    root = make_checkout(tmp_path, monkeypatch)
    skills = root / "backend" / "app" / "agent" / "skills"
    skills.mkdir(parents=True)
    (root / ".env").write_text("MODEL_ID=gpt-checkout\nOPENAI_API_KEY=fixture-web-key\n", encoding="utf-8")
    monkeypatch.delenv("ASTRAOPS_WEB_WORKSPACE", raising=False)
    assert load_runtime_config().workspace == root.resolve() / "workspace"

    monkeypatch.setenv("ASTRAOPS_WEB_WORKSPACE", str(tmp_path / "override"))
    config = load_runtime_config()
    assert config.workspace == tmp_path.resolve() / "override"
    assert config.model_id == "gpt-checkout"
    assert config.api_key == "fixture-web-key"
    assert config.skills_fallback_dir == skills


def test_installed_layout_uses_current_directory_and_bundled_skills(tmp_path, monkeypatch):
    app = tmp_path / "site-packages" / "backend" / "app"
    app.mkdir(parents=True)
    monkeypatch.setattr(paths, "APP_DIR", app)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").touch()
    skills = app / "agent" / "skills"
    skills.mkdir(parents=True)

    assert paths.checkout_root() is None
    assert paths.default_env_file() == tmp_path.resolve() / ".env"
    assert paths.bundled_skills_dir() == skills
