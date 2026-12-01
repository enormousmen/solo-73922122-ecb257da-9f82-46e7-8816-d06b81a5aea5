"""测试运行脚本：优先使用 TEST_DATABASE_URL；没有外部库时启动内嵌 PostgreSQL。"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]


def embedded_dsn() -> tuple[str, object]:
    import pgserver

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ledger-pg-"))
    server = pgserver.get_server(tmp / "pgdata", cleanup_mode=None)
    return server.get_uri(), server


def main() -> int:
    dsn = os.environ.get("TEST_DATABASE_URL")
    server = None
    tmpdir = None
    if dsn:
        print(f"using external database {dsn.split('@')[-1]}")
    else:
        try:
            dsn, server = embedded_dsn()
            tmpdir = server.pgdata.parent
            print(f"started embedded PostgreSQL at {server.pgdata}")
        except Exception as exc:  # noqa: BLE001 - 环境缺失时降级为错误码
            print(f"embedded PostgreSQL unavailable: {exc}", file=sys.stderr)
            return 2

    env = dict(os.environ, TEST_DATABASE_URL=dsn)
    try:
        return subprocess.call(
            [sys.executable, "-m", "pytest", "tests", "-q", "--timeout=120"]
            if _has_timeout_plugin()
            else [sys.executable, "-m", "pytest", "tests", "-q"],
            cwd=ROOT,
            env=env,
        )
    finally:
        if server is not None:
            try:
                server._cleanup()
            except Exception:  # noqa: BLE001 - 清理失败不影响测试结果
                print("warning: embedded server cleanup failed", file=sys.stderr)
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)


def _has_timeout_plugin() -> bool:
    return importlib.util.find_spec("pytest_timeout") is not None


if __name__ == "__main__":
    raise SystemExit(main())
