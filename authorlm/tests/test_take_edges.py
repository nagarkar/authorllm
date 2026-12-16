"""Take edges: the blip after the last word is cut, no word ever is."""
from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import unittest
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from authorlm import generation, take_edges as te

SR = te.SR


def tone(ms: int, amp: float = 0.3) -> list[float]:
    return [amp * math.sin(2 * math.pi * 220 * i / SR) for i in range(SR * ms // 1000)]


def quiet(ms: int) -> list[float]:
    return [0.0] * (SR * ms // 1000)


def clip(*parts: list[float]) -> array:
    a = array("f")
    for p in parts:
        a.extend(p)
    return a


class PlanTests(unittest.TestCase):
    def test_end_blip_after_silence_is_cut_and_speech_kept(self) -> None:
        a = clip(quiet(100), tone(1500), quiet(800), tone(30))
        p = te.plan_edges(a)
        self.assertEqual(p["blipMs"], 30)
        speech_end = SR * 1600 // 1000
        self.assertGreaterEqual(p["endSample"], speech_end)
        self.assertLessEqual(p["endSample"], speech_end + SR * 310 // 1000)
        self.assertFalse(p["endsSounding"])

    def test_short_gap_keeps_the_last_word(self) -> None:
        # A final short word 100 ms after the one before is speech.
        a = clip(tone(1000), quiet(100), tone(60), quiet(100))
        self.assertEqual(te.plan_edges(a)["blipMs"], 0)

    def test_word_after_a_long_pause_is_kept(self) -> None:
        # Longer than any blip: a word, however isolated.
        a = clip(tone(1000), quiet(600), tone(200))
        p = te.plan_edges(a)
        self.assertEqual((p["blipMs"], p["endSample"]), (0, len(a)))
        self.assertTrue(p["endsSounding"])

    def test_sound_well_before_the_end_is_kept(self) -> None:
        a = clip(tone(1000), quiet(600), tone(30), quiet(400))
        self.assertEqual(te.plan_edges(a)["blipMs"], 0)

    def test_clean_ending_keeps_its_voice_and_300_ms_of_silence(self) -> None:
        a = clip(tone(1000), quiet(500))
        p = te.plan_edges(a)
        self.assertEqual((p["blipMs"], p["startSample"], p["endsSounding"]),
                         (0, 0, False))
        self.assertAlmostEqual(p["endSample"], SR * 1300 // 1000, delta=te.FRAME)

    def test_silent_edges_are_cut_to_300_ms_and_no_voice_is_taken(self) -> None:
        a = clip(quiet(2000), tone(800), quiet(200), tone(400), quiet(1300))
        p = te.plan_edges(a)
        self.assertAlmostEqual(p["startSample"], SR * 1700 // 1000, delta=te.FRAME)
        self.assertAlmostEqual(p["endSample"], SR * 3700 // 1000, delta=te.FRAME)
        # Short edges and inner pauses are left as they are; silence alone too.
        b = clip(quiet(200), tone(600), quiet(900), tone(600), quiet(250))
        q = te.plan_edges(b)
        self.assertEqual((q["startSample"], q["endSample"]), (0, len(b)))
        c = clip(quiet(1500))
        self.assertEqual((te.plan_edges(c)["startSample"], te.plan_edges(c)["endSample"]),
                         (0, len(c)))

    def test_names(self) -> None:
        q = "mp3_44100_192"
        self.assertEqual(te.edged_rel(f"audio/ab.20261214T060300Z.{q}.mp3", q),
                         f"audio/ab.20261214T060300Z-edged.{q}.mp3")
        self.assertEqual(te.edged_rel(f"audio/ab.{q}.mp3", q), f"audio/ab-edged.{q}.mp3")
        self.assertTrue(te.is_edged(te.edged_rel(f"audio/ab.{q}.mp3", q)))
        self.assertFalse(te.is_edged(f"audio/ab.{q}.mp3"))
        self.assertEqual(te.bitrate_of(q), "192k")
        self.assertIsNone(te.bitrate_of("pcm_44100"))


@unittest.skipUnless(generation.find_tool("ffmpeg"), "ffmpeg not on PATH")
class FileTests(unittest.TestCase):
    Q = "mp3_44100_192"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="authorlm-edges-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "audio").mkdir()
        self.ffmpeg = generation.find_tool("ffmpeg")

    def write_mp3(self, rel: str, a: array) -> None:
        subprocess.run([self.ffmpeg, "-y", "-v", "error", "-f", "f32le", "-ar", str(SR),
                        "-ac", "1", "-i", "-", "-c:a", "libmp3lame", "-b:a", "192k",
                        str(self.root / rel)], input=a.tobytes(), check=True)

    def test_clean_take_writes_beside_and_keeps_raw(self) -> None:
        rel = f"audio/ab.{self.Q}.mp3"
        self.write_mp3(rel, clip(quiet(100), tone(1500), quiet(900), tone(30)))
        raw = (self.root / rel).read_bytes()
        info = te.clean_take(self.ffmpeg, self.root, rel, self.Q)
        self.assertEqual((self.root / rel).read_bytes(), raw)
        self.assertGreater(info["blipMs"], 0)
        out = te.decode(self.ffmpeg, self.root / info["rel"])
        db = te.frame_db(out)
        runs = te.sounding_runs(db)
        self.assertEqual(len(runs), 1, runs)               # the speech alone
        self.assertGreaterEqual((runs[0][1] - runs[0][0]) * 10, 1450)
        self.assertLess(len(out) / SR, 2.0)

    def test_clean_edges_switches_the_state_once(self) -> None:
        sid = "a" * 32
        rel = f"audio/{sid}.{self.Q}.mp3"
        self.write_mp3(rel, clip(tone(800), quiet(600), tone(20)))
        (self.root / "chapters").mkdir()
        (self.root / "state").mkdir()
        (self.root / "audiobook.json").write_text(json.dumps(
            {"schema": 1, "quality": self.Q, "chapters": [{"stem": "c", "file": "chapters/c.json"}]}))
        (self.root / "chapters" / "c.json").write_text(json.dumps(
            {"schema": 1, "stem": "c", "sections": [{"type": "speech", "id": sid, "text": "Hi."}]}))
        state = generation.empty_state()
        state["sections"][sid] = {"audioFiles": {self.Q: rel}}
        state["stitched"][self.Q] = "audio/c.mp3"
        generation.save_state(self.root, "c", state)
        ms = {"name": "T"}
        orig = generation.audio.audio_dir
        generation.audio.audio_dir = lambda m: self.root
        self.addCleanup(setattr, generation.audio, "audio_dir", orig)
        dry = generation.clean_edges(ms, "c", dry_run=True)
        self.assertEqual(len(dry["cleaned"]), 1)
        self.assertEqual(generation.load_state(self.root, "c")["sections"][sid]
                         ["audioFiles"][self.Q], rel)
        first = generation.clean_edges(ms, None)
        st = generation.load_state(self.root, "c")
        entry = st["sections"][sid]
        self.assertTrue(te.is_edged(entry["audioFiles"][self.Q]))
        self.assertEqual(entry["edges"]["raw"], rel)
        self.assertEqual(st["stitched"], {})
        self.assertEqual(first["cleaned"][0]["blipMs"], 20)
        again = generation.clean_edges(ms, "c")
        self.assertEqual((again["cleaned"], again["already"]), ([], 1))

    def test_cleaned_copy_loses_only_the_silent_edges(self) -> None:
        rel = f"audio/lead.{self.Q}.mp3"
        self.write_mp3(rel, clip(quiet(2000), tone(1000), quiet(1500)))
        info = te.clean_take(self.ffmpeg, self.root, rel, self.Q)
        self.assertAlmostEqual(info["leadSecs"], 1.7, delta=0.06)
        out = te.decode(self.ffmpeg, self.root / info["rel"])
        self.assertAlmostEqual(len(out) / SR, 1.6, delta=0.08)
        self.assertGreater(max(abs(x) for x in out[SR // 2: SR]), 0.2)

    def test_effect_is_part_of_the_cleaned_copy(self) -> None:
        rel = f"audio/fx.{self.Q}.mp3"
        self.write_mp3(rel, clip(quiet(100), tone(1500), quiet(400)))
        plain = te.clean_take(self.ffmpeg, self.root, rel, self.Q)
        plain_secs = len(te.decode(self.ffmpeg, self.root / plain["rel"])) / SR
        self.assertEqual(plain["recipe"], te.EDGE_RECIPE)
        fx = {"pitch": 0.92, "shadow": 0.28}
        info = te.clean_take(self.ffmpeg, self.root, rel, self.Q, effect=fx)
        self.assertEqual(info["recipe"], te.EDGE_RECIPE + ";fx:pitch=0.92,shadow=0.28")
        out = te.decode(self.ffmpeg, self.root / info["rel"])
        # The pace is kept: only the shadow's delay is added.
        self.assertAlmostEqual(len(out) / SR, plain_secs, delta=0.08)
        # The voice is lower: a 220 Hz tone crosses zero less often.
        def crossings(a: array) -> int:
            body = a[SR // 2: SR]
            return sum(1 for i in range(1, len(body)) if (body[i - 1] < 0) != (body[i] < 0))
        self.assertLess(crossings(out),
                        crossings(te.decode(self.ffmpeg, self.root / rel)) * 0.97)

    def test_changed_effect_remakes_the_copy_from_the_raw_take(self) -> None:
        sid = "b" * 32
        rel = f"audio/{sid}.{self.Q}.mp3"
        self.write_mp3(rel, clip(tone(800), quiet(400)))
        (self.root / "chapters").mkdir()
        (self.root / "state").mkdir()
        (self.root / "audiobook.json").write_text(json.dumps(
            {"schema": 1, "quality": self.Q, "chapters": [{"stem": "c", "file": "chapters/c.json"}]}))
        (self.root / "chapters" / "c.json").write_text(json.dumps(
            {"schema": 1, "stem": "c", "sections": [
                {"type": "speech", "id": sid, "text": "Hi.", "cast": "ghost"}]}))
        state = generation.empty_state()
        state["sections"][sid] = {"audioFiles": {self.Q: rel}}
        generation.save_state(self.root, "c", state)
        declared: dict = {"effects": {}}
        orig = generation.audio.audio_dir
        generation.audio.audio_dir = lambda m: self.root
        self.addCleanup(setattr, generation.audio, "audio_dir", orig)
        orig_config = generation.effects_config
        generation.effects_config = lambda root: declared
        self.addCleanup(setattr, generation, "effects_config", orig_config)
        ms = {"name": "T"}
        generation.clean_edges(ms, "c")
        entry = generation.load_state(self.root, "c")["sections"][sid]
        self.assertEqual(entry["edges"]["recipe"], te.EDGE_RECIPE)
        edged = entry["audioFiles"][self.Q]
        before = (self.root / edged).read_bytes()

        declared["effects"] = {"ghost": {"pitch": 0.92, "shadow": 0.28}}
        again = generation.clean_edges(ms, "c")
        self.assertEqual(len(again["cleaned"]), 1)
        entry = generation.load_state(self.root, "c")["sections"][sid]
        self.assertEqual(entry["audioFiles"][self.Q], edged)
        self.assertEqual(entry["edges"]["raw"], rel)
        self.assertIn("fx:pitch=0.92,shadow=0.28", entry["edges"]["recipe"])
        self.assertNotEqual((self.root / edged).read_bytes(), before)
        self.assertEqual(generation.clean_edges(ms, "c")["already"], 1)

        declared["effects"] = {}
        generation.clean_edges(ms, "c")
        entry = generation.load_state(self.root, "c")["sections"][sid]
        self.assertEqual(entry["edges"]["recipe"], te.EDGE_RECIPE)

    def test_noise_under_a_voice_is_removed_for_that_voice_only(self) -> None:
        import random
        rnd = random.Random(7)
        def noisy(part: list[float]) -> list[float]:
            return [x + rnd.uniform(-0.002, 0.002)
                    + 0.004 * math.sin(2 * math.pi * 50 * i / SR) for i, x in enumerate(part)]
        rel = f"audio/noisy.{self.Q}.mp3"
        self.write_mp3(rel, clip(noisy(tone(800)), noisy(quiet(900)), noisy(tone(800))))
        def gap_db(out_rel: str) -> float:
            a = te.decode(self.ffmpeg, self.root / out_rel)
            body = a[int(SR * 1.1): int(SR * 1.5)]
            return 10 * math.log10(sum(x * x for x in body) / len(body) + 1e-12)
        plain = te.clean_take(self.ffmpeg, self.root, rel, self.Q)
        before = gap_db(plain["rel"])
        fx = {"rumble": 90.0, "denoise": 18.0, "gate": 3.0}
        info = te.clean_take(self.ffmpeg, self.root, rel, self.Q, effect=fx)
        self.assertEqual(info["recipe"], te.EDGE_RECIPE + ";fx:denoise=18,gate=3,rumble=90")
        self.assertLess(gap_db(info["rel"]), before - 15)
        out = te.decode(self.ffmpeg, self.root / info["rel"])
        self.assertGreater(max(abs(x) for x in out[SR // 4: SR // 2]), 0.2)
        f = te.effect_filter({"rumble": 90.0, "pitch": 0.92})
        self.assertLess(f.index("highpass"), f.index("asetrate"))
        self.assertEqual(te.effect_filter({"level": -20.0}), "")

    def test_effects_table_is_checked_by_name(self) -> None:
        from authorlm import audio
        audio._validate_effects({"the_dead": {"pitch": 0.92, "shadow": 0.28}}, "t")
        for bad in ({"the_dead": {"echo": 1}}, {"the_dead": {"pitch": 3}},
                    {"the_dead": 0.9}, {"The Dead": {"pitch": 0.9}}):
            with self.assertRaises(audio.AudioError):
                audio._validate_effects(bad, "t")
        self.assertIsNone(audio.effect_of({"effects": {"a": {"pitch": 1.0}}}, "a"))
        self.assertEqual(audio.effect_of({"effects": {"a": {"shadow": 0.3}}}, "a"),
                         {"shadow": 0.3})

    def test_takes_are_levelled_to_the_books_loudness(self) -> None:
        from authorlm import audio
        loud, soft = f"audio/loud.{self.Q}.mp3", f"audio/soft.{self.Q}.mp3"
        self.write_mp3(loud, clip(quiet(100), tone(2000), quiet(400)))
        body = clip(quiet(100), tone(2000), quiet(400))
        self.write_mp3(soft, array("f", (x * 0.1 for x in body)))
        effect = audio.effect_of({"effects": {}, "takes": {"loudness_lufs": -20}}, "anyone")
        self.assertEqual(effect, {"level": -20.0})
        self.assertEqual(te.effect_filter(effect), "")
        got = {}
        for rel in (loud, soft):
            info = te.clean_take(self.ffmpeg, self.root, rel, self.Q, effect=effect)
            self.assertEqual(info["recipe"], te.EDGE_RECIPE + ";fx:level=-20")
            got[rel] = (info["gainDb"],
                        te.measure_lufs(self.ffmpeg, self.root / info["rel"], "anull"))
        # 20 dB apart as rendered, one loudness once cleaned.
        self.assertAlmostEqual(got[soft][0] - got[loud][0], 20, delta=1.5)
        for rel in got:
            self.assertAlmostEqual(got[rel][1], -20, delta=1.5)
        peak = max(abs(x) for x in te.decode(self.ffmpeg, self.root / te.edged_rel(soft, self.Q)))
        self.assertLessEqual(peak, 0.9)
        # Off by default; silence is left alone; the setting is checked.
        self.assertIsNone(audio.effect_of({"effects": {}, "takes": {"loudness_lufs": 0}}, "a"))
        self.assertEqual(te.level_filter(None, -20), ("", 0.0))
        self.assertEqual(te.level_filter(-90.0, -20)[1], te.LEVEL_MAX_GAIN_DB)
        with self.assertRaises(audio.AudioError):
            audio._validate_config({"takes": {"loudness_lufs": -5}}, "t")

    def test_cut_off_take_is_listed_on_every_run(self) -> None:
        sid = "b" * 32
        rel = f"audio/{sid}.{self.Q}.mp3"
        self.write_mp3(rel, clip(quiet(50), tone(900)))
        (self.root / "chapters").mkdir()
        (self.root / "audiobook.json").write_text(json.dumps(
            {"schema": 1, "quality": self.Q, "chapters": [{"stem": "c", "file": "chapters/c.json"}]}))
        (self.root / "chapters" / "c.json").write_text(json.dumps(
            {"schema": 1, "stem": "c", "sections": [{"type": "speech", "id": sid, "text": "Hi."}]}))
        state = generation.empty_state()
        state["sections"][sid] = {"audioFiles": {self.Q: rel}}
        generation.save_state(self.root, "c", state)
        orig = generation.audio.audio_dir
        generation.audio.audio_dir = lambda m: self.root
        self.addCleanup(setattr, generation.audio, "audio_dir", orig)
        first = generation.clean_edges({"name": "T"}, "c")
        again = generation.clean_edges({"name": "T"}, "c")
        self.assertEqual([x["id"] for x in first["sounding"]], [sid])
        self.assertEqual([x["id"] for x in again["sounding"]], [sid])

    def test_cleaning_failure_keeps_the_paid_take(self) -> None:
        from unittest import mock
        with mock.patch.object(te.os, "replace", side_effect=OSError("disk")):
            rel = f"audio/cc.{self.Q}.mp3"
            self.write_mp3(rel, clip(tone(500), quiet(400), tone(20)))
            with self.assertRaises(OSError):
                te.clean_take(self.ffmpeg, self.root, rel, self.Q)
        self.assertEqual(sorted(p.name for p in (self.root / "audio").iterdir()),
                         [f"cc.{self.Q}.mp3"])


if __name__ == "__main__":
    unittest.main()
