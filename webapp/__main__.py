"""容器入口：等待数据库就绪、建表灌数据，然后启动 Flask。"""

from __future__ import annotations

import logging
import os
import sys
import time

import psycopg

from webapp.app import create_app
from webapp.seed_data import ASSET_ROWS

log = logging.getLogger("ledger.bootstrap")

DDL = """
CREATE TABLE IF NOT EXISTS assets (
    asset_no    integer PRIMARY KEY,
    name        text NOT NULL,
    cabinet_no  integer NOT NULL,
    room_no     integer NOT NULL,
    status      text NOT NULL
);
"""


def wait_for_db(dsn: str, attempts: int = 60, delay: float = 1.0) -> None:
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with psycopg.connect(dsn, connect_timeout=3) as conn:
                conn.execute("SELECT 1")
            log.info("database ready after %d attempt(s)", attempt)
            return
        except psycopg.Error as exc:
            last = exc
            log.warning(
                "database not ready (attempt %d/%d): %s", attempt, attempts, exc
            )
            time.sleep(delay)
    raise SystemExit(f"database unreachable: {last}")


def seed(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(DDL)
        existing = conn.execute("SELECT count(*) FROM assets").fetchone()[0]
        if existing == 0:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO assets (asset_no, name, cabinet_no, room_no, status) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    ASSET_ROWS,
                )
            log.info("seeded %d asset rows", len(ASSET_ROWS))
        else:
            log.info("assets table already has %d rows, skip seeding", existing)


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("DATABASE_URL is required")
    wait_for_db(dsn)
    seed(dsn)

    host = os.environ.get("BIND_HOST", "0.0.0.0")
    port = int(os.environ.get("BIND_PORT", "8000"))
    if os.environ.get("USE_GUNICORN", "1") == "1":
        # 交给 gunicorn 的 wsgi 入口建池，避免在这里先建一次无用连接
        os.execv(
            sys.executable,
            [
                sys.executable,
                "-m",
                "gunicorn",
                "--bind",
                f"{host}:{port}",
                "--workers",
                "1",
                "--threads",
                os.environ.get("GUNICORN_THREADS", "8"),
                "--timeout",
                "60",
                "--access-logfile",
                "-",
                "--error-logfile",
                "-",
                "webapp.wsgi:app",
            ],
        )
    create_app(dsn).run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
