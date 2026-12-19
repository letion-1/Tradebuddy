"""Hard limits. Pure functions, no MT5 calls, so every rule is unit-tested.

An order that breaks any rule is refused, whether or not you approved it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Limits:
    max_lot: float = 0.10
    max_total_lots: float = 0.30
    max_open_positions: int = 3
    max_loss_per_trade: float = 50.0
    require_stop_loss: bool = True
    daily_loss_limit: float = 150.0
    daily_loss_limit_pct: float = 2.0
    close_positions_on_kill: bool = True
    day_reset_hour_utc: int = 0

    @classmethod
    def from_dict(cls, d: dict | None) -> "Limits":
        d = d or {}
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


def normalize_volume(volume: float, step: float, vmin: float, vmax: float) -> float:
    """Round down to the broker's lot step. Returns 0 if below the broker minimum."""
    if step <= 0:
        step = 0.01
    v = math.floor(volume / step + 1e-9) * step
    v = round(v, max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0)
    if v < vmin:
        return 0.0
    return min(v, vmax)


def daily_loss(day_start_equity: float | None, equity: float) -> float:
    return 0.0 if not day_start_equity else max(0.0, day_start_equity - equity)


def daily_limit_hit(lim: Limits, day_start_equity: float | None, equity: float) -> str | None:
    loss = daily_loss(day_start_equity, equity)
    if lim.daily_loss_limit and loss >= lim.daily_loss_limit:
        return f"Daily loss {loss:.2f} reached the limit of {lim.daily_loss_limit:.2f}"
    if lim.daily_loss_limit_pct and day_start_equity and loss / day_start_equity * 100 >= lim.daily_loss_limit_pct:
        return f"Daily loss {loss / day_start_equity * 100:.2f}% reached the limit of {lim.daily_loss_limit_pct}%"
    return None


def check_order(lim: Limits, *, side: str, volume: float, entry: float, sl: float | None, tp: float | None,
                positions: list[dict], kill: bool, day_start_equity: float | None, equity: float,
                loss_at_stop: float | None, account_ok: list[str]) -> list[str]:
    """Return the list of reasons to refuse. Empty list = allowed."""
    why: list[str] = list(account_ok)
    if kill:
        why.append("Kill switch is on")
    if side not in ("buy", "sell"):
        why.append(f"Bad side {side!r}")
    if volume <= 0:
        why.append("Volume is zero after rounding to the broker's lot step")
    if volume > lim.max_lot + 1e-9:
        why.append(f"Volume {volume} is above max_lot {lim.max_lot}")
    open_lots = sum(p["volume"] for p in positions)
    if open_lots + volume > lim.max_total_lots + 1e-9:
        why.append(f"Open lots would be {open_lots + volume:.2f}, above max_total_lots {lim.max_total_lots}")
    if len(positions) >= lim.max_open_positions:
        why.append(f"Already {len(positions)} open positions (max {lim.max_open_positions})")

    if sl:
        if (side == "buy" and sl >= entry) or (side == "sell" and sl <= entry):
            why.append(f"Stop loss {sl} is on the wrong side of entry {entry}")
    elif lim.require_stop_loss:
        why.append("No stop loss (require_stop_loss is on)")
    if tp and ((side == "buy" and tp <= entry) or (side == "sell" and tp >= entry)):
        why.append(f"Take profit {tp} is on the wrong side of entry {entry}")

    if sl and lim.max_loss_per_trade:
        if loss_at_stop is None:
            why.append("Could not work out the loss at the stop, so the per-trade limit can't be checked")
        elif loss_at_stop > lim.max_loss_per_trade:
            why.append(f"Loss at stop would be {loss_at_stop:.2f}, above max_loss_per_trade {lim.max_loss_per_trade}")

    hit = daily_limit_hit(lim, day_start_equity, equity)
    if hit:
        why.append(hit)
    return why
