"""配料台中心账（fwstack.quota）的单元测试。

覆盖：签发上限、回放证实耗用、重复回放去重、未证实挂账、退券释放、
复位批号区分、断线/暂停、可复算，以及题面演练账。
"""
import unittest

from fwstack.quota import (
    CONSUMED,
    ISSUED,
    RETURNED,
    UNCONFIRMED,
    QuotaLedger,
    compile_voucher,
    recompute,
    run_scenario,
    voucher_key,
)


def ev_issue(board, batch, seq, shift="S"):
    return {"kind": "issue", "board_id": board, "batch_no": batch,
            "service_seq": seq, "shift": shift}


def ev_replay(board, batch, seq, **kw):
    base = {"kind": "replay", "board_id": board, "batch_no": batch,
            "service_seq": seq, "started": 10, "finished": 40,
            "entry_at": 0, "exit_at": 100, "deadline_tick": 200}
    base.update(kw)
    return base


def ev_return(board, batch, seq, shift="S"):
    return {"kind": "return", "board_id": board, "batch_no": batch,
            "service_seq": seq, "shift": shift}


class VoucherCompileTests(unittest.TestCase):
    def test_full_use_within_window(self):
        state, _ = compile_voucher(
            {"started": 10, "finished": 40, "entry_at": 0,
             "exit_at": 100, "deadline_tick": 200})
        self.assertEqual(state, CONSUMED)

    def test_never_started_unconfirmed(self):
        self.assertEqual(compile_voucher({"started": None, "finished": None})[0],
                         UNCONFIRMED)

    def test_waiting_only_unconfirmed(self):
        # 只在等待：看到了到达但没开始
        self.assertEqual(
            compile_voucher({"started": None, "finished": None,
                             "entry_at": 0})[0], UNCONFIRMED)

    def test_no_finish_unconfirmed(self):
        self.assertEqual(compile_voucher({"started": 10, "finished": None})[0],
                         UNCONFIRMED)

    def test_after_deadline_unconfirmed(self):
        self.assertEqual(
            compile_voucher({"started": 10, "finished": 250,
                             "deadline_tick": 200})[0], UNCONFIRMED)


class IssueTests(unittest.TestCase):
    def test_issue_up_to_total_then_refuse(self):
        led = QuotaLedger(shift_total=2)
        self.assertTrue(led.apply_issue("A", "B1", 1, "S").accepted)
        self.assertTrue(led.apply_issue("A", "B1", 2, "S").accepted)
        d = led.apply_issue("A", "B1", 3, "S")
        self.assertFalse(d.accepted)
        self.assertEqual(d.code, "quota_exceeded")
        self.assertEqual(led.occupation(), 2)

    def test_duplicate_issue_same_key_not_recounted(self):
        led = QuotaLedger(shift_total=1)
        self.assertTrue(led.apply_issue("A", "B1", 1, "S").accepted)
        d = led.apply_issue("A", "B1", 1, "S")
        self.assertTrue(d.accepted)
        self.assertEqual(d.code, "already_issued")
        self.assertEqual(led.occupation(), 1)
        self.assertEqual(len(led.transactions), 1)


