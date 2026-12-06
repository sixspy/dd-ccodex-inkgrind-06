"""inkgrind-06 · 甲路径：溶剂阀反馈断 → 分散釜服务同事务硬闸。

主链路口径（编号 inkgrind-06）：
  「溶剂阀反馈断禁开研磨计时」。

甲路径要求：
  1. 研磨计时启动与溶剂阀回讯核对落在同一个数据库事务里；
  2. 回讯中断（solvent_valve_ok=0）时，分散釜服务必须拒绝开正式计时，
     正式计时行零增（无 grind_official_clocks 运行行 / 正式秒数为 0 /
     ink_lots.grind_timer_started 不被置 1）；
  3. 粘度正常、清洗灯亮都不能代替阀回讯——三盏灯分开看；
  4. 阀回讯正常时甲口必须能开正式钟且秒数真实往前走（防止一刀切假绿）；
  5. 登录身份必须是研磨员一号 mixer01，而不是借来的会话。

本文件在修复前必须整体红灯（新钟契约/同事务正式行尚不存在）。
"""

from __future__ import annotations

import time

import pytest

from backend import sqlite_boot as boot

KETTLE_NO = 1
AMBER_LOT_ID = 1  # fixtures/seed_board.json：IG-2401-A 琥珀金，种子里 grind_timer_started=1


def _db():
    return boot.get_database()


def _set_valve(client, headers, ok: bool) -> dict:
    r = client.post(f"/api/kettles/{KETTLE_NO}/valve", headers=headers, json={"ok": ok})
    assert r.status_code == 200, r.text
    return r.json()["kettle"]


