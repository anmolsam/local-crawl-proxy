from __future__ import annotations

import time
from collections.abc import Callable


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


def wait_for(ready: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not ready():
        if time.monotonic() >= deadline:
            raise AssertionError("workers failed to reach the rendezvous")
        time.sleep(0.001)