class ConsumeTests(unittest.TestCase):
    def test_consume_counts_extra_use(self):
        led = QuotaLedger(shift_total=2)
        led.apply_issue("A", "B1", 1, "S")
        led.apply_issue("A", "B1", 2, "S")
        d = led.apply_replay(ev_replay("A", "B1", 1))
        self.assertTrue(d.accepted)
        self.assertEqual(d.code, "consumed")
        self.assertEqual(led.state_of(voucher_key("B1", "A", 1)), CONSUMED)
        # 已用仍占用额度
        self.assertEqual(led.occupation(), 2)

    def test_repeat_replay_no_second_consumption(self):
        led = QuotaLedger(shift_total=2)
        led.apply_issue("A", "B1", 1, "S")
        led.apply_replay(ev_replay("A", "B1", 1))
        n_txn = len(led.transactions)
        d = led.apply_replay(ev_replay("A", "B1", 1))
        self.assertTrue(d.accepted)
        self.assertEqual(d.code, "already_consumed")
        self.assertEqual(len(led.transactions), n_txn)  # 无第二笔事务
        self.assertEqual(led.occupation(), 1)

    def test_unconfirmed_keeps_occupying(self):
        led = QuotaLedger(shift_total=1)
        led.apply_issue("A", "B1", 1, "S")
        d = led.apply_replay(ev_replay("A", "B1", 1, started=None,
                                       finished=None))
        self.assertTrue(d.accepted)
        self.assertEqual(d.code, "unconfirmed")
        self.assertEqual(led.state_of(voucher_key("B1", "A", 1)), UNCONFIRMED)
        self.assertEqual(led.occupation(), 1)
        # 再发会超总额
        self.assertFalse(led.apply_issue("A", "B1", 2, "S").accepted)

    def test_repeat_unconfirmed_not_double_counted(self):
        led = QuotaLedger(shift_total=1)
        led.apply_issue("A", "B1", 1, "S")
        led.apply_replay(ev_replay("A", "B1", 1, started=None, finished=None))
        n_txn = len(led.transactions)
        d = led.apply_replay(ev_replay("A", "B1", 1, started=None, finished=None))
        self.assertEqual(d.code, "already_unconfirmed")
        self.assertEqual(len(led.transactions), n_txn)

    def test_replay_without_issue_rejected(self):
        led = QuotaLedger(shift_total=2)
        d = led.apply_replay(ev_replay("A", "B1", 1))
        self.assertFalse(d.accepted)
        self.assertEqual(d.code, "unknown_voucher")


class ReturnTests(unittest.TestCase):
    def test_return_releases_quota(self):
        led = QuotaLedger(shift_total=1)
        led.apply_issue("A", "B1", 1, "S")
        self.assertEqual(led.available(), 0)
        d = led.apply_return("A", "B1", 1, "S")
        self.assertTrue(d.accepted)
        self.assertEqual(led.state_of(voucher_key("B1", "A", 1)), RETURNED)
        self.assertEqual(led.available(), 1)

    def test_return_after_consumed_refused(self):
        led = QuotaLedger(shift_total=1)
        led.apply_issue("A", "B1", 1, "S")
        led.apply_replay(ev_replay("A", "B1", 1))
        d = led.apply_return("A", "B1", 1, "S")
        self.assertFalse(d.accepted)
        self.assertEqual(d.code, "already_consumed")

    def test_return_idempotent(self):
        led = QuotaLedger(shift_total=1)
        led.apply_issue("A", "B1", 1, "S")
        led.apply_return("A", "B1", 1, "S")
        d = led.apply_return("A", "B1", 1, "S")
        self.assertTrue(d.accepted)
        self.assertEqual(d.code, "already_returned")
        self.assertEqual(led.available(), 1)


