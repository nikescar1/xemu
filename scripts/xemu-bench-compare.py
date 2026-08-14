#!/usr/bin/env python3
"""Compare xemu benchmark captures produced by the XEMU_BENCH_* harness.

Each side may be a single JSON file or a directory of JSON files holding
repeated runs of the same build. With repeats, spread across runs is reported
and a difference is only called significant when it clears the combined noise.

    scripts/xemu-bench-compare.py baseline.json optimized.json
    scripts/xemu-bench-compare.py runs/baseline/ runs/optimized/
"""

import argparse
import json
import math
import os
import sys

# metric key -> (label, higher_is_better)
METRICS = [
    ("guest_fps_avg", "Guest FPS (avg)", True),
    ("frame_time_ms.guest.median", "Guest frame time p50 (ms)", False),
    ("frame_time_ms.guest.p99", "Guest frame time p99 (ms)", False),
    ("frame_time_ms.host.median", "Host frame time p50 (ms)", False),
    ("cpu_ms_per_guest_frame", "CPU ms per guest frame", False),
    ("cpu_total_s", "CPU seconds total", False),
    ("host_fps_avg", "Host FPS (avg)", None),  # informational
]


def dig(obj, dotted):
    for part in dotted.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return None
        obj = obj[part]
    return obj


def load_side(path):
    """Return a list of parsed capture dicts."""
    if os.path.isdir(path):
        files = sorted(
            os.path.join(path, f) for f in os.listdir(path) if f.endswith(".json")
        )
        if not files:
            sys.exit("no .json captures found in %s" % path)
    else:
        files = [path]

    runs = []
    for f in files:
        try:
            with open(f) as fh:
                runs.append(json.load(fh))
        except (OSError, ValueError) as e:
            sys.exit("cannot read %s: %s" % (f, e))
    return runs


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stddev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def series(runs, key):
    vals = []
    for r in runs:
        v = dig(r.get("summary", {}), key)
        if isinstance(v, (int, float)):
            vals.append(float(v))
    return vals


def fmt_delta(base, opt, higher_is_better):
    if base == 0:
        return ("n/a", "")
    pct = (opt - base) / abs(base) * 100.0
    arrow = ""
    if higher_is_better is not None and abs(pct) >= 0.5:
        improved = pct > 0 if higher_is_better else pct < 0
        arrow = "  better" if improved else "  WORSE"
    return ("%+.2f%%" % pct, arrow)


# Two-tailed t critical values at p=0.05, by degrees of freedom.
_T_CRIT = {1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447,
           7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228, 12: 2.179, 15: 2.131,
           20: 2.086, 30: 2.042, 60: 2.000}

# Differences smaller than this are treated as noise regardless of statistics.
MIN_EFFECT_PCT = 1.0


def t_critical(df):
    if df <= 0:
        return float("inf")
    if df >= 60:
        return 1.960
    for k in sorted(_T_CRIT):
        if df <= k:
            return _T_CRIT[k]
    return 1.960


def significant(base_vals, opt_vals):
    """Welch's t-test at p=0.05, plus a minimum effect size.

    Returns True/False, or None when there are too few repeats to judge.
    Three runs per side is the practical minimum: with two, the variance
    estimate is so poor that identical builds routinely look different.
    """
    n1, n2 = len(base_vals), len(opt_vals)
    if n1 < 3 or n2 < 3:
        return None

    m1, m2 = mean(base_vals), mean(opt_vals)
    if m1 != 0 and abs(m2 - m1) / abs(m1) * 100.0 < MIN_EFFECT_PCT:
        return False

    v1, v2 = stddev(base_vals) ** 2, stddev(opt_vals) ** 2
    se_sq = v1 / n1 + v2 / n2
    if se_sq <= 0:
        # No variance at all: call it significant only if the means differ.
        return m1 != m2

    t = abs(m2 - m1) / math.sqrt(se_sq)
    num = se_sq ** 2
    den = (v1 / n1) ** 2 / (n1 - 1) + (v2 / n2) ** 2 / (n2 - 1)
    df = num / den if den > 0 else float("inf")
    return t > t_critical(df)


