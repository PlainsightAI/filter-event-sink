#!/usr/bin/env python

"""
Unit tests for FilterEventSinkConfig

Tests configuration normalization and validation
"""

import unittest

from filter_event_sink import FilterEventSink, FilterEventSinkConfig


class TestFilterEventSinkConfig(unittest.TestCase):
    """Test configuration normalization and validation"""

    def test_required_fields_validation(self):
        """Test that required fields are validated"""
        config = FilterEventSinkConfig()

        # Missing api_endpoint
        with self.assertRaises(ValueError) as ctx:
            FilterEventSink.normalize_config(config)
        self.assertIn('api_endpoint', str(ctx.exception))

        # Missing api_token
        config.api_endpoint = 'https://api.example.com/filter-pipelines/test/events'
        with self.assertRaises(ValueError) as ctx:
            FilterEventSink.normalize_config(config)
        self.assertIn('api_token', str(ctx.exception))

        # Should succeed with both required fields
        config.api_token = 'ps_test123'
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(
            normalized.api_endpoint,
            'https://api.example.com/filter-pipelines/test/events',
        )
        self.assertEqual(normalized.api_token, 'ps_test123')

    def test_endpoint_used_as_is(self):
        """Test that endpoint URL is used as-is (not modified)"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com/filter-pipelines/test/events?project=uuid',
            api_token='ps_test',
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(
            normalized.api_endpoint,
            'https://api.example.com/filter-pipelines/test/events?project=uuid',
        )

    def test_pipeline_id_warning_if_missing(self):
        """Test that warning is logged if pipeline_id is missing"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com', api_token='ps_test'
        )

        with self.assertLogs('filter_event_sink.config', level='WARNING') as log:
            _ = FilterEventSink.normalize_config(config)
            self.assertTrue(
                any(
                    "pipeline_id not found in config" in message
                    for message in log.output
                )
            )

    def test_topic_list_normalization_from_string(self):
        """Test that topic string is converted to list"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            event_topics='detections,alerts,metrics',
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(normalized.event_topics, ['detections', 'alerts', 'metrics'])

    def test_topic_list_preserved(self):
        """Test that topic list is preserved"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            event_topics=['detections', 'alerts'],
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(normalized.event_topics, ['detections', 'alerts'])

    def test_spool_configuration_normalization(self):
        """Test normalization of spool_dir, spool_path, spool_max_bytes"""
        # Test spool_dir stripped
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir='  /tmp/event_spool  ',
            spool_max_bytes=50 * 1024 * 1024,
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(normalized.spool_dir, '/tmp/event_spool')
        self.assertEqual(normalized.spool_max_bytes, 50 * 1024 * 1024)

        # Test spool_path alias
        config_alias = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_path='/var/spool/events',
        )
        normalized_alias = FilterEventSink.normalize_config(config_alias)
        self.assertEqual(normalized_alias.spool_dir, '/var/spool/events')

        # Test invalid spool_max_bytes reset to default
        config_invalid_bytes = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_max_bytes=-100,
        )
        normalized_invalid = FilterEventSink.normalize_config(config_invalid_bytes)
        self.assertEqual(normalized_invalid.spool_max_bytes, 100 * 1024 * 1024)

        # Test boolean spool_max_bytes reset to default
        config_bool_bytes = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_max_bytes=True,
        )
        normalized_bool = FilterEventSink.normalize_config(config_bool_bytes)
        self.assertEqual(normalized_bool.spool_max_bytes, 100 * 1024 * 1024)

        # Test boolean max_retry_backoff_seconds reset to default
        config_bool_backoff = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            max_retry_backoff_seconds=True,
        )
        normalized_backoff = FilterEventSink.normalize_config(config_bool_backoff)
        self.assertEqual(normalized_backoff.max_retry_backoff_seconds, 60.0)

        # Test spool_max_bytes raised when below batch headroom
        config_low_cap = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            spool_dir='/tmp/spool',
            max_batch_size_bytes=5 * 1024 * 1024,
            spool_max_bytes=1000,
        )
        normalized_low_cap = FilterEventSink.normalize_config(config_low_cap)
        self.assertGreaterEqual(normalized_low_cap.spool_max_bytes, 10 * 1024 * 1024)

    def test_batch_size_capping(self):
        """Test that batch size is capped to API limit"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            max_batch_size_bytes=10 * 1024 * 1024,  # 10 MiB
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(
            normalized.max_batch_size_bytes, 5 * 1024 * 1024
        )  # Capped to 5 MiB

    def test_gzip_compression_level_validation(self):
        """Test that invalid compression level is reset to default"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            gzip_compression_level=15,  # Invalid
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(normalized.gzip_compression_level, 6)  # Default

    def test_custom_headers_from_string(self):
        """Test that single custom header string is normalized to dict"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            api_custom_headers='X-Scope-OrgID: 48eec17d-3089-4d13-a107-24f5f4cf84c7',
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(
            normalized.api_custom_headers,
            {'X-Scope-OrgID': '48eec17d-3089-4d13-a107-24f5f4cf84c7'},
        )

    def test_custom_headers_from_list(self):
        """Test that list of header strings is normalized to dict"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            api_custom_headers=[
                'X-Scope-OrgID: 48eec17d-3089-4d13-a107-24f5f4cf84c7',
                'X-Custom-Header: custom-value',
            ],
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(
            normalized.api_custom_headers,
            {
                'X-Scope-OrgID': '48eec17d-3089-4d13-a107-24f5f4cf84c7',
                'X-Custom-Header': 'custom-value',
            },
        )

    def test_custom_headers_from_dict(self):
        """Test that dict custom headers are preserved"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
            api_custom_headers={
                'X-Scope-OrgID': '48eec17d-3089-4d13-a107-24f5f4cf84c7'
            },
        )
        normalized = FilterEventSink.normalize_config(config)
        self.assertEqual(
            normalized.api_custom_headers,
            {'X-Scope-OrgID': '48eec17d-3089-4d13-a107-24f5f4cf84c7'},
        )

    def test_source_without_ephemeral_warns(self):
        """Test that source without ?? logs warning instead of raising"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
        )
        config.sources = ['tcp://localhost:5550;main>VideoIn']

        with self.assertLogs('filter_event_sink.config', level='WARNING') as log:
            normalized = FilterEventSink.normalize_config(config)
            self.assertTrue(any('doubly ephemeral' in msg for msg in log.output))
        # Should NOT raise - filter continues to work
        self.assertIsNotNone(normalized)

    def test_source_without_remap_raises(self):
        """Test that source without > still raises ValueError"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
        )
        config.sources = ['tcp://localhost:5550??']

        with self.assertRaises(ValueError) as ctx:
            FilterEventSink.normalize_config(config)
        self.assertIn('does not remap', str(ctx.exception))

    def test_source_with_ephemeral_no_warning(self):
        """Test that properly formatted source does not warn"""
        config = FilterEventSinkConfig(
            api_endpoint='https://api.example.com',
            api_token='ps_test',
            pipeline_id='test-pipeline-id',
        )
        config.sources = ['tcp://upstream:5550??;>VideoIn']

        # No warnings expected for properly formatted sources
        with self.assertNoLogs('filter_event_sink.config', level='WARNING'):
            normalized = FilterEventSink.normalize_config(config)
        self.assertIsNotNone(normalized)


if __name__ == '__main__':
    unittest.main()
