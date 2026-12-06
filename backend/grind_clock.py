"""inkgrind-06 研磨计时时钟域服务。

主链路：**溶剂阀反馈断 → 禁开研磨计时**。

两条落地路径共用本模块的事务与口径：

* 甲路径（分散釜服务 ``kettle_ops``）：开正式计时与读取溶剂阀回讯放在
  同一个 ``BEGIN IMMEDIATE`` 事务里；阀回讯中断则抛
  :class:`SolventValveTimerError`，正式钟行零增（不插行、不置位、不写秒）。
* 乙路径（研磨看板服务 ``lot_board``）：阀断时看板开钟只创建/复用一张
  活动「影子计时草稿」，看板主秒表保持停止；阀回讯恢复时在同一事务内
  把草稿原子升正为**从零开始**的正式钟，草稿秒数冻结留在草稿角，
  绝不中途并入正式钟。

正确性口径：
  正式钟（``grind_official_clocks``）与影子草稿（``grind_timer_drafts``）
  是两套钟；正式秒数只允许来自阀回讯正常时段；阀断后任何误走秒数经
  ``reconcile_lot`` 从正式行剔除，只进草稿角。

三盏灯分立：本模块只认 ``kettle_units.solvent_valve_ok``（溶剂阀回讯）。
``wash_complete``（清洗灯）与 ``ink_lots.viscosity_pass``（粘度灯）
只在快照里如实展示，永不参与阀判定。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Generator

from backend.cut_stubs.solvent_valve_grind_timer import SolventValveTimerError
from backend.sqlite_boot import Database, fetch_all, fetch_one

# 进程内时钟事务串行锁。SQLite 的 BEGIN IMMEDIATE + 部分唯一索引是
# 跨连接/跨进程的兜底；这把锁保证单进程（uvicorn / TestClient 线程池）
# 内“读阀讯→写钟”临界区不被两路并发撕开。
CLOCK_LOCK = threading.RLock()

SHADOW = "shadow"
QUARANTINE = "quarantine"
DRAFT_ACTIVE = "active"
DRAFT_PROMOTED = "promoted"
DRAFT_QUARANTINED = "quarantined"


class ClockNotFound(LookupError):
    """批次或釜不存在。"""


class ClockNotBound(ValueError):
    """批次未绑定分散釜，无法核对阀回讯。"""


# ---------------------------------------------------------------------------
# 时间工具（带微秒，秒表走秒测试依赖 ≥1s 的整数跳变）
# ---------------------------------------------------------------------------

def now_dt() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_dt().isoformat(timespec="microseconds")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def whole_seconds_between(start: datetime, end: datetime) -> int:
    return max(0, int((end - start).total_seconds()))


# ---------------------------------------------------------------------------
# 事务
# ---------------------------------------------------------------------------

@contextmanager
def clock_transaction(db: Database) -> Generator[sqlite3.Connection, None, None]:
    """所有时钟写口共用的即时事务 + 进程锁。"""
    conn = db.conn
    CLOCK_LOCK.acquire()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        CLOCK_LOCK.release()


# ---------------------------------------------------------------------------
# 读数口径
# ---------------------------------------------------------------------------

def draft_elapsed_seconds(draft: dict[str, Any], at: datetime | None = None) -> int:
    """草稿秒数：活动影子钟按锚点实时走；已升正/已剔除的草稿冻结落账秒数。"""
    stored = int(draft.get("elapsed_seconds") or 0)
    if draft.get("status") == DRAFT_ACTIVE and draft.get("kind") == SHADOW and draft.get("started_at"):
        return stored + whole_seconds_between(parse_iso(draft["started_at"]), at or now_dt())
    return stored


def official_elapsed_seconds(
    official: dict[str, Any],
    kettle: dict[str, Any] | None,
    at: datetime | None = None,
) -> int:
    """正式钟权威读数。

    正常运行段 = 已落账 banked + 当前段锚点至今的整秒；
    若阀回讯已断而正式行仍是 running（缺陷版本遗留的误走行），
    当前段最多只计到 ``kettle.valve_feedback_at``（断讯时刻），
    断讯之后的秒数一律不计入正式钟。
    """
    at = at or now_dt()
    total = int(official.get("banked_seconds") or 0)
    if official.get("state") == "running" and official.get("started_at"):
        start = parse_iso(official["started_at"])
        end = at
        if kettle is not None and not bool(kettle.get("solvent_valve_ok")) and kettle.get("valve_feedback_at"):
            broken_at = parse_iso(kettle["valve_feedback_at"])
            if broken_at < end:
                end = broken_at
        if end > start:
            total += whole_seconds_between(start, end)
    return max(0, total)


def draft_view(draft: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": draft["id"],
        "lot_id": draft["lot_id"],
        "kettle_no": draft["kettle_no"],
        "kind": draft["kind"],
        "status": draft["status"],
        "elapsed_seconds": draft_elapsed_seconds(draft),
        "started_at": draft["started_at"],
        "promoted_at": draft.get("promoted_at"),
        "note": draft.get("note"),
    }


def load_lot_and_kettle(
    conn: sqlite3.Connection, lot_id: int
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    lot = fetch_one(conn, "SELECT * FROM ink_lots WHERE id=?", (lot_id,))
    if not lot:
        raise ClockNotFound(f"批次 {lot_id} 不存在")
    kettle = None
    if lot.get("kettle_no") is not None:
        kettle = fetch_one(conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (lot["kettle_no"],))
    return lot, kettle


def build_snapshot(db: Database, lot_id: int) -> dict[str, Any]:
    """研磨看板主秒表 + 草稿角的统一权威快照（只读）。"""
    lot, kettle = load_lot_and_kettle(db.conn, lot_id)
    official = fetch_one(
        db.conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (lot_id,)
    )
    drafts = fetch_all(
        db.conn,
        "SELECT * FROM grind_timer_drafts WHERE lot_id=? ORDER BY id DESC",
        (lot_id,),
    )

    valve_ok = bool(kettle and kettle.get("solvent_valve_ok"))
    official_state = official["state"] if official else "idle"
    elapsed = official_elapsed_seconds(official, kettle) if official else 0
    running = official_state == "running" and valve_ok

    active_shadow = next(
        (d for d in drafts if d["status"] == DRAFT_ACTIVE and d["kind"] == SHADOW),
        None,
    )
    quarantine = next((d for d in drafts if d["status"] == DRAFT_QUARANTINED), None)
    current_draft = active_shadow or quarantine

    return {
        "lot_id": lot_id,
        "lot_code": lot["lot_code"],
        "hue_name": lot["hue_name"],
        "kettle_no": lot.get("kettle_no"),
        "board_column": lot["board_column"],
        "valve_ok": valve_ok,
        "valve_pointer": "open" if valve_ok else "closed",
        "valve_feedback_at": kettle.get("valve_feedback_at") if kettle else None,
        "official": {
            "state": official_state,
            "elapsed_seconds": elapsed,
            "banked_seconds": int(official["banked_seconds"]) if official else 0,
            "started_at": official["started_at"] if official else None,
        },
        "draft": draft_view(current_draft) if current_draft else None,
        "drafts": [draft_view(d) for d in drafts],
        "board_stopwatch": {
            "running": running,
            "elapsed_seconds": elapsed,
            "label": "研磨主秒表",
        },
        # 三盏灯分立展示：任何一盏都不能冒充溶剂阀回讯。
        "lamps": {
            "solvent_valve_ok": valve_ok,
            "wash_complete": bool(kettle["wash_complete"]) if kettle else None,
            "viscosity_pass": bool(lot["viscosity_pass"]),
        },
    }


def list_kettle_drafts(db: Database, kettle_no: int) -> list[dict[str, Any]]:
    rows = fetch_all(
        db.conn,
        """
        SELECT d.*, l.lot_code, l.hue_name
        FROM grind_timer_drafts d
        LEFT JOIN ink_lots l ON l.id = d.lot_id
        WHERE d.kettle_no=?
        ORDER BY d.id DESC
        """,
        (kettle_no,),
    )
    views = []
    for row in rows:
        view = draft_view(row)
        view["lot_code"] = row.get("lot_code")
        view["hue_name"] = row.get("hue_name")
        views.append(view)
    return views


# ---------------------------------------------------------------------------
# 甲路径：分散釜服务的同事务硬闸
# ---------------------------------------------------------------------------

def _audit(conn: sqlite3.Connection, lot_id: int, column: str, actor: str, detail: str, now: str) -> None:
    conn.execute(
        """
        INSERT INTO board_audit(lot_id,from_column,to_column,actor,detail,created_at)
        VALUES(?,?,?,?,?,?)
        """,
        (lot_id, column, column, actor, detail, now),
    )


def start_official_for_kettle(
    db: Database, kettle_no: int, lot_id: int, actor: str = "operator"
) -> dict[str, Any]:
    """甲路径：阀回讯核对与正式钟启动在同一事务；阀断则正式行零增。"""
    with clock_transaction(db) as conn:
        kettle = fetch_one(
            conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)
        )
        lot = fetch_one(conn, "SELECT * FROM ink_lots WHERE id=?", (lot_id,))
        if not kettle or not lot:
            raise ClockNotFound("釜或批次不存在")
        if not kettle["solvent_valve_ok"]:
            # 不写任何正式计时行/标志；事务随异常回滚（此处本就尚未写）。
            raise SolventValveTimerError("溶剂阀反馈中断，禁止开启研磨计时（甲路径：正式计时行零增）")

        now = now_iso()
        official = fetch_one(
            conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (lot_id,)
        )
        if official is None:
            conn.execute(
                """
                INSERT INTO grind_official_clocks(
                    lot_id,kettle_no,state,started_at,banked_seconds,created_at,updated_at
                ) VALUES(?,?, 'running', ?, 0, ?, ?)
                """,
                (lot_id, kettle_no, now, now, now),
            )
        elif official["state"] != "running":
            # 阀正常后恢复一段已冻结的正式钟：沿用原正式行与已落账秒数。
            conn.execute(
                "UPDATE grind_official_clocks SET state='running', started_at=?, updated_at=? WHERE lot_id=?",
                (now, now, lot_id),
            )
        conn.execute(
            "UPDATE ink_lots SET grind_timer_started=1, updated_at=? WHERE id=?",
            (now, lot_id),
        )
        _audit(conn, lot_id, lot["board_column"], actor, "甲路径：阀回讯正常，同事务开启正式研磨计时", now)

    return build_snapshot(db, lot_id)


# ---------------------------------------------------------------------------
# 乙路径：看板开钟 → 阀断只开影子草稿；阀正常则直接正式钟
# ---------------------------------------------------------------------------

def start_board_clock(
    db: Database, lot_id: int, actor: str = "operator"
) -> tuple[dict[str, Any], str]:
    """返回 (快照, clock_kind)；clock_kind 为 ``official`` 或 ``shadow``。"""
    with clock_transaction(db) as conn:
        lot, kettle = load_lot_and_kettle(conn, lot_id)
        if kettle is None:
            raise ClockNotBound(f"批次 {lot_id} 未绑定分散釜，无法核对溶剂阀回讯")
        now = now_iso()

        if kettle["solvent_valve_ok"]:
            official = fetch_one(
                conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (lot_id,)
            )
            if official is None:
                conn.execute(
                    """
                    INSERT INTO grind_official_clocks(
                        lot_id,kettle_no,state,started_at,banked_seconds,created_at,updated_at
                    ) VALUES(?,?, 'running', ?, 0, ?, ?)
                    """,
                    (lot_id, kettle["kettle_no"], now, now, now),
                )
            elif official["state"] != "running":
                conn.execute(
                    "UPDATE grind_official_clocks SET state='running', started_at=?, updated_at=? WHERE lot_id=?",
                    (now, now, lot_id),
                )
            conn.execute(
                "UPDATE ink_lots SET grind_timer_started=1, updated_at=? WHERE id=?",
                (now, lot_id),
            )
            _audit(conn, lot_id, lot["board_column"], actor, "看板开钟：阀回讯正常，开启正式研磨钟", now)
            kind = "official"
        else:
            # 乙路径：阀讯中断，只允许影子草稿。活动草稿每缸唯一（锁 + 部分唯一索引）。
            existing = fetch_one(
                conn,
                """
                SELECT * FROM grind_timer_drafts
                WHERE lot_id=? AND status='active' AND kind='shadow'
                ORDER BY id DESC LIMIT 1
                """,
                (lot_id,),
            )
            if existing is not None:
                conn.execute(
                    "UPDATE grind_timer_drafts SET updated_at=? WHERE id=?",
                    (now, existing["id"]),
                )
                draft_id = existing["id"]
            else:
                cur = conn.execute(
                    """
                    INSERT INTO grind_timer_drafts(
                        lot_id,kettle_no,kind,status,started_at,elapsed_seconds,created_at,updated_at,note
                    ) VALUES(?,?, 'shadow','active',?,0,?,?,?)
                    """,
                    (
                        lot_id,
                        kettle["kettle_no"],
                        now,
                        now,
                        now,
                        "溶剂阀回讯中断：仅开影子计时草稿，草稿秒数不计入正式研磨工时",
                    ),
                )
                draft_id = cur.lastrowid
            _audit(
                conn,
                lot_id,
                lot["board_column"],
                actor,
                f"乙路径：阀回讯中断，开启影子计时草稿 #{draft_id}，看板主秒表保持停止",
                now,
            )
            kind = "shadow"

    return build_snapshot(db, lot_id), kind


# ---------------------------------------------------------------------------
# 误走剔除：把缺陷版本遗留的、阀断后仍计入正式行的秒数 quarantined 到草稿角
# ---------------------------------------------------------------------------

def reconcile_lot(db: Database, lot_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
    info = {"frozen_official_seconds": 0, "quarantined_seconds": 0, "draft_id": None}
    with clock_transaction(db) as conn:
        lot, kettle = load_lot_and_kettle(conn, lot_id)
        official = fetch_one(
            conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (lot_id,)
        )
        if official is not None and kettle is not None:
            now_dt_value = now_dt()
            now = now_iso()
            if official["state"] == "running" and not kettle["solvent_valve_ok"] and official["started_at"]:
                start = parse_iso(official["started_at"])
                uncapped = whole_seconds_between(start, now_dt_value)
                cap_end = now_dt_value
                if kettle.get("valve_feedback_at"):
                    broken_at = parse_iso(kettle["valve_feedback_at"])
                    if broken_at < cap_end:
                        cap_end = broken_at
                valid = whole_seconds_between(start, cap_end) if cap_end > start else 0
                misrun = max(0, uncapped - valid)
                new_banked = int(official.get("banked_seconds") or 0) + valid
                conn.execute(
                    """
                    UPDATE grind_official_clocks
                    SET state='stopped', started_at=NULL, banked_seconds=?, valve_frozen_at=?, updated_at=?
                    WHERE lot_id=?
                    """,
                    (new_banked, now, now, lot_id),
                )
                info["frozen_official_seconds"] = new_banked
                if misrun > 0:
                    cur = conn.execute(
                        """
                        INSERT INTO grind_timer_drafts(
                            lot_id,kettle_no,kind,status,started_at,elapsed_seconds,created_at,updated_at,note
                        ) VALUES(?,?, 'quarantine','quarantined',?,?,?,?,?)
                        """,
                        (
                            lot_id,
                            kettle["kettle_no"],
                            now,
                            misrun,
                            now,
                            now,
                            f"阀讯中断后误走的 {misrun} 秒已从正式钟剔除，仅留存草稿角",
                        ),
                    )
                    info["quarantined_seconds"] = misrun
                    info["draft_id"] = cur.lastrowid
            elif official["state"] == "running" and kettle["solvent_valve_ok"]:
                info["frozen_official_seconds"] = official_elapsed_seconds(official, kettle, now_dt_value)

    return build_snapshot(db, lot_id), info


# ---------------------------------------------------------------------------
# 阀回讯写入：断讯冻结正式钟；恢复时原子升正影子草稿（从零起正式钟）
# ---------------------------------------------------------------------------

def apply_valve_feedback(
    db: Database, kettle_no: int, ok: bool, actor: str = "operator"
) -> tuple[dict[str, Any], dict[str, Any]]:
    transition: dict[str, Any] = {
        "valve_ok": bool(ok),
        "frozen_official_lots": [],
        "promoted_drafts": [],
        "resumed_official_lots": [],
    }
    with clock_transaction(db) as conn:
        kettle = fetch_one(
            conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)
        )
        if not kettle:
            raise ClockNotFound(f"釜 {kettle_no} 不存在")
        now_dt_value = now_dt()
        now = now_dt_value.isoformat(timespec="microseconds")
        conn.execute(
            "UPDATE kettle_units SET solvent_valve_ok=?, valve_feedback_at=? WHERE kettle_no=?",
            (1 if ok else 0, now, kettle_no),
        )

        if not ok:
            # 回讯中断：把仍在 running 的正式钟冻结在断讯瞬间读数，之后不再 accrual。
            running = fetch_all(
                conn,
                "SELECT * FROM grind_official_clocks WHERE kettle_no=? AND state='running'",
                (kettle_no,),
            )
            for official in running:
                segment = 0
                if official.get("started_at"):
                    segment = whole_seconds_between(parse_iso(official["started_at"]), now_dt_value)
                new_banked = int(official.get("banked_seconds") or 0) + segment
                conn.execute(
                    """
                    UPDATE grind_official_clocks
                    SET state='stopped', started_at=NULL, banked_seconds=?, valve_frozen_at=?, updated_at=?
                    WHERE lot_id=?
                    """,
                    (new_banked, now, now, official["lot_id"]),
                )
                transition["frozen_official_lots"].append(official["lot_id"])
                _audit(
                    conn, official["lot_id"], "研磨中", actor,
                    f"溶剂阀回讯中断：正式钟冻结于 {new_banked}s，阀断后秒数不计入", now,
                )
        else:
            # 回讯恢复：活动影子草稿原子升正。草稿秒数冻结留存，正式钟从零另起
            # （若该缸本就有甲路径冻结的正式行，则续走原正式钟；草稿秒仍不并入）。
            drafts = fetch_all(
                conn,
                """
                SELECT * FROM grind_timer_drafts
                WHERE kettle_no=? AND status='active' AND kind='shadow'
                ORDER BY id ASC
                """,
                (kettle_no,),
            )
            for draft in drafts:
                frozen_draft_seconds = draft_elapsed_seconds(draft, now_dt_value)
                conn.execute(
                    """
                    UPDATE grind_timer_drafts
                    SET status='promoted', promoted_at=?, elapsed_seconds=?, updated_at=?
                    WHERE id=?
                    """,
                    (now, frozen_draft_seconds, now, draft["id"]),
                )
                official = fetch_one(
                    conn,
                    "SELECT * FROM grind_official_clocks WHERE lot_id=?",
                    (draft["lot_id"],),
                )
                if official is None:
                    conn.execute(
                        """
                        INSERT INTO grind_official_clocks(
                            lot_id,kettle_no,state,started_at,banked_seconds,valve_frozen_at,created_at,updated_at
                        ) VALUES(?,?, 'running', ?, 0, NULL, ?, ?)
                        """,
                        (draft["lot_id"], kettle_no, now, now, now),
                    )
                elif official["state"] == "stopped":
                    conn.execute(
                        "UPDATE grind_official_clocks SET state='running', started_at=?, updated_at=? WHERE lot_id=?",
                        (now, now, draft["lot_id"]),
                    )
                    transition["resumed_official_lots"].append(draft["lot_id"])
                conn.execute(
                    "UPDATE ink_lots SET grind_timer_started=1, updated_at=? WHERE id=?",
                    (now, draft["lot_id"]),
                )
                transition["promoted_drafts"].append(draft["id"])
                _audit(
                    conn, draft["lot_id"], "研磨中", actor,
                    f"阀回讯恢复：影子草稿 #{draft['id']}（{frozen_draft_seconds}s）原子升正，"
                    "正式钟从零另起，草稿秒数不并入",
                    now,
                )

        kettle_row = fetch_one(
            conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,)
        )

    return kettle_row, transition
