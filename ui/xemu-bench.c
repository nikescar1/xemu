/*
 * xemu benchmark harness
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

#include "qemu/osdep.h"
#include "qemu/thread.h"
#include "qemu/timer.h"

#include <math.h>

#include "xemu-bench.h"
#include "xemu-settings.h"
#include "xemu-version.h"

#ifdef _WIN32
#include <windows.h>
#else
#include <sys/resource.h>
#endif

/*
 * Upper bound on NV2A profiling counters retained per frame. The counter set
 * is a compile-time list; this only needs to exceed it. Extra counters beyond
 * this bound are dropped rather than causing a buffer overrun.
 */
#define BENCH_MAX_COUNTERS 128

/* Refuse absurd capture sizes so a typo cannot exhaust memory. */
#define BENCH_MAX_FRAMES 200000

typedef struct GuestSample {
    int frame_ms;
    int counters[BENCH_MAX_COUNTERS];
} GuestSample;

typedef struct BenchStats {
    double min, max, mean, median, p1, p95, p99, stddev;
} BenchStats;

static struct {
    bool enabled;
    bool finished;

    char *out_path;
    char *label;
    unsigned int frames_wanted;
    unsigned int warmup_wanted;
    bool exit_when_done;
    bool per_frame_counters;

    QemuMutex lock;

    /* Guest (emulated) frames. */
    GuestSample *guest;
    unsigned int guest_count;
    unsigned int guest_seen;      /* including warmup */
    unsigned int num_counters;
    XemuBenchCounterNameFn name_fn;

    /* Host presents. */
    double *host_ms;
    unsigned int host_count;
    unsigned int host_capacity;
    int64_t host_last_ns;

    int64_t start_ns;             /* first post-warmup guest frame */
    int64_t end_ns;
} bench;

static unsigned int env_uint(const char *name, unsigned int fallback,
                             unsigned int limit)
{
    const char *raw = getenv(name);
    if (!raw || !*raw) {
        return fallback;
    }

    char *end = NULL;
    unsigned long long parsed = strtoull(raw, &end, 10);
    if (end == raw || (end && *end)) {
        fprintf(stderr, "xemu-bench: ignoring malformed %s='%s'\n", name, raw);
        return fallback;
    }
    if (parsed > limit) {
        fprintf(stderr, "xemu-bench: clamping %s=%llu to %u\n", name, parsed,
                limit);
        return limit;
    }
    return (unsigned int)parsed;
}

static bool env_bool(const char *name, bool fallback)
{
    const char *raw = getenv(name);
    if (!raw || !*raw) {
        return fallback;
    }
    return !(raw[0] == '0' && raw[1] == '\0');
}

void xemu_bench_init(void)
{
    const char *out = getenv("XEMU_BENCH_OUT");
    if (!out || !*out) {
        return;
    }

    bench.frames_wanted = env_uint("XEMU_BENCH_FRAMES", 1800, BENCH_MAX_FRAMES);
    bench.warmup_wanted = env_uint("XEMU_BENCH_WARMUP", 300, BENCH_MAX_FRAMES);
    if (bench.frames_wanted == 0) {
        fprintf(stderr, "xemu-bench: XEMU_BENCH_FRAMES=0, harness disabled\n");
        return;
    }

    bench.out_path = g_strdup(out);
    const char *label = getenv("XEMU_BENCH_LABEL");
    bench.label = g_strdup(label ? label : "");
    bench.exit_when_done = env_bool("XEMU_BENCH_EXIT", true);
    bench.per_frame_counters = env_bool("XEMU_BENCH_PER_FRAME", false);

    bench.guest = g_new0(GuestSample, bench.frames_wanted);
    /*
     * Host presents are not locked to guest frames; allow generous headroom so
     * a fast host loop is not truncated before the guest frame budget is met.
     */
    bench.host_capacity = bench.frames_wanted * 4 + 1024;
    bench.host_ms = g_new0(double, bench.host_capacity);

    qemu_mutex_init(&bench.lock);
    bench.enabled = true;

    fprintf(stderr,
            "xemu-bench: capturing %u guest frames (after %u warmup) -> %s\n",
            bench.frames_wanted, bench.warmup_wanted, bench.out_path);
}

