#!/usr/bin/env python3
"""Report regression checks using synthetic traces. No app, build or UI is involved."""
import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("scroll_lab", Path(__file__).with_name("scroll-lab.py"))
LAB = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LAB)


class ScrollLabReportTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)

    def run_record(self, name, *, trace=True, finished=True, exit_status=0, metadata=True):
        directory = self.root / name
        directory.mkdir()
        if metadata:
            (directory / "run.meta.json").write_text(json.dumps({"build": name, "exitStatus": exit_status}))
        if trace:
            records = [{"kind": "boot"}]
            if finished:
                records.append({"kind": "end"})
            (directory / "run.ndjson").write_text("\n".join(json.dumps(record) for record in records))

    def report(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return LAB.report(self.root)

    def test_a_missing_trace_fails_even_when_another_build_finished(self):
        self.run_record("baseline")
        self.run_record("candidate", trace=False)
        self.assertEqual(self.report(), 1)
        report = (self.root / "report.md").read_text()
        self.assertIn("baseline, candidate", report)
        self.assertIn("Runs : 2 (1 interrompus)", report)

    def test_a_failed_launch_fails_even_when_the_trace_has_an_end(self):
        self.run_record("candidate", exit_status=124)
        self.assertEqual(self.report(), 1)

    def test_an_interrupted_trace_fails(self):
        self.run_record("candidate", finished=False)
        self.assertEqual(self.report(), 1)

    def test_a_completed_run_succeeds(self):
        self.run_record("candidate")
        self.assertEqual(self.report(), 0)

    def test_old_trace_only_runs_remain_readable(self):
        self.run_record("candidate", metadata=False)
        self.assertEqual(self.report(), 0)


class LiveEndJudgementTests(unittest.TestCase):
    MOVED = {"stillResidue": 0.5, "residue": 0.5, "shift": 0}

    def judge(self, label, kind, *, from_end=0, stable=True, pixels=None):
        record = {"step": {"kind": kind, "label": label}, "t0": 0, "t1": 1, "frames": [],
                  "place": {"fromEnd": from_end}, "result": {"stable": stable, "pixels": pixels}}
        return LAB.judge(record, {})["failures"]

    def test_a_chat_reopened_while_its_agent_writes_follows_the_end(self):
        self.assertEqual(self.judge("vivant-espace/longue/back", "select", stable=False), [])
        self.assertEqual(self.judge("vivant-onglet/neuve/rest-back", "rest", pixels=self.MOVED), [])
        self.assertEqual(self.judge("vivant-onglet/neuve/after", "rest", pixels=self.MOVED), [])

    def test_a_chat_reopened_while_its_agent_writes_fails_when_it_leaves_the_end(self):
        for label, kind in [("vivant-espace/longue/back", "select"), ("vivant-onglet/neuve/rest-back", "rest")]:
            self.assertEqual(self.judge(label, kind, from_end=120, stable=False), ["décroche du direct (120 pt du bas)"])
        self.assertEqual(self.judge("vivant-onglet/neuve/after", "rest", from_end=120, pixels=self.MOVED),
                         ["bouge au repos : change (résidu 0.50)"])

    def test_quiet_steps_of_a_live_scenario_stay_strict(self):
        self.assertEqual(self.judge("vivant-espace/longue/select", "select", stable=False), ["jamais au repos"])
        for phase in ("read", "working"):
            self.assertEqual(self.judge(f"vivant-espace/longue/{phase}", "rest", pixels=self.MOVED),
                             ["bouge au repos : change (résidu 0.50)"])


class FollowJudgementTests(unittest.TestCase):
    VIEWPORT, FRAME = 600.0, 1 / 120

    def frames(self, gaps, document=10_000.0):
        """One frame per gap from the end, in a document that does not change."""
        return [[index * self.FRAME, document - self.VIEWPORT - gap, document, self.VIEWPORT, 0]
                for index, gap in enumerate(gaps)]

    def judge(self, label, frames, *, from_end=0, follow=True):
        record = {"step": {"kind": "rest", "label": label}, "t0": 0, "t1": 1, "frames": frames,
                  "place": {"fromEnd": from_end}, "result": {}}
        return LAB.judge(record, {}, follow)

    def test_a_gap_closing_over_several_frames_is_a_travel(self):
        self.assertEqual(LAB.follow_track(self.frames([40, 30, 20, 12, 6, 2, 0]))["travels"], 1)

    def test_a_view_held_at_the_end_shows_no_travel(self):
        self.assertEqual(LAB.follow_track(self.frames([0] * 20))["travels"], 0)

    def test_a_single_late_frame_is_not_a_travel(self):
        self.assertEqual(LAB.follow_track(self.frames([0, 0, 20, 0, 0]))["travels"], 0)

    def test_a_following_view_may_trail_the_end_while_it_travels(self):
        entry = self.judge("suivi/texte/follow", self.frames([60, 40, 25, 12, 4, 0]), from_end=50)
        self.assertEqual(entry["failures"], [])

    def test_without_the_follower_the_same_trail_lets_the_end_go(self):
        entry = self.judge("direct-longue/longue/follow", [], from_end=50, follow=False)
        self.assertEqual(entry["failures"], ["décroche du direct (50 pt du bas)"])

    def test_a_travel_taken_back_with_nothing_shrinking_fails(self):
        entry = self.judge("suivi/texte/follow", self.frames([30, 20, 40, 20, 0]))
        self.assertEqual(entry["failures"], ["recule pendant le suivi x1"])

    def test_a_view_left_short_of_the_end_with_nothing_arriving_fails(self):
        still = int(1.2 / self.FRAME)
        entry = self.judge("suivi/texte/follow", self.frames([20] * still), from_end=20)
        self.assertEqual(len(entry["failures"]), 1)
        self.assertTrue(entry["failures"][0].startswith("s'arrête avant la fin"))

    def test_a_jump_while_the_agent_writes_is_judged_on_reaching_the_following(self):
        record = {"step": {"kind": "jump", "label": "suivi/texte/back"}, "t0": 0, "t1": 1, "frames": [],
                  "place": {"fromEnd": 50}, "result": {"stable": False, "atEnd": False, "shifts": [[0, 10, 0.0, 0.5], [1, 12, 0.0, 0.5]]}}
        self.assertEqual(LAB.judge(record, {}, True)["failures"], [])
        record["place"]["fromEnd"] = 400
        self.assertEqual(LAB.judge(record, {}, True)["failures"], ["décroche du direct (400 pt du bas)"])

    def test_a_step_with_no_frame_measured_nothing(self):
        entry = self.judge("suivi/texte/follow", [], from_end=72)
        self.assertEqual(entry["failures"], ["mesure invalide : aucune image, écran éteint ?"])

    def test_a_live_chat_shown_while_it_travels_is_judged_on_its_frames(self):
        travel = [[0, 1000, 2000, 600, 0], [1, 1010, 2020, 600, 0], [2, 1030, 2030, 600, 0]]
        shrink = [[3, 869, 1869, 600, 0]]
        record = {"step": {"kind": "select", "label": "vivant-onglet/neuve/back"}, "t0": 0, "t1": 1,
                  "frames": travel + shrink, "place": {"fromEnd": 41},
                  "result": {"stable": False, "shifts": [[0, 264, 0.0, 0.5]]}}
        self.assertEqual(LAB.judge(record, {}, True)["failures"], [])
        record["frames"].append([4, 669, 1869, 600, 0])
        self.assertEqual(LAB.judge(record, {}, True)["failures"], ["saut vers le haut x1 (pire 200 pt)"])

    def test_a_live_chat_reopened_a_travel_short_of_its_end_is_reopened_at_its_end(self):
        self.assertEqual(LAB.reopening_failures({"fromEnd": 0}, {"fromEnd": 41}, LAB.FOLLOW_THRESHOLD), [])
        self.assertEqual(LAB.reopening_failures({"fromEnd": 0}, {"fromEnd": 41}),
                         ["rouverte ailleurs (41 pt du bas au lieu du bas)"])

    def test_the_following_ends_at_the_end_once_the_agent_stops(self):
        entry = self.judge("suivi/texte/after", [], from_end=30)
        self.assertEqual(entry["failures"], ["lâche la fin (30 pt du bas)"])


if __name__ == "__main__":
    unittest.main()
