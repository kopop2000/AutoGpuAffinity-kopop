import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "AutoGpuAffinity"))
from game_capture import CPU_SET_STRUCT, parse_cpu_set_buffer


class ParseCpuSetBufferTests(unittest.TestCase):
    def make_record(self, info_type=0, flags=0):
        return CPU_SET_STRUCT.pack(CPU_SET_STRUCT.size, info_type, 7, 0, 3, 1, 0, 0, 0, flags, 2, 0)

    def test_reads_cpu_set_and_parked_flag(self):
        parsed = parse_cpu_set_buffer(self.make_record(flags=0b00000101))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["cpu_set_id"], 7)
        self.assertEqual(parsed[0]["group"], 0)
        self.assertEqual(parsed[0]["logical_processor_index"], 3)
        self.assertEqual(parsed[0]["core_index"], 1)
        self.assertTrue(parsed[0]["parked"])
        self.assertFalse(parsed[0]["allocated"])
        self.assertTrue(parsed[0]["allocated_to_target_process"])

    def test_skips_unknown_record_types_using_declared_size(self):
        unknown = struct.pack("<II", 8, 99)
        parsed = parse_cpu_set_buffer(unknown + self.make_record(flags=0))
        self.assertEqual(len(parsed), 1)
        self.assertFalse(parsed[0]["parked"])

    def test_rejects_truncated_record(self):
        with self.assertRaises(ValueError):
            parse_cpu_set_buffer(struct.pack("<II", 40, 0) + bytes(8))

    def test_rejects_short_cpu_set_record(self):
        with self.assertRaises(ValueError):
            parse_cpu_set_buffer(struct.pack("<II", 12, 0) + bytes(4))

    def test_empty_buffer(self):
        self.assertEqual(parse_cpu_set_buffer(b""), [])


if __name__ == "__main__":
    unittest.main()
