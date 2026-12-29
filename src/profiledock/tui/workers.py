from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import copy_context
from threading import Lock
from typing import Any

from textual.dom import DOMNode
from textual.worker import Worker


class ActionRequest:
    def __init__(self, action: str, values: dict[str, object]) -> None:
        self._batch = action == "launch-tag"
        self._cancel_remaining = False
        self._dismissible = (
            action in {"list", "status", "show", "logs", "doctor", "tabs"}
            or (action == "read" and not values.get("url"))
            or (
                action == "cookies"
                and not any(values.get(k) for k in ("clear", "clear_all", "load", "output"))
            )
        )
        self._lock = Lock()
        self._started = False
        self._dismissed = False

    def start(self) -> bool:
        with self._lock:
            if self._dismissed or self._started:
                return False
            self._started = True
            return True

    @property
    def cancel_remaining(self) -> bool:
        with self._lock:
            return self._cancel_remaining

    def withdrawn(self) -> bool:
        with self._lock:
            return self._dismissed

    def dismiss(self) -> bool:
        with self._lock:
            if self._started and not self._dismissible:
                self._cancel_remaining = self._batch
                return False
            self._dismissed = True
            return True


class BackgroundJobs:
    def __init__(self, owner: DOMNode) -> None:
        self.owner = owner
        self._running: dict[str, int] = {}
        self._pending: dict[str, Callable[[], None]] = {}
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._pending.clear()

    def discard(self, group: str) -> None:
        self._pending.pop(group, None)

    def active(self, group: str) -> bool:
        return bool(self._running.get(group))

    def submit(self, group: str, fn: Callable[[], Any], deliver: Callable[[Any], None]) -> None:
        if self._closed:
            return

        # A cancelled Textual worker cannot stop a thread already doing I/O.
        # Allow one replacement read alongside it and retain only the latest queued request.
        limit = 1 if group == "profiles" else 2
        if self._running.get(group, 0) >= limit:
            self._pending[group] = lambda: self.submit(group, fn, deliver)
            return
        self._running[group] = self._running.get(group, 0) + 1
        app = self.owner.app

        def finish(result: Any) -> None:
            self._running[group] -= 1
            if (
                self._closed
                or not self.owner.is_attached
                or not app.is_running
                or getattr(app, "_stopping", False)
            ):
                return
            queued = self._pending.pop(group, None)
            if queued is not None:
                queued()
            try:
                deliver(result)
            except Exception as exc:
                app.log.error(group, "result delivery failed", type(exc).__name__)
                app.notify(
                    "Could not display the result. Check the profile before retrying.", severity="error"
                )

        def completed(task: asyncio.Future[Any]) -> None:
            try:
                result = task.result()
            except (Exception, asyncio.CancelledError) as exc:
                app.log.error(group, "background operation failed", type(exc).__name__)
                result = None
            finish(result)

        started = False

        async def run() -> None:
            nonlocal started
            started = True
            if self._closed:
                return
            try:
                future = asyncio.get_running_loop().run_in_executor(None, copy_context().run, fn)
            except Exception as exc:
                app.log.error(group, "could not submit operation", type(exc).__name__)
                finish(None)
                return
            # Keep ownership until the thread finishes even if Textual cancels the waiter.
            future.add_done_callback(completed)
            await asyncio.wait({future})

        try:
            worker: Worker[None] = self.owner.run_worker(run, group=group, description=group)
        except Exception as exc:
            app.log.error(group, "could not start worker", type(exc).__name__)
            finish(None)
            return

        def check_start() -> None:
            if not started and worker.is_cancelled:
                finish(None)

        asyncio.get_running_loop().call_soon(check_start)
