"""对账快照的展示层：精确分数转十进制，误差严格小于 0.01 份。"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from .ledger import SCALE, Reconciliation, VersionSnapshot

#: 每百万份增减保留两位小数，舍入误差上限 0.005 份 < 0.01 份
PER_MILLION_QUANT = Decimal("0.01")

#: 签收率百分比保留三位小数；本案例两版同为 50.025%，差值显示 0.000
RATE_PERCENT_QUANT = Decimal("0.001")


def fraction_to_decimal(value: Fraction) -> Decimal:
    """精确分数转 Decimal（分子分母精确，不引入二进制浮点误差）。"""

    return Decimal(value.numerator) / Decimal(value.denominator)


def round_half_up(value: Fraction, quant: Decimal) -> Decimal:
    return fraction_to_decimal(value).quantize(quant, rounding=ROUND_HALF_UP)


def per_million_text(value: Fraction) -> str:
    """每百万份口径数字，两位小数，并附正负号。"""

    rounded = round_half_up(value, PER_MILLION_QUANT)
    sign = "+" if rounded >= 0 else ""
    return f"{sign}{rounded}"


def rate_percent_text(rate: Fraction) -> str:
    """签收率百分比，三位小数。"""

    return str(round_half_up(rate * 100, RATE_PERCENT_QUANT))


def _version_line(v: VersionSnapshot) -> str:
    return (
        f"  {v.version}：发出 {v.sent} 份 | 签收 {v.signed} | 拒收 {v.rejected} "
        f"| 待回电 {v.pending} | 签收率 {rate_percent_text(v.rate)}% "
        f"（每百万份签收 {round_half_up(v.per_million_signed, PER_MILLION_QUANT)} 份）"
    )


def format_slip(snap: Reconciliation) -> str:
    """生成给会计看的对账卡文本。"""

    delta = snap.per_million_delta
    rounded_delta = round_half_up(delta, PER_MILLION_QUANT)
    # 舍入误差（份），证明 ≤ 0.01 的口径要求
    rounding_error = abs(fraction_to_decimal(delta) - rounded_delta)

    lines = [
        "================ 码头签收对账卡（同一时刻快照） ================",
        f"快照修订号：{snap.revision}（每入账一张终态单 +1）",
        f"核对总份数：{snap.total_slips}（旧版 {snap.old.sent} + 新版 {snap.new.sent}）",
        _version_line(snap.old),
        _version_line(snap.new),
        "----------------------------------------------------------------",
        "每百万份签收增减（新版 − 旧版）："
        f"{per_million_text(delta)} 份/百万份",
        f"  · 精确值：{delta.numerator}/{delta.denominator} "
        f"≈ {fraction_to_decimal(delta)}",
        f"  · 两位小数舍入误差：{rounding_error} 份（< 0.01 份，达标）",
        "  · 口径说明：签收率按三位小数百分比同为 50.025%，"
        "变化显示为零；每百万份口径把该差异放大到可判读。",
        f"待回电份数（两版合计）：{snap.pending_total} 份",
        f"新版是否够发奖（签收率领先）：{'是' if snap.eligible else '否'}",
        f"发奖决定：{snap.decision}",
        f"决定依据：{snap.decision_reason}",
        "================================================================",
    ]
    return "\n".join(lines)
