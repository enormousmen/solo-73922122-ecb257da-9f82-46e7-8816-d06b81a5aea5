"""预置查询目录。

三条查询都只接收一个整数参数，用于演示事务池下 PREPARE/EXECUTE 的
连接亲和性：预备语句挂在物理连接上，换了物理连接就必须重新 PREPARE。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass

PARAM_TYPE = "int"


@dataclass(frozen=True)
class QueryDef:
    id: str
    label: str
    param_label: str
    sql: str

    @property
    def statement_key(self) -> str:
        """按查询定义（而非逻辑会话里的名字）计算物理预备语句的键。"""
        raw = f"{self.sql}\x00{PARAM_TYPE}".encode()
        return hashlib.sha256(raw).hexdigest()[:16]

    @property
    def statement_name(self) -> str:
        return f"ps_{self.statement_key}"

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "param_label": self.param_label,
            "sql": self.sql,
            "statement_name": self.statement_name,
        }


_BASE_COLUMNS = "asset_no, cabinet_no, room_no, status"

QUERIES: Mapping[str, QueryDef] = {
    "asset": QueryDef(
        id="asset",
        label="按资产号查设备",
        param_label="资产号",
        sql=(
            f"SELECT {_BASE_COLUMNS} FROM assets WHERE asset_no = $1 ORDER BY asset_no"
        ),
    ),
    "cabinet": QueryDef(
        id="cabinet",
        label="按机柜号查设备",
        param_label="机柜号",
        sql=(
            f"SELECT {_BASE_COLUMNS} FROM assets "
            "WHERE cabinet_no = $1 ORDER BY asset_no"
        ),
    ),
    "room": QueryDef(
        id="room",
        label="按机房号查设备",
        param_label="机房号",
        sql=(
            f"SELECT {_BASE_COLUMNS} FROM assets WHERE room_no = $1 ORDER BY asset_no"
        ),
    ),
}


def get_query(query_id: str) -> QueryDef | None:
    return QUERIES.get(query_id)
