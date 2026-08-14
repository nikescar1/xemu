#!/usr/bin/env python3
"""Run xemu under the benchmark harness N times and collect the captures.

    scripts/xemu-bench-run.py --xemu build/qemu-system-i386 \
        --runs 3 --out runs/baseline -- -dvd_path /games/foo.iso

Everything after `--` is passed through to xemu unchanged, so the usual
-bootrom / -hdd / -dvd_path arguments apply. A capture ends once the requested
number of emulated frames has been recorded, at which point xemu exits by
itself; --timeout bounds the wait if the guest never gets that far.
"""

import argparse
import os
import shutil
import subprocess
import sys
import time


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--xemu", default="build/qemu-system-i386",
                    help="path to the xemu binary")
    ap.add_argument("--runs", type=int, default=3, help="captures to collect")
    ap.add_argument("--out", required=True, help="output directory for captures")
    ap.add_argument("--frames", type=int, default=1800,
                    help="emulated frames per capture")
    ap.add_argument("--warmup", type=int, default=300,
                    help="emulated frames discarded before capture")
    ap.add_argument("--label", default="", help="label recorded in each capture")
    ap.add_argument("--per-frame-counters", action="store_true",
                    help="record per-frame counter series (larger files)")
    ap.add_argument("--timeout", type=int, default=900,
                    help="seconds before a run is killed")
    ap.add_argument("--xvfb", action="store_true",
                    help="run under xvfb-run (headless hosts)")
    ap.add_argument("xemu_args", nargs=argparse.REMAINDER,
                    help="arguments after -- are passed to xemu")
    args = ap.parse_args()

    if not os.path.exists(args.xemu):
        sys.exit("xemu binary not found: %s" % args.xemu)

    passthrough = args.xemu_args
    if passthrough and passthrough[0] == "--":
        passthrough = passthrough[1:]

    os.makedirs(args.out, exist_ok=True)

    if args.xvfb and not shutil.which("xvfb-run"):
        sys.exit("--xvfb requested but xvfb-run is not installed")

    failures = 0
    for i in range(1, args.runs + 1):
        capture = os.path.abspath(os.path.join(args.out, "run%02d.json" % i))
        env = dict(os.environ)
        env.update({
            "XEMU_BENCH_OUT": capture,
            "XEMU_BENCH_FRAMES": str(args.frames),
            "XEMU_BENCH_WARMUP": str(args.warmup),
            "XEMU_BENCH_EXIT": "1",
            "XEMU_BENCH_LABEL": args.label or os.path.basename(args.out),
        })
        if args.per_frame_counters:
            env["XEMU_BENCH_PER_FRAME"] = "1"

        cmd = [args.xemu] + passthrough
        if args.xvfb:
            cmd = ["xvfb-run", "-a", "-s", "-screen 0 1280x720x24"] + cmd

        print("[%d/%d] %s" % (i, args.runs, " ".join(cmd)), flush=True)
        started = time.time()
        log_path = os.path.join(args.out, "run%02d.log" % i)
        try:
            with open(log_path, "wb") as log:
                subprocess.run(cmd, env=env, timeout=args.timeout,
                               stdout=log, stderr=subprocess.STDOUT, check=False)
        except subprocess.TimeoutExpired:
            print("      timed out after %ds" % args.timeout)

        if os.path.exists(capture):
            print("      captured in %.1fs -> %s" % (time.time() - started, capture))
        else:
            failures += 1
            print("      NO CAPTURE written; see %s" % log_path)

    if failures:
        print("\n%d of %d runs produced no capture." % (failures, args.runs))
        return 1

    print("\nAll %d runs captured in %s" % (args.runs, args.out))
    print("Compare with: scripts/xemu-bench-compare.py <baseline-dir> %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
