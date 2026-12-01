"""Gunicorn 入口：单 worker、多线程，连接池仅创建一次。"""

from __future__ import annotations

import logging
import os

from webapp.app import create_app

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

app = create_app(os.environ["DATABASE_URL"])
