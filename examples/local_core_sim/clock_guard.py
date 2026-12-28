"""Experimental single-host clock guard, not a production time authority."""
from datetime import datetime, timezone
import math
import time


class HostClockGuard:
    def __init__(self, fault, wall=lambda: datetime.now(timezone.utc), mono=time.monotonic):
        self.fault = fault
        self.wall = wall
        self.mono = mono
        self.previous = None

    def observe(self):
        try:
            if self.fault.is_set():
                raise ValueError("clock fault latched")
            before, wall, after = self.mono(), self.wall(), self.mono()
            if (not isinstance(wall, datetime) or wall.utcoffset() is None
                    or not all(type(v) in (float, int) and math.isfinite(v) for v in (before, after))
                    or not 0 <= after - before <= .020):
                raise ValueError("untrusted sample")
            wall = wall.astimezone(timezone.utc)
            if self.previous is not None:
                b, w, a = self.previous
                delta = (wall - w).total_seconds()
                if delta < 0 or before < a or abs(delta - (before - b)) > .100 + (a-b) + (after-before):
                    raise ValueError("clock discontinuity")
            self.previous = before, wall, after
            if self.fault.is_set():
                raise ValueError("clock fault latched")
            return wall
        except Exception as exc:
            self.fault.set()
            raise ValueError("clock_untrusted") from exc
