import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "AutoGpuAffinity"))
from framerate import Fps


class FpsTests(unittest.TestCase):
    def test_average_and_extremes(self):
        fps = Fps([10.0, 20.0, 30.0, 40.0])
        self.assertEqual(fps.average(), 40.0)
        self.assertEqual(fps.maximum(), 100.0)
        self.assertEqual(fps.minimum(), 25.0)

    def test_percentile_is_bounded_and_uses_worst_tail(self):
        fps = Fps([10.0, 20.0, 30.0, 40.0])
        self.assertEqual(fps.percentile(25), 25.0)
        self.assertEqual(fps.percentile(100), 100.0)

    def test_low_is_mean_fps_of_slowest_frames(self):
        fps = Fps([10.0, 20.0, 30.0, 40.0])
        self.assertEqual(fps.lows(25), 25.0)
        self.assertAlmostEqual(fps.lows(50), (25.0 + 1000.0 / 30.0) / 2)

    def test_invalid_frametimes_are_ignored(self):
        fps = Fps([10.0, 0.0, -1.0, float("nan"), float("inf"), 20.0])
        self.assertEqual(fps.average(), 2000.0 / 30.0)

    def test_empty_or_invalid_input_rejected(self):
        for values in ([], [0.0, -5.0, float("nan")]):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    Fps(values)

    def test_single_sample_stdev_is_zero(self):
        self.assertEqual(Fps([16.0]).stdev(), 0.0)

    def test_invalid_percentile_rejected(self):
        fps = Fps([10.0, 20.0])
        with self.assertRaises(ValueError):
            fps.percentile(0)
        with self.assertRaises(ValueError):
            fps.lows(101)


if __name__ == "__main__":
    unittest.main()
