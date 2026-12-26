"""通过真实适配器喂入模拟的云端消息。不启麦，不连接云端。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from server.session import Session, load_config

SAMPLE = (ROOT / "tests/fixtures/script_sample.txt").read_text().strip()


class Follow(unittest.TestCase):
    def setUp(self):
        self.s = Session(load_config(ROOT / "config.json"), allow_asr=False)
        self.s.active = True
        self.s.set_script(SAMPLE)

    def hear(self, text, sid=1, final=False, **extra):
        sentence = dict(sentence_id=sid, sentence_end=final, text=text, **extra)
        self.s.asr._handle_result({"payload": {"output": {"sentence": sentence}}})
        return self.s.snap.p

    def test_revision(self):
        self.s.set_script("很多人以为自律是靠意志力硬扛，其实不是。意志力是一种资源，用一次，少一次。到了晚上，你就很难拒绝第二块蛋糕。")
        text = "".join(c.text for c in self.s.index.clauses)
        for k in [4, 8, 12, 16, 20, 24, 26, 28, 30, 32, 34, 36]:
            partial = text[:k] if k <= 24 else text[:14] + "，" + text[14:k]
            self.assertEqual(self.hear(partial), k)

    def test_unique_jump_and_retake(self):
        self.s.set_script(SAMPLE + "。剪辑和配音都有技巧。" * 35 + "镜头推近点开设置。")
        self.assertEqual(self.hear("很多人以为"), 5)
        self.assertEqual(self.hear("镜头推近点开", sid=2), self.s.index.norm.index("镜头推近") + 6)
        self.assertEqual(self.hear("意志力是一种会消耗", sid=3), 27)
        self.assertEqual(self.hear("意志力是一种会消耗的", sid=3), 28)

    def test_ambiguous(self):
        self.s.set_script("开场先讲一个故事。然后我们打开软件。接下来介绍基本功能。然后我们打开终端。")
        self.assertEqual(self.hear("开场先讲"), 4)
        self.assertEqual(self.hear("然后我们打开", sid=2), 4)
        self.assertEqual(self.hear("然后我们打开终端", sid=2), len(self.s.index.norm))

    def test_late_edit_is_not_a_retake(self):
        a = self.s.index.norm
        self.assertEqual(self.hear(a[:20]), 20)
        self.assertEqual(self.hear(a[:9]), 20)
        self.assertEqual(self.hear(a[:14]), 20)
        self.assertEqual(self.hear(a[:6] + "绿" + a[7:24]), 24)
        self.assertEqual(self.hear(a[:24], final=True), 24)

    def frames(self, quiet, count):
        pcm = (b"\x00\x00" if quiet else b"\x10\x40") * 1600
        for _ in range(count):
            self.s.feed_pcm(pcm)

    def test_pause_in_same_utterance(self):
        self.frames(False, 4)
        first = self.s.index.norm[:46]
        self.hear(first)
        self.frames(True, 3)
        self.assertTrue(self.s.frozen)
        self.frames(True, 5)
        self.frames(False, 2)
        self.assertFalse(self.s.frozen)
        self.assertEqual(self.hear(first + "其实"), 46)
        self.assertEqual(self.hear(first + "其实不是"), 18)

    def test_long_pause_resets_context(self):
        self.s.set_script("大家好，今天讲语音对齐。稍微调一下你的麦克风。现在看看结果。")
        self.frames(False, 3)
        self.hear("大家好今天讲语音对齐")
        self.hear("等一下重新来", sid=2)
        self.frames(True, 21)
        self.frames(False, 3)
        self.assertEqual(self.hear("大家好", sid=3), 3)

    def test_older_audio_never_rewinds(self):
        a = self.s.index.norm
        self.hear(a[:14], sid=1, words=[{"end_time": 1700}])
        self.hear(a[14:34], sid=2, words=[{"end_time": 5500}])
        self.assertEqual(self.hear(a[:12], sid=1, final=True, words=[{"end_time": 1400}]), 34)
        self.assertEqual(self.hear(a[:12], sid=3, words=[{"end_time": 8000}]), 12)

    def test_polyphonic_character_at_partial_boundary(self):
        a = self.s.index.norm
        self.assertEqual(self.hear(a[:55]),55)
        self.assertEqual(self.hear(a[:56]),56)

    def test_long_dictation(self):
        a = self.s.index.norm
        for size in [2, 3, 4, 5, 8, 10]:
            self.s.set_script(SAMPLE)
            for end in range(size, len(a)+size, size):
                partial = a[:end]
                self.assertEqual(self.hear(partial, sid=size), len(partial))

    def test_same_sentence_correction_and_filler(self):
        self.hear("很多人以为自律是靠")
        self.assertEqual(self.hear("很多人都以为自律是靠意志力"),12)
        self.assertEqual(self.hear("很多人都以为自律是靠意志力硬扛"),14)
        self.assertEqual(self.hear("先让我喝一口水", sid=2),14)
        self.assertEqual(self.hear("先让我喝一口水其实不是", sid=2),18)

    def test_fast_restart_nearby_after_breath(self):
        self.frames(False, 4)
        self.hear(self.s.index.norm[:52])
        self.frames(True, 12)
        self.frames(False, 3)
        self.assertEqual(self.hear("比如把", sid=2), 81)

    def test_short_filler_cannot_jump_far(self):
        self.frames(False, 4)
        self.hear("很多人以")
        self.frames(True, 9)
        self.frames(False, 2)
        self.assertEqual(self.hear("比如把", sid=2), 4)

    def test_speech_timing_fallback(self):
        events = []
        self.s.broadcast_threadsafe = events.append
        self.s.asr._handle_result({"payload": {"output": {"sentence": {
            "text": "很多人以为", "sentence_id": 1, "words": [{"end_time": 700}]
        }}}}, sent_ms=1000)
        self.assertEqual(events[0]["audioEndMs"], 700)
        self.assertEqual(events[0]["lagMs"], 300)
        self.hear("很多人以为自律")
        self.assertIsNone(events[-2]["lagMs"])

    def frames_db(self, db, count):
        import math, struct
        amp = int(max(0, min(32767, round(32768.0 * (10.0 ** (db / 20.0))))))
        pcm = struct.pack("<h", amp) * 1600
        for _ in range(count):
            self.s.feed_pcm(pcm)

    def test_weak_voice_level_gate_does_not_freeze(self):
        # 模拟真实手机弱声：底噪 -80 dBFS，说话 -56 dBFS
        self.frames_db(-80, 10)
        self.assertTrue(self.s.frozen)
        self.frames_db(-56, 3)
        self.assertFalse(self.s.frozen)
        self.frames_db(-80, 3)
        self.assertTrue(self.s.frozen)

    def test_weak_voice_flicker_does_not_trigger_false_pause_delay(self):
        # 故障 B：即使声音低于门限且偶发 2 帧越限闪烁，持续有音频推进的非最终结果
        # 不应反复触发 800ms 停顿切分把已匹配线索清掉。
        a = self.s.index.norm
        self.frames_db(-80, 5)
        self.assertEqual(self.hear(a[:18], sid=1, words=[{"end_time": 1000}]), 18)
        # 连续 5 帧低于门限，期间 ASR 持续吐出带递增时间戳的新内容
        self.frames_db(-72, 5)
        self.assertEqual(self.hear(a[:26], sid=1, words=[{"end_time": 1700}]), 26)
        self.frames_db(-72, 5)
        # 偶发 2 帧越限闪烁
        self.frames_db(-45, 2)
        # 此时 _resume_gap_ms 应小于 800ms，修订+前向长唯一匹配应立刻追上
        p = self.hear(a[:10] + "嗯" + a[10:42], sid=1, words=[{"end_time": 2400}])
        self.assertEqual(p, 42)

    def test_revised_boundary_drift_recovers_unique_forward_match(self):
        # 修订导致已消费边界漂移/缩短后，句尾存在长唯一前向匹配时应立刻追上，
        # 同时不能误回退或对重复短语误跳。
        a = self.s.index.norm
        self.assertEqual(self.hear(a[:20], sid=1, words=[{"end_time": 1000}]), 20)
        # 人为模拟已读边界偏大（如前序口癖被删），但句尾 12 字唯一对应前方位置
        self.s.aligner._used = 36
        p = self.hear(a[:16] + a[24:40], sid=1, words=[{"end_time": 1800}])
        self.assertEqual(p, 40)
        # 缩短到已读位置之前，绝不能回退
        p2 = self.hear(a[:15], sid=1, words=[{"end_time": 2000}])
        self.assertEqual(p2, 40)

    def test_rewind_with_homophone_and_long_distance(self):
        # 回读时带同音错字，且回退距离超过 200 字，应立即跳回
        long_script = SAMPLE + "。" + "这里是一段用来拉长稿件距离的过渡文字。" * 15 + "结尾最后一句在这里。"
        self.s.set_script(long_script)
        a = self.s.index.norm
        end_pos = a.index("结尾最后1句") + 6
        self.assertGreater(end_pos, 260)
        self.assertEqual(self.hear("结尾最后一句", sid=1, words=[{"end_time": 1000}]), end_pos)
        # 读回开头附近，带同音错字（"意志力是一种" -> "艺智力是一种"）
        target = a.index("意志力是1种") + 6
        self.assertEqual(self.hear("艺智力是一种", sid=2, words=[{"end_time": 2000}]), target)

    def test_rewind_in_same_sentence_after_revision(self):
        # 同句里前面改了字，后面紧接着往回重读，不应被 tainted 锁死
        a = self.s.index.norm
        self.assertEqual(self.hear(a[:46], sid=1, words=[{"end_time": 1000}]), 46)
        # 前文加了一个口癖（触发 revised），但 46 处边界仍完整，紧接回读"意志力是一种"
        target = a.index("意志力是1种") + 6
        self.assertEqual(
            self.hear("嗯" + a[:46] + "意志力是一种", sid=1, words=[{"end_time": 1800}]),
            target,
        )
