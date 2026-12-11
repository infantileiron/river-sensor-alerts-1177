"""对账数字、幂等与并发不变式测试。"""

from __future__ import annotations

import threading
import time
import unittest
from decimal import Decimal
from fractions import Fraction

from dock_audit.ledger import (
    AlreadyFinal,
    Ledger,
    LockTimeout,
    ReceiptResult,
    SEAT_WAIT_LIMIT_SECONDS,
    Status,
    UnknownSlip,
    build_initial_ledger,
    decide_payout,
)
from dock_audit.report import (
    PER_MILLION_QUANT,
    format_slip,
    fraction_to_decimal,
    per_million_text,
    rate_percent_text,
    round_half_up,
)


class TestInitialFigures(unittest.TestCase):
    def test_initial_counts(self) -> None:
        snap = build_initial_ledger().reconcile()
        self.assertEqual((snap.old.sent, snap.old.signed, snap.old.rejected, snap.old.pending),
                         (2001, 1001, 999, 1))
        self.assertEqual((snap.new.sent, snap.new.signed, snap.new.rejected, snap.new.pending),
                         (1999, 1000, 999, 0))
        self.assertEqual(snap.total_slips, 4000)
        self.assertEqual(snap.pending_total, 1)

    def test_initial_delta_exact_value(self) -> None:
        snap = build_initial_ledger().reconcile()
        # (1000/1999 − 1001/2001) × 1e6 = 1e6 / (1999×2001)
        self.assertEqual(
            snap.per_million_delta,
            Fraction(1_000_000, 1999 * 2001),
        )
        self.assertEqual(per_million_text(snap.per_million_delta), "+0.25")

    def test_rounding_error_under_one_hundredth(self) -> None:
        snap = build_initial_ledger().reconcile()
        exact = fraction_to_decimal(snap.per_million_delta)
        shown = round_half_up(snap.per_million_delta, PER_MILLION_QUANT)
        self.assertLess(abs(exact - shown), Decimal("0.01"))

    def test_rate_change_displays_zero(self) -> None:
        snap = build_initial_ledger().reconcile()
        self.assertEqual(rate_percent_text(snap.old.rate), "50.025")
        self.assertEqual(rate_percent_text(snap.new.rate), "50.025")
        shown_diff = (
            round_half_up(snap.new.rate * 100, Decimal("0.001"))
            - round_half_up(snap.old.rate * 100, Decimal("0.001"))
        )
        self.assertEqual(shown_diff, Decimal("0.000"))

    def test_pending_sign_flips_to_behind(self) -> None:
        ledger = build_initial_ledger()
        ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)
        snap = ledger.reconcile()
        self.assertEqual(snap.pending_total, 0)
        # (1000/1999 − 1002/2001) × 1e6 = −666000000/1333333 ≈ −499.50
        self.assertEqual(
            snap.per_million_delta,
            Fraction(-1_998_000_000, 3_999_999),
        )
        self.assertEqual(snap.per_million_delta, Fraction(-666_000_000, 1_333_333))
        self.assertEqual(per_million_text(snap.per_million_delta), "-499.50")
        self.assertFalse(snap.eligible)

    def test_pending_reject_keeps_new_ahead(self) -> None:
        ledger = build_initial_ledger()
        ledger.apply_receipt("OLD-PENDING-1", Status.REJECTED)
        snap = ledger.reconcile()
        self.assertEqual(snap.pending_total, 0)
        # 旧版 1001/2001 不变，新版仍领先
        self.assertEqual(snap.per_million_delta, Fraction(1_000_000, 1999 * 2001))
        self.assertTrue(snap.eligible)
        self.assertEqual(snap.decision, "准予发放")


class TestIdempotency(unittest.TestCase):
    def test_same_status_retry_is_duplicate(self) -> None:
        ledger = build_initial_ledger()
        first = ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)
        rev_after_first = ledger.reconcile().revision
        retry = ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)
        self.assertIs(first, ReceiptResult.APPLIED)
        self.assertIs(retry, ReceiptResult.DUPLICATE_IGNORED)
        self.assertEqual(ledger.reconcile().revision, rev_after_first)

    def test_conflicting_status_rejected_and_state_kept(self) -> None:
        ledger = build_initial_ledger()
        ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)
        with self.assertRaises(AlreadyFinal):
            ledger.apply_receipt("OLD-PENDING-1", Status.REJECTED)
        snap = ledger.reconcile()
        self.assertEqual(snap.old.signed, 1002)
        self.assertEqual(snap.old.rejected, 999)
        self.assertFalse(snap.eligible)
        self.assertEqual(snap.pending_total, 0)

    def test_unknown_slip(self) -> None:
        with self.assertRaises(UnknownSlip):
            build_initial_ledger().apply_receipt("NOPE", Status.SIGNED)

    def test_pending_is_not_a_receipt(self) -> None:
        with self.assertRaises(Exception):
            build_initial_ledger().apply_receipt("OLD-PENDING-1", Status.PENDING)


