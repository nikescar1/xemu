/*
 * xemu benchmark harness
 *
 * Captures per-frame timing and NV2A profiling counters to a machine-readable
 * file so that two builds can be compared directly.
 *
 * The harness is completely inert unless XEMU_BENCH_OUT is set in the
 * environment, so an instrumented binary and a stock one behave identically
 * when benchmarking is not requested. This is what makes it valid to carry the
 * same harness on both a baseline and an optimized branch.
 *
 * Copyright (c) 2026 xemu contributors
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2 of the License, or (at your option) any later version.
 *
 * This library is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
 * Lesser General Public License for more details.
 *
 * You should have received a copy of the GNU Lesser General Public
 * License along with this library; if not, see <http://www.gnu.org/licenses/>.
 */

#ifndef XEMU_BENCH_H
#define XEMU_BENCH_H

#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Returns the display name of profiling counter `cnt`. */
typedef const char *(*XemuBenchCounterNameFn)(unsigned int cnt);

/*
 * Read configuration from the environment. Safe to call once, early in
 * startup, before any frame hook runs.
 *
 *   XEMU_BENCH_OUT=<path>   Enable the harness and write results to <path>.
 *   XEMU_BENCH_FRAMES=<n>   Guest frames to capture after warmup (default 1800).
 *   XEMU_BENCH_WARMUP=<n>   Guest frames to discard first (default 300).
 *   XEMU_BENCH_EXIT=<0|1>   Exit once results are written (default 1).
 *   XEMU_BENCH_PER_FRAME=1  Also emit per-frame counter series.
 *   XEMU_BENCH_LABEL=<str>  Free-form label recorded in the output.
 */
void xemu_bench_init(void);

/* True when a capture was requested and has not finished yet. */
bool xemu_bench_active(void);

/*
 * Record one completed emulated frame. `counters` holds `num_counters` NV2A
 * profiling counters for the frame just finished; `name_fn` resolves counter
 * names and is retained from the first call.
 */
void xemu_bench_guest_frame(int frame_ms, const int *counters,
                            unsigned int num_counters,
                            XemuBenchCounterNameFn name_fn);

/* Record one completed host present. */
void xemu_bench_host_frame(void);

/*
 * Write results out. Called automatically once the requested frame count is
 * reached; calling it directly captures a partial run. Idempotent.
 */
void xemu_bench_finish(void);

#ifdef __cplusplus
}
#endif

#endif
