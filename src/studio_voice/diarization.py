"""Local, bounded file diarization with anonymous labels.

VAD determines where audio is spoken; a speaker-embedding model groups small
windows by voice. Labels are local to one upload. This is not identity
verification or speech separation: overlapping speech can be misgrouped.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
import math

import numpy as np


SAMPLE_RATE = 16_000
MAX_AUDIO_SECONDS = 120
MAX_SPEAKERS = 6
MAX_VAD_REGIONS = 512
MAX_WINDOWS = 100
MAX_ASR_SEGMENTS = 48

_WINDOW = SAMPLE_RATE * 3 // 2
_MIN_VOICED = SAMPLE_RATE * 9 // 10
_LINK_GAP = SAMPLE_RATE * 18 // 100
_ASR_GAP = SAMPLE_RATE * 25 // 100
_MAX_ASR_SPAN = 12 * SAMPLE_RATE
_MATCH_THRESHOLD = 0.65
_NEW_SPEAKER_THRESHOLD = 0.51
_MATCH_MARGIN = 0.08


@dataclass(frozen=True)
class _Window:
    start: int
    end: int
    voiced: int


@dataclass
class _Cluster:
    direction: np.ndarray
    total: np.ndarray


def _ranges(regions: Iterable[Mapping[str, float]], length: int) -> list[tuple[int, int]]:
    """Clamp VAD timestamps to the upload and combine only overlapping regions."""
    bounds: list[tuple[int, int]] = []
    duration = length / SAMPLE_RATE
    for count, region in enumerate(regions, 1):
        if count > MAX_VAD_REGIONS:
            raise ValueError("音频切分片段过多，请分段上传")
        start, end = float(region["start"]), float(region["end"])
        if not math.isfinite(start) or not math.isfinite(end):
            raise ValueError("语音分段时间无效")
        left = round(min(max(start, 0), duration) * SAMPLE_RATE)
        right = round(min(max(end, 0), duration) * SAMPLE_RATE)
        if right > left:
            bounds.append((left, right))

    combined: list[tuple[int, int]] = []
    for start, end in sorted(bounds):
        if combined and start <= combined[-1][1]:
            combined[-1] = (combined[-1][0], max(combined[-1][1], end))
        else:
            combined.append((start, end))
    return combined


def _windows(ranges: list[tuple[int, int]]) -> list[_Window]:
    islands: list[list[tuple[int, int]]] = []
    for start, end in ranges:
        if islands and start - islands[-1][-1][1] <= _LINK_GAP:
            islands[-1].append((start, end))
        else:
            islands.append([(start, end)])
    result: list[_Window] = []
    for island in islands:
        start, end = island[0][0], island[-1][1]
        # Use balanced windows, avoiding a poor-quality short tail. The small
        # gaps within an island count as silence, not as embedding evidence.
        count = max(1, (end - start + _WINDOW // 2) // _WINDOW)
        if len(result) + count > MAX_WINDOWS:
            raise ValueError("音频切分片段过多，请分段上传")
        for index in range(count):
            left = start + (end - start) * index // count
            right = start + (end - start) * (index + 1) // count
            voiced = sum(max(0, min(right, b) - max(left, a)) for a, b in island)
            if voiced:
                result.append(_Window(left, right, voiced))
    return result


def _direction(value) -> np.ndarray | None:
    if value is None:
        return None
    vector = np.asarray(value, dtype=np.float64)
    if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all():
        return None
    norm = np.linalg.norm(vector)
    return vector / norm if np.isfinite(norm) and norm > 1e-12 else None


def _labels(windows: list[_Window], samples: np.ndarray, embed: Callable,
            limit: int) -> list[tuple[int, int, int | None]]:
    clusters: list[_Cluster] = []
    labels = []
    for window in windows:
        left, right = window.start, window.end
        label = None
        vector = _direction(embed(samples[left:right])) if window.voiced >= _MIN_VOICED else None
        if vector is not None:
            if clusters and vector.shape != clusters[0].direction.shape:
                raise ValueError("声纹模型输出维度不一致")
            scores = sorted(
                ((float(cluster.direction @ vector), index) for index, cluster in enumerate(clusters)),
                reverse=True,
            )
            if not scores or (scores[0][0] < _NEW_SPEAKER_THRESHOLD and len(clusters) < limit):
                label = len(clusters)
                clusters.append(_Cluster(vector, vector * window.voiced))
            elif (scores[0][0] >= _MATCH_THRESHOLD
                  and (len(scores) == 1 or scores[0][0] - scores[1][0] >= _MATCH_MARGIN)):
                label = scores[0][1]
                cluster = clusters[label]
                cluster.total += vector * window.voiced
                cluster.direction = cluster.total / np.linalg.norm(cluster.total)
            # Poor or ambiguous evidence stays unknown, even if there is an
            # expected speaker count. Never expose scores or enrolment labels.
        labels.append((left, right, label))
    return labels


def _asr_spans(labels: list[tuple[int, int, int | None]]) -> list[tuple[int, int, int | None]]:
    spans: list[tuple[int, int, int | None]] = []
    for start, end, label in labels:
        if spans:
            last_start, last_end, last_label = spans[-1]
            if (label is not None and last_label == label and start - last_end <= _ASR_GAP
                    and end - last_start <= _MAX_ASR_SPAN):
                spans[-1] = (last_start, end, label)
                continue
        spans.append((start, end, label))
        if len(spans) > MAX_ASR_SEGMENTS:
            raise ValueError("录音中的谈话片段过多，请分段上传")
    return spans


def diarize(
    samples: np.ndarray,
    *,
    detect: Callable[[np.ndarray], Iterable[Mapping[str, float]]],
    embed: Callable[[np.ndarray], np.ndarray | None],
    transcribe: Callable[[np.ndarray], str] | None = None,
    speaker_count: int | None = None,
) -> list[dict[str, str | float]]:
    """Transcribe speaker-labelled spans of one mono 16 kHz float32 upload.

    `speaker_count` caps the inferred clusters; it never forces a poor or short
    sample onto one of them. Result timestamps refer to the original file and\n    retain sample-level precision. With no transcriber this returns a plan\n    with empty text; the caller can schedule each ASR span separately.
    """
    if speaker_count is not None and (
        type(speaker_count) is not int or not 1 <= speaker_count <= MAX_SPEAKERS
    ):
        raise ValueError(f"说话人数须为 1 到 {MAX_SPEAKERS} 的整数")
    if samples.ndim != 1 or samples.size > MAX_AUDIO_SECONDS * SAMPLE_RATE:
        raise ValueError(f"需要不超过 {MAX_AUDIO_SECONDS} 秒的 16 kHz 单声道音频")
    if not samples.size:
        return []
    samples = np.ascontiguousarray(samples, dtype=np.float32)
    if not np.isfinite(samples).all():
        raise ValueError("音频包含无效采样")
    windows = _windows(_ranges(detect(samples), samples.size))
    spans = _asr_spans(_labels(windows, samples, embed, speaker_count or MAX_SPEAKERS))
    result: list[dict[str, str | float]] = []
    public_labels: dict[int, str] = {}
    for start, end, label in spans:
        text = transcribe(samples[start:end]).strip() if transcribe is not None else ""
        if transcribe is not None and not text:
            continue
        name = "unknown"
        if label is not None:
            name = public_labels.setdefault(label, f"speaker_{len(public_labels) + 1}")
        result.append({
            "speaker": name,
            "start": round(start / SAMPLE_RATE, 5),
            "end": round(end / SAMPLE_RATE, 5),
            "text": text,
        })
    return result
