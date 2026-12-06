#!/usr/bin/env python3
"""inkgrind-06 · 并发双请求对决脚本：race_ig_f06_valve_duel.py

场景：一号釜（分散釜甲）溶剂阀回讯中断，琥珀金（IG-2401-A, lot_id=1）
的研磨秒表不得往前走。

本脚本按题面规定的「五页核对顺序」对**正在运行的服务**发真实 HTTP 请求：
  ① 分散釜页：先确认阀回讯确实是断的（同时把清洗灯/粘度灯弄绿，证明三盏灯分立）；
  ② 研磨看板页：双路同时发起两笔计时（栅栏对齐），阀不回讯则两路都必须
     fail-closed；看板主秒表保持停；乙路径只在草稿角开影子草稿；
  ③ 调度队列：这缸不得因秒表走动被排进队列；
  ④ 色样实验室：不得带着空计时去做比对、不得写研磨工时；
  ⑤ 登录页：确认操作身份是「研磨员一号 mixer01」的真实会话，而非借来的会话。
收口：阀回讯恢复 → 影子草稿原子升正为从零起的正式钟，草稿秒数不接在后面。

用法：
  python3 race_ig_f06_valve_duel.py --base-url http://127.0.0.1:13511
退出码 0 表示全部不变量成立，非 0 表示有红灯未消除。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

KETTLE_NO = 1
AMBER_LOT_ID = 1
VALID_USER = ("mixer01", "mixer01")


@dataclass
class Report:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((name, bool(ok), detail))
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
        return bool(ok)

    @property
    def all_ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)


def http_call(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    token: str | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    url = base_url.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return exc.code, {"detail": raw}


def login(base_url: str, username: str, password: str) -> dict[str, Any]:
    status, body = http_call(base_url, "POST", "/api/auth/login",
                             {"username": username, "password": password})
    if status != 200:
        raise SystemExit(f"登录失败 HTTP {status}: {body}")
    return body


def duel_two_starts(base_url: str, token: str, lot_id: int) -> list[tuple[int, Any]]:
    """两路在栅栏处同时发起甲口正式计时。"""
    barrier = threading.Barrier(2, timeout=20)
    results: list[tuple[int, Any] | None] = [None, None]

    def strike(idx: int) -> None:
        barrier.wait()
        results[idx] = http_call(
            base_url,
            "POST",
            f"/api/kettles/{KETTLE_NO}/grind-timer?lot_id={lot_id}",
            token=token,
        )

    threads = [threading.Thread(target=strike, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return [r for r in results if r is not None]


def main() -> int:
    parser = argparse.ArgumentParser(description="inkgrind-06 阀讯中断双路计时对决")
    parser.add_argument("--base-url", default="http://127.0.0.1:13511")
    parser.add_argument("--username", default=VALID_USER[0])
    parser.add_argument("--password", default=VALID_USER[1])
    parser.add_argument("--lot-id", type=int, default=AMBER_LOT_ID)
    parser.add_argument("--observe-seconds", type=float, default=2.0)
    args = parser.parse_args()

    rep = Report()
    print(f"=== inkgrind-06 race_ig_f06_valve_duel @ {args.base_url} "
          f"釜{KETTLE_NO} 缸{args.lot_id}（琥珀金）===\n")

    # 机械登录拿令牌（身份核对放在第⑤步按规定顺序做）。
    login_body = login(args.base_url, args.username, args.password)
    token = login_body["token"]
    actor = login_body.get("user", {})
    print(f"[机械登录] token 已获取，登录响应身份={actor.get('display_name')} "
          f"({actor.get('username')})\n")

    # ---- ① 分散釜页：先看阀回讯是不是断的 ---------------------------------
    print("── ① 分散釜页：阀回讯 / 清洗灯 / 粘度灯 三盏分开看 ──")
    st, kettles_body = http_call(args.base_url, "GET", "/api/kettles", token=token)
    k1 = next((k for k in kettles_body.get("kettles", []) if k["kettle_no"] == KETTLE_NO), None)
    rep.check("分散釜接口可读", st == 200 and k1 is not None, f"HTTP {st}")

    st, valve_body = http_call(args.base_url, "POST", f"/api/kettles/{KETTLE_NO}/valve",
                               {"ok": False}, token=token)
    valve_k = (valve_body or {}).get("kettle", {})
    rep.check("把溶剂阀回讯打成中断", st == 200 and valve_k.get("solvent_valve_ok") is False,
              f"HTTP {st} solvent_valve_ok={valve_k.get('solvent_valve_ok')}")

    # 另外两盏灯刻意弄绿：粘度合格在线、清洗完成。
    st, visc = http_call(args.base_url, "POST", "/api/viscosity/reading",
                         {"lot_id": args.lot_id, "reading_cp": 28.0, "instrument_online": True},
                         token=token)
    rep.check("粘度台正常（28cP 在线）", st == 200 and visc.get("viscosity_pass") is True,
              f"HTTP {st} viscosity_pass={visc.get('viscosity_pass')}")
    st, wash = http_call(args.base_url, "POST", "/api/wash/complete",
                         {"kettle_no": KETTLE_NO, "passed": True}, token=token)
    rep.check("清洗灯亮（清洗完成）", st == 200 and wash.get("wash_complete") is True,
              f"HTTP {st} wash_complete={wash.get('wash_complete')}")

    st, kdetail = http_call(args.base_url, "GET", f"/api/kettles/{KETTLE_NO}", token=token)
    kv = kdetail.get("kettle", {})
    print(f"    三灯现状：溶剂阀回讯={kv.get('solvent_valve_ok')}（必须为断）｜"
          f"清洗灯={kv.get('wash_complete')}（亮）｜粘度判定=True（绿）")
    rep.check("只有阀回讯是断的，另两盏灯为绿",
              kv.get("solvent_valve_ok") is False and kv.get("wash_complete") is True)

    # ---- ② 研磨看板页：双路对决 + 主秒表冻结 + 影子草稿 -------------------
    print("\n── ② 研磨看板页：双路同时启动两笔计时（阀不回讯，秒表不许走）──")
    duel = duel_two_starts(args.base_url, token, args.lot_id)
    for i, (status, body) in enumerate(duel, start=1):
        detail = (body or {}).get("detail", body)
        print(f"     duel 第{i}路 -> HTTP {status}: {detail}")
    rep.check("两路并发甲口启动均被拒绝（422）",
              sorted(s for s, _ in duel) == [422, 422],
              f"statuses={[s for s, _ in duel]}")
    rep.check("拒绝原因明确指向溶剂阀回讯",
              all("溶剂阀" in str((b or {}).get("detail", "")) for _, b in duel))

    st, clock0 = http_call(args.base_url, "GET", f"/api/lots/{args.lot_id}/grind-clock", token=token)
    rep.check("看板钟快照可读", st == 200, f"HTTP {st}")
    rep.check("阀位指针停在关闭", clock0.get("valve_pointer") == "closed",
              f"valve_pointer={clock0.get('valve_pointer')}")
    rep.check("看板主秒表未点亮（running=False, 0s）",
              clock0.get("board_stopwatch", {}).get("running") is False
              and clock0.get("board_stopwatch", {}).get("elapsed_seconds") == 0,
              str(clock0.get("board_stopwatch")))

    time.sleep(1.2)
    _, clock_tick = http_call(args.base_url, "GET", f"/api/lots/{args.lot_id}/grind-clock", token=token)
    main_after_wait = clock_tick.get("board_stopwatch", {}).get("elapsed_seconds")
    rep.check("等待 1.2s 后主秒表数字不跳", main_after_wait == 0,
              f"main elapsed={main_after_wait}")

    st, board_start = http_call(args.base_url, "POST",
                                f"/api/lots/{args.lot_id}/grind-clock/start", token=token)
    rep.check("看板开钟走乙路径只开影子草稿",
              st == 200 and board_start.get("clock_kind") == "shadow"
              and (board_start.get("draft") or {}).get("status") == "active",
              f"HTTP {st} clock_kind={board_start.get('clock_kind')}")
    draft = board_start.get("draft") or {}
    draft_id = draft.get("id")

    time.sleep(args.observe_seconds)
    _, clock_draft = http_call(args.base_url, "GET", f"/api/lots/{args.lot_id}/grind-clock", token=token)
    d_now = clock_draft.get("draft") or {}
    main_during_draft = clock_draft.get("board_stopwatch", {}).get("elapsed_seconds")
    print(f"    草稿角影子钟 #{draft_id} 读数={d_now.get('elapsed_seconds')}s（可走）；"
          f"看板主秒表={main_during_draft}s（必须停）")
    rep.check("影子草稿独立走秒", int(d_now.get("elapsed_seconds") or 0) >= 1,
              f"draft elapsed={d_now.get('elapsed_seconds')}")
    rep.check("草稿期间看板主秒表仍为 0（两钟不混用）", main_during_draft == 0,
              f"main={main_during_draft}")

    st, drafts_body = http_call(args.base_url, "GET",
                                f"/api/kettles/{KETTLE_NO}/grind-drafts", token=token)
    rep.check("分散釜页草稿角能读到该草稿",
              st == 200 and any(d.get("id") == draft_id for d in drafts_body.get("drafts", [])),
              f"HTTP {st}")

    # ---- ③ 调度队列：不得因秒表走动排进队列 -------------------------------
    print("\n── ③ 调度队列核对 ──")
    st, queue_body = http_call(args.base_url, "GET", "/api/dispatch/queue", token=token)
    queued_ids = [item.get("lot_id") for item in queue_body.get("queue", [])]
    rep.check("琥珀金未因秒表走动进入调度队列",
              st == 200 and args.lot_id not in queued_ids, f"queue lot_ids={queued_ids}")

    # ---- ④ 色样实验室：不带空计时做比对 -----------------------------------
    print("\n── ④ 色样实验室核对 ──")
    st, swatch = http_call(
        args.base_url, "POST", "/api/lab/swatch",
        {"lot_id": args.lot_id,
         "target_l": 72.0, "target_a": 8.0, "target_b": 48.0,
         "measured_l": 72.1, "measured_a": 8.0, "measured_b": 47.9},
        token=token,
    )
    rep.check("色样比对正常完成且通过", st == 200 and swatch.get("approved") is True,
              f"HTTP {st} delta_e={swatch.get('delta_e')}")
    _, clock_lab = http_call(args.base_url, "GET", f"/api/lots/{args.lot_id}/grind-clock", token=token)
    rep.check("比对后正式钟仍零增、草稿仍独立",
              clock_lab.get("official", {}).get("elapsed_seconds") == 0
              and (clock_lab.get("draft") or {}).get("id") == draft_id
              and (clock_lab.get("draft") or {}).get("status") == "active",
              f"official={clock_lab.get('official')}")
    _, queue_after = http_call(args.base_url, "GET", "/api/dispatch/queue", token=token)
    rep.check("比对移栏后仍未进调度队列",
              args.lot_id not in [i.get("lot_id") for i in queue_after.get("queue", [])])

    # ---- ⑤ 登录页：操作的是研磨员一号，不是借来的会话 ----------------------
    print("\n── ⑤ 登录页 / 会话身份核对 ──")
    relogin = login(args.base_url, args.username, args.password)
    u = relogin.get("user", {})
    rep.check("登录账号是 mixer01 / 研磨员一号",
              u.get("username") == "mixer01" and u.get("display_name") == "研磨员一号",
              f"user={u}")
    st, me = http_call(args.base_url, "GET", "/api/auth/me", token=relogin["token"])
    rep.check("/api/auth/me 回显研磨员一号",
              st == 200 and me.get("display_name") == "研磨员一号", f"HTTP {st} {me}")
    st, _ = http_call(args.base_url, "GET", "/api/board", token="borrowed-or-forged-token")
    rep.check("借来/伪造会话被拒（401）", st == 401, f"HTTP {st}")

    # ---- 收口：阀回讯恢复 → 原子升正，正式钟从零起，草稿秒不接后面 ----------
    print("\n── 收口：阀回讯恢复 → 草稿原子升正为从零起的正式钟 ──")
    st, recover = http_call(args.base_url, "POST", f"/api/kettles/{KETTLE_NO}/valve",
                            {"ok": True}, token=token)
    transition = (recover or {}).get("clock_transition", {})
    rep.check("恢复事务把影子草稿原子升正",
              st == 200 and draft_id in transition.get("promoted_drafts", []),
              f"promoted_drafts={transition.get('promoted_drafts')}")

    _, promoted_clock = http_call(args.base_url, "GET", f"/api/lots/{args.lot_id}/grind-clock", token=token)
    off = promoted_clock.get("official", {})
    rep.check("升正后正式钟 running 且从零（banked=0, elapsed=0）",
              promoted_clock.get("valve_ok") is True and off.get("state") == "running"
              and int(off.get("banked_seconds") or 0) == 0
              and int(off.get("elapsed_seconds") or 0) == 0,
              f"official={off}")
    promoted_draft = next((d for d in promoted_clock.get("drafts", []) if d.get("id") == draft_id), {})
    rep.check("草稿秒数冻结留存为 promoted（未并入正式钟）",
              promoted_draft.get("status") == "promoted"
              and int(promoted_draft.get("elapsed_seconds") or 0) >= 1,
              f"draft={promoted_draft}")

    time.sleep(1.2)
    _, running_clock = http_call(args.base_url, "GET", f"/api/lots/{args.lot_id}/grind-clock", token=token)
    off2 = running_clock.get("official", {})
    rep.check("新正式钟自己走秒（1~3s）且 banked 仍为 0（不含草稿秒）",
              off2.get("state") == "running" and int(off2.get("banked_seconds") or 0) == 0
              and 1 <= int(off2.get("elapsed_seconds") or 0) <= 3,
              f"official={off2}")

    # ---- 总结 ---------------------------------------------------------------
    print("\n=== 对决结果 ===")
    passed = sum(1 for _, ok, _ in rep.checks if ok)
    print(f"通过 {passed}/{len(rep.checks)} 项不变量")
    if rep.all_ok:
        print("VERDICT: GREEN — 阀不回讯，秒表不走；草稿单独搁置；恢复后正式钟从零另起。")
        return 0
    print("VERDICT: RED — 仍有不变量被破坏，见上面 [FAIL] 行。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
