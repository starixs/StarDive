# C-level PCM frame statistics for the realtime audio path

`pcm_rms`, `pcm_zcr` and `pcm_speech_band_ratio` in
`src/freefall/stardive/audio.py` are called for every 20 ms audio frame:

- `stardive/audio_gate.py` calls `pcm_rms` on every packet and `pcm_zcr` when
  no neural VAD is available (the fallback gate);
- `SpectralSileroVAD._speech_rms` calls all three to decide whether a frame
  carries speech;
- `EnergyVAD`, `SpeechOnsetGate` and mic calibration use `pcm_rms` / `pcm_zcr`
  on the same 640-byte (or 960-byte) frames.

Each function unpacked the frame with `struct.unpack` and then summed per
sample in Python generators: `sum(s * s for s in samples)`,
`sum(1 for i in range(1, n) if (samples[i-1] >= 0) != (samples[i] >= 0))` and
a second generator for the first-order difference energy.

The branch keeps the exact same values but moves the loops into C:

- `pcm_rms`: `math.sumprod(samples, samples)` over the unpacked tuple.
- `pcm_speech_band_ratio`: `math.sumprod` for the frame energy and for
  `sum((a - b)^2) = sum(a^2) + sum(b^2) - 2*sum(a*b)` over the two shifted
  sample tuples. All terms stay exact Python integers, so the divisions and
  the final ratio are bit-identical.
- `pcm_zcr`: the sign of a little-endian PCM16 sample is the top bit of its
  second byte. The high bytes are translated to one sign bit per sample,
  folded into one big integer with `int.from_bytes`, XORed with the same
  integer shifted by one byte and the selected low bits counted with
  `bit_count()`. No per-sample Python loop remains.
- Python 3.11 has no `math.sumprod`; `pcm_rms` and `pcm_speech_band_ratio`
  keep the generator sums there (`_SUMPROD is None`), while `pcm_zcr` uses
  the same sign-bit fold on every supported version.

Run from a checkout with the Freefall environment active:

```sh
python scripts/bench_pcm_stats.py
```

The script runs only in-memory calls on synthetic frames: no screen, network,
model, key or input device. It first compares the current functions with the
reference formulas on 205 signals (silence, DC, full-scale extremes, tones,
uniform random bytes, every short length, odd byte lengths and random frames
up to 2000 samples) and exits nonzero on any difference. Then it times each
function on 320-sample (20 ms at 16 kHz) and 480-sample frames, and two
end-to-end paths: `SpectralSileroVAD._speech_rms` on a speech/noise/click
frame sequence, and `AudioGate.feed_packet` on the fallback path (no neural
VAD, so every packet runs both `pcm_rms` and `pcm_zcr`).

Timings are the median of 7 batches on the same machine; the reference
formulas are the code on `main` (`ecd0f290`).

| Metric (µs per call or frame) | main | branch | speedup |
| --- | --- | --- | --- |
| `pcm_rms`, 320-sample speech frame | 7.10 | 2.90 | 2.45x |
| `pcm_zcr`, 320-sample speech frame | 7.20 | 0.51 | 14.1x |
| `pcm_speech_band_ratio`, 320-sample speech frame | 18.17 | 6.95 | 2.61x |
| `pcm_rms`, 480-sample speech frame | 10.65 | 4.26 | 2.50x |
| `pcm_zcr`, 480-sample speech frame | 11.50 | 0.66 | 17.4x |
| `pcm_speech_band_ratio`, 480-sample speech frame | 27.60 | 10.11 | 2.73x |
| `pcm_rms` / `pcm_zcr` / band ratio, 320-sample noise frame | 7.17 / 9.55 / 18.40 | 2.92 / 0.51 / 7.10 | 2.46x / 18.7x / 2.59x |
| `pcm_rms` / `pcm_zcr` / band ratio, 320-sample click frame | 4.55 / 5.64 / 13.03 | 1.59 / 0.48 / 5.34 | 2.86x / 11.8x / 2.44x |
| `SpectralSileroVAD._speech_rms` per frame | 25.74 | 8.28 | 3.11x |
| `AudioGate.feed_packet` fallback, per packet | 14.79 | 4.36 | 3.39x |

On `main` a 20 ms frame costs 25.7 µs in `_speech_rms` and 14.8 µs in the
fallback audio gate; the branch brings those to 8.3 µs and 4.4 µs. The
remaining cost is the `struct.unpack_from` call and the branch logic around
the statistics; the per-sample Python loops are gone.

All 205 reference comparisons match exactly, including the Python 3.11
fallback path (`tests/test_pcm_stats.py` also pins this with `_SUMPROD`
patched to `None`). Decisions in `SpectralSileroVAD`, `SpeechOnsetGate`,
`EnergyVAD` and the audio gate are unchanged because the inputs they compare
are bit-identical.
