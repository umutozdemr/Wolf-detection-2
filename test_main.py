import csv
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import main as app


class TestMain(unittest.TestCase):
    def test_random_sound_no_repeat(self):
        last = None
        for _ in range(20):
            chosen = app.pick_random_sound(last)
            self.assertNotEqual(chosen, last)
            last = chosen

    def test_wolf_requires_three_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "events.csv"
            _, streak, sound = app.process_labels([("wolf", 0.85)], 0, silent=True, log_file=log_file)
            self.assertIsNone(sound)
            self.assertEqual(streak, 1)

            _, streak, sound = app.process_labels([("wolf", 0.88)], streak, silent=True, log_file=log_file)
            self.assertIsNone(sound)
            self.assertEqual(streak, 2)

            action, streak, sound = app.process_labels([("wolf", 0.91)], streak, silent=True, log_file=log_file)
            self.assertEqual(action, "WOLF_TRIGGERED")
            self.assertIsNotNone(sound)
            self.assertTrue(log_file.exists())

    def test_confirmed_wolf_logs_playback_outcome(self):
        cases = [
            (False, True, "WOLF_DETERRENT"),
            (False, False, "WOLF_AUDIO_FAILED"),
            (True, False, "WOLF_AUDIO_SKIPPED"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "events.csv"
            for silent, playback_ok, _ in cases:
                with mock.patch.object(app, "play_sound", return_value=playback_ok):
                    action, streak, sound = app.process_labels(
                        [("wolf", 0.92)], app.CONFIRM_FRAMES - 1,
                        silent=silent, log_file=log_file,
                    )
                self.assertEqual((action, streak), ("WOLF_TRIGGERED", 0))
                self.assertIsNotNone(sound)
            with log_file.open(newline="", encoding="utf-8") as stream:
                self.assertEqual(
                    [row["event"] for row in csv.DictReader(stream)],
                    [event for _, _, event in cases],
                )

    def test_pre_play_delay_runs_before_audio(self):
        order = []
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "events.csv"
            with mock.patch.object(app.time, "sleep", side_effect=lambda _: order.append("delay")), \
                 mock.patch.object(app, "play_sound", side_effect=lambda *a, **k: order.append("play")):
                app.process_labels(
                    [("wolf", 0.92)],
                    app.CONFIRM_FRAMES - 1,
                    silent=False,
                    log_file=log_file,
                    before_playback=lambda: order.append("before"),
                    pre_play_delay=2.0,
                )
        self.assertEqual(order, ["before", "delay", "play"])

    def test_person_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "events.csv"
            action, streak, sound = app.process_labels([("person", 0.92)], 2, silent=True, log_file=log_file)
            self.assertEqual(action, "PERSON_IGNORED")
            self.assertEqual(streak, 0)
            self.assertIsNone(sound)

    def test_deer_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "events.csv"
            action, streak, sound = app.process_labels([("deer", 0.90)], 1, silent=True, log_file=log_file)
            self.assertEqual(action, "NO_WOLF")
            self.assertEqual(streak, 0)
            self.assertIsNone(sound)

    def test_active_hours_day_and_overnight(self):
        overnight = app.parse_active_hours("18-7")
        self.assertTrue(app.is_within_active_hours(22, overnight))
        self.assertTrue(app.is_within_active_hours(3, overnight))
        self.assertFalse(app.is_within_active_hours(12, overnight))

        daytime = app.parse_active_hours("8-18")
        self.assertTrue(app.is_within_active_hours(10, daytime))
        self.assertFalse(app.is_within_active_hours(20, daytime))


if __name__ == "__main__":
    unittest.main()
