import math
import unittest

from narwhal.observability.metrics import exposition
from narwhal.observability.metrics.exposition import Histogram, Sample

AWKWARD = 'a "quoted" path\\to\nnext line'


class WriterTests(unittest.TestCase):
    def test_a_label_value_with_a_quote_backslash_and_newline_is_escaped(self):
        lines = exposition.metric_lines("narwhal_x", "help", "gauge", [({"iid": AWKWARD}, 1)])
        self.assertEqual(lines[2], 'narwhal_x{iid="a \\"quoted\\" path\\\\to\\nnext line"} 1')
        self.assertEqual(len("\n".join(lines).splitlines()), 3)

    def test_a_histogram_escapes_its_labels_on_every_line(self):
        histogram = Histogram((1.0,), labels={"iid": AWKWARD})
        histogram.observe(0.5)
        for line in histogram.samples("narwhal_h"):
            with self.subTest(line=line):
                self.assertIn('iid="a \\"quoted\\" path\\\\to\\nnext line"', line)

    def test_a_string_value_is_written_as_given_and_no_labels_write_no_braces(self):
        self.assertEqual(
            exposition.metric_lines("narwhal_y", "help", "gauge", [({}, "1.500")])[2],
            "narwhal_y 1.500",
        )


class ParserTests(unittest.TestCase):
    def test_written_labels_read_back_unescaped(self):
        text = "\n".join(
            exposition.metric_lines("narwhal_x", "help", "gauge", [({"iid": AWKWARD}, 2)])
        )
        self.assertEqual(exposition.parse(text), [Sample("narwhal_x", {"iid": AWKWARD}, 2.0)])

    def test_comments_blank_and_unreadable_lines_are_skipped(self):
        text = '# HELP a help\n\na 1\nb{x=1} 2\nc{x="1"} not-a-number\nd{x="1",} 3 1700000000000\n'
        self.assertEqual(
            exposition.parse(text), [Sample("a", {}, 1.0), Sample("d", {"x": "1"}, 3.0)]
        )

    def test_special_values_parse(self):
        found = exposition.parse("a NaN\nb +Inf\nc -Inf\n")
        self.assertTrue(math.isnan(found[0].value))
        self.assertEqual([s.value for s in found[1:]], [math.inf, -math.inf])

    def test_values_select_by_name_and_every_given_label(self):
        samples = exposition.parse(
            'w{stage="prefill",slo="2"} 1\nw{stage="decode",slo="2"} 2\nw 4\nv{stage="prefill"} 8\n'
        )
        self.assertEqual(exposition.values(samples, "w"), [1.0, 2.0, 4.0])
        self.assertEqual(exposition.values(samples, "w", {"stage": "prefill"}), [1.0])
        self.assertEqual(exposition.values(samples, "w", {"stage": "other"}), [])

    def test_label_values_may_hold_braces_and_commas(self):
        self.assertEqual(
            exposition.parse('  a{x="}, {",y="z"} 1\n'), [Sample("a", {"x": "}, {", "y": "z"}, 1.0)]
        )

    def test_an_exemplar_after_the_value_is_ignored(self):
        self.assertEqual(
            exposition.parse('a_bucket{le="1"} 3 # {trace_id="t"} 0.5\n'),
            [Sample("a_bucket", {"le": "1"}, 3.0)],
        )
