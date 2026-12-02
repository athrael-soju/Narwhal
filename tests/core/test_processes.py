import os
import tempfile
import unittest
from pathlib import Path

from narwhal import processes

# Fields 3 to 23 of /proc/<pid>/stat: state, parent, group, session, 15 more fields, the start
# time in clock ticks and the virtual memory size.
REST = "S 1 40 41 " + "0 " * 15 + "9876 0"


class ProcessStatTests(unittest.TestCase):
    def proc(self, files: dict[str, str]) -> Path:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        for name, text in files.items():
            (root / name).mkdir()
            (root / name / "stat").write_text(text)
        return root

    def test_a_command_name_with_spaces_and_parentheses_keeps_the_fields_after_it(self):
        root = self.proc({"40": f"40 (a) b (c) {REST}"})
        self.assertEqual(processes.stat(40, root), processes.Stat("S", 1, 40, 41, 9876))
        self.assertTrue(processes.stat(40, root).running)

    def test_a_zombie_is_not_running(self):
        root = self.proc({"41": "41 (z) Z" + REST[1:]})
        self.assertFalse(processes.stat(41, root).running)

    def test_a_short_stat_is_malformed(self):
        root = self.proc({"42": "42 (short) S 1 40"})
        with self.assertRaisesRegex(ValueError, "has 3 fields"):
            processes.stat(42, root)

    def test_the_table_skips_unreadable_and_malformed_processes(self):
        root = self.proc({"40": f"40 (a) {REST}", "42": "42 (short) S", "self": f"1 (b) {REST}"})
        (root / "43").mkdir()
        self.assertEqual(list(processes.table(root)), [40])

    def test_this_process_reads_as_running_on_this_boot(self):
        found = processes.stat(os.getpid())
        self.assertTrue(found.running)
        self.assertEqual(found.parent, os.getppid())
        self.assertEqual(found.group, os.getpgid(0))
        self.assertEqual(found.session, os.getsid(0))
        self.assertRegex(processes.boot_id(), r"^[0-9a-f-]{36}$")