bool xemu_bench_active(void)
{
    return bench.enabled && !bench.finished;
}

void xemu_bench_guest_frame(int frame_ms, const int *counters,
                            unsigned int num_counters,
                            XemuBenchCounterNameFn name_fn)
{
    if (!bench.enabled) {
        return;
    }

    qemu_mutex_lock(&bench.lock);
    if (bench.finished) {
        qemu_mutex_unlock(&bench.lock);
        return;
    }

    if (bench.guest_seen++ < bench.warmup_wanted) {
        qemu_mutex_unlock(&bench.lock);
        return;
    }

    if (!bench.name_fn) {
        bench.name_fn = name_fn;
        bench.num_counters = MIN(num_counters, BENCH_MAX_COUNTERS);
    }
    if (bench.guest_count == 0) {
        bench.start_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    }

    GuestSample *s = &bench.guest[bench.guest_count++];
    s->frame_ms = frame_ms;
    if (counters && bench.num_counters) {
        memcpy(s->counters, counters, bench.num_counters * sizeof(int));
    }

    bool done = bench.guest_count >= bench.frames_wanted;
    if (done) {
        bench.end_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    }
    qemu_mutex_unlock(&bench.lock);

    if (done) {
        xemu_bench_finish();
    }
}

void xemu_bench_host_frame(void)
{
    if (!bench.enabled) {
        return;
    }

    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);

    qemu_mutex_lock(&bench.lock);
    if (bench.finished) {
        qemu_mutex_unlock(&bench.lock);
        return;
    }

    /* Only sample once the guest capture window has opened. */
    if (bench.guest_count > 0 && bench.host_last_ns > 0 &&
        bench.host_count < bench.host_capacity) {
        bench.host_ms[bench.host_count++] =
            (double)(now - bench.host_last_ns) / 1.0e6;
    }
    bench.host_last_ns = now;
    qemu_mutex_unlock(&bench.lock);
}