def _create_lot(client, headers, code: str) -> int:
    r = client.post(
        "/api/lots",
        headers=headers,
        json={"lot_code": code, "hue_name": "甲路径金", "kettle_no": KETTLE_NO},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _official_row(lot_id: int) -> dict | None:
    return boot.fetch_one(
        _db().conn,
        "SELECT * FROM grind_official_clocks WHERE lot_id=?",
        (lot_id,),
    )


def test_jia_01_valve_broken_kettle_start_rejected_and_official_row_zero(client, auth_headers):
    """阀断 + 粘度灯绿 + 清洗灯绿：甲口仍必须 422，正式计时行零增。"""
    # 先把另外两盏灯弄绿，证明它们救不了阀闸（假绿陷阱的来源）。
    client.post(
        "/api/viscosity/reading",
        headers=auth_headers,
        json={"lot_id": AMBER_LOT_ID, "reading_cp": 28.0, "instrument_online": True},
    )
    client.post("/api/wash/complete", headers=auth_headers,
                json={"kettle_no": KETTLE_NO, "passed": True})
    kettle = _set_valve(client, auth_headers, False)
    assert kettle["solvent_valve_ok"] is False
    assert kettle["wash_complete"] is True  # 清洗灯亮着

    lot_id = _create_lot(client, auth_headers, "IG-F06-JIA-01")
    lot = boot.fetch_one(_db().conn, "SELECT grind_timer_started FROM ink_lots WHERE id=?", (lot_id,))
    assert lot["grind_timer_started"] == 0

    r = client.post(
        f"/api/kettles/{KETTLE_NO}/grind-timer",
        headers=auth_headers,
        params={"lot_id": lot_id},
    )
    assert r.status_code == 422, f"阀讯中断必须禁开正式计时，实际 {r.status_code}: {r.text}"
    assert "溶剂阀" in r.json()["detail"]

    # 看板权威钟快照契约：正式钟必须是零/未启动。
    clock = client.get(f"/api/lots/{lot_id}/grind-clock", headers=auth_headers)
    assert clock.status_code == 200, f"研磨看板钟契约缺失: {clock.status_code} {clock.text}"
    snap = clock.json()
    assert snap["valve_ok"] is False
    assert snap["valve_pointer"] == "closed"
    assert snap["official"]["state"] in ("idle", "stopped")
    assert snap["official"]["elapsed_seconds"] == 0
    assert snap["board_stopwatch"]["running"] is False
    assert snap["board_stopwatch"]["elapsed_seconds"] == 0

    # 正式计时行零增：没有任何正式钟行，或行内没有累积秒。
    row = _official_row(lot_id)
    assert row is None or (row["state"] in ("idle", "stopped") and int(row["banked_seconds"]) == 0)
    lot_after = boot.fetch_one(
        _db().conn, "SELECT grind_timer_started FROM ink_lots WHERE id=?", (lot_id,)
    )
    assert lot_after["grind_timer_started"] == 0


def test_jia_02_valve_ok_kettle_start_opens_official_clock_and_ticks(client, auth_headers):
    """正向对照：阀回讯正常时甲口开正式钟，秒数必须真实往前走（防一刀切）。"""
    _set_valve(client, auth_headers, True)
    lot_id = _create_lot(client, auth_headers, "IG-F06-JIA-02")

    r = client.post(
        f"/api/kettles/{KETTLE_NO}/grind-timer",
        headers=auth_headers,
        params={"lot_id": lot_id},
    )
    assert r.status_code == 200, r.text
    assert r.json()["grind_timer_started"] is True

    snap0 = client.get(f"/api/lots/{lot_id}/grind-clock", headers=auth_headers).json()
    assert snap0["official"]["state"] == "running"
    assert snap0["board_stopwatch"]["running"] is True

    time.sleep(1.15)
    snap1 = client.get(f"/api/lots/{lot_id}/grind-clock", headers=auth_headers).json()
    assert snap1["official"]["elapsed_seconds"] >= 1, "阀正常时正式钟应当走秒"
    assert snap1["board_stopwatch"]["elapsed_seconds"] >= 1

    # 阀讯中断瞬间，正式钟冻结在当前读数；之后不再跳。
    frozen = snap1["official"]["elapsed_seconds"]
    _set_valve(client, auth_headers, False)
    time.sleep(1.15)
    snap2 = client.get(f"/api/lots/{lot_id}/grind-clock", headers=auth_headers).json()
    assert snap2["valve_ok"] is False
    assert snap2["official"]["state"] == "stopped"
    assert snap2["official"]["elapsed_seconds"] == frozen, (
        f"阀断后正式钟必须停在断讯读数 {frozen}，实际 {snap2['official']['elapsed_seconds']}"
    )
    assert snap2["board_stopwatch"]["running"] is False


def test_jia_03_seed_amber_gold_already_clicked_still_zero_official_when_valve_broken(
    client, auth_headers
):
    """种子琥珀金计时已被点开（grind_timer_started=1）；阀打成中断后，
    甲口不得再写正式计时，权威正式行不得有正秒增。"""
    kettle = _set_valve(client, auth_headers, False)
    assert kettle["kettle_no"] == AMBER_LOT_ID or kettle["kettle_no"] == KETTLE_NO

    r = client.post(
        f"/api/kettles/{KETTLE_NO}/grind-timer",
        headers=auth_headers,
        params={"lot_id": AMBER_LOT_ID},
    )
    assert r.status_code == 422
    assert "溶剂阀" in r.json()["detail"]

    snap = client.get(f"/api/lots/{AMBER_LOT_ID}/grind-clock", headers=auth_headers)
    assert snap.status_code == 200
    body = snap.json()
    assert body["valve_ok"] is False
    assert body["official"]["elapsed_seconds"] == 0
    assert body["board_stopwatch"]["elapsed_seconds"] == 0
    row = _official_row(AMBER_LOT_ID)
    assert row is None or int(row["banked_seconds"]) == 0


def test_jia_04_gate_consults_only_valve_feedback_not_wash_or_viscosity():
    """单元口径：闸函数只认 solvent_valve_ok；清洗/粘度状态不得参与阀判定。"""
    from backend.cut_stubs.solvent_valve_grind_timer import (
        SolventValveTimerError,
        assert_valve_before_grind_timer,
    )

    with pytest.raises(SolventValveTimerError):
        assert_valve_before_grind_timer(
            {
                "solvent_valve_ok": False,
                "wash_complete": True,      # 清洗灯亮
                "viscosity_pass": True,    # 粘度正常
                "instrument_online": True,
                "aligned": True,
            }
        )
    # 阀回讯正常时，即使其它灯有问题也不应由本闸拦截（其它裁切口各管各的）。
    assert_valve_before_grind_timer(
        {"solvent_valve_ok": True, "wash_complete": False, "viscosity_pass": False}
    )


def test_jia_05_login_is_grinder_one_with_real_session(client):
    """第五页（登录页）核对：操作的是研磨员一号 mixer01 的真实会话。"""
    r = client.post("/api/auth/login", json={"username": "mixer01", "password": "mixer01"})
    assert r.status_code == 200
    user = r.json()["user"]
    assert user["username"] == "mixer01"
    assert user["display_name"] == "研磨员一号"
    token = r.json()["token"]

    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["display_name"] == "研磨员一号"

    # 借来/伪造的会话不得通过。
    bogus = client.get("/api/board", headers={"Authorization": "Bearer borrowed-session-token"})
    assert bogus.status_code == 401
