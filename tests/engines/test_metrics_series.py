import unittest

from narwhal.backends.sglang.metrics import TRANSFER_SERIES, TRANSFER_STAGE, SglangMetrics
from narwhal.engines.metrics import EngineMetrics, Series
from narwhal.observability.metrics.exposition import parse


class SeriesTests(unittest.TestCase):
    def test_a_series_reads_values_or_label_values_and_skips_non_finite_ones(self):
        samples = parse('a 1\na NaN\nb{size="16"} 1\nb{size="x"} 1\nc{size="+Inf"} 1\n')
        self.assertEqual(Series("a").values(samples), [1.0])
        self.assertEqual(Series(label="size").values(samples), [16.0])
        self.assertEqual(Series("b", "size").values(samples), [16.0])


class SglangTransferTests(unittest.TestCase):
    def test_only_the_transfer_series_of_the_decode_stage_count(self):
        stage = f'{{stage="{TRANSFER_STAGE}"}}'
        text = (
            f"{TRANSFER_SERIES}_count{stage} 4\n"
            f"{TRANSFER_SERIES}_sum{stage} 2\n"
            f'{TRANSFER_SERIES}_count{{stage="prefill"}} 100\n'
            f"count{stage} 5\n"
            f"sum{stage} NaN\n"
        )
        self.assertEqual(SglangMetrics().transfer_totals(text), (4.0, 2.0))
        self.assertIsNone(SglangMetrics().transfer_totals(f"count{stage} 5\n"))


class DefaultReaderTests(unittest.TestCase):
    def test_prefix_hits_and_transfers_read_the_named_series(self):
        class Named(EngineMetrics):
            transfer_series = "x_transfer_seconds"
            kv_capacity_series = None
            block_tokens_series = None
            prefix_hits_series = Series("x_cached_tokens_total")

        text = (
            'x_cached_tokens_total{source="device"} 3\nx_cached_tokens_total{source="host"} 4.4\n'
            "x_transfer_seconds_count 2\nx_transfer_seconds_sum 0.5\n"
        )
        self.assertEqual(Named().prefix_cache_hits(text), 7)
        self.assertEqual(Named().transfer_totals(text), (2.0, 0.5))
        self.assertIsNone(Named().prefix_cache_hits("y 1\n"))
        self.assertIsNone(Named().transfer_totals("y 1\n"))

    def test_an_engine_without_a_transfer_series_reports_no_transfers(self):
        class Unnamed(EngineMetrics):
            kv_capacity_series = None
            block_tokens_series = None
            prefix_hits_series = None

        self.assertIsNone(Unnamed().transfer_totals("x_transfer_seconds_count 2\n"))
        self.assertIsNone(Unnamed().prefix_cache_hits("x 1\n"))
