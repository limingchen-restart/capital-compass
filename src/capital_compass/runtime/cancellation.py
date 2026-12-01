import asyncio
import sys
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any, TypeVar

T = TypeVar("T")


class RunStopped(Exception):
    pass


class RunControl:
    def __init__(self):
        self.cancelled = Event()

    def stop(self):
        self.cancelled.set()

    def check(self):
        if self.cancelled.is_set():
            raise RunStopped("Stopped by user.")

    def call(self, operation: Callable[[], T], *, timeout_seconds: float = 60) -> T:
        self.check()
        started = time.monotonic()
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="finance-tool")
        future = executor.submit(operation)
        try:
            while not future.done():
                self.check()
                if time.monotonic() - started >= timeout_seconds:
                    raise TimeoutError("Read-only tool exceeded its execution timeout.")
                self.cancelled.wait(0.05)
            result = future.result()
            self.check()
            return result
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def run_async(self, operation: Callable[[], Coroutine[Any, Any, T]]) -> T:
        self.check()

        async def run():
            task = asyncio.create_task(operation())
            try:
                while not task.done():
                    self.check()
                    await asyncio.wait({task}, timeout=0.05)
                result = task.result()
                self.check()
                return result
            finally:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

        return asyncio.run(
            run(),
            loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None,
        )
