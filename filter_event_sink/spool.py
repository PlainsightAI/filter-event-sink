"""
On-disk spool management for Event Sink Filter batches

Provides bounded, size-capped on-disk spooling for CloudEvents batches:
- Atomic file writes (.tmp -> .json)
- Oldest-first FIFO replay
- Size-capped capacity with oldest-first dropping and metrics/logging
- Stable batch ID preservation
"""

import email.utils
import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_SPOOL_MAX_BYTES = 100 * 1024 * 1024  # 100 MiB default spool size cap
SAFE_BATCH_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")


def parse_retry_after(retry_after: Optional[str], default_delay: float = 1.0) -> float:
    """
    Parse HTTP Retry-After header value

    Accepts:
    - Integer / float seconds: e.g. "120", "2.5"
    - HTTP date format (RFC 7231 / RFC 2822): e.g. "Wed, 21 Oct 2026 07:28:00 GMT"

    Returns:
        Delay in seconds (finite float >= 0.0)
    """
    if not retry_after:
        return default_delay

    retry_after_str = str(retry_after).strip()
    if not retry_after_str:
        return default_delay

    # Try numeric seconds first
    try:
        val = float(retry_after_str)
        if math.isfinite(val):
            return max(0.0, val)
        return default_delay
    except ValueError:
        pass

    # Try parsing as HTTP-date
    try:
        dt = email.utils.parsedate_to_datetime(retry_after_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        delay = (dt - now).total_seconds()
        if math.isfinite(delay):
            return max(0.0, delay)
        return default_delay
    except (ValueError, TypeError) as e:
        logger.debug(f"Failed to parse Retry-After header '{retry_after_str}': {e}")
        return default_delay


@dataclass
class SpooledBatch:
    """Represents a batch stored on disk in the spool"""

    file_path: str
    batch_id: str
    events: list[dict]
    created_at: float
    size_bytes: int


class DiskSpool:
    """
    Bounded, size-capped on-disk spool for CloudEvents batches

    Stores batches as JSON files with monotonic timestamp prefixes:
    `batch_{timestamp_ns:020d}_{batch_id}.json`

    Guarantees:
    - Atomic writes: writes to a .tmp file then renames to .json
    - Oldest-first FIFO ordering based on filename / timestamp
    - Size cap enforcement: when total size exceeds max_bytes, drops oldest batches
    - Drop accounting: increments dropped_batches_count and dropped_events_count
    """

    def __init__(self, spool_dir: str, max_bytes: int = DEFAULT_SPOOL_MAX_BYTES):
        self.spool_dir = os.path.abspath(spool_dir)
        self.max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._last_timestamp_ns = 0

        # Metrics / Counters
        self.dropped_batches_count = 0
        self.dropped_events_count = 0
        self.total_spool_bytes = 0

        # Initialize directory and scan existing spool files
        self._setup_spool_dir()

    def _setup_spool_dir(self) -> None:
        """Create spool directory if needed and index existing batches"""
        os.makedirs(self.spool_dir, exist_ok=True)

        # Test writability
        test_file = os.path.join(self.spool_dir, f".write_test_{time.time_ns()}.tmp")
        try:
            with open(test_file, "w") as f:
                f.write("ok")
            os.remove(test_file)
        except Exception as e:
            raise PermissionError(
                f"Spool directory '{self.spool_dir}' is not writable: {e}"
            ) from e

        with self._lock:
            # Clean up leftover .tmp files from previous unclean shutdowns
            for fname in os.listdir(self.spool_dir):
                if fname.endswith(".tmp"):
                    tmp_path = os.path.join(self.spool_dir, fname)
                    try:
                        os.remove(tmp_path)
                        logger.debug(f"Removed stale spool tmp file: {tmp_path}")
                    except OSError:
                        pass

            # Calculate initial total bytes and seed _last_timestamp_ns from newest existing batch file
            self._recalculate_total_bytes()
            for fname in self._get_batch_files_unlocked():
                try:
                    parts = fname.split('_')
                    if len(parts) >= 2 and parts[1].isdigit():
                        ts = int(parts[1])
                        if ts > self._last_timestamp_ns:
                            self._last_timestamp_ns = ts
                except Exception:
                    pass

            # Enforce max_bytes cap on startup if existing files exceed it
            self._enforce_capacity(0)

        logger.info(
            f"DiskSpool initialized at '{self.spool_dir}' "
            f"(max_bytes={self.max_bytes}, current_bytes={self.total_spool_bytes}, "
            f"batches={self.count()})"
        )

    def _recalculate_total_bytes(self) -> None:
        """Recalculate total spool bytes from disk (must be called with _lock held)"""
        total = 0
        for fname in self._get_batch_files_unlocked():
            file_path = os.path.join(self.spool_dir, fname)
            try:
                total += os.path.getsize(file_path)
            except OSError:
                pass
        self.total_spool_bytes = total

    def _get_batch_files_unlocked(self) -> list[str]:
        """Get sorted list of batch files (oldest first) (must be called with _lock held)"""
        try:
            files = [
                f
                for f in os.listdir(self.spool_dir)
                if f.startswith("batch_") and f.endswith(".json")
            ]
            files.sort()
            return files
        except OSError as e:
            logger.error(f"Error listing spool directory '{self.spool_dir}': {e}")
            return []

    def _enforce_capacity(self, new_bytes: int) -> None:
        """
        Drop oldest batches if total_spool_bytes + new_bytes > max_bytes.
        Must be called with _lock held.
        """
        batch_files = self._get_batch_files_unlocked()

        for oldest_file in batch_files:
            if self.total_spool_bytes + new_bytes <= self.max_bytes:
                break
            oldest_path = os.path.join(self.spool_dir, oldest_file)

            try:
                file_size = os.path.getsize(oldest_path)
                event_count = 0
                try:
                    with open(oldest_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        events = data.get("events", [])
                        if isinstance(events, list):
                            event_count = len(events)
                except Exception:
                    event_count = 1  # Fallback estimate

                os.remove(oldest_path)
                self.total_spool_bytes = max(0, self.total_spool_bytes - file_size)
                self.dropped_batches_count += 1
                self.dropped_events_count += event_count

                logger.warning(
                    f"Spool cap reached ({self.max_bytes} bytes). Dropped oldest spooled batch "
                    f"'{oldest_file}' ({file_size} bytes, {event_count} events). "
                    f"Total dropped batches: {self.dropped_batches_count}, "
                    f"total dropped events: {self.dropped_events_count}"
                )
            except OSError as e:
                logger.error(f"Error dropping oldest spool file '{oldest_path}': {e}")

    def write_batch(
        self,
        events: list[dict],
        batch_id: str,
        created_at: Optional[float] = None,
    ) -> SpooledBatch:
        """
        Write a batch to the spool atomically.

        Args:
            events: List of CloudEvent dicts
            batch_id: Stable batch UUID
            created_at: Creation timestamp (defaults to current time)

        Returns:
            SpooledBatch instance
        """
        if created_at is None:
            created_at = time.time()

        # Sanitize batch_id for safe filenames
        clean_batch_id = (
            str(batch_id) if SAFE_BATCH_ID_RE.match(str(batch_id)) else "batch"
        )

        payload_dict = {
            "batch_id": str(batch_id),
            "created_at": created_at,
            "events": events,
        }
        payload_bytes = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
        file_size = len(payload_bytes)

        with self._lock:
            # If a single batch is larger than max_bytes, reject it explicitly
            if file_size > self.max_bytes:
                self.dropped_batches_count += 1
                self.dropped_events_count += len(events)
                raise ValueError(
                    f"Batch {batch_id} ({file_size} bytes, {len(events)} events) exceeds "
                    f"spool max_bytes ({self.max_bytes} bytes)."
                )

            # Enforce capacity before writing new batch
            self._enforce_capacity(file_size)

            # Monotonic timestamp_ns inside lock
            timestamp_ns = max(time.time_ns(), self._last_timestamp_ns + 1)
            self._last_timestamp_ns = timestamp_ns

            filename = f"batch_{timestamp_ns:020d}_{clean_batch_id}.json"
            tmp_filename = f"{filename}.tmp"
            tmp_path = os.path.join(self.spool_dir, tmp_filename)
            final_path = os.path.join(self.spool_dir, filename)

            try:
                # Write to .tmp file first
                with open(tmp_path, "wb") as f:
                    f.write(payload_bytes)
                    f.flush()
                    os.fsync(f.fileno())

                # Atomic rename
                os.replace(tmp_path, final_path)
                self.total_spool_bytes += file_size
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise

            logger.debug(
                f"Spooled batch {batch_id} ({len(events)} events, {file_size} bytes) "
                f"to '{final_path}' (total spool: {self.total_spool_bytes} bytes)"
            )

        return SpooledBatch(
            file_path=final_path,
            batch_id=str(batch_id),
            events=events,
            created_at=created_at,
            size_bytes=file_size,
        )

    def peek_oldest(self) -> Optional[SpooledBatch]:
        """
        Peek at the oldest valid batch without removing it.
        Advances past and removes corrupted/unreadable files.

        Returns:
            SpooledBatch or None if spool has no readable batches
        """
        with self._lock:
            for oldest_file in self._get_batch_files_unlocked():
                oldest_path = os.path.join(self.spool_dir, oldest_file)

                try:
                    with open(oldest_path, "r", encoding="utf-8") as f:
                        data = json.load(f)

                    if not isinstance(data, dict):
                        raise ValueError("Spool payload must be a JSON object")

                    batch_id = data.get("batch_id")
                    created_at = data.get("created_at", 0.0)
                    events = data.get("events")

                    if not isinstance(batch_id, str) or not batch_id:
                        raise ValueError("Invalid or missing 'batch_id'")
                    if not isinstance(events, list):
                        raise ValueError("Invalid or missing 'events' list")

                    file_size = os.path.getsize(oldest_path)

                    return SpooledBatch(
                        file_path=oldest_path,
                        batch_id=batch_id,
                        events=events,
                        created_at=(
                            float(created_at)
                            if isinstance(created_at, (int, float))
                            else 0.0
                        ),
                        size_bytes=file_size,
                    )
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
                    logger.error(
                        f"Corrupted or invalid spool file '{oldest_path}': {e}. Removing."
                    )
                    self.dropped_batches_count += 1
                    try:
                        os.remove(oldest_path)
                        self._recalculate_total_bytes()
                    except OSError:
                        pass
                except OSError as e:
                    logger.warning(
                        f"Transient OS error reading spool file '{oldest_path}': {e}"
                    )
                    return None
            return None

    def remove_batch(self, file_path: str) -> bool:
        """
        Remove a batch file after successful delivery or unrecoverable client error.

        Args:
            file_path: Full path to the spool file

        Returns:
            True if removed successfully, False otherwise
        """
        if not file_path:
            return False

        with self._lock:
            try:
                if os.path.exists(file_path):
                    size = os.path.getsize(file_path)
                    os.remove(file_path)
                    self.total_spool_bytes = max(0, self.total_spool_bytes - size)
                    logger.debug(f"Removed delivered spool file: {file_path}")
                    return True
                return False
            except OSError as e:
                logger.error(f"Failed to remove spool file '{file_path}': {e}")
                self._recalculate_total_bytes()
                return False

    def count(self) -> int:
        """Return the number of spooled batches"""
        with self._lock:
            return len(self._get_batch_files_unlocked())

    def total_bytes(self) -> int:
        """Return the total spool size in bytes"""
        with self._lock:
            return self.total_spool_bytes

    def clear(self) -> None:
        """Delete all spooled batches (primarily for test cleanup)"""
        with self._lock:
            for fname in os.listdir(self.spool_dir):
                if fname.startswith("batch_") and (
                    fname.endswith(".json") or fname.endswith(".json.tmp")
                ):
                    fpath = os.path.join(self.spool_dir, fname)
                    try:
                        if os.path.isfile(fpath):
                            os.remove(fpath)
                    except OSError:
                        pass
            self.total_spool_bytes = 0
