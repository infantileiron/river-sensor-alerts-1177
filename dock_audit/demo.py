"""场景演示：四席并发核账、补签撞车、旧回执重试。

运行：python3 -m dock_audit.demo
"""

from __future__ import annotations

import threading
import time

from .ledger import (
    AlreadyFinal,
    ReceiptResult,
    SEAT_WAIT_LIMIT_SECONDS,
    Status,
    build_initial_ledger,
)
from .report import format_slip


def run() -> None:
    ledger = build_initial_ledger()

    print("【场景一】散工前账上快照（旧版还有 1 份待回电）")
    before = ledger.reconcile()
    print(format_slip(before))
    assert before.pending_total == 1
    assert before.eligible is True

    # --- 并发部分：4 个核账席持续读 + 1 个补签线程写 -------------------
    waits: list[float] = []
    barrier = threading.Barrier(5)  # 4 读 + 1 写同时放行，制造撞车
    stop = threading.Event()
    errors: list[Exception] = []

    def audit_seat(seat: int) -> None:
        try:
            barrier.wait()
            while not stop.is_set():
                t0 = time.perf_counter()
                snap = ledger.reconcile()
                waited = time.perf_counter() - t0
                waits.append(waited)
                # 不变式：同一张快照里三个派生数字必须自洽
                assert snap.pending_total == snap.old.pending + snap.new.pending
                assert snap.old.sent + snap.new.sent == 4000
                if snap.pending_total == 0:
                    assert "落后" in snap.decision or "准予" in snap.decision
                time.sleep(0.001)
        except Exception as exc:  # noqa: BLE001 - 演示线程需回收全部异常
            errors.append(exc)

    def late_sign() -> None:
        barrier.wait()
        # 模拟明早旧单答复：补签
        result = ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)
        print(f"\n【补签线程】OLD-PENDING-1 签收入账：{result.value}")

    threads = [threading.Thread(target=audit_seat, args=(i,)) for i in range(4)]
    threads.append(threading.Thread(target=late_sign))
    for t in threads:
        t.start()
    for t in threads[4:]:
        t.join()
    # 补签完成后再让核账席跑一会儿，验证重试期间读到的都是新状态
    time.sleep(0.05)
    stop.set()
    for t in threads[:4]:
        t.join()

    if errors:
        raise errors[0]

    print("\n【场景二】补签入账后的快照（任何时刻再查都是这一版）")
    after = ledger.reconcile()
    print(format_slip(after))
    assert after.pending_total == 0
    assert after.eligible is False
    assert after.revision == before.revision + 1

    print("\n【场景三】旧回执重试：同态幂等、异态拒绝，账不再变")
    dup = ledger.apply_receipt("OLD-PENDING-1", Status.SIGNED)
    print(f"同终态（签收）重试 -> {dup.value}，修订号仍为 {ledger.reconcile().revision}")
    assert dup is ReceiptResult.DUPLICATE_IGNORED
    assert ledger.reconcile().revision == after.revision

    try:
        ledger.apply_receipt("OLD-PENDING-1", Status.REJECTED)
    except AlreadyFinal as exc:
        print(f"异终态（拒收）重试 -> 拒绝：{exc}")

    final = ledger.reconcile()
    assert final.eligible is False
    assert final.pending_total == 0
    print("\n重试后再查：新版落后、无人待回电、奖金不具备发放条件 —— 结论稳定。")

    max_wait_ms = max(waits) * 1000
    print(
        f"\n【并发指标】4 席共 {len(waits)} 次核账，"
        f"单次等锁最大 {max_wait_ms:.3f}ms，"
        f"上限 {SEAT_WAIT_LIMIT_SECONDS * 1000:.0f}ms，"
        f"{'达标' if max_wait_ms < SEAT_WAIT_LIMIT_SECONDS * 1000 else '超标'}"
    )


if __name__ == "__main__":
    run()
