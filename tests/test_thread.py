#!/usr/bin/env python

"""
Unit tests for EventSinkThread

Tests batch accumulation, HTTP posting, retry logic, and thread lifecycle
"""

import gzip
import json
import time
import unittest
from queue import Queue
from threading import Event

import responses

from filter_event_sink import EventSinkThread, FilterEventSink, FilterEventSinkConfig


class TestBatchAccumulation(unittest.TestCase):
    """Test batch accumulation and flush conditions"""

    def setUp(self):
        """Set up test thread"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            max_batch_size_bytes=1000,  # Small for testing
            max_batch_events=5,
            flush_interval_seconds=1.0,
        )
        self.config = FilterEventSink.normalize_config(config)
        self.thread = EventSinkThread(
            event_queue=Queue(), config=self.config, stop_evt=Event()
        )

    def test_should_flush_size_limit(self):
        """Test flush on size limit"""
        # Add events until size limit reached
        for i in range(10):
            event = {'topic': 'main', 'data': {'index': i, 'large_data': 'x' * 100}}
            self.thread._add_event_to_batch(event)

        self.assertTrue(self.thread._should_flush())

    def test_should_flush_count_limit(self):
        """Test flush on count limit"""
        # Add exactly max_batch_events
        for i in range(self.config.max_batch_events):
            event = {'topic': 'main', 'data': {'index': i}}
            self.thread._add_event_to_batch(event)

        self.assertTrue(self.thread._should_flush())

    def test_should_flush_time_limit(self):
        """Test flush on time limit"""
        # Add one event
        event = {'topic': 'main', 'data': {'test': 'data'}}
        self.thread._add_event_to_batch(event)

        # Should not flush immediately
        self.assertFalse(self.thread._should_flush())

        # Wait for time limit
        time.sleep(1.1)

        # Should flush now
        self.assertTrue(self.thread._should_flush())

    def test_should_not_flush_empty_batch(self):
        """Test that empty batch doesn't trigger flush"""
        self.assertFalse(self.thread._should_flush())


