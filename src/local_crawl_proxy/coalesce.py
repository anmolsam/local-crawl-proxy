"""Share concurrent work without retaining completed results."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from threading import Lock, get_ident
from typing import Generic, TypeVar

T = TypeVar("T")


class SingleFlight(Generic[T]):
    """Run one producer per key. Waiters share its value or failure."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._pending: dict[str, tuple[int, Future[T]]] = {}
        self._joined = 0

    @property
    def joined(self) -> int:
        with self._lock:
            return self._joined

    def do(self, key: str, producer: Callable[[], T]) -> T:
        with self._lock:
            current = self._pending.get(key)
            if current is None:
                future: Future[T] = Future()
                self._pending[key] = (get_ident(), future)
            else:
                owner, future = current
                if owner == get_ident():
                    raise RuntimeError("recursive request for the same key")
                self._joined += 1
        if current is not None:
            return future.result()
        try:
            value = producer()
            future.set_result(value)
            return value
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._pending[key]