class ReachabilityTests(unittest.TestCase):
    def test_disconnect_blocks_issue_but_allows_consume(self):
        led = QuotaLedger(shift_total=2)
        led.apply_issue("A", "B1", 1, "S")
        led.disconnect()
        self.assertFalse(led.apply_issue("Z", "B1", 1).accepted)
        # 已占用有效票仍可动用
        d = led.apply_replay(ev_replay("A", "B1", 1))
        self.assertTrue(d.accepted)
        self.assertEqual(d.code, "consumed")
        led.reconnect()
        self.assertTrue(led.apply_issue("Z", "B1", 1).accepted)

    def test_suspend_blocks_issue_but_allows_consume(self):
        led = QuotaLedger(shift_total=2)
        led.apply_issue("A", "B1", 1, "S")
        led.suspend()
        self.assertFalse(led.apply_issue("Z", "B1", 1).accepted)
        d = led.apply_replay(ev_replay("A", "B1", 1))
        self.assertTrue(d.accepted)

    def test_offline_board_cannot_take_new_ticket(self):
        led = QuotaLedger(shift_total=3)
        led.apply_issue("A", "B1", 1, "S")
        led.board_offline("A")
        self.assertFalse(led.apply_issue("A", "B1", 2).accepted)
        # 断线仍可动用已占用票
        d = led.apply_replay(ev_replay("A", "B1", 1))
        self.assertTrue(d.accepted)
        self.assertEqual(d.code, "consumed")

    def test_offline_board_reconciles_original_spend_on_reconnect(self):
        # 板在断线时用掉已占用的票，续接后交回同一回放：应查回原签、不重复计
        led = QuotaLedger(shift_total=2)
        led.apply_issue("A", "B1", 1, "S")
        led.board_offline("A")
        d1 = led.apply_replay(ev_replay("A", "B1", 1))
        self.assertEqual(d1.code, "consumed")
        n_txn = len(led.transactions)
        led.board_online("A")
        d2 = led.apply_replay(ev_replay("A", "B1", 1))
        self.assertEqual(d2.code, "already_consumed")
        self.assertEqual(len(led.transactions), n_txn)
        self.assertEqual(led.occupation(), 1)

    def test_offline_cannot_expand_balance_with_old_application(self):
        # 断线时不得凭旧申请扩大可动余额：新申请一律拒
        led = QuotaLedger(shift_total=3)
        led.apply_issue("A", "B1", 1, "S")
        led.board_offline("A")
        for seq in (2, 3):
            self.assertFalse(led.apply_issue("A", "B1", seq).accepted)


class ResetDisambiguationTests(unittest.TestCase):
    def test_same_seq_different_batch_are_distinct(self):
        # 复位前后服务序号都从 1 开始；靠批号区分
        k1 = voucher_key("B1", "A", 1)
        k2 = voucher_key("B2", "A", 1)
        self.assertNotEqual(k1, k2)

    def test_reset_independent_service_exhausts_balance(self):
        # A 实用一张后复位另做独立服务 -> 两张都已耗用，余额用尽
        events = [
            ev_issue("A", "B1", 1),
            ev_replay("A", "B1", 1),
            ev_issue("A", "B2", 1),
            ev_replay("A", "B2", 1),
            ev_issue("C", "B1", 1),
        ]
        led, _ = run_scenario(events, shift_total=3)
        self.assertEqual(led.available(), 0)
        self.assertEqual(led.occupation(), 3)


class DrillLedgerTests(unittest.TestCase):
    """题面演练：本班三张。"""

    def _base_events(self):
        return [
            ev_issue("A", "B1", 1),          # A 实用
            ev_issue("A", "B1", 2),          # 另一张已占、从未动用
            ev_replay("A", "B1", 1),         # 实用第一张
            ev_replay("A", "B1", 1),         # 原回放再来一遍：查回原签
            ev_return("A", "B1", 2),         # 交回未动用那张
            ev_issue("B", "B1", 1),          # B 一张挂着未退
            ev_issue("B", "B1", 2),          # B 可以再办一张
        ]

    def test_drill_two_occupied_by_b_stops_new_issue(self):
        events = self._base_events()
        led, trace = run_scenario(events, shift_total=3)
        self.assertEqual(led.occupation(), 3)
        self.assertEqual(led.available(), 0)
        # 第二次交来原 A 回放没有产生第二笔耗用
        repeat = trace[3][1]
        self.assertEqual(repeat.code, "already_consumed")
        consume_txns = [t for t in led.transactions if t["kind"] == "consume"]
        self.assertEqual(len(consume_txns), 1)

    def test_third_party_refused_at_capacity(self):
        events = self._base_events() + [ev_issue("C", "B1", 1)]
        led, trace = run_scenario(events, shift_total=3)
        self.assertFalse(trace[-1][1].accepted)
        self.assertEqual(trace[-1][1].code, "quota_exceeded")

    def test_recompute_matches(self):
        events = self._base_events()
        led, _ = run_scenario(events, shift_total=3)
        self.assertEqual(led.digest(), recompute(events, 3).digest())


if __name__ == "__main__":
    unittest.main()
