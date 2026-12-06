"""inkgrind-06 · 争用失败测：阀讯中断时两路并发启动计时。

口径：
  * 甲口（分散釜 /api/kettles/{no}/grind-timer）：阀断时两路同时发起，
    必须双双 fail-closed（422），正式计时行零增、无重复正式钟。
  * 乙口（看板 /api/lots/{id}/grind-clock/start）：阀断时两路并发开钟，
    只允许得到同一张活动影子草稿（数据库部分唯一索引兜底），
    正式钟始终不存在/零秒，绝不能两路都“成功”开成正式钟。
  * 阀恢复的升正转换并发触发时，草稿只能被升正一次，正式钟每缸一行、从零起。

修复前本文件必须红灯（钟契约端点尚不存在 / 无事务与唯一约束）。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from backend import sqlite_boot as boot

KETTLE_NO = 1


def _db():
    return boot.get_database()


def _set_valve(client, headers, ok: bool):
    r = client.post(f"/api/kettles/{KETTLE_NO}/valve", headers=headers, json={"ok": ok})
    assert r.status_code == 200, r.text


def _create_lot(client, headers, code: str) -> int:
    r = client.post(
        "/api/lots",
        headers=headers,
        json={"lot_code": code, "hue_name": "争用金", "kettle_no": KETTLE_NO},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _run_duel_two(func):
    """两路在栅栏处同时发起，最大化争用。"""
    barrier = threading.Barrier(2, timeout=15)

    def worker():
        barrier.wait()
        return func()

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(lambda _: worker(), range(2)))


def test_race_01_kettle_dual_start_while_valve_broken_both_rejected(client, auth_headers):
    """争用失败测（甲）：两路同时在阀讯中断时启动正式计时，不得有任何一路成功。"""
    _set_valve(client, auth_headers, False)
    lot_id = _create_lot(client, auth_headers, "IG-F06-RACE-JIA")
    headers = auth_headers

    def strike():
        return client.post(
            f"/api/kettles/{KETTLE_NO}/grind-timer",
            headers=headers,
            params={"lot_id": lot_id},
        )

    responses = _run_duel_two(strike)

    statuses = sorted(r.status_code for r in responses)
    assert statuses == [422, 422], f"阀断双路启动必须双双拒绝，实际 {statuses}: {[r.text for r in responses]}"
    for r in responses:
        assert "溶剂阀" in r.json()["detail"]

    clocks = boot.fetch_all(
        _db().conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (lot_id,)
    )
    assert clocks == [], "争用下不得产生任何正式计时行"
    lot = boot.fetch_one(_db().conn, "SELECT grind_timer_started FROM ink_lots WHERE id=?", (lot_id,))
    assert lot["grind_timer_started"] == 0


def test_race_02_board_dual_start_while_valve_broken_single_shadow_draft(client, auth_headers):
    """争用失败测（乙）：两路并发开看板钟，只能落一张活动影子草稿，正式钟零增。"""
    _set_valve(client, auth_headers, False)
    lot_id = _create_lot(client, auth_headers, "IG-F06-RACE-YI")

    def strike():
        return client.post(f"/api/lots/{lot_id}/grind-clock/start", headers=auth_headers)

    responses = _run_duel_two(strike)

    for r in responses:
        assert r.status_code == 200, f"看板影子开钟应返回 200: {r.status_code} {r.text}"
        body = r.json()
        assert body["clock_kind"] == "shadow"
        assert body["official"]["elapsed_seconds"] == 0
        assert body["official"]["state"] in ("idle", "stopped")
        assert body["board_stopwatch"]["running"] is False

    draft_ids = {r.json()["draft"]["id"] for r in responses}
    assert len(draft_ids) == 1, f"并发不得造出两张草稿，得到 {draft_ids}"

    active = boot.fetch_all(
        _db().conn,
        "SELECT * FROM grind_timer_drafts WHERE lot_id=? AND status='active'",
        (lot_id,),
    )
    assert len(active) == 1, f"活动影子草稿必须唯一，实际 {len(active)}"
    official = boot.fetch_all(
        _db().conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (lot_id,)
    )
    assert official == [], "阀断争用期间不得出现正式钟行"

    snap = client.get(f"/api/lots/{lot_id}/grind-clock", headers=auth_headers).json()
    assert snap["board_stopwatch"]["elapsed_seconds"] == 0


def test_race_03_concurrent_valve_recovery_promotes_draft_exactly_once(client, auth_headers):
    """恢复信号并发到达时，原子升正只生效一次：正式钟每缸一行、banked 为 0。"""
    _set_valve(client, auth_headers, False)
    lot_id = _create_lot(client, auth_headers, "IG-F06-RACE-PROMO")
    started = client.post(f"/api/lots/{lot_id}/grind-clock/start", headers=auth_headers)
    assert started.status_code == 200
    draft_id = started.json()["draft"]["id"]

    def recover():
        return client.post(f"/api/kettles/{KETTLE_NO}/valve", headers=auth_headers, json={"ok": True})

    responses = _run_duel_two(recover)
    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]

    drafts = boot.fetch_all(_db().conn, "SELECT * FROM grind_timer_drafts WHERE id=?", (draft_id,))
    assert len(drafts) == 1 and drafts[0]["status"] == "promoted"

    clocks = boot.fetch_all(
        _db().conn, "SELECT * FROM grind_official_clocks WHERE lot_id=?", (lot_id,)
    )
    assert len(clocks) == 1, "正式钟每缸只能有一行"
    assert clocks[0]["state"] == "running"
    assert int(clocks[0]["banked_seconds"]) == 0

    snap = client.get(f"/api/lots/{lot_id}/grind-clock", headers=auth_headers).json()
    assert snap["valve_ok"] is True
    assert snap["official"]["elapsed_seconds"] == 0
