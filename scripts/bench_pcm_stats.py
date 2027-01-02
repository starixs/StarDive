"""Measure the PCM frame statistics on 20 ms audio frames (offline).

`pcm_rms`, `pcm_zcr` and `pcm_speech_band_ratio` run for every 20 ms audio
frame: the StarDive audio gate calls `pcm_rms` (and `pcm_zcr` without a neural
VAD) on every packet, and `SpectralSileroVAD._speech_rms` calls all three to
decide whether a frame carries speech. They unpacked the PCM16 frame and then
summed per sample in Python generators.

The branch computes the same values with C-level integer loops: `math.sumprod`
over the unpacked samples and, for the zero-crossing rate, the sign bits of
the little-endian high bytes folded into one big integer and XORed with the
previous byte. All arithmetic stays exact integer arithmetic, so the results
are bit-identical to the reference formulas; Python 3.11 keeps the generator
fallback for `pcm_rms` and `pcm_speech_band_ratio`.

This script runs only in-memory calls on synthetic frames: no screen, network,
model, key or input device. It exits nonzero if any signal disagrees with the
reference formulas.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import struct
import sys
import time

import freefall.stardive.audio as audio
import freefall.stardive.audio_gate as audio_gate


def _baseline_rms(chunk: bytes) -> float:
    if len(chunk) < 2:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


def _baseline_zcr(chunk: bytes) -> float:
    if len(chunk) < 4:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    crossings = sum(1 for i in range(1, n) if (samples[i - 1] >= 0) != (samples[i] >= 0))
    return crossings / max(1, n - 1)


def _baseline_band_ratio(chunk: bytes) -> float:
    if len(chunk) < 8:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    total_e = sum(s * s for s in samples) / max(1, n)
    if total_e <= 1e-6:
        return 0.0
    diff_e = sum((samples[i] - samples[i - 1]) ** 2 for i in range(1, n)) / max(1, n - 1)
    ratio = diff_e / total_e
    return max(0.0, min(1.0, 1.0 - max(0.0, ratio - 1.6) / 2.0))


CURRENT = {
    "pcm_rms": audio.pcm_rms,
    "pcm_zcr": audio.pcm_zcr,
    "pcm_speech_band_ratio": audio.pcm_speech_band_ratio,
}
BASELINE = {
    "pcm_rms": _baseline_rms,
    "pcm_zcr": _baseline_zcr,
    "pcm_speech_band_ratio": _baseline_band_ratio,
}


def _pack(samples: list[int]) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def _tone(samples: int, hz: float = 300.0, amplitude: int = 4000) -> bytes:
    return _pack([int(amplitude * math.sin(2 * math.pi * hz * i / 16000.0)) for i in range(samples)])


def _noise(samples: int, seed: int, amplitude: int = 3000) -> bytes:
    rng = random.Random(seed)
    return _pack([rng.randint(-amplitude, amplitude) for _ in range(samples)])


def _click(samples: int) -> bytes:
    # Quiet frame with one sharp full-scale transient, like a mechanical tap.
    values = [0] * samples
    values[samples // 2] = 30000
    values[samples // 2 + 1] = -30000
    return _pack(values)


def _signals() -> list[bytes]:
    rng = random.Random(20270102)
    out = [b"", b"\x00", b"\x01\x02", b"\x00\x80", b"\x00\x80\x00\x80"]
    for n in (1, 2, 3, 4, 5, 8, 16, 159, 160, 240, 319, 320, 321, 480, 1000, 2000):
        out.extend(
            [
                _pack([0] * n),
                _pack([rng.randint(-32768, 32767) for _ in range(n)]),
                _pack([rng.choice([-32768, -1, 0, 1, 32767]) for _ in range(n)]),
                _tone(n),
                bytes(rng.getrandbits(8) for _ in range(2 * n)),
            ]
        )
    for _ in range(120):
        n = rng.randint(1, 600)
        out.append(bytes(rng.getrandbits(8) for _ in range(2 * n + rng.randint(0, 1))))
    return out


def _median_us(fn, chunk: bytes, *, calls: int = 4000, batches: int = 7) -> float:
    for _ in range(200):
        fn(chunk)
    samples = []
    for _ in range(batches):
        began = time.perf_counter()
        for _ in range(calls):
            fn(chunk)
        samples.append((time.perf_counter() - began) / calls * 1e6)
    return round(statistics.median(samples), 2)


def _patch(module, names, replacements) -> tuple:
    saved = tuple(getattr(module, name) for name in names)
    for name, replacement in zip(names, replacements):
        setattr(module, name, replacement)
    return saved


def _restore(module, names, saved) -> None:
    for name, value in zip(names, saved):
        setattr(module, name, value)


def _speech_rms_us(frames: list[bytes], *, calls: int = 20, batches: int = 7) -> float:
    vad = audio.SpectralSileroVAD(onnx_path="/nonexistent/silero.onnx")
    samples = []
    for _ in range(batches):
        began = time.perf_counter()
        for _ in range(calls):
            for frame in frames:
                vad._speech_rms(frame)
        samples.append((time.perf_counter() - began) / (calls * len(frames)) * 1e6)
    return round(statistics.median(samples), 2)


class _NoDetector:
    """Fallback audio-gate path: no neural VAD, so every packet runs both stats."""

    available = False
    backend = "unavailable"
    reason = "benchmark"

    def feed(self, pcm: bytes) -> float:  # pragma: no cover - never called
        raise AssertionError("fallback path must not call a detector")

    def reset(self) -> None:
        pass


def _gate_us(frames: list[bytes], *, calls: int = 10, batches: int = 7) -> float:
    samples = []
    for _ in range(batches):
        gate = audio_gate.AudioGate(detector=_NoDetector(), allow_fallback=True)
        began = time.perf_counter()
        for _ in range(calls):
            for frame in frames:
                gate.feed_packet(frame)
        samples.append((time.perf_counter() - began) / (calls * len(frames)) * 1e6)
    return round(statistics.median(samples), 2)


def _end_to_end(frames: list[bytes], *, baseline: bool) -> dict[str, float]:
    if baseline:
        saved_audio = _patch(
            audio,
            ("pcm_rms", "pcm_zcr", "pcm_speech_band_ratio"),
            (_baseline_rms, _baseline_zcr, _baseline_band_ratio),
        )
        saved_gate = _patch(audio_gate, ("pcm_rms", "pcm_zcr"), (_baseline_rms, _baseline_zcr))
    try:
        speech = _speech_rms_us(frames)
        gate = _gate_us(frames)
    finally:
        if baseline:
            _restore(audio, ("pcm_rms", "pcm_zcr", "pcm_speech_band_ratio"), saved_audio)
            _restore(audio_gate, ("pcm_rms", "pcm_zcr"), saved_gate)
    return {"spectral_speech_rms_us": speech, "audio_gate_packet_us": gate}


def run() -> dict:
    signals = _signals()
    mismatches = []
    for index, chunk in enumerate(signals):
        for name in CURRENT:
            expected = BASELINE[name](chunk)
            actual = CURRENT[name](chunk)
            if actual != expected or math.isnan(actual) != math.isnan(expected):
                mismatches.append(
                    {"signal": index, "bytes": len(chunk), "function": name, "baseline": expected, "current": actual}
                )

    frames = {
        "speech_20ms_16k": _tone(320),
        "speech_30ms_16k": _tone(480),
        "noise_320": _noise(320, 11),
        "click_320": _click(320),
    }
    timings = {}
    for label, chunk in frames.items():
        timings[label] = {
            name: {
                "baseline_us": _median_us(BASELINE[name], chunk),
                "current_us": _median_us(CURRENT[name], chunk),
            }
            for name in CURRENT
        }

    speech_frames = [_tone(320), _noise(320, 3), _click(320), _pack([0] * 320), _tone(320, hz=900.0)]
    return {
        "signals": len(signals),
        "mismatches": mismatches,
        "timings": timings,
        "end_to_end": {
            "baseline": _end_to_end(speech_frames, baseline=True),
            "current": _end_to_end(speech_frames, baseline=False),
        },
    }


def _speedup(baseline: float, current: float) -> float:
    return round(baseline / current, 2) if current else 0.0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = parser.parse_args()
    result = run()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"signals={result['signals']} mismatches={len(result['mismatches'])}")
        for mismatch in result["mismatches"]:
            print(f"  MISMATCH {mismatch}")
        for label, rows in result["timings"].items():
            for name, row in rows.items():
                print(
                    f"{label} {name}: {row['baseline_us']:.2f} -> {row['current_us']:.2f} us "
                    f"({_speedup(row['baseline_us'], row['current_us']):.2f}x)"
                )
        base, current = result["end_to_end"]["baseline"], result["end_to_end"]["current"]
        for key in base:
            print(f"{key}: {base[key]:.2f} -> {current[key]:.2f} us ({_speedup(base[key], current[key]):.2f}x)")
    return 0 if not result["mismatches"] else 1


if __name__ == "__main__":
    sys.exit(main())
