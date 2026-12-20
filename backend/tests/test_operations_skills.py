"""Exercise installed skill instructions, SQL drivers and both webhook protocols."""
import base64
from contextlib import closing, contextmanager
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from backend.app.agent.engines.skills import SkillEngine
from backend.app.core.paths import bundled_skills_dir


SKILLS_DIR = bundled_skills_dir()
DB_SCRIPT = SKILLS_DIR / "relational-db" / "scripts" / "relational_db.py"
BOT_SCRIPT = SKILLS_DIR / "group-bot" / "scripts" / "group_bot.py"
LOG_SCRIPT = SKILLS_DIR / "service-log-monitor" / "scripts" / "service_logs.py"
service_logs = import_module("backend.app.agent.skills.service-log-monitor.scripts.service_logs")


def cli(tmp_path, script, *args, env=None, check=True):
    command = [sys.executable, str(script), *map(str, args)]
    return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True,
                          timeout=30, check=check)


def test_catalog_and_rendered_paths(tmp_path):
    engine = SkillEngine(tmp_path, fallback_dir=bundled_skills_dir())
    for script in (DB_SCRIPT, BOT_SCRIPT, LOG_SCRIPT):
        name = script.parents[1].name
        assert f"{name} [builtin]" in engine.format_catalog()
        body = engine.load_skill(name)
        assert "{{" not in body and sys.executable in body
        assert script.is_file()
        assert script.as_posix() in body.replace("\\", "/")


