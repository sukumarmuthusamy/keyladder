"""Integer pricing (micro-USD) helpers. Money is never a float inside Keyladder."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

MICRO = 1_000_000
MTOK = 1_000_000


@dataclass(frozen=True, slots=True)
class Pricing:
    """Price per million tokens, in integer micro-USD (``$0.15/MTok`` -> ``150_000``)."""

    input_micro_usd_per_mtok: int
    output_micro_usd_per_mtok: int

    def __post_init__(self) -> None:
        if self.input_micro_usd_per_mtok < 0 or self.output_micro_usd_per_mtok < 0:
            raise ValueError("prices must be non-negative")

    @classmethod
    def from_usd_per_mtok(
        cls, input_usd: float | str | Decimal, output_usd: float | str | Decimal
    ) -> Pricing:
        return cls(usd_to_micro(input_usd), usd_to_micro(output_usd))


def usd_to_micro(value: float | str | Decimal) -> int:
    """Exact decimal conversion, rounded up to a whole micro-USD."""
    d = Decimal(str(value)) * MICRO
    return int(d.to_integral_value(rounding=ROUND_CEILING))


def cost_micro_usd(pricing: Pricing, input_tokens: int, output_tokens: int) -> int:
    """Cost of a call, rounded **up** to a whole micro-USD."""
    numerator = (
        input_tokens * pricing.input_micro_usd_per_mtok + output_tokens * pricing.output_micro_usd_per_mtok
    )
    return -(-numerator // MTOK)
