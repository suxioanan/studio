"""Synthetic fixtures: no enrollment, recordings, or model assets required."""

import unittest

import numpy as np

from studio_voice.diarization import MAX_AUDIO_SECONDS, MAX_WINDOWS, SAMPLE_RATE, diarize


def clip(*voices):
    """Each argument is (seconds, symbolic signal)."""
    return np.concatenate([
        np.full(round(SAMPLE_RATE * duration), level, dtype=np.float32)
        for duration, level in voices
    ])


def regions(*locations):
    return [{"start": start, "end": end} for start, end in locations]


def voices(samples):
    level = float(np.median(samples))
    return np.array([7.0, 0.0]) if level > 0.5 else np.array([0.0, 2.0])


def transcribe(samples):
    return "乙" if np.median(samples) < -0.5 else "甲"


class TestDiarization(unittest.TestCase):
    def test_alternating_speakers_within_one_vad_region(self):
        audio = clip((1.5, 0.8), (1.5, -0.8), (1.5, 0.8), (1.5, -0.8))
        result = diarize(audio, detect=lambda _: regions((0, 6)), embed=voices, transcribe=transcribe)
        self.assertEqual(result, [
            {"speaker": "speaker_1", "start": 0, "end": 1.5, "text": "甲"},
            {"speaker": "speaker_2", "start": 1.5, "end": 3, "text": "乙"},
            {"speaker": "speaker_1", "start": 3, "end": 4.5, "text": "甲"},
            {"speaker": "speaker_2", "start": 4.5, "end": 6, "text": "乙"},
        ])

    def test_speaker_cap_leaves_incompatible_speaker_unknown(self):
        audio = clip((1.5, 0.8), (1.5, -0.8), (1.5, 0.8))
        result = diarize(audio, detect=lambda _: regions((0, 4.5)), embed=voices,
                         transcribe=transcribe, speaker_count=1)
        self.assertEqual([item["speaker"] for item in result], ["speaker_1", "unknown", "speaker_1"])
        self.assertEqual(result[1]["text"], "乙")

    def test_similarity_tie_and_short_piece_are_not_attributed(self):
        audio = clip((1.5, 0.8), (1.5, -0.8), (1.5, 0.25), (0.7, 0), (0.35, -0.8))
        embedding_calls = []

        def embed(samples):
            embedding_calls.append(samples.size)
            if abs(float(np.median(samples))) < 0.5:
                return np.array([4.0, 4.0])
            return voices(samples)

        result = diarize(audio, detect=lambda _: regions((0, 4.5), (5.2, 5.55)),
                         embed=embed, transcribe=transcribe)
        self.assertEqual([item["speaker"] for item in result], ["speaker_1", "speaker_2", "unknown", "unknown"])
        self.assertEqual(embedding_calls, [24000] * 3)
        self.assertEqual((result[-1]["start"], result[-1]["end"]), (5.2, 5.55))

    def test_just_over_target_window_is_not_split_into_two_unusable_samples(self):
        audio = clip((1.55, 0.8))
        result = diarize(audio, detect=lambda _: regions((0, 1.55)), embed=voices, transcribe=transcribe)
        self.assertEqual(result, [{"speaker": "speaker_1", "start": 0, "end": 1.55, "text": "甲"}])

    def test_joins_one_speaker_across_short_pause_not_across_long_pause(self):
        audio = clip((1.5, 0.8), (0.2, 0.0), (1.5, 0.8), (0.8, 0), (1.5, 0.8))
        result = diarize(audio, detect=lambda _: regions((0, 1.5), (1.7, 3.2), (4, 5.5)),
                         embed=voices, transcribe=transcribe)
        self.assertEqual(result, [
            {"speaker": "speaker_1", "start": 0, "end": 3.2, "text": "甲"},
            {"speaker": "speaker_1", "start": 4, "end": 5.5, "text": "甲"},
        ])

    def test_timestamps_are_clamped_ordered_and_not_repeated_by_overlapping_vad(self):
        audio = clip((3, 0.8))
        result = diarize(audio, detect=lambda _: regions((1.4, 400), (-0.2, 1.6)),
                         embed=voices, transcribe=transcribe)
        self.assertEqual(result, [{"speaker": "speaker_1", "start": 0, "end": 3, "text": "甲"}])

    def test_no_transcriber_returns_sample_accurate_plan(self):
        audio = clip((2, 0.8))
        start, end = 327, 20317
        result = diarize(audio, detect=lambda _: regions((start / SAMPLE_RATE, end / SAMPLE_RATE)),
                         embed=voices)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["speaker"], "speaker_1")
        self.assertEqual(result[0]["text"], "")
        self.assertEqual(round(result[0]["start"] * SAMPLE_RATE), start)
        self.assertEqual(round(result[0]["end"] * SAMPLE_RATE), end)

    def test_long_asr_segment_is_bounded(self):
        audio = clip((30, 0.8))
        durations = []

        def run_asr(samples):
            durations.append(samples.size / SAMPLE_RATE)
            return "甲"

        result = diarize(audio, detect=lambda _: regions((0, 30)), embed=voices, transcribe=run_asr)
        self.assertEqual(durations, [12, 12, 6])
        self.assertEqual({item["speaker"] for item in result}, {"speaker_1"})

    def test_empty_or_silent_audio_never_calls_the_models(self):
        def unexpected(_):
            self.fail("unexpected embedding/transcription")

        self.assertEqual(diarize(np.empty(0), detect=unexpected, embed=unexpected, transcribe=unexpected), [])
        self.assertEqual(diarize(clip((1, 0)), detect=lambda _: [], embed=unexpected, transcribe=unexpected), [])

    def test_malformed_or_absent_embeddings_are_unknown(self):
        audio = clip((3, 0.8))
        outputs = iter([np.array([0.0, 0.0]), np.array([np.nan, 0.0])])
        result = diarize(audio, detect=lambda _: regions((0, 3)), embed=lambda _: next(outputs),
                         transcribe=transcribe)
        self.assertEqual([item["speaker"] for item in result], ["unknown", "unknown"])

    def test_excessive_fragmentation_is_rejected_before_any_asr(self):
        def unexpected(_):
            self.fail("highly fragmented input should not launch ASR")

        with self.assertRaisesRegex(ValueError, "切分片段过多"):
            diarize(clip((36, 0.8)), detect=lambda _: regions(*[
                (i * 0.32, i * 0.32 + 0.08) for i in range(MAX_WINDOWS + 1)
            ]), embed=unexpected, transcribe=unexpected)
        with self.assertRaisesRegex(ValueError, "谈话片段过多"):
            diarize(clip((17, 0.8)), detect=lambda _: regions(*[
                (i * 0.32, i * 0.32 + 0.08) for i in range(50)
            ]), embed=unexpected, transcribe=unexpected)

    def test_invalid_inputs(self):
        for count in [False, 0, 7, 1.5, "1"]:
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "说话人数"):
                diarize(clip((1, 0)), detect=lambda _: [], embed=voices, transcribe=transcribe,
                        speaker_count=count)
        for samples in [np.zeros((2, 2)), np.zeros(MAX_AUDIO_SECONDS * SAMPLE_RATE + 1)]:
            with self.assertRaisesRegex(ValueError, "单声道"):
                diarize(samples, detect=lambda _: [], embed=voices, transcribe=transcribe)
        with self.assertRaisesRegex(ValueError, "无效采样"):
            diarize(np.array([np.inf]), detect=lambda _: [], embed=voices, transcribe=transcribe)

    def test_unknown_fragment_not_joined_to_another_unknown_and_blank_text_omitted(self):
        audio = clip((0.3, 0.8), (0.2, 0), (0.3, -0.8))
        outputs = iter(["  ", "  乙  "])
        result = diarize(audio, detect=lambda _: regions((0, 0.3), (0.5, 0.8)),
                         embed=voices, transcribe=lambda _samples: next(outputs))
        self.assertEqual(result, [{"speaker": "unknown", "start": 0.5, "end": 0.8, "text": "乙"}])


if __name__ == "__main__":
    unittest.main()
