import unittest

from narwhal.backends.sglang.metrics import TRANSFER_SERIES, TRANSFER_STAGE, SglangMetrics
from narwhal.engines.metrics import Series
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
