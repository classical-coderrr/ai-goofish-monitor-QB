"""Shared cross-process lock for local JSONL result files."""

import os

from filelock import AsyncFileLock, FileLock, Timeout


JSONL_RESULT_LOCK_TIMEOUT_SECONDS = 30


def jsonl_result_lock_path(filepath: str) -> str:
    """Return one canonical sidecar lock path for every writer of a result file."""
    return f"{os.path.abspath(os.fspath(filepath))}.lock"


def async_jsonl_result_lock(filepath: str) -> AsyncFileLock:
    return AsyncFileLock(
        jsonl_result_lock_path(filepath),
        timeout=JSONL_RESULT_LOCK_TIMEOUT_SECONDS,
    )


def sync_jsonl_result_lock(filepath: str) -> FileLock:
    """Return the synchronous form of the shared JSONL sidecar lock."""
    return FileLock(
        jsonl_result_lock_path(filepath),
        timeout=JSONL_RESULT_LOCK_TIMEOUT_SECONDS,
    )


FileLockTimeout = Timeout
