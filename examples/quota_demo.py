#!/usr/bin/env python3
"""配料台中心账演练：全部离线、仅标准库。

依次演示：签发上限、回放证实耗用、重复回放去重、未证实挂账、退券释放、
复位批号区分、断线/暂停、可复算。题面演练账在最后一幕。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fwstack.quota import run_scenario, recompute


def hr(title: str) -> None:
    print("\n" + "=" * 76)
    print(title)
    print("=" * 76)


def show(led, trace) -> None:
    for ev, d in trace:
        key = "" if not d.key else f"{d.key[0]}/{d.key[1]}#{d.key[2]}"
        mark = "✓" if d.accepted else "✗"
        print(f"  {mark} {ev.get('kind', '?'):9s} {key:12s} {d.code:17s} "
              f"占用={d.occupation} 可发={d.available}  {d.reason}")
    snap = led.snapshot()
    print(f"  -> 占用 {snap['occupation']}/{snap['shift_total']}，"
          f"可发 {snap['available']}，事务 {snap['txn_count']} 笔")


def issue(board, seq, batch="B1"):
    return {"kind": "issue", "board_id": board, "batch_no": batch,
            "service_seq": seq, "shift": "S1"}


def replay(board, seq, batch="B1", **kw):
    base = {"kind": "replay", "board_id": board, "batch_no": batch,
            "service_seq": seq, "started": 1000, "entry_at": 900,
            "exit_at": 2000, "finished": 1910, "deadline_tick": 5000}
    base.update(kw)
    return base


def ret(board, seq, batch="B1"):
    return {"kind": "return", "board_id": board, "batch_no": batch,
            "service_seq": seq, "shift": "S1"}


def act_basic() -> None:
    hr("幕一：本班三张。A 实用一张后复位；B 一张挂着未退，可以再办一张")
    events = [
        issue("A", 1),          # A 实用那张
        issue("A", 2),          # A 另一张已占、从未动用
        replay("A", 1),         # 回放证实完整耗用
        replay("A", 1),         # 原回放再交一遍：查回原签，无第二笔耗用
        ret("A", 2),            # 交回未动用那张
        issue("B", 1),          # B 一张挂着未退
        issue("B", 2),          # B 可以再办一张
    ]
    led, trace = run_scenario(events, 3)
    show(led, trace)
    consume = [t for t in led.transactions if t["kind"] == "consume"]
    print(f"  重复回放的实耗事务数 = {len(consume)}（应为 1）")


def act_reset() -> None:
    hr("幕二：回放证明 A 复位另做一次独立服务（登册批号 B2）-> 余额用尽")
    events = [
        issue("A", 1, "B1"),
        replay("A", 1, "B1"),
        issue("A", 1, "B2"),    # 复位后服务序号从头开始，靠批号区分
        replay("A", 1, "B2"),
        issue("C", 1, "B1"),    # 第三张 -> 占用已满
    ]
    led, trace = run_scenario(events, 3)
    show(led, trace)
    print("  说明：B1/A#1 与 B2/A#1 是同序号不同批号的两张独立签条。")


def act_quota_stop() -> None:
    hr("幕三：仍照第一次真实记录，只把 B 占用改成两张 -> 停止发新票")
    events = [
        issue("A", 1),
        replay("A", 1),
        issue("B", 1),
        issue("B", 2),
        issue("C", 1),          # 第 4 张：占用 3+1 超总额，拒发
    ]
    led, trace = run_scenario(events, 3)
    show(led, trace)


def act_reachability() -> None:
    hr("幕四：断线再续接——已占用票仍能对回原支出；断线时不发新票")
    events = [
        issue("A", 1),
        {"kind": "disconnect"},
        issue("Z", 1),          # 断线：新领用依赖可达性 -> 拒
        replay("A", 1),         # 已占用有效票仍可动用
        {"kind": "reconnect"},
        issue("Z", 1),          # 恢复可达 -> 发
        # 板 A 暂时断线再续接：断线时用掉已占用票，续接后对回原签、不重复计
        {"kind": "board_offline", "board_id": "A"},
        issue("A", 2),          # 断线的板不能领新票
        replay("A", 1),         # 对回原有支出：already_consumed
        {"kind": "board_online", "board_id": "A"},
    ]
    led, trace = run_scenario(events, 3)
    show(led, trace)


def act_unconfirmed() -> None:
    hr("幕五：未看到结束 / 只在等待 -> 未能证实完整耗用，仍挂账")
    events = [
        issue("A", 1),
        replay("A", 1, started=None, finished=None),   # 从未开始
        replay("A", 1, finished=None),                 # 看到了开始但没看到结束
        replay("A", 1, finished=6000),                 # 超过截止拍
    ]
    led, trace = run_scenario(events, 3)
    show(led, trace)
    print("  说明：状态停在 unconfirmed，占用不释放；重复交来不重复记账。")


def act_recompute() -> None:
    hr("幕六：可复算——同一事件流重跑得同一份账与同一组决定")
    events = [
        issue("A", 1), issue("A", 2), replay("A", 1), replay("A", 1),
        ret("A", 2), {"kind": "disconnect"}, issue("B", 1),
        {"kind": "reconnect"}, issue("B", 1), issue("B", 2),
    ]
    led, _ = run_scenario(events, 3)
    rebuilt = recompute(events, 3)
    print(f"  原始摘要 {led.digest()}")
    print(f"  复算摘要 {rebuilt.digest()}")
    print(f"  一致: {led.digest() == rebuilt.digest()}")


if __name__ == "__main__":
    act_basic()
    act_reset()
    act_quota_stop()
    act_reachability()
    act_unconfirmed()
    act_recompute()
    hr("演练结束")
