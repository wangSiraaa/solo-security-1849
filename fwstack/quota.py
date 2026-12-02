"""配料台（离线配额/签券）——本题选择“中心账”方案。

背景：采样课要把每块模拟板真正完成的校验折成耗材。室内回放给出具名班次、
板身份、服务序号与有效进出记录，编成一张“实用签条”。配料台掌握机构本班
可发总额，并为每块板挂账待动用券、收妥退券单。

设计要点（中心账）
-----------------
* 永久事务：每一次受理的领用/归还/实际用都落成一条不可变事务，事务带稳定
  身份 ``txid``；重放同一份回放只会命中同一 ``txid``，只计一次。
* 可复算：状态完全由事务序列折叠得到；同一事件流重跑必得同一组决定与同一份
  账（见 ``run_scenario`` / ``QuotaLedger.recompute``）。
* 占用口径：``占用 = 实际用过 + 未归还的挂账``。退回的券释放额度，用过的券永久
  计入占用，未能证实完整耗用的券继续挂账。
* 复位区分：服务序号可能随复位从头开始，签条以“登册批号(batch_no)”区别两次启动，
  故 ``(batch_no, board_id, service_seq)`` 才是一张签条的唯一身份。
* 可达性：新领用依赖登记台可达；已占用有效票的动用（实际用）与退券不依赖可达性，
  但断线时不得凭旧申请扩大可动余额（新签发一律拒绝）。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

# 签条状态 --------------------------------------------------------------------
ISSUED = "issued"              # 已签发、占用中、待动用
CONSUMED = "consumed"          # 回放证实完整耗用
UNCONFIRMED = "unconfirmed"    # 未能证实完整耗用（仍挂账占用）
RETURNED = "returned"          # 未动用退回，释放额度

_OCCUPYING = frozenset({ISSUED, CONSUMED, UNCONFIRMED})


def _txid(kind: str, *parts) -> str:
    """稳定事务身份：同一事件必得同一 txid，用于重放去重。"""
    payload = json.dumps([kind, *parts], ensure_ascii=False,
                         separators=(",", ":"), sort_keys=True)
    return f"{kind}:{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:12]}"


def voucher_key(batch_no: str, board_id: str, service_seq: int) -> tuple:
    """一张实用签条的身份：登册批号区别复位后的两次启动，服务序号可重复。"""
    return (str(batch_no), str(board_id), int(service_seq))


def format_key(key: tuple) -> str:
    batch, board, seq = key
    return f"{batch}/{board}#{seq}"


# 回放 -> 签条 ----------------------------------------------------------------
CONSUME = "consumed"


def compile_voucher(evidence: dict) -> tuple[str, str]:
    """把一份室内回放折成 (状态, 说明)。

    “从未开始、只在等待或未看到结束”一律记未能证实完整耗用。只有确实观测到
    开始与结束（且落在有效进出与截止拍之内）才记完整耗用。
    """
    started = evidence.get("started")
    finished = evidence.get("finished")
    entry_at = evidence.get("entry_at")
    exit_at = evidence.get("exit_at")
    deadline_tick = evidence.get("deadline_tick")

    if started is None:
        return UNCONFIRMED, "从未开始（或只在等待），未能证实完整耗用"
    if finished is None:
        return UNCONFIRMED, "未看到结束，未能证实完整耗用"
    if finished < started:
        return UNCONFIRMED, "完成早于开始，记录不自洽"
    if entry_at is not None and started < entry_at:
        return UNCONFIRMED, "开始早于有效进入，记录不自洽"
    if exit_at is not None and finished > exit_at:
        return UNCONFIRMED, "完成晚于有效退出，记录不自洽"
    if deadline_tick is not None and finished > deadline_tick:
        return UNCONFIRMED, "超出预先签定的截止拍"
    return CONSUME, "完整耗用"


@dataclass
class Voucher:
    key: tuple
    shift: str
    state: str = ISSUED
    note: str = ""
    evidence: dict | None = None

    @property
    def occupying(self) -> bool:
        return self.state in _OCCUPYING


@dataclass
class Decision:
    """一次受理决定的完整快照，便于复算核对。"""
    accepted: bool
    code: str
    reason: str
    occupation: int
    available: int
    key: tuple | None = None
    txid: str | None = None
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "accepted": self.accepted,
            "code": self.code,
            "reason": self.reason,
            "occupation": self.occupation,
            "available": self.available,
            "key": list(self.key) if self.key else None,
            "txid": self.txid,
            "detail": self.detail,
        }


class QuotaLedger:
    """中心账：永久事务 + 由事务折叠得到的可复算状态。"""

    def __init__(self, shift_total: int, desk_id: str = "desk"):
        self.shift_total = int(shift_total)
        self.desk_id = desk_id
        self.transactions: list[dict] = []      # 已受理的永久事务（追加式）
        self.events: list[dict] = []            # 输入事件流（用于复算）
        self.log: list[dict] = []               # 每次事件的决定轨迹
        self._seen: set[str] = set()            # txid 去重
        self.vouchers: dict[tuple, Voucher] = {}
        self.reachable = True                   # 登记台/配料台可达性
        self.suspended = False
        self.offline_boards: set[str] = set()    # 暂时断线的板

    # -- 状态 ---------------------------------------------------------------
    def occupation(self) -> int:
        return sum(1 for v in self.vouchers.values() if v.occupying)

    def available(self) -> int:
        return self.shift_total - self.occupation()

    def state_of(self, key: tuple) -> str | None:
        v = self.vouchers.get(key)
        return v.state if v else None

    def snapshot(self) -> dict:
        return {
            "shift_total": self.shift_total,
            "occupation": self.occupation(),
            "available": self.available(),
            "suspended": self.suspended,
            "reachable": self.reachable,
            "offline_boards": sorted(self.offline_boards),
            "vouchers": {
                format_key(k): v.state for k, v in self.vouchers.items()
            },
            "txn_count": len(self.transactions),
        }

    def digest(self) -> str:
        payload = json.dumps(
            {"snap": self.snapshot(), "txns": self.transactions,
             "log": self.log},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    # -- 控制 ---------------------------------------------------------------
    def disconnect(self) -> None:
        """登记台暂时不可达：新领用暂停，已占用票的动用不受影响。"""
        self.reachable = False

    def reconnect(self) -> None:
        self.reachable = True

    def board_offline(self, board_id: str) -> None:
        """某块板暂时断线：它仍可动用已占用的有效票。"""
        self.offline_boards.add(board_id)

    def board_online(self, board_id: str) -> None:
        """板恢复续接：可对回它在断线期间产生的原有支出。"""
        self.offline_boards.discard(board_id)

    def suspend(self) -> None:
        """确认暂停新签发：自此刻起库房不再新增授权。"""
        self.suspended = True

    # -- 事务落地 -----------------------------------------------------------
    def _commit(self, txn: dict) -> bool:
        if txn["txid"] in self._seen:
            return False
        self._seen.add(txn["txid"])
        self.transactions.append(txn)
        return True

    def _decide(self, event: dict, decision: Decision) -> Decision:
        self.events.append(event)
        self.log.append({"event": event, "decision": decision.as_dict()})
        return decision

    # -- 领用 ---------------------------------------------------------------
    def apply_issue(self, board_id: str, batch_no: str, service_seq: int,
                    shift: str = "") -> Decision:
        key = voucher_key(batch_no, board_id, service_seq)
        event = {"kind": "issue", "board_id": board_id, "batch_no": batch_no,
                 "service_seq": service_seq, "shift": shift}

        if self.suspended:
            return self._decide(event, self._result(
                False, "suspended", "已暂停新签发，不再新增授权", key))
        if not self.reachable:
            return self._decide(event, self._result(
                False, "unreachable", "登记台不可达，新领用依赖可达性", key))
        if board_id in self.offline_boards:
            # 断线的板收不到新票；但已占用有效票仍可动用
            return self._decide(event, self._result(
                False, "board_offline", "该板暂时断线，不能领用新票", key))

        existing = self.vouchers.get(key)
        if existing is not None:
            if existing.state == RETURNED:
                return self._decide(event, self._result(
                    False, "returned", "该签条已退回，不能重新签发", key))
            return self._decide(event, self._result(
                True, "already_issued", "该签条此前已签发，去重不重复占额", key))

        # 申请一旦使占用超出本班总额，不开新票
        if self.occupation() + 1 > self.shift_total:
            return self._decide(event, self._result(
                False, "quota_exceeded",
                f"占用 {self.occupation()} + 1 将超出本班总额 {self.shift_total}",
                key))

        txnid = _txid("issue", list(key), shift)
        self._commit({"txid": txnid, "kind": "issue", "key": list(key),
                      "shift": shift})
        self.vouchers[key] = Voucher(key, shift, ISSUED, "已签发待动用")
        return self._decide(event, self._result(
            True, "issued", "已签发，挂账占用", key, txnid))

    # -- 归还 ---------------------------------------------------------------
    def return_unused(self, board_id: str, batch_no: str, service_seq: int,
                      shift: str = "") -> Decision:
        key = voucher_key(batch_no, board_id, service_seq)
        event = {"kind": "return", "board_id": board_id, "batch_no": batch_no,
                 "service_seq": service_seq, "shift": shift}

        v = self.vouchers.get(key)
        if v is None:
            return self._decide(event, self._result(
                False, "unknown_voucher", "没有对应的已签发签条", key))
        if v.state == RETURNED:
            return self._decide(event, self._result(
                True, "already_returned", "退券已收妥，去重不重复释放", key))
        if v.state == CONSUMED:
            return self._decide(event, self._result(
                False, "already_consumed", "该签条已证实耗用，不能再退", key))

        txnid = _txid("return", list(key))
        self._commit({"txid": txnid, "kind": "return", "key": list(key),
                      "shift": shift})
        v.state = RETURNED
        v.note = "未动用退回，释放额度"
        return self._decide(event, self._result(
            True, "returned", "退券收妥，释放一单位额度", key, txnid))

    # -- 实际用（回放） -----------------------------------------------------
    def submit_replay(self, evidence: dict) -> Decision:
        key = voucher_key(evidence.get("batch_no", ""),
                          evidence.get("board_id", ""),
                          evidence.get("service_seq", 0))
        event = {"kind": "replay", **evidence}
        status, why = compile_voucher(evidence)

        v = self.vouchers.get(key)
        if v is None:
            return self._decide(event, self._result(
                False, "unknown_voucher", "回放对应的签条尚未签发", key))
        if v.state == RETURNED:
            return self._decide(event, self._result(
                False, "voucher_returned", "该签条已退回，不能再记耗用", key))
        if v.state == CONSUMED:
            # 相同回放交来第二遍：查回原签，不再计第二笔耗用
            return self._decide(event, self._result(
                True, "already_consumed",
                "已查回原签（同一事务身份），不产生第二笔耗用", key))
        if v.state == UNCONFIRMED and status != CONSUME:
            # 同一份“未能证实”的回放再来一遍：仍挂账，不重复记账
            return self._decide(event, self._result(
                True, "already_unconfirmed",
                "同一份未能证实的回放重复交来，仍挂账，不重复记账", key))

        if status == CONSUME:
            txnid = _txid("consume", list(key))
            self._commit({"txid": txnid, "kind": "consume", "key": list(key),
                          "evidence": evidence})
            v.state = CONSUMED
            v.note = "回放证实完整耗用"
            v.evidence = evidence
            return self._decide(event, self._result(
                True, "consumed", "回放证实完整耗用，签条转为已用", key, txnid))

        # 未能证实完整耗用：仍挂账占用
        txnid = _txid("unconfirm", list(key), why)
        self._commit({"txid": txnid, "kind": "unconfirm", "key": list(key),
                      "reason": why, "evidence": evidence})
        v.state = UNCONFIRMED
        v.note = why
        v.evidence = evidence
        return self._decide(event, self._result(
            True, "unconfirmed", why, key, txnid))

    # -- 便捷别名 -----------------------------------------------------------
    def apply_replay(self, evidence: dict) -> Decision:
        """回放折签条、记实际用的便捷入口。"""
        return self.submit_replay(evidence)

    def apply_return(self, board_id: str, batch_no: str, service_seq: int,
                     shift: str = "") -> Decision:
        """退券的便捷入口。"""
        return self.return_unused(board_id, batch_no, service_seq, shift)

    # -- 事件调度（供演练与复算） -------------------------------------------
    def apply_event(self, event: dict) -> Decision:
        kind = event.get("kind")
        if kind == "issue":
            return self.apply_issue(event["board_id"], event["batch_no"],
                                    event["service_seq"], event.get("shift", ""))
        if kind == "return":
            return self.return_unused(event["board_id"], event["batch_no"],
                                      event["service_seq"], event.get("shift", ""))
        if kind == "replay":
            return self.submit_replay({k: v for k, v in event.items()
                                       if k != "kind"})
        if kind == "disconnect":
            self.disconnect()
            return self._decide(event, self._result(
                True, "disconnected", "登记台暂时不可达", None))
        if kind == "reconnect":
            self.reconnect()
            return self._decide(event, self._result(
                True, "reconnected", "登记台恢复可达", None))
        if kind == "board_offline":
            self.board_offline(event["board_id"])
            return self._decide(event, self._result(
                True, "board_offline", "板暂时断线（仍可动用已占用票）", None))
        if kind == "board_online":
            self.board_online(event["board_id"])
            return self._decide(event, self._result(
                True, "board_online", "板恢复续接，可对回原有支出", None))
        if kind == "suspend":
            self.suspend()
            return self._decide(event, self._result(
                True, "suspended", "确认暂停新签发", None))
        raise ValueError(f"未知事件类型 {kind!r}")

    def _result(self, accepted: bool, code: str, reason: str,
                key: tuple | None, txid: str | None = None) -> Decision:
        return Decision(accepted, code, reason, self.occupation(),
                        self.available(), key, txid,
                        {"reachable": self.reachable,
                         "suspended": self.suspended})


def run_scenario(events: list[dict], shift_total: int) -> tuple[QuotaLedger, list]:
    """按顺序跑一遍事件流，返回 (账本, [(事件, 决定), ...])。"""
    ledger = QuotaLedger(shift_total)
    trace = []
    for ev in events:
        trace.append((ev, ledger.apply_event(ev)))
    return ledger, trace


def recompute(events: list[dict], shift_total: int) -> QuotaLedger:
    """从同一事件流重建账本，用于核对“各次决定可复算”。"""
    ledger = QuotaLedger(shift_total)
    for ev in events:
        ledger.apply_event(ev)
    return ledger
