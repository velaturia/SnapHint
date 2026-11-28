from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextlib import suppress
from typing import TypeVar
from urllib.request import getproxies

import httpx


_T = TypeVar("_T")
_runtime_lock = threading.Lock()
_runtime: _HttpRuntime | None = None


class _HttpRuntime:
    """Keep the HTTP connection pool and its cancellation on a single event loop."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.client: httpx.AsyncClient | None = None
        self._proxy_settings: dict[str, str] = {}
        self._active: dict[httpx.AsyncClient, int] = {}
        self.thread = threading.Thread(target=self._run, name="snapai-http", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            self.loop.run_forever()
            self.loop.run_until_complete(self._shutdown())
        finally:
            self.loop.close()

    async def _shutdown(self) -> None:
        current = asyncio.current_task()
        tasks = [task for task in asyncio.all_tasks() if task is not current]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.client is not None:
            await self.client.aclose()

    async def request(self, operation: Callable[[httpx.AsyncClient], Awaitable[_T]]) -> _T:
        proxies = getproxies()
        if self.client is None or proxies != self._proxy_settings:
            old_client = self.client
            self.client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=90.0),
            )
            self._proxy_settings = proxies
            if old_client is not None and old_client not in self._active:
                await old_client.aclose()
        client = self.client
        self._active[client] = self._active.get(client, 0) + 1
        try:
            return await operation(client)
        finally:
            self._active[client] -= 1
            if not self._active[client]:
                del self._active[client]
                if client is not self.client:
                    await client.aclose()


def submit_http(operation: Callable[[httpx.AsyncClient], Awaitable[_T]]) -> Future[_T]:
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            _runtime = _HttpRuntime()
        return asyncio.run_coroutine_threadsafe(_runtime.request(operation), _runtime.loop)


def close_http_clients() -> None:
    global _runtime
    with _runtime_lock:
        runtime, _runtime = _runtime, None
        if runtime is not None:
            runtime.loop.call_soon_threadsafe(runtime.loop.stop)
    if runtime is not None:
        runtime.thread.join(timeout=1.0)


class CancellableRequest:
    """Wait in a worker thread while allowing the GUI to abort the network operation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._task: asyncio.Task | None = None

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            if self._task is not None:
                with suppress(RuntimeError):
                    self._task.get_loop().call_soon_threadsafe(self._task.cancel)

    def run(self, operation: Callable[[httpx.AsyncClient], Awaitable[_T]]) -> _T:
        async def execute(client: httpx.AsyncClient) -> _T:
            with self._lock:
                if self._cancelled:
                    raise asyncio.CancelledError
                self._task = asyncio.current_task()
            try:
                return await operation(client)
            finally:
                with self._lock:
                    self._task = None

        # Wait for the coroutine to unwind and close its response before the worker finishes.
        return submit_http(execute).result()