class TestHTTPPosting(unittest.TestCase):
    """Test HTTP posting with retry logic"""

    def setUp(self):
        """Set up test thread"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            max_retries=3,
            retry_backoff_base=0.1,  # Fast retries for testing
        )
        self.config = FilterEventSink.normalize_config(config)
        self.thread = EventSinkThread(
            event_queue=Queue(), config=self.config, stop_evt=Event()
        )

    @responses.activate
    def test_successful_post(self):
        """Test successful HTTP POST"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        result = self.thread._post_batch(batch)

        self.assertTrue(result)
        self.assertEqual(len(responses.calls), 1)

    @responses.activate
    def test_retry_on_server_error(self):
        """Test retry on 500 error"""
        # First two attempts fail, third succeeds
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=500,
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=500,
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        result = self.thread._post_batch(batch)

        self.assertTrue(result)
        self.assertEqual(len(responses.calls), 3)

    @responses.activate
    def test_no_retry_on_client_error(self):
        """Test no retry on 400 error"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=400,
            json={'error': 'Bad request'},
        )

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        result = self.thread._post_batch(batch)

        self.assertFalse(result)
        self.assertEqual(len(responses.calls), 1)  # No retry

    @responses.activate
    def test_retry_exhaustion(self):
        """Test all retries exhausted"""
        # All attempts fail
        for _ in range(3):
            responses.add(
                responses.POST,
                'https://api.example.com/filter-pipelines/test/events',
                status=500,
            )

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        result = self.thread._post_batch(batch)

        self.assertFalse(result)
        self.assertEqual(len(responses.calls), 3)

    @responses.activate
    def test_gzip_compression(self):
        """Test that payload is gzipped when enabled"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        self.config.enable_gzip = True
        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        self.thread._post_batch(batch)

        # Check that Content-Encoding header was set
        request = responses.calls[0].request
        self.assertEqual(request.headers.get('Content-Encoding'), 'gzip')

        # Check that body is gzipped
        decompressed = gzip.decompress(request.body)
        data = json.loads(decompressed)
        self.assertEqual(len(data), 1)

    @responses.activate
    def test_no_compression_when_disabled(self):
        """Test that payload is not gzipped when disabled"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        self.config.enable_gzip = False
        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        self.thread._post_batch(batch)

        # Check that Content-Encoding header was not set
        request = responses.calls[0].request
        self.assertNotIn('Content-Encoding', request.headers)

        # Check that body is plain JSON
        data = json.loads(request.body)
        self.assertEqual(len(data), 1)

    @responses.activate
    def test_custom_headers_sent(self):
        """Test that custom headers are sent in HTTP requests"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        # Create config with custom headers
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            api_custom_headers={
                'X-Scope-OrgID': '48eec17d-3089-4d13-a107-24f5f4cf84c7',
                'X-Custom-Header': 'custom-value',
            },
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        result = thread._post_batch(batch)

        self.assertTrue(result)
        self.assertEqual(len(responses.calls), 1)

        # Verify custom headers were sent
        request = responses.calls[0].request
        self.assertEqual(
            request.headers['X-Scope-OrgID'], '48eec17d-3089-4d13-a107-24f5f4cf84c7'
        )
        self.assertEqual(request.headers['X-Custom-Header'], 'custom-value')

    @responses.activate
    def test_batch_id_header_sent_and_reused_on_retries(self):
        """Test that X-Batch-ID header is sent and preserved across retries"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=500,
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        custom_batch_id = 'stable-uuid-12345'
        result = self.thread._post_batch(batch, batch_id=custom_batch_id)

        self.assertTrue(result)
        self.assertEqual(len(responses.calls), 2)
        # Both attempts must have the same stable X-Batch-ID header
        self.assertEqual(
            responses.calls[0].request.headers['X-Batch-ID'], custom_batch_id
        )
        self.assertEqual(
            responses.calls[1].request.headers['X-Batch-ID'], custom_batch_id
        )

    @responses.activate
    def test_retry_on_408_request_timeout(self):
        """Test retry on HTTP 408 Request Timeout"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=408,
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        result = self.thread._post_batch(batch)

        self.assertTrue(result)
        self.assertEqual(len(responses.calls), 2)

    @responses.activate
    def test_retry_on_429_too_many_requests(self):
        """Test retry on HTTP 429 Too Many Requests"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=429,
            headers={'Retry-After': '0.05'},
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        result = self.thread._post_batch(batch)

        self.assertTrue(result)
        self.assertEqual(len(responses.calls), 2)

    @responses.activate
    def test_retry_on_503_service_unavailable(self):
        """Test retry on HTTP 503 Service Unavailable"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=503,
            headers={'Retry-After': '0.05'},
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        batch = [{'id': '1', 'type': 'test', 'source': 'test', 'specversion': '1.0'}]
        result = self.thread._post_batch(batch)

        self.assertTrue(result)
        self.assertEqual(len(responses.calls), 2)


class TestThreadLifecycle(unittest.TestCase):
    """Test thread lifecycle management"""

    def test_thread_start_and_stop(self):
        """Test that thread starts and stops gracefully"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())

        # Start thread
        thread.start()
        self.assertTrue(thread.is_alive())

        # Stop thread
        thread.stop()
        self.assertFalse(thread.is_alive())

    @responses.activate
    def test_final_flush_on_shutdown(self):
        """Test that remaining events are flushed on shutdown"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            flush_interval_seconds=100,  # Very long to prevent time-based flush
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())

        # Add events to batch (but don't flush)
        event = {'topic': 'main', 'data': {'test': 'data'}}
        thread._add_event_to_batch(event)

        # Start and stop thread
        thread.start()
        time.sleep(0.1)  # Let thread initialize
        thread.stop()

        # Should have flushed on shutdown
        self.assertEqual(len(responses.calls), 1)


