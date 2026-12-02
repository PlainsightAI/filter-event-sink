"""
Background thread for event batching and HTTP posting
"""

import gzip
import json
import logging
import queue
import time
import uuid
from collections import deque
from queue import Queue
from threading import Event, Thread
from typing import Optional

import requests

from .cloudevents import build_cloudevent
from .config import FilterEventSinkConfig
from .spool import DiskSpool, parse_retry_after

logger = logging.getLogger(__name__)


class EventSinkThread(Thread):
    """
    Background thread that accumulates events and POSTs them to API endpoint

    Implements batch flushing based on:
    - Size limit (max_batch_size_bytes)
    - Count limit (max_batch_events)
    - Time limit (flush_interval_seconds)

    Supports durable on-disk spooling:
    - Bounded, size-capped directory spooling
    - Oldest-first FIFO replay
    - 408, 429, 503, 5xx, and network error retries with Retry-After and exponential backoff
    - Stable batch ID header (X-Batch-ID) preserved across retries
    - Fallback to in-memory buffering when spool is not configured or volume is unwritable
    """

    def __init__(
        self, event_queue: Queue, config: FilterEventSinkConfig, stop_evt: Event
    ):
        super().__init__(daemon=True, name='EventSinkThread')
        self.event_queue = event_queue
        self.config = config
        self.stop_evt = stop_evt

        # Batch state
        self.batch_buffer: list[dict] = []
        self.batch_size_bytes = 0
        self.last_flush_time = time.time()

        # Retry / Delivery state
        self.next_retry_time = 0.0
        self.consecutive_failures = 0
        self.in_memory_batch: Optional[dict] = None
        self.in_memory_spool_backlog: deque[dict] = deque()
        self.in_memory_spool_backlog_bytes = 0
        self.max_backlog_batches = 100

        # On-disk Spool
        self.spool: Optional[DiskSpool] = None
        if self.config.spool_dir:
            try:
                self.spool = DiskSpool(
                    spool_dir=self.config.spool_dir,
                    max_bytes=self.config.spool_max_bytes,
                )
                logger.info(
                    f"On-disk spool enabled at '{self.config.spool_dir}' "
                    f"(max_bytes={self.config.spool_max_bytes})"
                )
            except Exception as e:
                logger.warning(
                    f"Failed to initialize on-disk spool at '{self.config.spool_dir}': {e}. "
                    "Falling back to in-memory mode."
                )
                self.spool = None

        # HTTP session for connection pooling
        self.session = requests.Session()
        self.session.headers.update(
            {
                'Authorization': f'Bearer {self.config.api_token}',
                'Content-Type': 'application/cloudevents-batch+json',
            }
        )

        # Add custom headers if provided
        if self.config.api_custom_headers:
            self.session.headers.update(self.config.api_custom_headers)
            logger.info(
                f"Added custom headers: {list(self.config.api_custom_headers.keys())}"
            )

        # API endpoint URL
        self.api_url = self.config.api_endpoint

        # Get pipeline_id from config
        self.pipeline_id = self.config.pipeline_id

        logger.info(
            f"EventSinkThread initialized: endpoint={self.api_url}, "
            f"pipeline_id={self.pipeline_id}, "
            f"max_batch_events={self.config.max_batch_events}, "
            f"flush_interval={self.config.flush_interval_seconds}s, "
            f"spool_enabled={self.spool is not None}"
        )

    def stop(self) -> None:
        """Stop the thread and wait for graceful shutdown"""
        logger.info("Stopping EventSinkThread...")
        self.stop_evt.set()
        self.join(timeout=30)
        if self.is_alive():
            logger.warning("EventSinkThread did not stop gracefully within timeout")
        else:
            logger.info("EventSinkThread stopped successfully")

    def run(self) -> None:
        """Main thread loop: accumulate events, spool batches, and post serially"""
        logger.info("EventSinkThread started")

        try:
            while not self.stop_evt.is_set():
                # 1. Drain available events from queue into batch_buffer
                self._drain_queue(timeout=0.1)

                # 2. Check if batch_buffer should flush to spool or in-memory
                if self._should_flush():
                    self._flush_batch()

                # 3. Process pending batches (spooled or in-memory)
                self._process_pending_batches()

        except Exception as e:
            logger.error(f"Unexpected error in EventSinkThread: {e}", exc_info=True)

        finally:
            # Drain all queued events completely on shutdown
            self._drain_queue_shutdown()
            if self.batch_buffer:
                logger.info(
                    f"Flushing {len(self.batch_buffer)} remaining events on shutdown"
                )
                self._flush_batch()

            # Attempt a final delivery round on shutdown
            if (
                self.in_memory_batch
                or self.in_memory_spool_backlog
                or (self.spool and self.spool.count() > 0)
            ):
                self._shutdown_delivery_pass()

            # Clean up session
            self.session.close()
            logger.info("EventSinkThread cleanup completed")

    def _drain_queue(self, timeout: float = 0.1) -> None:
        """Drain events from queue into batch buffer"""
        try:
            event = self.event_queue.get(timeout=timeout)
            self._add_event_to_batch(event)
            if self._should_flush():
                self._flush_batch()
        except queue.Empty:
            return

        # Drain remaining queued events up to max_batch_events without blocking
        drained = 0
        while not self.stop_evt.is_set() and drained < self.config.max_batch_events:
            try:
                event = self.event_queue.get_nowait()
                drained += 1
                self._add_event_to_batch(event)
                if self._should_flush():
                    self._flush_batch()
            except queue.Empty:
                break

    def _drain_queue_shutdown(self) -> None:
        """Completely drain all queued events into batch buffer on shutdown"""
        while True:
            try:
                event = self.event_queue.get_nowait()
                self._add_event_to_batch(event)
                if self._should_flush():
                    self._flush_batch()
            except queue.Empty:
                break

    def _add_event_to_batch(self, event: dict) -> None:
        """Add event to batch buffer, updating serialized size and flushing when size limit is reached"""
        cloudevent = build_cloudevent(
            event=event,
            pipeline_id=self.pipeline_id,
            event_source_base=self.config.event_source_base,
        )
        event_json = json.dumps(cloudevent)
        event_size = len(event_json.encode('utf-8'))

        # Single event exceeding maximum batch size can never be accepted by the API
        if event_size + 2 > self.config.max_batch_size_bytes:
            logger.error(
                f"Oversized event ({event_size + 2} bytes) exceeds max_batch_size_bytes "
                f"({self.config.max_batch_size_bytes}); dropping event"
            )
            if self.spool:
                self.spool.dropped_events_count += 1
            return

        # If adding this event to existing buffer would exceed max_batch_size_bytes, flush current batch first
        projected_size = self.batch_size_bytes + event_size + 2
        if self.batch_buffer and projected_size > self.config.max_batch_size_bytes:
            self._flush_batch()

        self.batch_buffer.append(cloudevent)
        self.batch_size_bytes += event_size + 2

    def _should_flush(self) -> bool:
        """Check if batch should be flushed"""
        if not self.batch_buffer:
            return False

        # Check size limit
        if self.batch_size_bytes >= self.config.max_batch_size_bytes:
            logger.debug(
                f"Flushing batch: size limit reached ({self.batch_size_bytes} bytes)"
            )
            return True

        # Check count limit
        if len(self.batch_buffer) >= self.config.max_batch_events:
            logger.debug(
                f"Flushing batch: count limit reached ({len(self.batch_buffer)} events)"
            )
            return True

        # Check time limit
        time_since_last_flush = time.time() - self.last_flush_time
        if time_since_last_flush >= self.config.flush_interval_seconds:
            logger.debug(
                f"Flushing batch: time limit reached "
                f"({time_since_last_flush:.1f}s >= {self.config.flush_interval_seconds}s)"
            )
            return True

        return False

    def _reset_retry_state(self) -> None:
        """Reset failure counter and retry cooldown after successful delivery or client-error discard"""
        self.consecutive_failures = 0
        self.next_retry_time = 0.0

    def _log_client_error(
        self,
        status_code: Optional[int],
        batch_id: str,
        response: Optional[requests.Response],
    ) -> None:
        """Log non-retryable client error details"""
        err_text = response.text[:500] if response is not None else ""
        logger.error(
            f"Client error {status_code} for batch {batch_id}, discarding: {err_text}"
        )

    def _append_spool_backlog(self, batch_id: str, events: list[dict]) -> None:
        """Append a failed-spool batch to the in-memory backlog with capacity cap"""
        batch_size = sum(len(json.dumps(e).encode('utf-8')) + 2 for e in events)
        max_bytes = (
            self.config.spool_max_bytes
            if self.config.spool_max_bytes
            else 100 * 1024 * 1024
        )
        while self.in_memory_spool_backlog and (
            len(self.in_memory_spool_backlog) >= self.max_backlog_batches
            or self.in_memory_spool_backlog_bytes + batch_size > max_bytes
        ):
            dropped = self.in_memory_spool_backlog.popleft()
            dropped_size = dropped.get('size_bytes', 0)
            self.in_memory_spool_backlog_bytes = max(
                0, self.in_memory_spool_backlog_bytes - dropped_size
            )
            if self.spool:
                self.spool.dropped_batches_count += 1
                self.spool.dropped_events_count += len(dropped['events'])
            logger.warning(
                f"In-memory spool backlog cap reached; dropping oldest backlog batch "
                f"{dropped['batch_id']} ({len(dropped['events'])} events, {dropped_size} bytes)"
            )

        self.in_memory_spool_backlog.append(
            {
                'batch_id': batch_id,
                'events': events,
                'created_at': time.time(),
                'size_bytes': batch_size,
            }
        )
        self.in_memory_spool_backlog_bytes += batch_size

    def _flush_batch(self) -> bool:
        """Flush current batch to spool or in-memory holding"""
        if not self.batch_buffer:
            return True

        batch_count = len(self.batch_buffer)
        batch_size = self.batch_size_bytes
        events = list(self.batch_buffer)
        batch_id = str(uuid.uuid4())

        self.batch_buffer = []
        self.batch_size_bytes = 0
        self.last_flush_time = time.time()

        if self.spool:
            # Durable on-disk spool
            # First try flushing any queued in-memory backlog from previous disk write failures
            self._flush_spool_backlog()

            if not self.in_memory_spool_backlog:
                try:
                    self.spool.write_batch(events=events, batch_id=batch_id)
                    logger.debug(
                        f"Flushed batch {batch_id} ({batch_count} events, {batch_size} bytes) to on-disk spool"
                    )
                    return True
                except OSError as e:
                    logger.error(
                        f"Failed to write batch {batch_id} to spool ({e}); queueing in in-memory backlog"
                    )
                    self._append_spool_backlog(batch_id, events)
                    return False
                except ValueError as e:
                    logger.error(
                        f"Cannot spool batch {batch_id}: {e}; discarding batch"
                    )
                    return False
            else:
                # Spool write backlog exists; append to maintain strict FIFO order
                self._append_spool_backlog(batch_id, events)
                return False
        else:
            # Fallback in-memory mode: preserve FIFO ordering
            if self.in_memory_batch is not None:
                prev = self.in_memory_batch
                self.in_memory_batch = None
                self._reset_retry_state()
                self._post_batch(prev['events'], batch_id=prev['batch_id'])

            self.in_memory_batch = {
                'batch_id': batch_id,
                'events': events,
                'created_at': time.time(),
            }
            return True

    def _flush_spool_backlog(self) -> None:
        """Attempt to flush in-memory backlog batches into on-disk spool"""
        if not self.spool or not self.in_memory_spool_backlog:
            return

        while self.in_memory_spool_backlog:
            candidate = self.in_memory_spool_backlog[0]
            try:
                self.spool.write_batch(
                    events=candidate['events'],
                    batch_id=candidate['batch_id'],
                    created_at=candidate['created_at'],
                )
                popped = self.in_memory_spool_backlog.popleft()
                self.in_memory_spool_backlog_bytes = max(
                    0, self.in_memory_spool_backlog_bytes - popped.get('size_bytes', 0)
                )
            except OSError:
                break
            except ValueError as e:
                logger.error(
                    f"Discarding invalid backlog batch {candidate['batch_id']}: {e}"
                )
                popped = self.in_memory_spool_backlog.popleft()
                self.in_memory_spool_backlog_bytes = max(
                    0, self.in_memory_spool_backlog_bytes - popped.get('size_bytes', 0)
                )

    def _process_pending_batches(self) -> None:
        """Process pending batches from spool or in-memory holding serially"""
        now = time.time()
        if now < self.next_retry_time:
            # In retry backoff cooldown
            return

        if self.spool:
            # Try to persist any in-memory backlog if disk is accessible
            self._flush_spool_backlog()

            batches_sent = 0
            max_batches_per_cycle = 5

            # 1. First drain existing on-disk spooled batches in FIFO order
            while (
                self.spool.count() > 0
                and time.time() >= self.next_retry_time
                and not self.stop_evt.is_set()
                and batches_sent < max_batches_per_cycle
            ):
                spooled = self.spool.peek_oldest()
                if not spooled:
                    break

                batch_id = spooled.batch_id
                events = spooled.events
                status_code, response, exc = self._send_batch_request(events, batch_id)

                if status_code == 202:
                    # Success
                    self.spool.remove_batch(spooled.file_path)
                    self._reset_retry_state()
                    batches_sent += 1
                    logger.info(
                        f"Successfully posted batch {batch_id} ({len(events)} events) to API"
                    )
                elif self._is_retryable_status(status_code, exc, response):
                    self._handle_retryable_failure(status_code, response, exc, batch_id)
                    break
                else:
                    # Non-retryable client error (e.g., 413 Payload Too Large, 415, 422, or 400 bad batch)
                    self._log_client_error(status_code, batch_id, response)
                    self.spool.remove_batch(spooled.file_path)
                    self._reset_retry_state()

            # 2. If on-disk spool is empty but backlog exists (e.g. disk remains full/read-only),
            # deliver directly from in-memory backlog in FIFO order
            if self.spool.count() == 0 and self.in_memory_spool_backlog:
                while (
                    self.in_memory_spool_backlog
                    and time.time() >= self.next_retry_time
                    and not self.stop_evt.is_set()
                    and batches_sent < max_batches_per_cycle
                ):
                    candidate = self.in_memory_spool_backlog[0]
                    batch_id = candidate['batch_id']
                    events = candidate['events']
                    status_code, response, exc = self._send_batch_request(
                        events, batch_id
                    )

                    if status_code == 202:
                        popped = self.in_memory_spool_backlog.popleft()
                        self.in_memory_spool_backlog_bytes = max(
                            0,
                            self.in_memory_spool_backlog_bytes
                            - popped.get('size_bytes', 0),
                        )
                        self._reset_retry_state()
                        batches_sent += 1
                        logger.info(
                            f"Successfully posted backlog batch {batch_id} ({len(events)} events) to API"
                        )
                    elif self._is_retryable_status(status_code, exc, response):
                        self._handle_retryable_failure(
                            status_code, response, exc, batch_id
                        )
                        break
                    else:
                        self._log_client_error(status_code, batch_id, response)
                        popped = self.in_memory_spool_backlog.popleft()
                        self.in_memory_spool_backlog_bytes = max(
                            0,
                            self.in_memory_spool_backlog_bytes
                            - popped.get('size_bytes', 0),
                        )
                        self._reset_retry_state()

        elif self.in_memory_batch:
            batch_id = self.in_memory_batch['batch_id']
            events = self.in_memory_batch['events']
            status_code, response, exc = self._send_batch_request(events, batch_id)

            if status_code == 202:
                self.in_memory_batch = None
                self._reset_retry_state()
                logger.info(
                    f"Successfully posted in-memory batch {batch_id} ({len(events)} events) to API"
                )
            elif self._is_retryable_status(status_code, exc, response):
                self._handle_retryable_failure(status_code, response, exc, batch_id)
                if self.consecutive_failures >= self.config.max_retries:
                    logger.error(
                        f"Failed to post in-memory batch {batch_id} after {self.config.max_retries} attempts, dropping"
                    )
                    self.in_memory_batch = None
                    self._reset_retry_state()
            else:
                self._log_client_error(status_code, batch_id, response)
                self.in_memory_batch = None
                self._reset_retry_state()

    def _is_retryable_status(
        self,
        status_code: Optional[int],
        exc: Optional[Exception],
        response: Optional[requests.Response] = None,
    ) -> bool:
        """Determine if a failure is retryable"""
        if exc is not None:
            return True
        if status_code is None:
            return True
        # Retry 408 (Request Timeout), 429 (Too Many Requests), 503 (Service Unavailable), and all 5xx
        if status_code in (408, 429, 503) or status_code >= 500:
            return True
        # In spool mode, 401 (auth rotation), 403, and 404 (pipeline provisioning)
        # describe the pipeline/auth state rather than an invalid batch, so they must be retried with backoff.
        if self.spool is not None:
            if status_code in (401, 403, 404):
                return True
            if status_code == 400:
                # Differentiate between pipeline not ready ("invalid status") vs invalid batch payload ("invalid events")
                if response is not None and response.text:
                    resp_text = response.text.lower()
                    if (
                        "invalid status" in resp_text
                        or "not ready" in resp_text
                        or "provisioning" in resp_text
                    ):
                        return True
                    if (
                        "invalid events" in resp_text
                        or "payload" in resp_text
                        or "too large" in resp_text
                    ):
                        return False
                return True
        return False

    def _handle_retryable_failure(
        self,
        status_code: Optional[int],
        response: Optional[requests.Response],
        exc: Optional[Exception],
        batch_id: str,
    ) -> None:
        """Handle backoff and Retry-After scheduling for retryable errors"""
        self.consecutive_failures += 1

        retry_after_delay = None
        if response is not None and 'Retry-After' in response.headers:
            retry_after_delay = parse_retry_after(response.headers.get('Retry-After'))

        if retry_after_delay is not None:
            delay = min(retry_after_delay, self.config.max_retry_backoff_seconds)
            logger.warning(
                f"Received HTTP {status_code} with Retry-After: {delay:.1f}s for batch {batch_id} "
                f"(attempt {self.consecutive_failures})"
            )
        else:
            delay = min(
                self.config.max_retry_backoff_seconds,
                self.config.retry_backoff_base
                ** min(self.consecutive_failures - 1, 10),
            )
            if exc:
                logger.warning(
                    f"Request error on attempt {self.consecutive_failures} for batch {batch_id}: {exc}. "
                    f"Retrying in {delay:.1f}s..."
                )
            else:
                logger.warning(
                    f"Server/Transient error {status_code} on attempt {self.consecutive_failures} for batch {batch_id}. "
                    f"Retrying in {delay:.1f}s..."
                )

        self.next_retry_time = time.time() + delay

    def _send_batch_request(
        self, batch: list[dict], batch_id: str
    ) -> tuple[Optional[int], Optional[requests.Response], Optional[Exception]]:
        """
        Execute a single HTTP POST request for a batch.

        Args:
            batch: List of CloudEvent dicts
            batch_id: Stable batch UUID sent as X-Batch-ID header

        Returns:
            Tuple of (status_code, response_object, exception_if_any)
        """
        payload = json.dumps(batch).encode('utf-8')
        headers = {'X-Batch-ID': batch_id}

        if self.config.enable_gzip:
            payload = gzip.compress(
                payload, compresslevel=self.config.gzip_compression_level
            )
            headers['Content-Encoding'] = 'gzip'

        try:
            response = self.session.post(
                self.api_url,
                data=payload,
                headers=headers,
                timeout=self.config.request_timeout_seconds,
            )
            return response.status_code, response, None
        except requests.exceptions.RequestException as e:
            return None, None, e

    def _post_batch(self, batch: list[dict], batch_id: Optional[str] = None) -> bool:
        """
        POST batch to API with retry logic.
        Maintains backwards compatibility for tests and direct callers.
        """
        if not batch_id:
            batch_id = str(uuid.uuid4())

        for attempt in range(self.config.max_retries):
            status_code, response, exc = self._send_batch_request(batch, batch_id)

            if status_code == 202:
                return True

            if self._is_retryable_status(status_code, exc, response):
                reason = (
                    f"exception ({exc})" if exc is not None else f"HTTP {status_code}"
                )
                logger.warning(
                    f"Transient failure ({reason}) for batch {batch_id} on attempt "
                    f"{attempt + 1}/{self.config.max_retries}"
                )
                retry_after_delay = None
                if response is not None and 'Retry-After' in response.headers:
                    retry_after_delay = parse_retry_after(
                        response.headers.get('Retry-After')
                    )

                if attempt < self.config.max_retries - 1:
                    if retry_after_delay is not None:
                        sleep_time = min(
                            retry_after_delay, self.config.max_retry_backoff_seconds
                        )
                    else:
                        sleep_time = min(
                            self.config.max_retry_backoff_seconds,
                            self.config.retry_backoff_base**attempt,
                        )
                    logger.info(f"Retrying batch {batch_id} in {sleep_time:.1f}s...")
                    if self.stop_evt.is_set():
                        # During shutdown, stop_evt is already set; sleep directly to allow retries within join timeout
                        time.sleep(sleep_time)
                    elif self.stop_evt.wait(timeout=sleep_time):
                        break
                    continue
                else:
                    break
            else:
                self._log_client_error(status_code, batch_id, response)
                return False

        logger.error(
            f"Failed to post batch {batch_id} after {self.config.max_retries} attempts"
        )
        return False

    def _shutdown_delivery_pass(self) -> None:
        """Attempt to post remaining batches during shutdown"""
        if self.spool:
            # In spool mode, try to deliver spooled batches quickly before exiting
            while self.spool.count() > 0:
                spooled = self.spool.peek_oldest()
                if not spooled:
                    break
                status_code, response, exc = self._send_batch_request(
                    spooled.events, spooled.batch_id
                )
                if status_code == 202:
                    self.spool.remove_batch(spooled.file_path)
                else:
                    # If API is unreachable on shutdown, stop attempting; batches remain safely spooled
                    logger.warning(
                        f"Shutdown: API unavailable ({status_code or exc}). "
                        f"{self.spool.count()} batches remain durable on disk."
                    )
                    break

            # If any un-spooled backlog batches remain from disk write failures, attempt to deliver them
            # Only deliver backlog if on-disk spool is empty to maintain strict FIFO ordering
            if self.spool.count() == 0:
                while self.in_memory_spool_backlog:
                    candidate = self.in_memory_spool_backlog[0]
                    success = self._post_batch(
                        candidate['events'],
                        batch_id=candidate['batch_id'],
                    )
                    if success:
                        self.in_memory_spool_backlog.popleft()
                    else:
                        break

            # Account for any remaining undelivered in-memory backlog batches
            if self.in_memory_spool_backlog:
                dropped_cnt = len(self.in_memory_spool_backlog)
                dropped_evts = sum(
                    len(b['events']) for b in self.in_memory_spool_backlog
                )
                self.spool.dropped_batches_count += dropped_cnt
                self.spool.dropped_events_count += dropped_evts
                logger.error(
                    f"Shutdown: Dropping {dropped_cnt} undelivered in-memory backlog batches "
                    f"({dropped_evts} events)"
                )
                self.in_memory_spool_backlog.clear()
                self.in_memory_spool_backlog_bytes = 0
        elif self.in_memory_batch:
            success = self._post_batch(
                self.in_memory_batch['events'],
                batch_id=self.in_memory_batch['batch_id'],
            )
            if success:
                self.in_memory_batch = None
            else:
                logger.error(
                    f"Shutdown: Failed to deliver in-memory batch "
                    f"{self.in_memory_batch['batch_id']} after retries"
                )
