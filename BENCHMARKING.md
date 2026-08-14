# Benchmarking xemu

This tree carries a small benchmark harness used to compare builds against each
other with real numbers instead of impressions. It records per-frame timing and
the existing NV2A profiling counters to a JSON file that can be diffed between
two builds.

The harness is **inert unless `XEMU_BENCH_OUT` is set**. With that variable
unset, the instrumented binary takes exactly the same code paths as a stock one,
which is what makes it valid to carry the harness on both the baseline and the
optimized branch and still trust the comparison.

## Quick start

Capture three runs of a baseline build and three of a modified build, then diff:

```sh
# Baseline
scripts/xemu-bench-run.py --xemu build/qemu-system-i386 \
    --runs 3 --out runs/baseline -- \
    -bootrom /path/mcpx.bin -flash /path/bios.bin -hdd /path/xbox_hdd.qcow2 \
    -dvd_path /path/game.iso

# Optimized build (same arguments, different binary and output directory)
scripts/xemu-bench-run.py --xemu build-opt/qemu-system-i386 \
    --runs 3 --out runs/optimized -- \
    -bootrom /path/mcpx.bin -flash /path/bios.bin -hdd /path/xbox_hdd.qcow2 \
    -dvd_path /path/game.iso

scripts/xemu-bench-compare.py runs/baseline runs/optimized
```

`xemu-bench-run.py` sets the environment for you. To drive xemu directly:

```sh
XEMU_BENCH_OUT=/tmp/run.json XEMU_BENCH_FRAMES=1800 build/qemu-system-i386 ...
```

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `XEMU_BENCH_OUT` | unset | Output path. **Setting this enables the harness.** |
| `XEMU_BENCH_FRAMES` | `1800` | Emulated frames to capture after warmup. |
| `XEMU_BENCH_WARMUP` | `300` | Emulated frames discarded first, to skip load/shader-compile spikes. |
| `XEMU_BENCH_EXIT` | `1` | Exit as soon as the capture is written. Set `0` to keep playing. |
| `XEMU_BENCH_PER_FRAME` | `0` | Also record a per-frame series for every counter. Larger files. |
| `XEMU_BENCH_LABEL` | `""` | Free-form label stored in the capture. |

A capture ends by itself once the frame budget is met, so a benchmark run is
non-interactive: start it, wait, collect the JSON.

## What gets measured

Two independent frame clocks are recorded, and they answer different questions:

- **Guest frames** — one sample per emulated frame, taken where the NV2A
  finishes a frame (`nv2a_profile_flip_stall`). This is the *emulation
  throughput* number, and it is the one that matters for "does the game run
  faster".
- **Host frames** — one sample per present on the display thread. This is
  informational. A change that deliberately stops the display thread from
  spinning will *lower* host FPS while leaving guest FPS alone or improving it;
  that is a win, not a regression, so do not read host FPS as a score.

Alongside those, each capture records CPU seconds (user and system) and derives
**CPU milliseconds per emulated frame**, which is the cleanest single efficiency
metric: unlike FPS it is not capped by vsync.

Finally, every NV2A profiling counter is captured per frame and reported as a
per-frame mean. These are what turn a benchmark into a diagnosis — they say
*which* subsystem changed, and several optimizations can be verified directly
from a counter rather than from a timing delta.

## Reading a comparison

`xemu-bench-compare.py` accepts either a single JSON file or a directory of
repeated runs on each side. With at least **three** runs per side it applies
Welch's t-test at p=0.05 and additionally ignores differences below 1%.
Fewer than three runs reports `?` in the SIG column rather than guessing: with
two samples the variance estimate is so poor that two runs of the *same* binary
routinely look significantly different. **Single runs are not evidence.**

```
METRIC                             BASELINE    OPTIMIZED      DELTA SIG
----------------------------------------------------------------------------
Guest FPS (avg)                      52.140       58.902     +12.97% yes   better
Guest frame time p50 (ms)            19.100       16.900     -11.52% yes   better
CPU ms per guest frame               24.310       20.155     -17.09% yes   better
```

Keep the following constant across the two sides, or the comparison is
meaningless: the renderer backend, the surface scale, the game and the scene
being measured, and the host machine's power/thermal state. The compare script
warns when the renderer differs but cannot detect a different scene.

## Caveats

- Guest frame time is recorded at millisecond resolution, because that is the
  resolution the underlying profiler stores. Percentiles are therefore coarse at
  high frame rates; CPU-ms-per-frame and the counters are finer signals.
- The harness allocates its buffers up front from the requested frame count, so
  a very large `XEMU_BENCH_FRAMES` costs memory (roughly 0.5 KB per frame).
- Counters only advance while a game is actually rendering. Menu or dashboard
  captures are not a substitute for an in-game scene.
