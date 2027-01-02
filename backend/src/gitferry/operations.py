"""Controlled execution of the small set of currently supported Gitea writes."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gitferry.state_store import (
    RECEIPT_REQUIRED_CREATES,
    ExecutorLeaseConflict,
    OperationBlocked,
    OperationRecord,
    StateStore,
    TargetConfirmation,
)

RemoteWrite = Callable[[dict[str, Any]], TargetConfirmation]


class ExecutorBusy(RuntimeError):
    """Raised when the local state volume already has an active writer."""


def acquire_writer_lock(state: StateStore) -> int:
    """Acquire the local writer lock without starting an executor session."""
    return acquire_database_lock(state.path)


def acquire_database_lock(path: Path) -> int:
    """Use the writer lock without opening or migrating a database."""
    database = path.resolve(strict=True)
    if database.stat().st_nlink != 1:
        raise ExecutorBusy("GitFerry writer database must not have hard-link aliases")
    path = database.with_name(database.name + ".executor.lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(descriptor)
        raise ExecutorBusy("another GitFerry writer is active") from exc
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def release_writer_lock(descriptor: int) -> None:
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


class OutcomeUnknownError(RuntimeError):
    """Signals that a remote write may have succeeded without a usable response."""


class RemoteWriteConflict(RuntimeError):
    """Signals a verified pre-write refusal; the external write was not attempted."""

    def __init__(
        self,
        reason: str,
        *,
        conflict_type: str = "remote-precondition",
        evidence: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.conflict_type = conflict_type
        self.evidence = evidence or {"write_attempted": False}


class OperationExecutor:
    """Own the local writer lock while external calls run outside SQLite transactions."""

    def __init__(
        self,
        state: StateStore,
        executor_id: str,
        *,
        after_remote_hook: Callable[[], None] | None = None,
    ):
        self.state = state
        self.executor_id = executor_id
        self.after_remote_hook = after_remote_hook
        self._lock_fd: int | None = None

    def __enter__(self) -> OperationExecutor:
        self._lock_fd = acquire_writer_lock(self.state)
        try:
            self.state.start_executor_session(self.executor_id, recover_abandoned=True)
        except ExecutorLeaseConflict as exc:
            self._unlock()
            raise ExecutorBusy(str(exc)) from exc
        except Exception:
            self._unlock()
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        try:
            # On an exceptional exit the durable lease is the successor's proof that
            # an executing remote write was interrupted and needs reconciliation.
            if exc_type is None:
                self.state.end_executor_session(self.executor_id)
        finally:
            self._unlock()

    def _unlock(self) -> None:
        if self._lock_fd is None:
            return
        descriptor = self._lock_fd
        self._lock_fd = None
        release_writer_lock(descriptor)

    def _claim_operation(self, operation_id: str) -> OperationRecord:
        return self.state.claim_operation(operation_id, self.executor_id)

    def execute(self, operation_id: str, remote_write: RemoteWrite) -> OperationRecord:
        current = self.state.get_operation(operation_id)
        if current.status == "confirmed":
            return current
        if current.status == "outcome_unknown":
            raise OperationBlocked(
                f"operation {operation_id} has an unknown outcome; reconciliation required"
            )
        operation = self._claim_operation(operation_id)
        if operation.status == "confirmed":
            return operation
        try:
            target = remote_write(operation.intent)
            if operation.operation_type in RECEIPT_REQUIRED_CREATES:
                self.state.record_verified_create_response(operation_id, target)
        except RemoteWriteConflict as exc:
            self.state.mark_operation_conflict(
                operation_id,
                conflict_type=exc.conflict_type,
                reason=str(exc),
                evidence=exc.evidence,
            )
            raise OperationBlocked(
                f"operation {operation_id} has a verified pre-write conflict"
            ) from exc
        except Exception as exc:
            reason = f"remote write outcome is unknown: {exc}"
            self.state.mark_outcome_unknown(operation_id, reason)
            raise OperationBlocked(
                f"operation {operation_id} outcome is unknown; reconciliation required"
            ) from exc
        if self.after_remote_hook is not None:
            self.after_remote_hook()
        try:
            return self.state.confirm_operation(operation_id, target)
        except Exception as exc:
            current = self.state.get_operation(operation_id)
            if current.status == "confirmed":
                return current
            if current.status == "executing":
                self.state.mark_outcome_unknown(
                    operation_id, "local confirmation failed after the remote operation"
                )
            raise OperationBlocked(
                f"operation {operation_id} requires local reconciliation"
            ) from exc


__all__ = [
    "ExecutorBusy",
    "OperationBlocked",
    "OperationExecutor",
    "OutcomeUnknownError",
    "RemoteWriteConflict",
    "TargetConfirmation",
]
