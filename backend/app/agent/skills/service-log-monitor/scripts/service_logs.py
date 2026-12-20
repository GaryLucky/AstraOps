"""Incrementally inspect service logs and queue incident notifications."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import re
import sqlite3
import time

def _load_group_bot():
    # The skill folders use hyphenated names and the CLI can run from any workspace.
    path = Path(__file__).resolve().parents[2] / "group-bot" / "scripts" / "group_bot.py"
    spec = spec_from_file_location("astraops_group_bot", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load group-bot script at {path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


group_bot = _load_group_bot()

RULES = [
    ("memory", r"out of memory|oomkill(?:ed|er)?|cannot allocate memory|MemoryError\b",
     "critical", "核对内存限额、RSS 趋势及系统 OOM 记录。"),
    ("disk", r"no space left on device|disk (?:is )?full|ENOSPC",
     "critical", "检查数据盘容量、inode 和日志增长速度。"),
    ("connection", r"connection (?:refused|reset)|ECONNREFUSED|too many connections",
     "error", "核对目标服务监听端口、重启时间及连接池使用量。"),
    ("timeout", r"\btimed? ?out\b|\btimeout(?:error|exception)?\b|超时",
     "error", "对齐同一请求的上下游耗时，检查慢查询、队列和超时配置。"),
    ("http-5xx", r'HTTP/\d(?:\.\d)?[" ]+\s*5\d\d\b|\bstatus(?:_code)?[=: ]+5\d\d\b',
     "error", "按接口和时间窗口统计失败率，结合对应请求的异常栈定位。"),
    ("exception", r"\b(?:ERROR|CRITICAL|FATAL|PANIC)\b|\b\w+(?:Error|Exception):|异常|错误",
     "error", "检查首次异常前后的调用栈、依赖状态和近期变更。"),
]
RULES = [(key, re.compile(pattern, re.I), level, hint) for key, pattern, level, hint in RULES]

SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (
    source TEXT, service TEXT, identity TEXT, offset INTEGER, anchor TEXT, PRIMARY KEY(source, service));
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY, source TEXT, service TEXT, category TEXT, bucket INTEGER,
    severity TEXT, hits INTEGER, sample TEXT, hint TEXT, last_seen INTEGER,
    UNIQUE(source, service, category, bucket));
CREATE TABLE IF NOT EXISTS deliveries (
    incident INTEGER, channel TEXT, message TEXT, attempts INTEGER DEFAULT 0,
    due INTEGER DEFAULT 0, status TEXT DEFAULT 'pending', error TEXT,
    PRIMARY KEY(incident, channel));
"""


def classify(line):
    message = line
    level = ""
    status = None
    if line.lstrip().startswith("{"):
        try:
            data = json.loads(line)
        except ValueError:
            data = None
        if isinstance(data, dict):
            message = str(data.get("message", data.get("msg", "")))
            level = str(data.get("level", data.get("levelname", data.get("severity", "")))).upper()
            status = str(data.get("status_code", data.get("status", "")))
    for key, regex, severity, hint in RULES:
        if (key == "http-5xx" and re.fullmatch(r"5\d\d", status or "")) or regex.search(message) or (
            key == "exception" and level in {"ERROR", "CRITICAL", "FATAL", "PANIC"}
        ):
            if level in {"CRITICAL", "FATAL", "PANIC"}:
                severity = "critical"
            return key, severity, hint, redact(message)
    return None


def redact(message):
    message = re.sub(r"https?://\S+", "[URL]", message, flags=re.I)
    message = re.sub(r"(?i)\bbearer\s+[\w./+=~-]+", "Bearer [redacted]", message)
    message = re.sub(r"""(?ix)(["']?(?:password|passwd|pwd|token|api[_-]?key|secret|authorization|cookie)["']?
                      \s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)""", r"\1[redacted]", message)
    return " ".join(message.split())[:320]


def anchor(file, offset):
    start = max(0, offset - 128)
    file.seek(start)
    return hashlib.sha256(file.read(offset - start)).hexdigest()


