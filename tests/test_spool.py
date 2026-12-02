#!/usr/bin/env python

"""
Unit tests for DiskSpool and retry-after parsing
"""

import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

from filter_event_sink.spool import DiskSpool, parse_retry_after


class TestParseRetryAfter(unittest.TestCase):
    """Test parse_retry_after helper"""

    def test_numeric_seconds(self):
        """Test integer and float seconds"""
        self.assertEqual(parse_retry_after("10"), 10.0)
        self.assertEqual(parse_retry_after("0"), 0.0)
        self.assertEqual(parse_retry_after("2.5"), 2.5)
        self.assertEqual(parse_retry_after(" 30 "), 30.0)

    def test_http_date(self):
        """Test HTTP date formatted Retry-After"""
        future_dt = datetime.now(timezone.utc) + timedelta(seconds=45)
        # Format as RFC 7231 / RFC 2822: e.g. "Wed, 21 Oct 2026 07:28:00 GMT"
        http_date_str = future_dt.strftime("%a, %d %b %Y %H:%M:%S GMT")
        parsed = parse_retry_after(http_date_str)
        self.assertAlmostEqual(parsed, 45.0, delta=2.0)

    def test_past_http_date(self):
        """Test past date returns 0.0 delay"""
        past_dt = datetime.now(timezone.utc) - timedelta(seconds=10)
        http_date_str = past_dt.strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertEqual(parse_retry_after(http_date_str), 0.0)

    def test_none_or_empty_or_invalid(self):
        """Test None, empty string, and invalid strings return default delay"""
        self.assertEqual(parse_retry_after(None, default_delay=5.0), 5.0)
        self.assertEqual(parse_retry_after("", default_delay=5.0), 5.0)
        self.assertEqual(parse_retry_after("   ", default_delay=5.0), 5.0)
        self.assertEqual(parse_retry_after("invalid-text", default_delay=5.0), 5.0)