async def test_agent_loads_skill_and_queries_through_approved_shell(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage
    from backend.app.agent.config import AstraConfig
    from backend.app.agent.host import AstraRuntime
    from backend.app.infra.llm import ScriptedChatModel

    db_path = tmp_path / "demo.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("CREATE TABLE incident(id integer)")
    monkeypatch.setenv("ASTRAOPS_DB_ENGINE", "sqlite")
    monkeypatch.setenv("ASTRAOPS_DB_NAME", str(db_path))

    def run_table_command(messages):
        command = re.search(r'^"[^"]+" "[^"]+relational_db\.py" tables$', messages[-1].content, re.M)[0]
        return AIMessage(content="", tool_calls=[dict(id="sql", name="bash",
                         args=dict(command=command, intent="inspect database tables"))])

    def answer(messages):
        result = json.loads(messages[-1].content.split("\n", 1)[1])
        return AIMessage(content="Tables: " + ", ".join(row[0] for row in result["rows"]))

    worker = ScriptedChatModel(responses=[
        AIMessage(content="", tool_calls=[dict(id="load", name="load_skill", args=dict(name="relational-db"))]),
        run_table_command, answer,
    ])
    rt = AstraRuntime(AstraConfig(workspace=tmp_path, skills_fallback_dir=bundled_skills_dir()),
                      worker_model=worker)
    try:
        turn = await rt.submit("Show the tables in the default database")
        assert turn.pending_interrupts[0]["value"]["tool"] == "bash"
        turn = await rt.resume_interrupt(True)
        assert turn.reply_text == "Tables: incident"
    finally:
        await rt.aclose()


def test_sqlite_conversation_and_query_boundaries(tmp_path):
    pytest.importorskip("sqlglot")
    with closing(sqlite3.connect(tmp_path / "sales.db")) as db, db:
        db.executescript("CREATE TABLE sale(region TEXT, qty INTEGER);"
                         "INSERT INTO sale VALUES ('east',2),('west',3),('east',4)")
    env = dict(os.environ, ASTRAOPS_DB_TEST_ENGINE="sqlite", ASTRAOPS_DB_TEST_NAME=str(tmp_path / "sales.db"))

    def execute(action, *args):
        return json.loads(cli(tmp_path, DB_SCRIPT, action, "--profile", "test", *args, env=env).stdout)

    assert execute("tables")["rows"] == [["sale", "table"]]
    assert [row[0] for row in execute("describe", "--table", "sale")["rows"]] == ["region", "qty"]
    sql = tmp_path / "analysis.sql"
    sql.write_text("SELECT region, SUM(qty) AS total FROM sale GROUP BY region ORDER BY total DESC")
    result = execute("query", "--file", sql, "--limit", "1")
    assert result["rows"] == [["east", 6]] and result["truncated"]
    assert execute("query", "--sql", "SELECT SUM(qty) FROM sale WHERE region='east'")["rows"] == [[6]]
    for stmt in ("DELETE FROM sale", "SELECT 1; DELETE FROM sale", "WITH x AS (SELECT 1) DELETE FROM sale"):
        assert cli(tmp_path, DB_SCRIPT, "query", "--profile", "test", "--sql", stmt,
                   env=env, check=False).returncode != 0


@contextmanager
def receiver():
    messages = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages.append((self.path, payload))
            if self.path == "/unavailable":
                self.send_error(503)
                return
            self.send_response(200)
            self.end_headers()
            reply = {"errcode": 0} if self.path == "/wecom" else {"code": 0}
            if self.path == "/rejected":
                reply = {"errcode": 93000}
            self.wfile.write(json.dumps(reply).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", messages
        finally:
            server.shutdown()
            thread.join()


def test_live_log_append_to_signed_feishu_and_wecom(tmp_path):
    log = tmp_path / "api.log"
    log.write_bytes(b"old ERROR ignored\n")
    state = tmp_path / "state.db"
    with receiver() as (url, messages):
        env = dict(os.environ, ASTRAOPS_FEISHU_WEBHOOK=url + "/feishu",
                   ASTRAOPS_WECOM_WEBHOOK=url + "/wecom", ASTRAOPS_FEISHU_SECRET="test-secret")
        args = [str(log), "--state", str(state), "--service", "api", "--notify", "feishu", "--notify", "wecom"]
        proc = subprocess.Popen([sys.executable, str(LOG_SCRIPT),
                                 *args, "--seconds", "4"], env=env, cwd=tmp_path,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(80):
                if state.exists():
                    with closing(sqlite3.connect(state)) as db:
                        if db.execute("SELECT name FROM sqlite_master WHERE name='cursors'").fetchone():
                            if db.execute("SELECT offset FROM cursors").fetchone():
                                break
                time.sleep(.05)
            else:
                pytest.fail("Listener did not initialize")
            with log.open("ab") as stream:
                stream.write(b"ERROR connection refused token=private-value\n" * 2)
            stdout, stderr = proc.communicate(timeout=12)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        assert proc.returncode == 0, stderr
        report, summary = map(json.loads, stdout.splitlines())
        assert summary == {"status": "finished", "lines_seen": 2}
        assert report["incidents"][0]["hits"] == 2
        assert report["incidents"][0]["category"] == "connection"
        assert "private-value" not in stdout
        assert {r["status"] for r in report["deliveries"]} == {"accepted"}
        assert len(messages) == 2
        feishu = dict(messages)["/feishu"]
        signature = hmac.digest((feishu["timestamp"] + "\ntest-secret").encode(), b"", hashlib.sha256)
        assert base64.b64encode(signature).decode() == feishu["sign"]
        assert feishu["msg_type"] == "text"
        wecom = dict(messages)["/wecom"]
        assert wecom["msgtype"] == "text" and wecom["text"]["content"] == feishu["content"]["text"]
        assert "private-value" not in str(messages)
        cli(tmp_path, LOG_SCRIPT, *args, env=env)
        assert len(messages) == 2
        history = json.loads(cli(tmp_path, LOG_SCRIPT, *args, "--recent", env=env).stdout)
        assert len(history) == 2 and all(row["status"] == "accepted" for row in history)


def test_weixin_bridge_pair_and_send(tmp_path, monkeypatch):
    pytest.importorskip("qrcode")
    bridge = import_module("backend.app.agent.skills.group-bot.scripts.weixin_bridge")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ASTRAOPS_WEB_WORKSPACE", raising=False)
    monkeypatch.setattr(bridge.time, "sleep", lambda _: None)
    requests = []
    responses = iter([
        {"qrcode": "pair-key", "qrcode_img_content": "https://weixin.qq.com/pair"},
        {"status": "confirmed", "bot_token": "bot-secret", "ilink_user_id": "owner"},
        {"get_updates_buf": "cursor", "msgs": [
            {"from_user_id": "other", "message_type": 1, "context_token": "wrong-context"},
            {"from_user_id": "owner", "message_type": 1, "context_token": "right-context"},
        ]},
        {"ret": 0},
    ])

    def request(origin, endpoint, body=None, token=None, timeout=10):
        requests.append((origin, endpoint, body, token))
        return next(responses)

    monkeypatch.setattr(bridge, "request", request)
    bridge.bind()
    bridge.send("alert")
    assert bridge.load_state()["cursor"] == "cursor"
    _, endpoint, body, token = requests[-1]
    assert endpoint == "sendmessage" and token == "bot-secret"
    assert body["msg"]["to_user_id"] == "owner"
    assert body["msg"]["context_token"] == "right-context"
    assert body["msg"]["item_list"][0]["text_item"]["text"] == "alert"


def test_log_rotation_partial_and_delivery_recovery(tmp_path, monkeypatch):
    path = tmp_path / "app.log"
    path.write_bytes(b'{"level":"INFO","message":"healthy"}\n{"status_code":503,"message":"upstream"}')
    with closing(sqlite3.connect(":memory:")) as db, receiver() as (url, messages):
        db.executescript(service_logs.SCHEMA)
        channels = ["wecom", "feishu"]
        def scan():
            return service_logs.read_batch(db, path, "api", True, channels, 123)
        assert scan()["incidents"] == []
        with path.open("ab") as stream:
            stream.write(b"\n")
        assert scan()["incidents"][0]["category"] == "http-5xx"
        monkeypatch.setenv("ASTRAOPS_WECOM_WEBHOOK", url + "/rejected")
        monkeypatch.setenv("ASTRAOPS_FEISHU_WEBHOOK", url + "/unavailable")
        receipts = service_logs.flush(db, str(path), "api", channels)
        assert [r["status"] for r in receipts] == ["failed", "pending"]
        assert service_logs.flush(db, str(path), "api", channels) == []
        db.execute("UPDATE deliveries SET due=0")
        db.commit()
        monkeypatch.setenv("ASTRAOPS_FEISHU_WEBHOOK", url + "/feishu")
        assert service_logs.flush(db, str(path), "api", channels)[0]["status"] == "accepted"
        assert len(messages) == 3
        path.rename(tmp_path / "app.log.1")
        path.write_text("fatal: no space left on device\n")
        result = scan()
        assert result["source_reset"] and result["incidents"][0]["category"] == "disk"
        path.write_text("ERROR something else\n" * 5)
        assert scan()["source_reset"]


@pytest.mark.parametrize("engine,image,port", [("mysql", "mysql:8.0", 3306), ("postgres", "postgres:16", 5432)])
def test_docker_database_conversation(tmp_path, engine, image, port):
    """Opt in to disposable local containers. No existing database credentials or volumes are used."""
    if os.getenv("ASTRAOPS_TEST_DOCKER_DB") != "1":
        pytest.skip("Set ASTRAOPS_TEST_DOCKER_DB=1 to run Docker database integration tests")
    password = secrets.token_urlsafe(24)
    variables = ({"MYSQL_ROOT_PASSWORD": password, "MYSQL_DATABASE": "ops", "MYSQL_USER": "reader",
                  "MYSQL_PASSWORD": password} if engine == "mysql" else
                 {"POSTGRES_PASSWORD": password, "POSTGRES_DB": "ops", "POSTGRES_USER": "reader"})
    opts = [part for key in variables for part in ("--env", key)]
    volume = "/var/lib/mysql" if engine == "mysql" else "/var/lib/postgresql/data"
    cid = subprocess.check_output(["docker", "run", "-d", "--rm", "--pull=never", "--tmpfs", volume,
                                   "-p", f"127.0.0.1::{port}", *opts, image],
                                  env={**os.environ, **variables}, text=True).strip()
    try:
        mapped = subprocess.check_output(["docker", "port", cid, str(port)], text=True).strip().rsplit(":", 1)[1]
        env = dict(os.environ, ASTRAOPS_DB_ENGINE=engine, ASTRAOPS_DB_HOST="127.0.0.1", ASTRAOPS_DB_USER="reader",
                   ASTRAOPS_DB_NAME="ops", ASTRAOPS_DB_PASSWORD=password, ASTRAOPS_DB_PORT=mapped)
        for _ in range(60):
            attempt = cli(tmp_path, DB_SCRIPT, "tables", env=env, check=False)
            if attempt.returncode == 0:
                break
            time.sleep(.5)
        else:
            pytest.fail(f"database startup: {attempt.stderr}")
        if engine == "mysql":
            cmd = ["docker", "exec", "-i", "-e", "MYSQL_PWD", cid, "mysql", "-ureader", "ops"]
        else:
            cmd = ["docker", "exec", "-i", cid, "psql", "-v", "ON_ERROR_STOP=1", "-U", "reader", "ops"]
        subprocess.run(cmd, input="CREATE TABLE sale(qty integer); INSERT INTO sale VALUES (2),(3),(4);",
                       env={**os.environ, "MYSQL_PWD": password}, text=True, capture_output=True, check=True)
        def run(action, *args):
            return json.loads(cli(tmp_path, DB_SCRIPT, action, *args, env=env).stdout)
        assert any(row[1] == "sale" for row in run("tables")["rows"])
        assert run("describe", "--table", "sale")["rows"][0][0] == "qty"
        assert int(run("query", "--sql", "SELECT SUM(qty) AS total FROM sale")["rows"][0][0]) == 9
        assert run("query", "--sql", "WITH sales AS (SELECT qty FROM sale) SELECT qty FROM sales "
                   "WHERE qty > 2 ORDER BY qty")["rows"] == [[3], [4]]
    finally:
        subprocess.run(["docker", "stop", "-t", "2", cid], capture_output=True, check=True)
