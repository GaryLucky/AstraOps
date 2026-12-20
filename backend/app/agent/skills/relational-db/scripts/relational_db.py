"""Run read-only queries for the relational-db skill."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time

TABLES = {
    "mysql": """SELECT table_schema, table_name, table_type FROM information_schema.tables
                WHERE table_schema = DATABASE() ORDER BY table_name""",
    "postgres": """SELECT table_schema, table_name, table_type FROM information_schema.tables
                   WHERE table_schema NOT IN ('pg_catalog', 'information_schema')
                   AND table_schema NOT LIKE 'pg_toast%' ORDER BY table_schema, table_name""",
    "sqlite": """SELECT name, type FROM sqlite_schema WHERE type IN ('table','view')
                 AND name NOT LIKE 'sqlite_%' ORDER BY name""",
}


def settings(profile):
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,31}", profile):
        raise ValueError("Invalid profile name")
    prefix = "ASTRAOPS_DB_" + ("" if profile == "default" else profile.upper() + "_")
    cfg = {key: os.getenv(prefix + key, "") for key in
           ("ENGINE", "HOST", "PORT", "USER", "PASSWORD", "NAME", "SSL_CA", "SSLMODE")}
    if cfg["ENGINE"] == "postgresql":
        cfg["ENGINE"] = "postgres"
    if cfg["ENGINE"] not in TABLES or not cfg["NAME"]:
        raise ValueError(f"Set {prefix}ENGINE (mysql/postgres/sqlite) and {prefix}NAME")
    return cfg


def connect(cfg):
    engine = cfg["ENGINE"]
    if engine == "sqlite":
        db = sqlite3.connect(Path(cfg["NAME"]).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        deadline = time.monotonic() + 15
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        db.execute("PRAGMA query_only=ON")
        return db
    common = dict(host=cfg["HOST"] or "127.0.0.1", user=cfg["USER"], password=cfg["PASSWORD"],
                  connect_timeout=5)
    if engine == "mysql":
        import pymysql
        tls = dict(ssl_ca=cfg["SSL_CA"], ssl_verify_cert=True, ssl_verify_identity=True) if cfg["SSL_CA"] else {}
        return pymysql.connect(**common, **tls, port=int(cfg["PORT"] or 3306), database=cfg["NAME"],
                               charset="utf8mb4", read_timeout=20, write_timeout=5)
    import psycopg
    tls = dict(sslrootcert=cfg["SSL_CA"]) if cfg["SSL_CA"] else {}
    db = psycopg.connect(**common, **tls, port=int(cfg["PORT"] or 5432), dbname=cfg["NAME"],
                         sslmode=cfg["SSLMODE"] or ("verify-full" if tls else "prefer"),
                         options="-c statement_timeout=15000 -c lock_timeout=3000")
    db.read_only = True
    return db


def check_query(sql, dialect):
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    if len(sql) > 64000 or (dialect == "mysql" and ("/*!" in sql or "/*M!" in sql)):
        raise ValueError("Unsupported SQL length or executable comment")
    try:
        statements = sqlglot.parse(sql, read=dialect)
    except SqlglotError:
        raise ValueError("Cannot parse SQL in the configured dialect") from None
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("Use one SELECT, WITH ... SELECT, or set query")
    if statements[0].find(exp.DDL, exp.DML, exp.Into, exp.Lock, exp.Command):
        raise ValueError("Analysis queries must be read-only")


def query_for(args, engine):
    if args.action == "tables":
        return TABLES[engine], ()
    if args.action == "describe":
        if not args.table:
            raise ValueError("--table is required for describe")
        if engine == "sqlite":
            return "SELECT name,type,\"notnull\",pk FROM pragma_table_info(?) ORDER BY cid", (args.table,)
        default_schema = "DATABASE()" if engine == "mysql" else "current_schema()"
        return (f"""SELECT column_name, data_type, is_nullable FROM information_schema.columns
                    WHERE table_schema = COALESCE(%s, {default_schema}) AND table_name = %s
                    ORDER BY ordinal_position""", (args.schema, args.table))
    if bool(args.sql) == bool(args.file):
        raise ValueError("Use exactly one of --sql and --file")
    sql = args.sql or args.file.read_text(encoding="utf-8-sig")
    check_query(sql, engine)
    return sql, ()


def display_cell(value):
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    return text if len(text) <= 512 else text[:511] + "…"


def run(args):
    cfg = settings(args.profile)
    engine = cfg["ENGINE"]
    sql, params = query_for(args, engine)
    if not 1 <= args.limit <= 200:
        raise ValueError("--limit must be 1..200")
    with closing(connect(cfg)) as db:
        if engine == "mysql":
            import pymysql
            with db.cursor() as setup:
                setup.execute("SET SESSION MAX_EXECUTION_TIME = 15000")
                setup.execute("SET SESSION SQL_SELECT_LIMIT = %s", (args.limit + 1,))
                setup.execute("START TRANSACTION READ ONLY")
            cursor = db.cursor(pymysql.cursors.SSCursor)
        elif engine == "postgres":
            cursor = db.cursor(name="astraops_analysis")
        else:
            cursor = db.cursor()
        with closing(cursor):
            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)
            columns = [c[0] for c in cursor.description]
            rows = []
            size = 0
            for row in cursor.fetchmany(args.limit + 1):
                cells = [display_cell(v) for v in row]
                size += len(json.dumps(cells))
                if len(rows) == args.limit or size > 30000:
                    break
                rows.append(cells)
            else:
                return result(args, engine, columns, rows, False)
            return result(args, engine, columns, rows, True)


def result(args, engine, columns, rows, truncated):
    return dict(profile=args.profile, engine=engine, columns=columns, rows=rows, truncated=truncated)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("tables", "describe", "query"))
    parser.add_argument("--profile", default="default")
    parser.add_argument("--table")
    parser.add_argument("--schema")
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--sql")
    parser.add_argument("--file", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(run(args), default=str))
    except ImportError:
        parser.exit(2, "Install AstraOps with the database extra: pip install -e .[database]\n")
    except (ValueError, FileNotFoundError) as exc:
        parser.exit(2, f"{exc}\n")
    except Exception as exc:
        # Drivers sometimes include SQL text and row values in their error messages.
        code = getattr(exc, "sqlstate", None) or getattr(exc, "sqlite_errorname", None)
        if not code and exc.args and isinstance(exc.args[0], int):
            code = exc.args[0]
        parser.exit(1, f"Database operation failed ({type(exc).__name__}, code={code}). "
                    "Check connection, permissions, dialect and schema.\n")


if __name__ == "__main__":
    main()