def read_batch(db, path, service, from_start, channels, now):
    source = str(path)
    with path.open("rb") as file, db:
        db.execute("BEGIN IMMEDIATE")
        stat = os.fstat(file.fileno())
        identity = f"{stat.st_dev}:{stat.st_ino}"
        prev = db.execute("SELECT identity,offset,anchor FROM cursors WHERE source=? AND service=?",
                          (source, service)).fetchone()
        reset = bool(prev and (prev[0] != identity or prev[1] > stat.st_size or
                               anchor(file, prev[1]) != prev[2]))
        offset = (0 if from_start else stat.st_size) if prev is None else (0 if reset else prev[1])
        file.seek(offset)
        counts = Counter()
        samples = {}
        lines = 0
        for _ in range(500):
            raw = file.readline(65536)
            if not raw:
                break
            sample = raw
            while len(raw) == 65536 and not raw.endswith(b"\n"):
                raw = file.readline(65536)
            if not raw.endswith(b"\n"):
                break  # Retry the unfinished last record once the writer appends a newline.
            offset = file.tell()
            lines += 1
            match = classify(sample.decode("utf-8", "replace"))
            if match:
                category, severity, hint, example = match
                counts[category] += 1
                samples[category] = severity, hint, example
        db.execute("INSERT OR REPLACE INTO cursors VALUES (?, ?, ?, ?, ?)",
                   (source, service, identity, offset, anchor(file, offset)))
        found = []
        for category, count in counts.items():
            severity, hint, sample = samples[category]
            db.execute("""INSERT INTO incidents
                (source,service,category,bucket,severity,hits,sample,hint,last_seen)
                VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(source,service,category,bucket)
                DO UPDATE SET hits=hits+excluded.hits,last_seen=excluded.last_seen""",
                       (source, service, category, now // 60, severity, count, sample, hint, now))
            incident_id, total = db.execute(
                "SELECT id,hits FROM incidents WHERE source=? AND service=? AND category=? AND bucket=?",
                (source, service, category, now // 60)).fetchone()
            found.append(dict(id=incident_id, category=category, severity=severity, hits=total,
                              evidence=sample, investigate=hint))
            stamp = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(now))
            msg = f"[AstraOps #{incident_id}] {service} | {severity} | {category}\n{stamp} 已观察 {total} 条匹配日志。{hint}"
            db.executemany("INSERT OR IGNORE INTO deliveries (incident,channel,message) VALUES (?,?,?)",
                           [(incident_id, channel, msg) for channel in channels])
        return {"lines": lines, "source_reset": reset, "incidents": found}


def flush(db, source, service, channels):
    receipts = []
    for channel in channels:
        for _ in range(5):
            with db:
                # Serialize send + acknowledgement across concurrent watchers of this state file.
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("""SELECT incident, message, attempts FROM deliveries
                    JOIN incidents ON id=incident WHERE source=? AND service=? AND channel=?
                    AND status='pending' AND due<=? ORDER BY incident LIMIT 1""",
                                 (source, service, channel, int(time.time()))).fetchone()
                if row is None:
                    break
                incident, message, attempts = row
                status, error, delay = "accepted", None, 0
                try:
                    group_bot.deliver(channel, message)
                except group_bot.DeliveryError as exc:
                    status = "pending" if exc.retryable and attempts < 5 else "failed"
                    error, delay = str(exc), min(300, 5 * 2**attempts)
                db.execute("""UPDATE deliveries SET attempts=attempts+1,due=?,status=?,error=?
                           WHERE incident=? AND channel=?""",
                           (int(time.time()) + delay, status, error, incident, channel))
                receipts.append(dict(id=incident, channel=channel, status=status, error=error))
    return receipts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--service", required=True)
    parser.add_argument("--state", type=Path, default=Path(".astraops-log-watch.sqlite3"))
    parser.add_argument("--notify", choices=group_bot.CHANNELS, action="append", default=[])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--seconds", type=int, default=0)
    mode.add_argument("--follow", action="store_true")
    mode.add_argument("--recent", action="store_true")
    parser.add_argument("--from-start", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.seconds < 0 or not 1 <= len(args.service.strip()) <= 100:
        parser.error("Use nonnegative seconds and a 1..100 character service name")
    path = args.log.resolve()
    if path == args.state.resolve():
        parser.error("State and log file must differ")
    watching = args.follow or args.seconds > 0
    deadline = time.monotonic() + args.seconds
    try:
        with closing(sqlite3.connect(args.state, timeout=30)) as db:
            db.executescript(SCHEMA)
            if args.recent:
                db.row_factory = sqlite3.Row
                rows = db.execute("""SELECT id,category,severity,hits,sample,hint,last_seen,channel,status,error
                    FROM incidents LEFT JOIN deliveries ON incident=id
                    WHERE source=? AND service=? ORDER BY id DESC LIMIT 40""", (str(path), args.service))
                print(json.dumps([dict(row) for row in rows]))
                return
            with db:
                for channel in args.notify if args.retry_failed else ():
                    db.execute("""UPDATE deliveries SET status='pending',due=0,attempts=0 WHERE status='failed'
                        AND channel=? AND incident IN (SELECT id FROM incidents WHERE source=? AND service=?)""",
                               (channel, str(path), args.service))
            lines_seen = 0
            last_error = None
            while True:
                try:
                    report = read_batch(db, path, args.service, args.from_start or not watching,
                                        args.notify, int(time.time()))
                except FileNotFoundError:
                    report = {"lines": 0, "error": "log file missing"}
                receipts = flush(db, str(path), args.service, args.notify)
                error = report.get("error")
                lines_seen += report["lines"]
                if receipts or report.get("incidents") or report.get("source_reset") or error != last_error or not watching:
                    print(json.dumps({**report, "deliveries": receipts}), flush=True)
                last_error = error
                if not watching:
                    if "error" in report:
                        raise SystemExit(1)
                    if report["lines"] < 500:
                        break
                elif not args.follow and time.monotonic() >= deadline:
                    print(json.dumps({"status": "unavailable" if error else "finished",
                                      "lines_seen": lines_seen}), flush=True)
                    if error:
                        raise SystemExit(1)
                    break
                elif report["lines"] < 500:
                    time.sleep(1)
    except (OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Log monitor: {exc}\n")


if __name__ == "__main__":
    main()
