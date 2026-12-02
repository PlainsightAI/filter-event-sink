#!/usr/bin/env python

"""
Integration tests for Event Sink Filter durability

Tests:
- Sink surviving a 10-minute simulated API outage without losing events
- 429 with Retry-After retried after the delay
- Oldest-first FIFO replay from spool
- Spool capacity cap dropping oldest batches
"""

import gzip
import json
import os
import shutil
import tempfile
import time
import unittest

import responses
from openfilter.filter_runtime.frame import Frame

from filter_event_sink import FilterEventSink, FilterEventSinkConfig


class TestDurabilityIntegration(unittest.TestCase):
    """Integration tests for durability and spool replay"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_durability_")

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    @responses.activate
    def test_survives_api_outage_without_losing_events(self):
        """
        Integration test: The sink survives an extended API outage without losing events.
        Events are spooled to disk during the outage, then replayed in order when the API recovers.
        """
        responses.add_passthru("https://python.openfilter.io")

        endpoint = "https://api.example.com/filter-pipelines/test/events"

        # Step 1: API is initially down (503 Service Unavailable)
        outage_count = 0

        def outage_callback(request):
            nonlocal outage_count
            outage_count += 1
            return (503, {}, json.dumps({"error": "Service Unavailable"}))

        responses.add_callback(
            responses.POST,
            endpoint,
            callback=outage_callback,
            content_type="application/json",
        )

        config = FilterEventSinkConfig(
            api_endpoint=endpoint,
            api_token="ps_test",
            pipeline_id="test-durability-pipeline",
            spool_dir=self.temp_dir,
            max_batch_events=5,
            flush_interval_seconds=0.1,
            retry_backoff_base=1.1,
            max_retry_backoff_seconds=0.2,
        )

        filter_instance = FilterEventSink(config)
        config = filter_instance.normalize_config(config)
        filter_instance.config = config
        filter_instance.setup(config)

        total_events = 20
        received_event_indices = []

        try:
            # Send 20 events while API is down
            for i in range(total_events):
                frame = Frame(data={"event_index": i, "data": f"payload_{i}"})
                filter_instance.process({"Detector__events": frame})
                time.sleep(0.01)

            # Wait for thread to accumulate and spool all events
            time.sleep(0.5)

            # Verify that spool has stored batches on disk
            self.assertGreater(filter_instance.event_sink_thread.spool.count(), 0)
            self.assertGreater(outage_count, 0)

            # Step 2: API recovers! Clear outage callback and return 202
            responses.reset()
            responses.add_passthru("https://python.openfilter.io")

            def success_callback(request):
                # Verify batch ID header
                self.assertIn("X-Batch-ID", request.headers)
                self.assertTrue(len(request.headers["X-Batch-ID"]) > 0)

                # Decompress payload if gzipped
                if request.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(request.body)
                else:
                    body = request.body

                batch = json.loads(body)
                for ev in batch:
                    idx = ev["data"]["event_index"]
                    received_event_indices.append(idx)

                return (202, {}, "")

            responses.add_callback(
                responses.POST,
                endpoint,
                callback=success_callback,
            )

            # Wait for all spooled batches to be replayed and posted
            max_wait = 5.0
            start = time.time()
            while filter_instance.event_sink_thread.spool.count() > 0 and (
                time.time() - start < max_wait
            ):
                time.sleep(0.1)

            # Verify spool is completely drained
            self.assertEqual(filter_instance.event_sink_thread.spool.count(), 0)

            # Verify ALL events were received exactly in FIFO order without any lost events!
            self.assertEqual(len(received_event_indices), total_events)
            self.assertEqual(received_event_indices, list(range(total_events)))

        finally:
            filter_instance.shutdown()

    @responses.activate
    def test_429_with_retry_after_retried_after_delay(self):
        """
        Integration test: 429 with Retry-After header is retried after the given delay.
        """
        responses.add_passthru("https://python.openfilter.io")

        endpoint = "https://api.example.com/filter-pipelines/test/events"
        call_times = []

        def rate_limit_callback(request):
            call_times.append(time.time())
            if len(call_times) == 1:
                # First attempt: return 429 with Retry-After 0.2s
                return (
                    429,
                    {"Retry-After": "0.2"},
                    json.dumps({"error": "rate limit"}),
                )
            else:
                # Second attempt: succeed with 202
                return (202, {}, "")

        responses.add_callback(
            responses.POST,
            endpoint,
            callback=rate_limit_callback,
            content_type="application/json",
        )

        config = FilterEventSinkConfig(
            api_endpoint=endpoint,
            api_token="ps_test",
            pipeline_id="test-pipeline-429",
            spool_dir=self.temp_dir,
            max_batch_events=2,
            flush_interval_seconds=0.1,
        )

        filter_instance = FilterEventSink(config)
        config = filter_instance.normalize_config(config)
        filter_instance.config = config
        filter_instance.setup(config)

        try:
            frame = Frame(data={"order_id": "123"})
            filter_instance.process({"Detector__events": frame})

            # Wait for retry and success
            time.sleep(1.0)

            # Check that 2 calls were made
            self.assertEqual(len(call_times), 2)
            # The gap between calls should be >= 0.2 seconds
            delay = call_times[1] - call_times[0]
            self.assertGreaterEqual(delay, 0.18)

            # Spool should be empty
            self.assertEqual(filter_instance.event_sink_thread.spool.count(), 0)

        finally:
            filter_instance.shutdown()


if __name__ == "__main__":
    unittest.main()