static int cmp_double(const void *a, const void *b)
{
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

/* `sorted` must be ascending. */
static double percentile(const double *sorted, unsigned int n, double pct)
{
    if (n == 0) {
        return 0.0;
    }
    if (n == 1) {
        return sorted[0];
    }

    double pos = (pct / 100.0) * (double)(n - 1);
    unsigned int lo = (unsigned int)pos;
    unsigned int hi = lo + 1 < n ? lo + 1 : n - 1;
    double frac = pos - (double)lo;
    return sorted[lo] + (sorted[hi] - sorted[lo]) * frac;
}

static BenchStats compute_stats(const double *values, unsigned int n)
{
    BenchStats st = { 0 };
    if (n == 0) {
        return st;
    }

    double *sorted = g_memdup2(values, n * sizeof(double));
    qsort(sorted, n, sizeof(double), cmp_double);

    double sum = 0.0;
    for (unsigned int i = 0; i < n; i++) {
        sum += sorted[i];
    }
    st.mean = sum / (double)n;

    double sq = 0.0;
    for (unsigned int i = 0; i < n; i++) {
        double d = sorted[i] - st.mean;
        sq += d * d;
    }
    st.stddev = n > 1 ? sqrt(sq / (double)(n - 1)) : 0.0;

    st.min = sorted[0];
    st.max = sorted[n - 1];
    st.median = percentile(sorted, n, 50.0);
    st.p1 = percentile(sorted, n, 1.0);
    st.p95 = percentile(sorted, n, 95.0);
    st.p99 = percentile(sorted, n, 99.0);

    g_free(sorted);
    return st;
}

static void emit_stats(FILE *f, const char *name, BenchStats st, const char *sep)
{
    fprintf(f,
            "      \"%s\": {\"min\": %.4f, \"max\": %.4f, \"mean\": %.4f, "
            "\"median\": %.4f, \"p1\": %.4f, \"p95\": %.4f, \"p99\": %.4f, "
            "\"stddev\": %.4f}%s\n",
            name, st.min, st.max, st.mean, st.median, st.p1, st.p95, st.p99,
            st.stddev, sep);
}

static void emit_json_string(FILE *f, const char *s)
{
    fputc('"', f);
    for (const char *p = s ? s : ""; *p; p++) {
        switch (*p) {
        case '"':  fputs("\\\"", f); break;
        case '\\': fputs("\\\\", f); break;
        case '\n': fputs("\\n", f);  break;
        case '\r': fputs("\\r", f);  break;
        case '\t': fputs("\\t", f);  break;
        default:
            if ((unsigned char)*p < 0x20) {
                fprintf(f, "\\u%04x", (unsigned char)*p);
            } else {
                fputc(*p, f);
            }
        }
    }
    fputc('"', f);
}

static void get_cpu_times(double *user_s, double *sys_s)
{
#ifdef _WIN32
    FILETIME creation, exit, kernel, user;
    if (GetProcessTimes(GetCurrentProcess(), &creation, &exit, &kernel, &user)) {
        ULARGE_INTEGER k, u;
        k.LowPart = kernel.dwLowDateTime;
        k.HighPart = kernel.dwHighDateTime;
        u.LowPart = user.dwLowDateTime;
        u.HighPart = user.dwHighDateTime;
        /* FILETIME is in 100ns units. */
        *sys_s = (double)k.QuadPart / 1.0e7;
        *user_s = (double)u.QuadPart / 1.0e7;
        return;
    }
    *user_s = *sys_s = 0.0;
#else
    struct rusage ru;
    if (getrusage(RUSAGE_SELF, &ru) == 0) {
        *user_s = ru.ru_utime.tv_sec + ru.ru_utime.tv_usec / 1.0e6;
        *sys_s = ru.ru_stime.tv_sec + ru.ru_stime.tv_usec / 1.0e6;
        return;
    }
    *user_s = *sys_s = 0.0;
#endif
}

static const char *renderer_name(int renderer)
{
    /* Mirrors display.renderer in config_spec.yml. */
    static const char *const names[] = { "NULL", "OPENGL", "VULKAN" };
    if (renderer < 0 || renderer >= (int)ARRAY_SIZE(names)) {
        return "UNKNOWN";
    }
    return names[renderer];
}

void xemu_bench_finish(void)
{
    if (!bench.enabled) {
        return;
    }

    qemu_mutex_lock(&bench.lock);
    if (bench.finished) {
        qemu_mutex_unlock(&bench.lock);
        return;
    }
    bench.finished = true;

    unsigned int gn = bench.guest_count;
    unsigned int hn = bench.host_count;
    if (bench.end_ns == 0) {
        bench.end_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    }
    qemu_mutex_unlock(&bench.lock);

    if (gn == 0) {
        fprintf(stderr, "xemu-bench: no frames captured, nothing written\n");
        return;
    }

    FILE *f = fopen(bench.out_path, "w");
    if (!f) {
        fprintf(stderr, "xemu-bench: cannot open '%s': %s\n", bench.out_path,
                strerror(errno));
        return;
    }

    double elapsed_s = (double)(bench.end_ns - bench.start_ns) / 1.0e9;

    double *guest_ms = g_new0(double, gn);
    for (unsigned int i = 0; i < gn; i++) {
        guest_ms[i] = bench.guest[i].frame_ms;
    }
    BenchStats guest_st = compute_stats(guest_ms, gn);
    BenchStats host_st = compute_stats(bench.host_ms, hn);

    double user_s = 0.0, sys_s = 0.0;
    get_cpu_times(&user_s, &sys_s);

    fprintf(f, "{\n");
    fprintf(f, "  \"schema\": 1,\n");

    fprintf(f, "  \"meta\": {\n");
    fprintf(f, "    \"label\": ");
    emit_json_string(f, bench.label);
    fprintf(f, ",\n");
    fprintf(f, "    \"xemu_version\": ");
    emit_json_string(f, xemu_version);
    fprintf(f, ",\n");
    fprintf(f, "    \"xemu_commit\": ");
    emit_json_string(f, xemu_commit);
    fprintf(f, ",\n");
    fprintf(f, "    \"renderer\": ");
    emit_json_string(f, renderer_name(g_config.display.renderer));
    fprintf(f, ",\n");
    fprintf(f, "    \"surface_scale\": %d,\n",
            g_config.display.quality.surface_scale);
    fprintf(f, "    \"frames_requested\": %u,\n", bench.frames_wanted);
    fprintf(f, "    \"warmup_frames\": %u,\n", bench.warmup_wanted);
    fprintf(f, "    \"elapsed_s\": %.4f\n", elapsed_s);
    fprintf(f, "  },\n");

    fprintf(f, "  \"summary\": {\n");
    fprintf(f, "    \"guest_frames\": %u,\n", gn);
    fprintf(f, "    \"host_frames\": %u,\n", hn);
    fprintf(f, "    \"guest_fps_avg\": %.4f,\n",
            elapsed_s > 0.0 ? (double)gn / elapsed_s : 0.0);
    fprintf(f, "    \"host_fps_avg\": %.4f,\n",
            elapsed_s > 0.0 ? (double)hn / elapsed_s : 0.0);
    fprintf(f, "    \"cpu_user_s\": %.4f,\n", user_s);
    fprintf(f, "    \"cpu_sys_s\": %.4f,\n", sys_s);
    fprintf(f, "    \"cpu_total_s\": %.4f,\n", user_s + sys_s);
    fprintf(f, "    \"cpu_ms_per_guest_frame\": %.4f,\n",
            gn ? (user_s + sys_s) * 1000.0 / (double)gn : 0.0);
    fprintf(f, "    \"frame_time_ms\": {\n");
    emit_stats(f, "guest", guest_st, ",");
    emit_stats(f, "host", host_st, "");
    fprintf(f, "    }\n");
    fprintf(f, "  },\n");

    /* Counter totals and per-frame means. */
    fprintf(f, "  \"counters\": {\n");
    for (unsigned int c = 0; c < bench.num_counters; c++) {
        double total = 0.0;
        for (unsigned int i = 0; i < gn; i++) {
            total += bench.guest[i].counters[c];
        }
        const char *name = bench.name_fn ? bench.name_fn(c) : "?";
        fprintf(f, "    ");
        emit_json_string(f, name);
        fprintf(f, ": {\"total\": %.0f, \"per_frame\": %.4f}%s\n", total,
                total / (double)gn,
                c + 1 < bench.num_counters ? "," : "");
    }
    fprintf(f, "  },\n");

    /* Per-frame series. */
    fprintf(f, "  \"frames\": {\n");
    fprintf(f, "    \"guest_frame_ms\": [");
    for (unsigned int i = 0; i < gn; i++) {
        fprintf(f, "%s%d", i ? "," : "", bench.guest[i].frame_ms);
    }
    fprintf(f, "],\n");
    fprintf(f, "    \"host_frame_ms\": [");
    for (unsigned int i = 0; i < hn; i++) {
        fprintf(f, "%s%.4f", i ? "," : "", bench.host_ms[i]);
    }
    fprintf(f, "]%s\n", bench.per_frame_counters ? "," : "");

    if (bench.per_frame_counters) {
        fprintf(f, "    \"counters\": {\n");
        for (unsigned int c = 0; c < bench.num_counters; c++) {
            const char *name = bench.name_fn ? bench.name_fn(c) : "?";
            fprintf(f, "      ");
            emit_json_string(f, name);
            fprintf(f, ": [");
            for (unsigned int i = 0; i < gn; i++) {
                fprintf(f, "%s%d", i ? "," : "", bench.guest[i].counters[c]);
            }
            fprintf(f, "]%s\n", c + 1 < bench.num_counters ? "," : "");
        }
        fprintf(f, "    }\n");
    }
    fprintf(f, "  }\n");
    fprintf(f, "}\n");

    fclose(f);
    g_free(guest_ms);

    fprintf(stderr,
            "xemu-bench: wrote %s (%u guest frames, %.2f fps avg, "
            "%.2f ms median frame)\n",
            bench.out_path, gn, elapsed_s > 0.0 ? (double)gn / elapsed_s : 0.0,
            guest_st.median);

    if (bench.exit_when_done) {
        fprintf(stderr, "xemu-bench: capture complete, exiting\n");
        fflush(NULL);
        _exit(0);
    }
}