class TestPayoutDecision(unittest.TestCase):
    def test_eligibility_matrix(self) -> None:
        self.assertEqual(decide_payout(False, 0)[0], "暂缓发放（新版落后，不具备条件）")
        self.assertEqual(decide_payout(False, 1)[0], "暂缓发放（新版落后，不具备条件）")
        self.assertTrue(decide_payout(True, 1)[0].startswith("暂缓发放"))
        self.assertEqual(decide_payout(True, 0)[0], "准予发放")

    def test_initial_slip_carries_defer_decision(self) -> None:
        snap = build_initial_ledger().reconcile()
        self.assertTrue(snap.eligible)
        self.assertIn("挂账", snap.decision)
        self.assertIn("暂缓", snap.decision)


class TestConcurrency(unittest.TestCase):
    def test_race_between_readers_and_late_sign(self) -> None:
        ledger = build_initial_ledger()
        barrier = threading.Barrier(5)
        stop = threading.Event()
        errors: list[Exception] = []
        waits: list[float] = []

        def reader() -> None:
            try:
                barrier.wait()
                while not stop.is_set():
                    t0 = time.perf_counter()
                    snap = ledger.reconcile()
                    waits.append(time.perf_counter() - t0)
                    # 同一快照内三个指标必须互相吻合
                    self.assertEqual(
                        snap.pending_total, snap.old.pending + snap.new.pending
                    )
                    self.assertEqual(snap.old.sent + snap.new.sent, 4000)
                    self.assertEqual(
                        snap.eligible, snap.new.rate > snap.old.rate
                    )
                    time.sleep(0.0005)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def writer() -> None:
            barrier.wait()
            ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)

        threads = [threading.Thread(target=reader) for _ in range(4)]
        threads.append(threading.Thread(target=writer))
        for t in threads:
            t.start()
        threads[-1].join()
        time.sleep(0.05)
        stop.set()
        for t in threads[:-1]:
            t.join()

        self.assertEqual(errors, [])
        self.assertLess(max(waits), SEAT_WAIT_LIMIT_SECONDS)
        snap = ledger.reconcile()
        self.assertEqual(snap.pending_total, 0)
        self.assertFalse(snap.eligible)
        self.assertEqual(snap.revision, 1)

    def test_lock_wait_limit_enforced(self) -> None:
        from dock_audit.ledger import _Slip

        small = Ledger({"X": _Slip("X", "旧版")}, seat_wait_limit=0.01)
        small._lock.acquire()  # 占住锁
        try:
            with self.assertRaises(LockTimeout):
                small.reconcile()
        finally:
            small._lock.release()

    def test_repeated_retry_after_sign_never_flips_back(self) -> None:
        ledger = build_initial_ledger()
        ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)
        for _ in range(50):
            self.assertIs(
                ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED),
                ReceiptResult.DUPLICATE_IGNORED,
            )
        snap = ledger.reconcile()
        self.assertFalse(snap.eligible)
        self.assertEqual(snap.pending_total, 0)
        self.assertEqual(per_million_text(snap.per_million_delta), "-499.50")

    def test_counters_match_per_slip_state_after_contention(self) -> None:
        """增量计数器与逐张单据实况在并发前后必须恒等。"""

        ledger = build_initial_ledger()

        def assert_consistent() -> None:
            # 扫描与快照放进同一临界区，保证比对的是同一时刻
            ledger._lock.acquire()
            try:
                scan = {"旧版": [0, 0, 0, 0], "新版": [0, 0, 0, 0]}  # 发/签/拒/待
                status_index = {Status.SIGNED: 1, Status.REJECTED: 2, Status.PENDING: 3}
                for slip in ledger._slips.values():
                    row = scan[slip.version]
                    row[0] += 1
                    row[status_index[slip.status]] += 1
                snap = ledger._snapshot_locked()
            finally:
                ledger._lock.release()
            for name, v in (("旧版", snap.old), ("新版", snap.new)):
                self.assertEqual((v.sent, v.signed, v.rejected, v.pending),
                                 tuple(scan[name]))

        assert_consistent()
        barrier = threading.Barrier(9)
        stop = threading.Event()
        errors: list[Exception] = []

        def reader() -> None:
            try:
                barrier.wait()
                while not stop.is_set():
                    assert_consistent()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def signer() -> None:
            barrier.wait()
            ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)

        def repeaters() -> None:
            barrier.wait()
            while not stop.is_set():
                ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)

        threads = [threading.Thread(target=reader) for _ in range(4)]
        threads += [threading.Thread(target=signer),
                    threading.Thread(target=repeaters),
                    threading.Thread(target=repeaters),
                    threading.Thread(target=repeaters),
                    threading.Thread(target=repeaters)]
        for t in threads:
            t.start()
        time.sleep(0.3)
        stop.set()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        assert_consistent()


class TestReport(unittest.TestCase):
    def test_slip_contains_required_fields(self) -> None:
        text = format_slip(build_initial_ledger().reconcile())
        for needle in (
            "每百万份签收增减",
            "+0.25",
            "待回电份数",
            "发奖决定",
            "< 0.01 份",
        ):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
