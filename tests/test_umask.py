import os
import unittest

from tests import UMASK


class UmaskTests(unittest.TestCase):
    def test_a_test_that_changes_the_umask_leaves_the_next_test_the_run_umask(self):
        class Inner(unittest.TestCase):
            def runTest(self):
                os.umask(UMASK ^ 0o070)

        result = unittest.TestResult()
        Inner().run(result)
        self.assertTrue(result.wasSuccessful())
        after = os.umask(UMASK)
        self.assertEqual(after, UMASK)


if __name__ == "__main__":
    unittest.main()
