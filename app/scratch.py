"""
Bounded extra-scratch staging for join output.

The service itself streams with constant working memory. An operator may
additionally allow staging rewritten chunks into a temporary scratch file:

  * limit == 0  -> pure streaming, no scratch file is ever created;
  * limit > 0   -> chunks are spooled in rolling segments of at most `limit`
                   bytes, re-read and released, so the peak scratch footprint
                   never exceeds the configured limit regardless of volume
                   length.

Peak bytes actually held in scratch files are tracked for the job metrics.
"""

from __future__ import annotations

import os
import tempfile
from typing import Iterator


class ScratchLimitExceeded(Exception):
    """Raised when a single chunk cannot fit the configured scratch limit."""


class ScratchSpool:
    def __init__(self, scratch_dir: str, limit: int):
        if limit < 0:
            raise ValueError("scratch_limit must be >= 0")
        self.scratch_dir = scratch_dir
        self.limit = limit
        self.peak_bytes = 0
        self.total_bytes = 0
        self._path: str | None = None
        self._fh = None
        self._active_size = 0

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    @property
    def path(self) -> str | None:
        return self._path

    def _open_segment(self) -> None:
        os.makedirs(self.scratch_dir, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="join-", suffix=".part", dir=self.scratch_dir)
        self._fh = os.fdopen(fd, "w+b")
        self._path = path
        self._active_size = 0

    def _close_segment(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        if self._path is not None:
            try:
                os.unlink(self._path)
            except FileNotFoundError:
                pass
            self._path = None
        self._active_size = 0

    def stage(self, chunk: bytes) -> Iterator[bytes]:
        """
        Yield output blocks. With scratch disabled the chunk passes through.
        Otherwise it is written to the rolling scratch segment, re-read and
        released; segments roll over before exceeding the byte limit.
        """
        if not self.enabled:
            # pure streaming: nothing is written to any scratch file
            yield chunk
            return

        size = len(chunk)
        if size > self.limit:
            # A single output chunk larger than the whole budget cannot be
            # spooled; callers pass a chunk size small enough to avoid this.
            raise ScratchLimitExceeded(
                f"chunk of {size} bytes exceeds scratch_limit {self.limit}"
            )

        if self._fh is None:
            self._open_segment()
        elif self._active_size + size > self.limit:
            # flush the full segment to the client before rolling over
            yield from self._drain()
            self._close_segment()
            self._open_segment()

        self._fh.write(chunk)
        self._fh.flush()
        self._active_size += size
        self.total_bytes += size
        self.peak_bytes = max(self.peak_bytes, self._active_size)

        if self._active_size >= self.limit:
            yield from self._drain()
            self._close_segment()

    def _drain(self) -> Iterator[bytes]:
        assert self._fh is not None
        self._fh.seek(0)
        while True:
            block = self._fh.read(1024 * 1024)
            if not block:
                break
            yield block

    def remaining(self) -> Iterator[bytes]:
        """Drain and release any segment still held at end of stream."""
        if self._fh is not None:
            yield from self._drain()
            self._close_segment()

    def close(self) -> None:
        self._close_segment()
