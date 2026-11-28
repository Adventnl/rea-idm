"""Shared speed and rolling-hour limits for managed transfers."""

from threading import Lock
from time import monotonic, time

from .transfer import check_stop


class Limits:
    def __init__(self, usage):
        self.lock = Lock()
        self.usage = {int(minute): amount for minute, amount in usage.items()}
        self.next_at = 0

    def snapshot(self):
        with self.lock:
            return dict(self.usage)

    def acquire(self, amount, limits, stop, cancel=None):
        while amount:
            check_stop(stop, cancel)
            speed, quota = limits()
            with self.lock:
                minute = int(time() // 60)
                for expired in [key for key in self.usage if key < minute - 60]:
                    del self.usage[expired]
                available = max(0, quota - sum(self.usage.values())) if quota else amount
                wait = 0
                if available:
                    now = monotonic()
                    sent = min(amount, available)
                    if speed:
                        sent = min(sent, max(1, speed // 4))
                        begin = max(now, self.next_at)
                        if begin - now > 0.25:
                            wait = min(begin - now, 0.25)
                        else:
                            self.next_at = begin + sent / speed
                            wait = self.next_at - now
                            amount -= sent
                            self.usage[minute] = self.usage.get(minute, 0) + sent
                    else:
                        amount -= sent
                        self.usage[minute] = self.usage.get(minute, 0) + sent
                else:
                    wait = 0.25
            if wait and stop.wait(wait):
                check_stop(stop, cancel)
