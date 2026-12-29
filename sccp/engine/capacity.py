"""Capacity-aware published green windows.

The failure mode you identified: publish "corridor X is green
07:30-08:00" and everyone piles in until road width wins. The guard is
arithmetic, not hope:

  theoretical window capacity (PCU)
      = saturation_flow_per_lane * lanes * (g/C) * window_duration

  advertised capacity = margin * theoretical   (margin < 1)

and a day-over-day adaptation rule: if observed inflow exceeded a high
watermark of advertised capacity, shrink/split the next window; if it
undershot a low watermark, widen it. Trial and error, but as a bounded
control loop.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta

from ..models.corridor import Corridor, GreenWindow


def _dur_s(w: GreenWindow) -> float:
    d = (datetime.combine(datetime.min, w.end)
         - datetime.combine(datetime.min, w.start))
    return d.total_seconds()


def size_window(corridor: Corridor, window: GreenWindow,
                coordinated_green_s: float,
                margin: float = 0.85) -> GreenWindow:
    """Fill in the capacity fields of a window before publication."""
    g_over_c = coordinated_green_s / window.cycle_s
    theoretical = (corridor.saturation_flow_pcu_hr_lane * corridor.lanes
                   * g_over_c * (_dur_s(window) / 3600.0))
    window.theoretical_capacity_pcu = round(theoretical, 0)
    window.advertised_capacity_pcu = round(margin * theoretical, 0)
    return window


def adapt_window(window: GreenWindow, observed_inflow_pcu: float,
                 high_watermark: float = 0.95,
                 low_watermark: float = 0.50,
                 step_min: int = 5) -> GreenWindow:
    """Day-over-day adaptation. Returns the NEXT occurrence's window.

    Saturated  -> end the window earlier (shrink) so the tail of the
                  wave doesn't dissolve into a queue; the publication
                  layer should simultaneously advertise a staggered
                  window on a parallel corridor if one exists.
    Underused  -> extend, capturing more demand into the coordinated
                  band.
    """
    if window.advertised_capacity_pcu in (None, 0):
        raise ValueError("size_window must be called before adapt_window")

    u = observed_inflow_pcu / window.advertised_capacity_pcu
    new = window.model_copy(deep=True)
    new.utilization_last_run = round(u, 2)

    end_dt = datetime.combine(datetime.min, window.end)
    if u >= high_watermark:
        end_dt -= timedelta(minutes=step_min)
        new.notes = (f"shrunk {step_min} min: utilization {u:.0%} >= "
                     f"{high_watermark:.0%} watermark")
    elif u <= low_watermark:
        end_dt += timedelta(minutes=step_min)
        new.notes = (f"extended {step_min} min: utilization {u:.0%} <= "
                     f"{low_watermark:.0%} watermark")
    else:
        new.notes = f"unchanged: utilization {u:.0%} within band"

    start_dt = datetime.combine(datetime.min, window.start)
    if end_dt <= start_dt + timedelta(minutes=10):
        end_dt = start_dt + timedelta(minutes=10)  # floor: 10-minute window
        new.notes += " (floored at 10 min -- corridor needs capacity, "\
                     "not timing: flag for infra report)"
    new.end = time(end_dt.hour, end_dt.minute)
    return new
