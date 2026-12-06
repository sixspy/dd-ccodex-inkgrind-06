"""inkgrind-06 · 乙路径：研磨看板秒表 + 影子计时草稿。

口径（编号 inkgrind-06）：
  阀讯中断时，看板主秒表不许走；只允许在分散釜页边缘开一个「影子计时草稿」。
  两套钟不得混用：草稿秒数不能中途加进正式钟。
  阀回讯恢复后，草稿原子升正为正式钟——但正式钟从零另起，不接草稿秒数。
  若主秒表已经误走，误走秒数必须从正式行剔除，只留在草稿角。

另含五页核对中的跨服务断言：
  调度队列不得因秒表走动把这缸排进去；色样实验室不得带着空计时做比对。

本文件在修复前必须整体红灯。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from backend import sqlite_boot as boot

KETTLE_NO = 1
AMBER_LOT_ID = 1


def _db():
    return boot.get_database()


def _set_valve(client, headers, ok: bool):
    r = client.post(f"/api/kettles/{KETTLE_NO}/valve", headers=headers, json={"ok": ok})
    assert r.status_code == 200, r.text
    return r.json()


def _clock(client, headers, lot_id: int) -> dict:
    r = client.get(f"/api/lots/{lot_id}/grind-clock", headers=headers)
    assert r.status_code == 200, f"看板钟契约缺失: {r.status_code} {r.text}"
    return r.json()


def _start_board_clock(client, headers, lot_id: int) -> dict:
    r = client.post(f"/api/lots/{lot_id}/grind-clock/start", headers=headers)
    assert r.status_code == 200, f"看板开钟失败: {r.status_code} {r.text}"
    return r.json()


def test_yi_01_board_main_stopwatch_stays_stopped_while_valve_broken(client, auth_headers):
    """失败测乙：阀断后研磨看板主秒表不得继续往上走。"""
    _set_valve(client, auth_headers, False)

    snap = _clock(client, auth_headers, AMBER_LOT_ID)
    assert snap["valve_ok"] is False
    assert snap["valve_pointer"] == "closed"
    assert snap["board_stopwatch"]["running"] is False
    assert snap["board_stopwatch"]["elapsed_seconds"] == 0
    assert snap["official"]["elapsed_seconds"] == 0

    time.sleep(1.2)
    again = _clock(client, auth_headers, AMBER_LOT_ID)
    assert again["board_stopwatch"]["elapsed_seconds"] == 0, (
        f"阀断期间看板主秒表误走: {again['board_stopwatch']['elapsed_seconds']}s"
    )
    assert again["official"]["elapsed_seconds"] == 0


def test_yi_02_broken_valve_board_start_only_opens_shadow_draft(client, auth_headers):
    """阀断时看板开钟 → 只开影子草稿；草稿自己走秒，主秒表仍停；重复开不产生第二张草稿。"""
    _set_valve(client, auth_headers, False)

    started = _start_board_clock(client, auth_headers, AMBER_LOT_ID)
    assert started["clock_kind"] == "shadow"
    draft = started["draft"]
    assert draft is not None and draft["status"] == "active" and draft["kind"] == "shadow"
    assert started["official"]["state"] in ("idle", "stopped")
    assert started["official"]["elapsed_seconds"] == 0
    assert started["board_stopwatch"]["running"] is False
    draft_id = draft["id"]

    time.sleep(1.2)
    snap = _clock(client, auth_headers, AMBER_LOT_ID)
    # 草稿角的钟可以走（它是影子钟，单独搁着）。
    assert snap["draft"] is not None and snap["draft"]["id"] == draft_id
    assert snap["draft"]["elapsed_seconds"] >= 1, "影子草稿应当独立计时"
    # 主秒表/正式钟一丝不动。
    assert snap["board_stopwatch"]["elapsed_seconds"] == 0
    assert snap["official"]["elapsed_seconds"] == 0

    # 重复点击开钟：幂等回到同一张活动草稿，不得造第二张。
    again = _start_board_clock(client, auth_headers, AMBER_LOT_ID)
    assert again["draft"]["id"] == draft_id

    drafts = client.get(f"/api/kettles/{KETTLE_NO}/grind-drafts", headers=auth_headers)
    assert drafts.status_code == 200, drafts.text
    active = [d for d in drafts.json()["drafts"] if d["lot_id"] == AMBER_LOT_ID and d["status"] == "active"]
    assert len(active) == 1
    assert active[0]["id"] == draft_id


def test_yi_03_recovery_promotes_draft_atomically_to_fresh_official_zero(client, auth_headers):
    """回讯恢复 → 草稿原子升正；正式钟从零起，草稿秒数不接在后面；草稿秒数单独留存。"""
    _set_valve(client, auth_headers, False)
    started = _start_board_clock(client, auth_headers, AMBER_LOT_ID)
    draft_id = started["draft"]["id"]

    # 让草稿空转一段（题面：琥珀金若已空转一段，空转秒数不算研磨工时）。
    time.sleep(1.3)
    before = _clock(client, auth_headers, AMBER_LOT_ID)
    draft_seconds = before["draft"]["elapsed_seconds"]
    assert draft_seconds >= 1

    # 阀回讯恢复：同一事务内完成升正。
    rec = _set_valve(client, auth_headers, True)
    promoted_ids = rec.get("clock_transition", {}).get("promoted_drafts", [])
    assert draft_id in promoted_ids

    snap = _clock(client, auth_headers, AMBER_LOT_ID)
    assert snap["valve_ok"] is True
    assert snap["valve_pointer"] == "open"
    # 正式钟是从零另起的新钟。
    assert snap["official"]["state"] == "running"
    assert int(snap["official"]["banked_seconds"]) == 0
    assert snap["official"]["elapsed_seconds"] == 0, (
        f"升正后正式钟必须从零起，却读出 {snap['official']['elapsed_seconds']}s（疑似接入草稿秒）"
    )
    assert snap["board_stopwatch"]["running"] is True
    assert snap["board_stopwatch"]["elapsed_seconds"] == 0
    # 草稿已升正并冻结留存自己的秒数，没有被删掉、也没有并入正式行。
    assert snap["draft"] is None or snap["draft"]["status"] != "active"
    drafts = client.get(f"/api/kettles/{KETTLE_NO}/grind-drafts", headers=auth_headers).json()["drafts"]
    promoted = next(d for d in drafts if d["id"] == draft_id)
    assert promoted["status"] == "promoted"
    assert promoted["elapsed_seconds"] >= draft_seconds

    # 新正式钟随后自己走秒；走 1.2s 后也只可能是 1~2s，绝不含草稿那一段。
    time.sleep(1.2)
    after = _clock(client, auth_headers, AMBER_LOT_ID)
    assert 1 <= after["official"]["elapsed_seconds"] <= 2
    assert int(after["official"]["banked_seconds"]) == 0

    row = boot.fetch_one(_db().conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (AMBER_LOT_ID,))
    assert row is not None and int(row["banked_seconds"]) == 0


def test_yi_04_misrun_seconds_purged_from_official_into_draft_corner(client, auth_headers):
    """主秒表已误走（legacy 运行行 + 阀断后仍在跳）：对账后正式钟停在断讯读数，
    误走秒数从正式行剔除，只进草稿角。"""
    _set_valve(client, auth_headers, False)
    now = datetime.now(timezone.utc)
    # 模拟缺陷版本写下的正式钟：10 秒前起跑且一直 running；阀回讯 2 秒前才断。
    boot.execute(
        _db().conn,
        """
        INSERT INTO grind_official_clocks(
            lot_id,kettle_no,state,started_at,banked_seconds,created_at,updated_at
        ) VALUES(?,?, 'running', ?, 0, ?, ?)
        """,
        (
            AMBER_LOT_ID,
            KETTLE_NO,
            (now - timedelta(seconds=10)).isoformat(),
            now.isoformat(),
            now.isoformat(),
        ),
    )
    boot.execute(
        _db().conn,
        "UPDATE kettle_units SET valve_feedback_at=? WHERE kettle_no=?",
        ((now - timedelta(seconds=2)).isoformat(), KETTLE_NO),
    )
    _db().conn.commit()

    rec = client.post(
        f"/api/lots/{AMBER_LOT_ID}/grind-clock/reconcile", headers=auth_headers
    )
    assert rec.status_code == 200, rec.text
    info = rec.json()["reconciled"]
    # 断讯前有效约 8s 留在正式钟；断讯后误走约 2s 剔除到草稿。
    assert 6 <= info["frozen_official_seconds"] <= 9, info
    assert 1 <= info["quarantined_seconds"] <= 4, info

    snap = _clock(client, auth_headers, AMBER_LOT_ID)
    assert snap["official"]["state"] == "stopped"
    assert 6 <= snap["official"]["elapsed_seconds"] <= 9
    assert snap["board_stopwatch"]["running"] is False
    q = snap["draft"]
    assert q is not None and q["kind"] == "quarantine"
    assert 1 <= q["elapsed_seconds"] <= 4

    # 对账后再等：正式钟读数不再跳。
    frozen = snap["official"]["elapsed_seconds"]
    time.sleep(1.1)
    snap2 = _clock(client, auth_headers, AMBER_LOT_ID)
    assert snap2["official"]["elapsed_seconds"] == frozen

    row = boot.fetch_one(_db().conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (AMBER_LOT_ID,))
    assert row["state"] == "stopped" and row["started_at"] is None
    assert int(row["banked_seconds"]) == frozen


def test_yi_05_dispatch_queue_and_color_lab_do_not_carry_phantom_clock(client, auth_headers):
    """第三/四页核对：秒表/草稿走动不得把琥珀金排进调度队列；色样比对不得带着空计时落工时。"""
    _set_valve(client, auth_headers, False)
    _start_board_clock(client, auth_headers, AMBER_LOT_ID)
    time.sleep(1.1)

    queue = client.get("/api/dispatch/queue", headers=auth_headers)
    assert queue.status_code == 200
    assert all(item["lot_id"] != AMBER_LOT_ID for item in queue.json()["queue"]), (
        "研磨中且阀断的缸不得因秒表走动进入调度队列"
    )

    # 色样实验室对琥珀金做一次合格比对（参照色卡琥珀金 L72 a8 b48）。
    sw = client.post(
        "/api/lab/swatch",
        headers=auth_headers,
        json={
            "lot_id": AMBER_LOT_ID,
            "target_l": 72.0, "target_a": 8.0, "target_b": 48.0,
            "measured_l": 72.1, "measured_a": 8.0, "measured_b": 47.9,
        },
    )
    assert sw.status_code == 200, sw.text
    assert sw.json()["approved"] is True

    # 比对之后：正式钟仍零增，影子草稿秒数仍只在草稿里，实验室没有写任何研磨工时。
    snap = _clock(client, auth_headers, AMBER_LOT_ID)
    assert snap["official"]["elapsed_seconds"] == 0
    assert snap["official"]["state"] in ("idle", "stopped")
    assert snap["draft"] is not None and snap["draft"]["status"] == "active"

    queue2 = client.get("/api/dispatch/queue", headers=auth_headers)
    assert all(item["lot_id"] != AMBER_LOT_ID for item in queue2.json()["queue"])


def test_yi_06_viscosity_and_wash_lamps_never_drive_board_clock(client, auth_headers):
    """三盏灯分开看：粘度在线合格、清洗完成，都不能让阀断时的看板主秒表点亮。"""
    client.post(
        "/api/viscosity/reading",
        headers=auth_headers,
        json={"lot_id": AMBER_LOT_ID, "reading_cp": 30.0, "instrument_online": True},
    )
    client.post("/api/wash/complete", headers=auth_headers,
                json={"kettle_no": KETTLE_NO, "passed": True})
    _set_valve(client, auth_headers, False)

    snap = _clock(client, auth_headers, AMBER_LOT_ID)
    assert snap["lamps"]["solvent_valve_ok"] is False
    assert snap["lamps"]["wash_complete"] is True
    assert snap["lamps"]["viscosity_pass"] is True
    assert snap["board_stopwatch"]["running"] is False
    assert snap["board_stopwatch"]["elapsed_seconds"] == 0
