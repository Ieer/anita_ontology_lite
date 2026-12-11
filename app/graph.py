"""图谱层：实体 / 事实 CRUD + 双时态（bitemporal）查询。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone


def list_entities(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM entities ORDER BY id").fetchall()


def add_entity(conn: sqlite3.Connection, name: str, type_: str = "Thing", *, commit: bool = True) -> int:
    from .ontology_documents import register_runtime_entity_type

    type_ = type_.strip()
    register_runtime_entity_type(conn, type_)
    cur = conn.execute("INSERT INTO entities(name, type) VALUES (?, ?)", (name, type_))
    if commit:
        conn.commit()
    return cur.lastrowid


def add_fact(
    conn: sqlite3.Connection,
    subject_id: int,
    predicate: str,
    object_id: int,
    valid_from: str,
    valid_to: str | None = None,
    source: str | None = None,
    *,
    commit: bool = True,
) -> int:
    from .ontology_documents import validate_runtime_fact

    validate_runtime_fact(conn, predicate, subject_id, object_id, valid_from, valid_to)
    cur = conn.execute(
        "INSERT INTO facts(subject_id, predicate, object_id, valid_from, valid_to, source) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (subject_id, predicate, object_id, valid_from, valid_to, source),
    )
    if commit:
        conn.commit()
    return cur.lastrowid


def correct_fact(
    conn: sqlite3.Connection,
    fact_id: int,
    new_object_id: int,
    note: str = "",
    *,
    commit: bool = True,
) -> int:
    """双时态纠错：关闭旧事实并链接新事实，而非覆盖。

    - 旧事实：status → 'superseded'，recorded_to 设为当前时刻，superseded_by → 新 id
    - 新事实：asserted_at = 当前时刻，source 记录「更正自 #旧id」
    这样图谱保留了「系统曾经相信过旧值」这条认知历史。
    """
    old = conn.execute("SELECT * FROM facts WHERE id = ?", (fact_id,)).fetchone()
    if old is None or old["status"] != "active":
        raise ValueError(f"事实 #{fact_id} 不存在或已失效")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    from .ontology_documents import validate_runtime_fact

    validate_runtime_fact(
        conn,
        old["predicate"],
        old["subject_id"],
        new_object_id,
        old["valid_from"],
        old["valid_to"],
        exclude_fact_id=fact_id,
    )
    cur = conn.execute(
        "INSERT INTO facts(subject_id, predicate, object_id, valid_from, valid_to, asserted_at, source) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            old["subject_id"],
            old["predicate"],
            new_object_id,
            old["valid_from"],
            old["valid_to"],
            now,
            f"correction of #{fact_id}" + (f": {note}" if note else ""),
        ),
    )
    new_id = cur.lastrowid
    conn.execute(
        "UPDATE facts SET status = 'superseded', recorded_to = ?, superseded_by = ? WHERE id = ?",
        (now, new_id, fact_id),
    )
    if commit:
        conn.commit()
    return new_id


def active_facts(
    conn: sqlite3.Connection,
    as_of: str | None = None,
    believed_at: str | None = None,
) -> list[sqlite3.Row]:
    """查询「当前有效」的事实，可选两条时间线过滤：

    - as_of：真实世界时间线 —— 事实在该日期是否成立
    - believed_at：系统认知时间线 —— 系统在该时刻是否已记录
    二者独立，正是双时态与普通「单时间戳」的区别。
    """
    q, params = _active_facts_query(as_of, believed_at)
    return conn.execute(q, params).fetchall()


def _active_facts_query(as_of: str | None, believed_at: str | None) -> tuple[str, list[str]]:
    if believed_at:
        belief_time = _date_end(believed_at)
        q = (
            "SELECT * FROM facts WHERE julianday(asserted_at) <= julianday(?) "
            "AND (recorded_to IS NULL OR julianday(recorded_to) > julianday(?))"
        )
        params: list[str] = [belief_time, belief_time]
    else:
        q = "SELECT * FROM facts WHERE status = 'active'"
        params = []
    if as_of:
        q += " AND valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)"
        params += [as_of, as_of]
    return q, params


def page_active_facts(
    conn: sqlite3.Connection,
    cursor: int,
    limit: int,
    as_of: str | None = None,
    believed_at: str | None = None,
    entity_id: int | None = None,
) -> list[sqlite3.Row]:
    query, params = _active_facts_query(as_of, believed_at)
    query += " AND id > ?"
    values: list[str | int] = [*params, cursor]
    if entity_id is not None:
        query += " AND (subject_id = ? OR object_id = ?)"
        values.extend((entity_id, entity_id))
    query += " ORDER BY id LIMIT ?"
    values.append(limit)
    return conn.execute(query, values).fetchall()


def _date_end(value: str) -> str:
    """Treat a date-only belief time as the end of that UTC calendar day."""
    if len(value) == 10:
        return f"{value}T23:59:59.999999"
    return value


def entity_facts(conn: sqlite3.Connection, entity_id: int, as_of: str | None = None) -> list[sqlite3.Row]:
    """某实体（作为主语）的事实，含被取代的历史链。"""
    q = (
        "SELECT f.*, o.name AS object_name "
        "FROM facts f JOIN entities o ON f.object_id = o.id "
        "WHERE f.subject_id = ?"
    )
    params: list = [entity_id]
    if as_of:
        q += " AND f.valid_from <= ? AND (f.valid_to IS NULL OR f.valid_to > ?)"
        params += [as_of, as_of]
    q += " ORDER BY f.id"
    return conn.execute(q, params).fetchall()


def set_fact_attribute(conn: sqlite3.Connection, fact_id: int, key: str, value: str) -> None:
    """边物化：给事实（边）设置一个属性键值对（如 since/confidence/role）。"""
    conn.execute(
        "INSERT INTO fact_attributes(fact_id, key, value) VALUES (?, ?, ?) "
        "ON CONFLICT(fact_id, key) DO UPDATE SET value=excluded.value",
        (fact_id, key, value),
    )
    conn.commit()


def get_fact_attributes(conn: sqlite3.Connection, fact_id: int) -> dict[str, str]:
    """读取某事实（边）的全部属性。"""
    return {
        r["key"]: r["value"]
        for r in conn.execute("SELECT key, value FROM fact_attributes WHERE fact_id=?", (fact_id,)).fetchall()
    }


def set_entity_attribute(conn: sqlite3.Connection, entity_id: int, key: str, value: str) -> None:
    """实体属性：给实体（节点）设置一个属性键值对（如 salary=30000）。"""
    conn.execute(
        "INSERT INTO entity_attributes(entity_id, key, value) VALUES (?, ?, ?) "
        "ON CONFLICT(entity_id, key) DO UPDATE SET value=excluded.value",
        (entity_id, key, value),
    )
    conn.commit()


def get_entity_attributes(conn: sqlite3.Connection, entity_id: int) -> dict[str, str]:
    """读取某实体（节点）的全部属性。"""
    return {
        r["key"]: r["value"]
        for r in conn.execute("SELECT key, value FROM entity_attributes WHERE entity_id=?", (entity_id,)).fetchall()
    }
