"""SuperTuxKart 1.5 profile summaries count physics updates."""
from pathlib import Path
import runpy
import unittest

benchmark = runpy.run_path(str(Path(__file__).resolve().parents[1] / "virtual-gpu/stk-benchmark.py"))


def race():
    lines = ["Vulkan renderer: Virtio-GPU Venus (AMD)",
             "You choose to use 1920x1080.", "Nb of karts=16, ghost karts:0",
             "fps: time 0.000000 distance 0.0 dt 0.900000 fps 1.11"]
    for i in range(1, 201):
        dt = .025 if i < 199 else (.040 if i == 199 else .050)
        lines.append(f"fps: time {i / 40:.6f} distance 1.0 dt {dt:.6f} fps {1 / dt:.6f}")
    lines.append("profile: Number of frames: 1205 time 10.1, Average FPS: 119.3")
    return "\n".join(lines)


def parse(log):
    return benchmark["parse"](log, "gvisor", False, "1920x1080", 5, True)


class RaceTiming(unittest.TestCase):
    def test_countdown_and_physics_updates_excluded(self):
        _, samples = parse(race())
        count, elapsed, fps, low, p99, worst = benchmark["metrics"](samples)
        self.assertEqual(count, 200)
        self.assertAlmostEqual(elapsed, 5.04)
        self.assertAlmostEqual(fps, 200 / 5.04)
        self.assertAlmostEqual(low, 2 / .09)
        self.assertEqual((p99, worst), (25, 50))

    def test_incomplete_or_wrong_workload(self):
        with self.assertRaises(ValueError):
            parse(race() + "larger than your screen")
        for log in (race().split("profile:")[0], race().replace("fps: time 2.", "missing "),
                    race().replace("1920x1080", "800x600"), race().replace("karts=16", "karts=2"),
                    race() + "\nUnsupported MESA_VK_WSI_PRESENT_MODE value!"):
            with self.assertRaises(ValueError):
                parse(log)

    def test_resolution_independent_of_karts(self):
        for size in benchmark["SIZES"]:
            for heavy in (True, False):
                game = benchmark["workload"](heavy, 5, size)
                karts = 16 if heavy else 2
                self.assertIn(f"--numkarts={karts}", game)
                self.assertIn(f"--screensize={size}", game)
                log = race().replace("1920x1080", size).replace("karts=16", f"karts={karts}")
                benchmark["parse"](log, "gvisor", False, size, 5, heavy)
                with self.assertRaises(ValueError):
                    benchmark["parse"](log, "gvisor", False, size, 5, not heavy)

    def test_insufficient_data_for_low(self):
        with self.assertRaises(ValueError):
            benchmark["metrics"]([(1, .01)] * 99)


if __name__ == "__main__":
    unittest.main()
