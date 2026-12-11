"""核心台账：一张单一个状态，所有派生数字来自同一把锁下的快照。

并发模型
========
四个核账席并发读取、补签线程并发写入，全部经同一把可超时的锁串行化。
锁内只做 O(1) 计数更新与快照组装，核账席等锁上限 350ms，超时直接抛
``LockTimeout``，不允许读到半截状态。

幂等模型
========
回执以单据号为键：终态（签收/拒收）只允许写一次；同一终态重试返回
``DUPLICATE_IGNORED``，不同终态冲突抛 ``AlreadyFinal``。补签入账后任何
旧回执重试都无法再改变结果，再查仍看到补签后的快照。

精度模型
========
签收率与每百万份增减全部用 :class:`fractions.Fraction` 精确有理数运算，
展示层才做四舍五入；折算到百万份的误差严格小于 0.01 份（见 report 模块）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from fractions import Fraction

#: 每百万份口径
SCALE = 1_000_000

#: 核账席等锁上限（秒）：350 毫秒
SEAT_WAIT_LIMIT_SECONDS = 0.350


class Status(str, Enum):
    """一张领取单的三种互斥结果。"""

    PENDING = "待回电"
    SIGNED = "签收"
    REJECTED = "拒收"


class LedgerError(Exception):
    """台账错误基类。"""


class UnknownSlip(LedgerError):
    """回执指向不存在的单据号。"""


class AlreadyFinal(LedgerError):
    """单据已是终态，且新回执与已有终态冲突。"""


class LockTimeout(LedgerError):
    """等锁超过核账席 350ms 上限。"""


@dataclass(frozen=True)
class VersionSnapshot:
    """单个版本在同一时刻的计数与派生率（精确分数）。"""

    version: str
    sent: int
    signed: int
    rejected: int
    pending: int
    rate: Fraction  # 签收率 = signed / sent

    @property
    def per_million_signed(self) -> Fraction:
        """每百万份中的签收份数（精确）。"""

        return self.rate * SCALE


@dataclass(frozen=True)
class Reconciliation:
    """一次对账的完整快照：三个派生指标必须同属一个时刻。"""

    revision: int
    old: VersionSnapshot
    new: VersionSnapshot
    #: 新版相对旧版的每百万份签收增减（精确分数，正=多签收）
    per_million_delta: Fraction
    #: 两版合计既没签收也没拒收的份数
    pending_total: int
    #: 按当前回执，新版是否够发奖（仅看签收率孰高）
    eligible: bool
    #: 账上的发奖决定（含保守的发放闸门，见 decide_payout）
    decision: str
    decision_reason: str

    @property
    def total_slips(self) -> int:
        return self.old.sent + self.new.sent


class ReceiptResult(str, Enum):
    APPLIED = "applied"          # 本次入账
    DUPLICATE_IGNORED = "duplicate"  # 同终态重试，幂等忽略
    CONFLICT_REJECTED = "conflict"   # 不同终态冲突（同时抛 AlreadyFinal）


@dataclass
class _Slip:
    slip_id: str
    version: str
    status: Status = Status.PENDING


def decide_payout(eligible: bool, pending_total: int) -> tuple[str, str]:
    """发奖决定。奖金发出收不回，因此待回电未清零前一律挂账。"""

    if not eligible:
        return (
            "暂缓发放（新版落后，不具备条件）",
            "当前回执下新版签收率不高于旧版，奖金属不应发款项。",
        )
    if pending_total > 0:
        return (
            "暂缓发放（挂账待明早最后回执）",
            "新版当前领先但尚有单据待回电，存在补签后反转的风险；"
            "奖金发出收不回，待回电清零再放行。",
        )
    return (
        "准予发放",
        "回电全部清零且新版签收率领先，条件确定，可发夜班改版奖。",
    )


class _Counters:
    """单个版本的增量计数：临界区内只动这几个整数，保证 O(1)。"""

    __slots__ = ("sent", "signed", "rejected", "pending")

    def __init__(self) -> None:
        self.sent = 0
        self.signed = 0
        self.rejected = 0
        self.pending = 0


class Ledger:
    """线程安全的领取单台账。

    计数以增量方式维护，读快照和写入账在锁内都只做 O(1) 整数运算，
    不做 4000 张单的全表扫描，从而把核账席等锁时间压在 350ms 以内。
    """

    def __init__(
        self,
        slips: dict[str, _Slip],
        seat_wait_limit: float = SEAT_WAIT_LIMIT_SECONDS,
    ) -> None:
        self._slips = slips
        self._lock = threading.Lock()
        # 核账席（读）等锁上限 350ms；补签写入不走席位时限，避免竞争失败丢回执
        self._seat_wait_limit = seat_wait_limit
        # 每次入账 +1，快照带上修订号，方便核对「同一时刻」
        self._revision = 0
        self._counts = {"旧版": _Counters(), "新版": _Counters()}
        for slip in slips.values():
            c = self._counts[slip.version]
            c.sent += 1
            if slip.status is Status.SIGNED:
                c.signed += 1
            elif slip.status is Status.REJECTED:
                c.rejected += 1
            else:
                c.pending += 1

    # -- 内部工具 -------------------------------------------------------

    def _acquire_for_seat(self) -> threading.Lock:
        if not self._lock.acquire(timeout=self._seat_wait_limit):
            raise LockTimeout(
                f"核账席等锁超过 {self._seat_wait_limit * 1000:.0f}ms 上限"
            )
        return self._lock

    def _acquire_for_write(self) -> threading.Lock:
        # 回执不能因等锁超时而丢失：写路径一直等到拿锁，拿锁后仍是 O(1) 临界区
        self._lock.acquire()
        return self._lock

    def _snapshot_locked(self) -> Reconciliation:
        snaps: dict[str, VersionSnapshot] = {}
        for version in ("旧版", "新版"):
            c = self._counts[version]
            # sent 恒定为正数（2001 / 1999），Fraction 构造无除零风险
            snaps[version] = VersionSnapshot(
                version=version,
                sent=c.sent,
                signed=c.signed,
                rejected=c.rejected,
                pending=c.pending,
                rate=Fraction(c.signed, c.sent),
            )

        old, new = snaps["旧版"], snaps["新版"]
        delta = (new.rate - old.rate) * SCALE
        pending_total = old.pending + new.pending
        eligible = new.rate > old.rate
        decision, reason = decide_payout(eligible, pending_total)
        return Reconciliation(
            revision=self._revision,
            old=old,
            new=new,
            per_million_delta=delta,
            pending_total=pending_total,
            eligible=eligible,
            decision=decision,
            decision_reason=reason,
        )

    # -- 对外接口 -------------------------------------------------------

    def apply_receipt(self, slip_id: str, status: Status) -> ReceiptResult:
        """登记一张单的终态回执，可安全重试。

        - 单据不存在 → :class:`UnknownSlip`
        - 同终态重试 → ``DUPLICATE_IGNORED``，状态与修订号不变
        - 不同终态冲突 → :class:`AlreadyFinal`，原状态保持不变
        - 待回电 → 终态入账，修订号 +1，计数器同步 O(1) 调整
        """

        if status is Status.PENDING:
            raise LedgerError("回执必须是签收或拒收，待回电不是终态")
        lock = self._acquire_for_write()
        try:
            slip = self._slips.get(slip_id)
            if slip is None:
                raise UnknownSlip(f"单据号不存在：{slip_id}")
            if slip.status is status:
                return ReceiptResult.DUPLICATE_IGNORED
            if slip.status is not Status.PENDING:
                raise AlreadyFinal(
                    f"{slip_id} 已是{slip.status.value}，不能改判为{status.value}"
                )
            counters = self._counts[slip.version]
            counters.pending -= 1
            if status is Status.SIGNED:
                counters.signed += 1
            else:
                counters.rejected += 1
            slip.status = status
            self._revision += 1
            return ReceiptResult.APPLIED
        finally:
            lock.release()

    def reconcile(self) -> Reconciliation:
        """取当前时刻的一致性对账快照（等锁受 350ms 上限约束）。"""

        lock = self._acquire_for_seat()
        try:
            return self._snapshot_locked()
        finally:
            lock.release()

    # -- 测试/演示辅助 --------------------------------------------------

    def pending_slip_ids(self) -> list[str]:
        lock = self._acquire_for_seat()
        try:
            return [
                slip.slip_id
                for slip in self._slips.values()
                if slip.status is Status.PENDING
            ]
        finally:
            lock.release()


def build_initial_ledger(
    seat_wait_limit: float = SEAT_WAIT_LIMIT_SECONDS,
) -> Ledger:
    """按题目口径构造初始 4000 份台账。

    旧版 2001 份：1001 签收、999 拒收、1 待回电（``OLD-PENDING-1``）。
    新版 1999 份：1000 签收、999 拒收、0 待回电。
    """

    slips: dict[str, _Slip] = {}
    for i in range(1, 1002):
        slips[f"OLD-S-{i:04d}"] = _Slip(f"OLD-S-{i:04d}", "旧版", Status.SIGNED)
    for i in range(1, 1000):
        slips[f"OLD-R-{i:04d}"] = _Slip(f"OLD-R-{i:04d}", "旧版", Status.REJECTED)
    slips["OLD-PENDING-1"] = _Slip("OLD-PENDING-1", "旧版", Status.PENDING)

    for i in range(1, 1001):
        slips[f"NEW-S-{i:04d}"] = _Slip(f"NEW-S-{i:04d}", "新版", Status.SIGNED)
    for i in range(1, 1000):
        slips[f"NEW-R-{i:04d}"] = _Slip(f"NEW-R-{i:04d}", "新版", Status.REJECTED)

    ledger = Ledger(slips, seat_wait_limit=seat_wait_limit)
    assert len(slips) == 4000
    return ledger