class TestDiskSpool(unittest.TestCase):
    """Test DiskSpool operations"""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="test_spool_")

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def test_write_and_peek_batch(self):
        """Test writing a batch and peeking it back"""
        spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=1024 * 1024)

        events = [{"id": "evt-1", "type": "test", "data": {"key": "val"}}]
        batch_id = "test-batch-uuid-1"

        spooled = spool.write_batch(events=events, batch_id=batch_id)
        self.assertEqual(spooled.batch_id, batch_id)
        self.assertEqual(spooled.events, events)
        self.assertEqual(spool.count(), 1)
        self.assertGreater(spool.total_bytes(), 0)

        # Peek oldest batch
        peeked = spool.peek_oldest()
        self.assertIsNotNone(peeked)
        self.assertEqual(peeked.batch_id, batch_id)
        self.assertEqual(peeked.events, events)
        self.assertEqual(peeked.file_path, spooled.file_path)

    def test_fifo_ordering(self):
        """Test that batches are read in oldest-first order"""
        spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=1024 * 1024)

        batch_ids = [f"batch-{i}" for i in range(5)]
        for b_id in batch_ids:
            spool.write_batch(events=[{"id": b_id}], batch_id=b_id)
            time.sleep(0.002)  # small pause to ensure distinct timestamp

        self.assertEqual(spool.count(), 5)

        # Remove each batch and verify FIFO ordering
        for expected_id in batch_ids:
            peeked = spool.peek_oldest()
            self.assertIsNotNone(peeked)
            self.assertEqual(peeked.batch_id, expected_id)
            removed = spool.remove_batch(peeked.file_path)
            self.assertTrue(removed)

        self.assertEqual(spool.count(), 0)
        self.assertIsNone(spool.peek_oldest())

    def test_capacity_enforcement_drops_oldest(self):
        """Test that exceeding max_bytes drops oldest batches and updates counters"""
        # Small max_bytes allowing roughly ~2 batches
        single_event = [{"id": "e", "data": "x" * 200}]
        temp_spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=1024 * 1024)
        sample = temp_spool.write_batch(events=single_event, batch_id="sample")
        batch_size = sample.size_bytes
        temp_spool.remove_batch(sample.file_path)

        # Set max_bytes to hold exactly 2 batches
        max_bytes = batch_size * 2 + 10
        spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=max_bytes)

        # Write 4 batches
        for i in range(4):
            spool.write_batch(events=single_event, batch_id=f"batch-{i}")
            time.sleep(0.002)

        # Total batches stored should be at most 2
        self.assertLessEqual(spool.total_bytes(), max_bytes)
        self.assertEqual(spool.count(), 2)

        # Dropped count should be 2
        self.assertEqual(spool.dropped_batches_count, 2)
        self.assertEqual(spool.dropped_events_count, 2)

        # Oldest batches (batch-0, batch-1) should have been dropped; batch-2 and batch-3 remain
        peeked1 = spool.peek_oldest()
        self.assertEqual(peeked1.batch_id, "batch-2")
        spool.remove_batch(peeked1.file_path)

        peeked2 = spool.peek_oldest()
        self.assertEqual(peeked2.batch_id, "batch-3")

    def test_oversized_batch_raises_value_error(self):
        """Test that writing a batch larger than spool max_bytes raises ValueError"""
        spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=100)
        events = [{"id": "large_event", "data": "x" * 200}]

        with self.assertRaises(ValueError):
            spool.write_batch(events=events, batch_id="oversized_batch")
        self.assertEqual(spool.count(), 0)

    def test_stale_tmp_cleanup_on_startup(self):
        """Test that leftover .tmp files are cleaned up on initialization"""
        stale_tmp = os.path.join(self.temp_dir, "batch_000000000_leftover.json.tmp")
        with open(stale_tmp, "w") as f:
            f.write("partial")

        self.assertTrue(os.path.exists(stale_tmp))

        # Initialize DiskSpool
        spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=1024 * 1024)
        self.assertFalse(os.path.exists(stale_tmp))
        self.assertEqual(spool.count(), 0)

    def test_peek_oldest_skips_and_removes_corrupted_files(self):
        """Test that peek_oldest removes corrupted/invalid JSON files and returns next valid batch"""
        spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=1024 * 1024)
        bad_path = os.path.join(self.temp_dir, "batch_00000000000000000001_bad.json")
        with open(bad_path, "w", encoding="utf-8") as f:
            f.write("{corrupt json")

        valid = spool.write_batch(events=[{"id": "ok"}], batch_id="valid-batch")
        spool._recalculate_total_bytes()

        peeked = spool.peek_oldest()
        self.assertIsNotNone(peeked)
        self.assertEqual(peeked.batch_id, "valid-batch")
        self.assertEqual(spool.dropped_batches_count, 1)
        self.assertFalse(os.path.exists(bad_path))
        self.assertEqual(spool.total_bytes(), valid.size_bytes)

    def test_peek_oldest_transient_oserror_does_not_delete_file(self):
        """Test that transient OSError during peek_oldest returns None without deleting the file"""
        from unittest.mock import patch

        spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=1024 * 1024)
        spool.write_batch(events=[{"id": "ok"}], batch_id="valid-batch")

        with patch("builtins.open", side_effect=OSError("Too many open files")):
            peeked = spool.peek_oldest()
            self.assertIsNone(peeked)

        self.assertEqual(spool.count(), 1)
        self.assertEqual(spool.dropped_batches_count, 0)

        # After transient error resolves, peek_oldest succeeds
        peeked_after = spool.peek_oldest()
        self.assertIsNotNone(peeked_after)
        self.assertEqual(peeked_after.batch_id, "valid-batch")

    def test_setup_spool_dir_seeds_last_timestamp_ns(self):
        """Test that DiskSpool initialization seeds _last_timestamp_ns from highest existing batch filename"""
        future_ts = 9999999999999999999
        future_file = os.path.join(self.temp_dir, f"batch_{future_ts:020d}_future.json")
        with open(future_file, "w") as f:
            f.write('{"batch_id": "future", "created_at": 1.0, "events": [{"id": 1}]}')

        spool = DiskSpool(spool_dir=self.temp_dir, max_bytes=1024 * 1024)
        self.assertEqual(spool._last_timestamp_ns, future_ts)

        # Next written batch gets timestamp > future_ts
        next_batch = spool.write_batch(events=[{"id": 2}], batch_id="next")
        next_fname = os.path.basename(next_batch.file_path)
        next_ts = int(next_fname.split("_")[1])
        self.assertGreater(next_ts, future_ts)

    def test_unwritable_directory_raises(self):
        """Test that directory failing writability probe raises PermissionError"""
        from unittest.mock import patch

        with patch("builtins.open", side_effect=OSError("Read-only file system")):
            with self.assertRaises(PermissionError):
                DiskSpool(spool_dir=self.temp_dir, max_bytes=1024)


if __name__ == "__main__":
    unittest.main()