def counter_table(base_runs, opt_runs, limit, show_all):
    names = set()
    for r in base_runs + opt_runs:
        names.update((r.get("counters") or {}).keys())

    rows = []
    for name in sorted(names):
        b = mean([float((r.get("counters", {}).get(name) or {}).get("per_frame", 0.0))
                  for r in base_runs])
        o = mean([float((r.get("counters", {}).get(name) or {}).get("per_frame", 0.0))
                  for r in opt_runs])
        if b == 0.0 and o == 0.0:
            continue
        if b == 0.0:
            pct = float("inf")
        else:
            pct = (o - b) / abs(b) * 100.0
        rows.append((name, b, o, pct))

    if not show_all:
        rows = [r for r in rows if r[3] == float("inf") or abs(r[3]) >= 1.0]
    rows.sort(key=lambda r: (-abs(r[3]) if r[3] != float("inf") else -1e18))
    return rows[:limit] if limit else rows


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("baseline", help="baseline capture file or directory")
    ap.add_argument("optimized", help="optimized capture file or directory")
    ap.add_argument("--counters", type=int, default=25,
                    help="max counter rows to show (0 = all)")
    ap.add_argument("--all-counters", action="store_true",
                    help="include counters that barely moved")
    args = ap.parse_args()

    base_runs = load_side(args.baseline)
    opt_runs = load_side(args.optimized)

    def describe(runs, path):
        m = runs[0].get("meta", {})
        return "%s  (%d run%s, renderer=%s, scale=%s, commit=%s)" % (
            path, len(runs), "" if len(runs) == 1 else "s",
            m.get("renderer", "?"), m.get("surface_scale", "?"),
            (m.get("xemu_commit") or "?")[:10],
        )

    print("baseline : %s" % describe(base_runs, args.baseline))
    print("optimized: %s" % describe(opt_runs, args.optimized))

    b_rend = base_runs[0].get("meta", {}).get("renderer")
    o_rend = opt_runs[0].get("meta", {}).get("renderer")
    if b_rend != o_rend:
        print("\nWARNING: renderers differ (%s vs %s); comparison is not apples "
              "to apples." % (b_rend, o_rend))

    print("\n%-30s %12s %12s %10s %s" %
          ("METRIC", "BASELINE", "OPTIMIZED", "DELTA", "SIG"))
    print("-" * 82)

    for key, label, hib in METRICS:
        b, o = series(base_runs, key), series(opt_runs, key)
        if not b or not o:
            continue
        bm, om = mean(b), mean(o)
        delta, arrow = fmt_delta(bm, om, hib)
        sig = significant(b, o)
        sig_s = "?" if sig is None else ("yes" if sig else "no")
        if sig is False:
            arrow = ""  # indistinguishable from noise; do not editorialize
        print("%-30s %12.3f %12.3f %10s %-4s%s" %
              (label, bm, om, delta, sig_s, arrow))
        if len(b) > 1 or len(o) > 1:
            print("%-30s %12s %12s" %
                  ("", "+/-%.3f" % stddev(b), "+/-%.3f" % stddev(o)))

    rows = counter_table(base_runs, opt_runs, args.counters, args.all_counters)
    if rows:
        print("\nNV2A counters (per emulated frame)")
        print("%-42s %12s %12s %10s" % ("COUNTER", "BASELINE", "OPTIMIZED", "DELTA"))
        print("-" * 80)
        for name, b, o, pct in rows:
            pct_s = "new" if pct == float("inf") else "%+.1f%%" % pct
            print("%-42s %12.3f %12.3f %10s" % (name, b, o, pct_s))

    if len(base_runs) < 3 or len(opt_runs) < 3:
        print("\nNote: significance needs >=3 runs per side (Welch's t-test at "
              "p=0.05). Capture repeats into a directory for reliable numbers.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