class TestSpoolThreadOperations(unittest.TestCase):
    """Test thread operations when on-disk spool is active"""

    def setUp(self):
        import tempfile

        self.temp_dir = tempfile.mkdtemp(prefix="test_thread_spool_")

    def tearDown(self):
        import os
        import shutil

        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    @responses.activate
    def test_spool_replay_and_drain(self):
        """Test that batches spooled to disk are posted in FIFO order and cleaned up"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            flush_interval_seconds=0.1,
            max_batch_events=2,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )
        self.assertIsNotNone(thread.spool)

        thread.start()
        try:
            # Enqueue 4 events (will form 2 batches)
            for i in range(4):
                event_queue.put({'topic': 'main', 'data': {'event_num': i}})

            # Wait for thread to process and post
            time.sleep(0.5)

            # Check that API received batches
            self.assertGreaterEqual(len(responses.calls), 2)
            # Spool should be empty after successful posts
            self.assertEqual(thread.spool.count(), 0)
        finally:
            thread.stop()

    @responses.activate
    def test_client_error_413_discarded_from_spool(self):
        """Test that non-retryable 413 Payload Too Large client error discards batch from spool"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=413,
            json={'error': 'Payload Too Large'},
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            flush_interval_seconds=0.1,
            max_batch_events=2,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )
        thread.start()
        try:
            event_queue.put({'topic': 'main', 'data': {'bad': 'event'}})
            time.sleep(0.5)

            # API called once with 413
            self.assertEqual(len(responses.calls), 1)
            # Batch should be discarded from spool, not retried
            self.assertEqual(thread.spool.count(), 0)
        finally:
            thread.stop()

    @responses.activate
    def test_pipeline_errors_retried_in_spool_mode(self):
        """Test that 401, 404, 400 (pipeline provisioning/auth) are retried in spool mode without deleting the spool"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=401,
            json={'error': 'Unauthorized'},
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            flush_interval_seconds=0.05,
            max_batch_events=2,
            retry_backoff_base=1.1,
            max_retry_backoff_seconds=0.1,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )
        thread.start()
        try:
            event_queue.put({'topic': 'main', 'data': {'event': 1}})
            # Wait for retry to succeed
            time.sleep(0.5)

            # Should have retried and then succeeded
            self.assertGreaterEqual(len(responses.calls), 2)
            self.assertEqual(thread.spool.count(), 0)
        finally:
            thread.stop()

    @responses.activate
    def test_spool_write_failure_preserves_fifo_delivery(self):
        """Test that repeated OSError in spool.write_batch keeps batches in backlog and delivers all in FIFO order"""
        from unittest.mock import patch

        received_batch_indices = []

        def capture_callback(request):
            body = request.body
            if request.headers.get("Content-Encoding") == "gzip":
                import gzip

                body = gzip.decompress(body)
            data = json.loads(body)
            for ev in data:
                received_batch_indices.append(ev["data"]["batch_idx"])
            return (202, {}, "")

        responses.add_callback(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            callback=capture_callback,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            flush_interval_seconds=0.05,
            max_batch_events=1,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )

        # Mock write_batch to raise OSError simulating disk full/read-only
        with patch.object(
            thread.spool, "write_batch", side_effect=OSError("Disk full")
        ):
            thread.start()
            try:
                for i in range(5):
                    event_queue.put({'topic': 'main', 'data': {'batch_idx': i}})
                    time.sleep(0.02)

                # Wait for thread to process and post all batches directly from backlog
                time.sleep(0.5)

                # All 5 batches must have been delivered in exact FIFO order
                self.assertEqual(received_batch_indices, [0, 1, 2, 3, 4])
                self.assertEqual(len(thread.in_memory_spool_backlog), 0)
            finally:
                thread.stop()

    def test_spool_backlog_capacity_cap_drops_oldest(self):
        """Test that in_memory_spool_backlog caps max batches and drops oldest"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())
        thread.max_backlog_batches = 3

        for i in range(5):
            thread._append_spool_backlog(
                batch_id=f"batch-{i}",
                events=[{'id': f'evt-{i}'}],
            )

        self.assertEqual(len(thread.in_memory_spool_backlog), 3)
        self.assertEqual(thread.spool.dropped_batches_count, 2)
        self.assertEqual(thread.spool.dropped_events_count, 2)
        remaining_ids = [b['batch_id'] for b in thread.in_memory_spool_backlog]
        self.assertEqual(remaining_ids, ["batch-2", "batch-3", "batch-4"])

    @responses.activate
    def test_shutdown_delivers_spool_backlog_when_spool_empty(self):
        """Test that shutdown delivery pass flushes in_memory_spool_backlog when spool count is 0"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            flush_interval_seconds=100.0,
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())
        thread._append_spool_backlog(
            batch_id="backlog-shutdown-1",
            events=[{'id': 'evt-backlog'}],
        )

        self.assertEqual(thread.spool.count(), 0)
        self.assertEqual(len(thread.in_memory_spool_backlog), 1)

        thread.stop_evt.set()
        thread.run()

        self.assertEqual(len(responses.calls), 1)
        self.assertEqual(len(thread.in_memory_spool_backlog), 0)

    @responses.activate
    def test_shutdown_accounts_dropped_backlog_when_spool_undelivered(self):
        """Test that when spool delivery fails on shutdown, backlog batches are recorded as dropped"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=503,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            flush_interval_seconds=100.0,
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())
        thread.spool.write_batch(events=[{'id': 'spooled'}], batch_id="spooled-1")
        thread._append_spool_backlog(
            batch_id="backlog-1",
            events=[{'id': 'b1'}, {'id': 'b2'}],
        )

        self.assertEqual(thread.spool.count(), 1)
        self.assertEqual(len(thread.in_memory_spool_backlog), 1)

        thread.stop_evt.set()
        thread.run()

        # Spooled batch remains on disk
        self.assertEqual(thread.spool.count(), 1)
        # Backlog batch was accounted as dropped
        self.assertEqual(thread.spool.dropped_batches_count, 1)
        self.assertEqual(thread.spool.dropped_events_count, 2)
        self.assertEqual(len(thread.in_memory_spool_backlog), 0)

    def test_spool_backlog_byte_capacity_cap(self):
        """Test that in_memory_spool_backlog drops oldest batches when byte size exceeds spool_max_bytes"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            max_batch_size_bytes=100,
            spool_max_bytes=300,
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())

        for i in range(5):
            thread._append_spool_backlog(
                batch_id=f"batch-{i}",
                events=[{'id': f'evt-{i}', 'data': 'x' * 50}],
            )

        self.assertLessEqual(thread.in_memory_spool_backlog_bytes, 300)
        self.assertGreater(thread.spool.dropped_batches_count, 0)

    @responses.activate
    def test_batch_size_framing_never_exceeds_max_batch_size_bytes(self):
        """Test that serialized JSON batch payloads never exceed max_batch_size_bytes even when events cross limits"""
        posted_payload_sizes = []

        def capture_callback(request):
            body = request.body
            if request.headers.get("Content-Encoding") == "gzip":
                import gzip

                body = gzip.decompress(body)
            posted_payload_sizes.append(len(body))
            return (202, {}, "")

        responses.add_callback(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            callback=capture_callback,
        )

        limit = 1000
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            max_batch_size_bytes=limit,
            flush_interval_seconds=100.0,
            max_batch_events=100,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )

        thread.start()
        try:
            for i in range(10):
                event_queue.put(
                    {'topic': 'main', 'data': {'padding': 'a' * 150, 'idx': i}}
                )
                time.sleep(0.01)

            time.sleep(0.3)
        finally:
            thread.stop()

        self.assertGreater(len(posted_payload_sizes), 0)
        for size in posted_payload_sizes:
            self.assertLessEqual(size, limit)

    def test_oversized_single_event_is_dropped(self):
        """Test that an event whose individual serialized size exceeds max_batch_size_bytes is dropped"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            max_batch_size_bytes=200,
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())

        thread._add_event_to_batch({'topic': 'main', 'data': {'huge': 'x' * 500}})
        self.assertEqual(len(thread.batch_buffer), 0)
        self.assertEqual(thread.spool.dropped_events_count, 1)

    @responses.activate
    def test_http_400_response_differentiation_retry_vs_discard(self):
        """Test that 400 for unready pipeline is retried, while 400 for bad batch is discarded"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            body='{"error": "invalid status: pipeline is provisioning"}',
            status=400,
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            retry_backoff_base=1.0,
            max_retry_backoff_seconds=0.01,
        )
        config = FilterEventSink.normalize_config(config)

        thread = EventSinkThread(event_queue=Queue(), config=config, stop_evt=Event())
        spool = thread.spool
        spool.write_batch(events=[{'id': 1}], batch_id="pipeline-not-ready-batch")

        # Cycle 1: sees 400 invalid status, sets retry backoff, does not discard
        thread._process_pending_batches()
        self.assertEqual(spool.count(), 1)
        self.assertEqual(thread.consecutive_failures, 1)

        # Allow cooldown and process again -> succeeds with 202
        thread.next_retry_time = 0.0
        thread._process_pending_batches()
        self.assertEqual(spool.count(), 0)
        self.assertEqual(thread.consecutive_failures, 0)

        # Now test 400 with "invalid events: bad schema" -> discarded immediately
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            body='{"error": "invalid events: bad payload"}',
            status=400,
        )
        spool.write_batch(events=[{'id': 2}], batch_id="bad-payload-batch")
        thread._process_pending_batches()
        # Bad batch should be discarded from spool and not block replay
        self.assertEqual(spool.count(), 0)
        self.assertEqual(thread.consecutive_failures, 0)

    @responses.activate
    def test_shutdown_drains_all_queued_events(self):
        """Test that all queued events are completely drained and flushed on shutdown"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            flush_interval_seconds=100.0,
            max_batch_events=10,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        # Put 50 events into queue before thread starts
        for i in range(50):
            event_queue.put({'topic': 'main', 'data': {'num': i}})

        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )
        # Immediately stop thread
        thread.stop_evt.set()
        # Run cleanup / shutdown pass
        thread.run()

        # Queue should be completely empty
        self.assertEqual(event_queue.qsize(), 0)

    def test_spool_init_failure_falls_back_to_in_memory(self):
        """Test that DiskSpool init failure falls back to in-memory mode gracefully"""
        from unittest.mock import patch

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
        )
        config = FilterEventSink.normalize_config(config)

        with patch(
            "filter_event_sink.thread.DiskSpool",
            side_effect=PermissionError("Permission denied"),
        ):
            thread = EventSinkThread(
                event_queue=Queue(), config=config, stop_evt=Event()
            )
            # Thread should start in in-memory mode without raising
            self.assertIsNone(thread.spool)

    @responses.activate
    def test_shutdown_delivery_pass_with_spool(self):
        """Test that spooled batches are attempted to be delivered on shutdown"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir=self.temp_dir,
            flush_interval_seconds=100.0,  # Long flush interval
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )
        event_queue.put({'topic': 'main', 'data': {'shutdown_event': 1}})

        thread.start()
        time.sleep(0.05)
        thread.stop()

        # Shutdown flush should have delivered the batch
        self.assertEqual(len(responses.calls), 1)
        self.assertEqual(thread.spool.count(), 0)


class TestInMemoryFallbackOperations(unittest.TestCase):
    """Test thread operations when in fallback in-memory mode"""

    @responses.activate
    def test_in_memory_fallback_fifo_ordering(self):
        """Test that in-memory fallback maintains FIFO ordering when multiple flushes occur"""
        received_batches = []

        def capture_callback(request):
            body = request.body
            if request.headers.get("Content-Encoding") == "gzip":
                import gzip

                body = gzip.decompress(body)
            data = json.loads(body)
            received_batches.append(data[0]["data"]["batch_index"])
            return (202, {}, "")

        responses.add_callback(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            callback=capture_callback,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir='',  # In-memory mode
            max_batch_events=1,
            flush_interval_seconds=0.05,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )
        self.assertIsNone(thread.spool)

        thread.start()
        try:
            for i in range(3):
                event_queue.put({'topic': 'main', 'data': {'batch_index': i}})
                time.sleep(0.02)

            time.sleep(0.5)
            self.assertEqual(received_batches, [0, 1, 2])
        finally:
            thread.stop()

    @responses.activate
    def test_shutdown_delivery_pass_with_in_memory(self):
        """Test that in-memory batch is delivered on shutdown"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir='',
            flush_interval_seconds=100.0,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )
        event_queue.put({'topic': 'main', 'data': {'in_memory_shutdown': 1}})

        thread.start()
        time.sleep(0.05)
        thread.stop()

        self.assertEqual(len(responses.calls), 1)
        self.assertIsNone(thread.in_memory_batch)

    @responses.activate
    def test_shutdown_in_memory_retries_transient_failure(self):
        """Test that in-memory batch retries transient failure during shutdown delivery pass"""
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=503,
            headers={'Retry-After': '0.05'},
        )
        responses.add(
            responses.POST,
            'https://api.example.com/filter-pipelines/test/events',
            status=202,
        )

        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir='',
            flush_interval_seconds=100.0,
            max_retries=3,
        )
        config = FilterEventSink.normalize_config(config)

        event_queue = Queue()
        thread = EventSinkThread(
            event_queue=event_queue, config=config, stop_evt=Event()
        )
        event_queue.put({'topic': 'main', 'data': {'in_memory_shutdown_retry': 1}})

        thread.start()
        time.sleep(0.05)
        thread.stop()

        # Should have made 2 attempts (503 then 202) during shutdown
        self.assertEqual(len(responses.calls), 2)
        self.assertIsNone(thread.in_memory_batch)


if __name__ == '__main__':
    unittest.main()
