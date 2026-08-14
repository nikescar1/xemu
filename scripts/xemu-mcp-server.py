#!/usr/bin/env python3
"""MCP server for xemu build/run/benchmark loops.

Exposes the edit -> build -> run -> measure -> inspect cycle as MCP tools so an
agent can drive it without a human relaying output by hand. Speaks MCP over
stdio using only the standard library, so there is nothing to install.

Configure with environment variables (all optional except XEMU_ROOT if the
server is not started from inside the checkout):

    XEMU_ROOT      xemu source checkout           (default: parent of this file)
    XEMU_BUILD     build directory                (default: $XEMU_ROOT/build)
    XEMU_BINARY    binary to run       (default: $XEMU_BUILD/qemu-system-i386)
    XEMU_BOOTROM   MCPX boot ROM image
    XEMU_FLASH     BIOS image
    XEMU_HDD       hard disk image
    XEMU_DVD       default disc image
    XEMU_CONFIG    xemu config file to use for runs
    XEMU_RUNS_DIR  where run logs and captures land (default: $XEMU_ROOT/runs)
    XEMU_INBOX     directory to look in for logs pasted/dropped by the user
    XEMU_XVFB      "1" to wrap runs in xvfb-run (headless hosts)

Register it with Claude Code, e.g.:

    claude mcp add xemu -- python3 /path/to/xemu/scripts/xemu-mcp-server.py

Media images are never bundled or fetched; point the variables at your own.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import time

PROTOCOL_VERSION = "2024-11-05"
MAX_OUTPUT = 20000  # characters returned per tool call


def root():
    return os.environ.get(
        "XEMU_ROOT", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )


def build_dir():
    return os.environ.get("XEMU_BUILD", os.path.join(root(), "build"))


def binary():
    return os.environ.get("XEMU_BINARY", os.path.join(build_dir(), "qemu-system-i386"))


def runs_dir():
    d = os.environ.get("XEMU_RUNS_DIR", os.path.join(root(), "runs"))
    os.makedirs(d, exist_ok=True)
    return d


def clip(text, limit=MAX_OUTPUT):
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    half = limit // 2
    return (
        text[:half]
        + "\n\n... [%d characters omitted] ...\n\n" % (len(text) - limit)
        + text[-half:]
    )


def run_cmd(cmd, timeout, cwd=None, env=None):
    """Run a command, returning (exit_code, combined_output)."""
    merged = dict(os.environ)
    if env:
        merged.update(env)
    try:
        p = subprocess.run(
            cmd, cwd=cwd, env=merged, timeout=timeout, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace",
        )
        return p.returncode, p.stdout
    except subprocess.TimeoutExpired as e:
        out = e.output or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return 124, out + "\n[timed out after %ss]" % timeout
    except FileNotFoundError as e:
        return 127, str(e)


def media_args(dvd=None, extra=None):
    """Assemble xemu media arguments from configuration."""
    args, missing = [], []
    for flag, var in (("-bootrom", "XEMU_BOOTROM"), ("-flash", "XEMU_FLASH"),
                      ("-hdd", "XEMU_HDD")):
        path = os.environ.get(var)
        if path and os.path.exists(path):
            args += [flag, path]
        elif path:
            missing.append("%s points at a missing file: %s" % (var, path))
        else:
            missing.append("%s is not set" % var)

    disc = dvd or os.environ.get("XEMU_DVD")
    if disc:
        if os.path.exists(disc):
            args += ["-dvd_path", disc]
        else:
            missing.append("disc image not found: %s" % disc)

    cfg = os.environ.get("XEMU_CONFIG")
    if cfg:
        args += ["-config_path", cfg]

    if extra:
        args += shlex.split(extra)
    return args, missing


def wrap_xvfb(cmd):
    if os.environ.get("XEMU_XVFB") == "1":
        if not shutil.which("xvfb-run"):
            raise RuntimeError("XEMU_XVFB=1 but xvfb-run is not installed")
        return ["xvfb-run", "-a", "-s", "-screen 0 1280x720x24"] + cmd
    return cmd


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------

def tool_status(_args):
    lines = ["xemu MCP server", "  root:   %s" % root(),
             "  build:  %s" % build_dir(), "  binary: %s%s" % (
                 binary(), "" if os.path.exists(binary()) else "  (MISSING)")]

    code, out = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], 30, cwd=root())
    lines.append("  branch: %s" % (out.strip() if code == 0 else "unknown"))
    code, out = run_cmd(["git", "log", "--oneline", "-5"], 30, cwd=root())
    if code == 0:
        lines.append("  recent commits:")
        lines += ["    " + l for l in out.strip().splitlines()]
    code, out = run_cmd(["git", "status", "--short"], 30, cwd=root())
    if code == 0:
        lines.append("  working tree: %s" %
                     ("clean" if not out.strip() else "\n    " + out.strip()))

    _, missing = media_args()
    lines.append("  media: %s" % ("configured" if not missing
                                  else "INCOMPLETE -> " + "; ".join(missing)))
    return "\n".join(lines)


def tool_build(args):
    target = args.get("target", "qemu-system-i386")
    if not os.path.isdir(build_dir()):
        return "Build directory %s does not exist. Configure the tree first." % build_dir()
    started = time.time()
    code, out = run_cmd(["ninja", target], args.get("timeout", 3600), cwd=build_dir())
    took = time.time() - started

    if code == 0:
        warnings = [l for l in out.splitlines() if "warning:" in l]
        summary = "Build OK in %.1fs (%d warning lines)." % (took, len(warnings))
        if warnings and args.get("show_warnings"):
            summary += "\n" + "\n".join(warnings[:60])
        return summary

    errors = [l for l in out.splitlines()
              if "error:" in l or "FAILED:" in l or "undefined reference" in l]
    return "Build FAILED (exit %d) after %.1fs.\n\n%s\n\nFull tail:\n%s" % (
        code, took, "\n".join(errors[:60]) or "(no error lines matched)",
        clip(out[-6000:]))


def tool_run(args):
    if not os.path.exists(binary()):
        return "xemu binary not found at %s. Build first." % binary()

    xemu_args, missing = media_args(args.get("dvd"), args.get("extra_args"))
    if missing and not args.get("allow_incomplete_media"):
        return ("Cannot boot a game: %s.\n\nSet the environment variables listed "
                "in the server docstring, or pass allow_incomplete_media=true to "
                "start xemu anyway (it will sit at the UI without booting)."
                % "; ".join(missing))

    seconds = int(args.get("seconds", 30))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_path = os.path.join(runs_dir(), "run-%s.log" % stamp)

    cmd = wrap_xvfb([binary()] + xemu_args)
    started = time.time()
    code, out = run_cmd(cmd, seconds)
    with open(log_path, "w") as f:
        f.write(out)

    interesting = [l for l in out.splitlines() if any(
        k in l.lower() for k in
        ("error", "assert", "fail", "warning", "segfault", "abort", "unhandled"))]

    verdict = ("ran for the full %ss without exiting (normal for an interactive "
               "run)" % seconds) if code == 124 else "exited with code %d" % code

    return ("Run %s after %.1fs\nLog: %s\n\nNotable lines (%d):\n%s\n\nTail:\n%s"
            % (verdict, time.time() - started, log_path, len(interesting),
               "\n".join(interesting[:40]) or "(none)", clip(out[-4000:])))


def tool_benchmark(args):
    if not os.path.exists(binary()):
        return "xemu binary not found at %s. Build first." % binary()

    xemu_args, missing = media_args(args.get("dvd"), args.get("extra_args"))
    if missing:
        return ("Benchmarking needs a booting guest; counters only advance while "
                "a game renders. Missing: %s" % "; ".join(missing))

    out_dir = args.get("out")
    if not out_dir:
        out_dir = os.path.join(runs_dir(), "bench-%s" % time.strftime("%Y%m%d-%H%M%S"))
    if not os.path.isabs(out_dir):
        out_dir = os.path.join(runs_dir(), out_dir)

    cmd = [sys.executable, os.path.join(root(), "scripts", "xemu-bench-run.py"),
           "--xemu", binary(), "--runs", str(args.get("runs", 3)),
           "--frames", str(args.get("frames", 1800)),
           "--warmup", str(args.get("warmup", 300)),
           "--out", out_dir, "--timeout", str(args.get("timeout_per_run", 900))]
    if args.get("label"):
        cmd += ["--label", args["label"]]
    if os.environ.get("XEMU_XVFB") == "1":
        cmd += ["--xvfb"]
    cmd += ["--"] + xemu_args

    code, out = run_cmd(cmd, int(args.get("runs", 3)) * int(
        args.get("timeout_per_run", 900)) + 120)
    return "Benchmark %s\nOutput directory: %s\n\n%s" % (
        "completed" if code == 0 else "had failures (exit %d)" % code,
        out_dir, clip(out))


def tool_compare(args):
    for key in ("baseline", "optimized"):
        if key not in args:
            return "compare requires 'baseline' and 'optimized' paths"
    cmd = [sys.executable, os.path.join(root(), "scripts", "xemu-bench-compare.py"),
           args["baseline"], args["optimized"]]
    if args.get("all_counters"):
        cmd.append("--all-counters")
    code, out = run_cmd(cmd, 300)
    return clip(out) if code == 0 else "compare failed (exit %d):\n%s" % (code, clip(out))


def tool_counters(args):
    """Summarize counters from a capture, for verifying a specific fix."""
    path = args.get("capture")
    if not path or not os.path.exists(path):
        return "capture file not found: %s" % path
    try:
        with open(path) as f:
            data = json.load(f)
    except ValueError as e:
        return "capture is not valid JSON: %s" % e

    counters = data.get("counters", {})
    wanted = args.get("names")
    if wanted:
        rows = [(n, counters.get(n)) for n in wanted]
    else:
        rows = sorted(counters.items(),
                      key=lambda kv: -(kv[1] or {}).get("per_frame", 0))[:30]

    summary = data.get("summary", {})
    lines = ["capture: %s" % path,
             "guest frames: %s, guest fps avg: %.2f, cpu ms/frame: %.2f" % (
                 summary.get("guest_frames"), summary.get("guest_fps_avg", 0.0),
                 summary.get("cpu_ms_per_guest_frame", 0.0)),
             "", "%-44s %12s %12s" % ("COUNTER", "PER FRAME", "TOTAL")]
    for name, v in rows:
        if v is None:
            lines.append("%-44s %12s %12s" % (name, "ABSENT", "-"))
        else:
            lines.append("%-44s %12.3f %12.0f" %
                         (name, v.get("per_frame", 0.0), v.get("total", 0)))
    return "\n".join(lines)


def tool_read_log(args):
    """Read a log file: the server's own runs, or one the user dropped in."""
    path = args.get("path")
    if not path:
        return "read_log requires 'path'"
    if not os.path.isabs(path):
        for base in (os.environ.get("XEMU_INBOX"), runs_dir(), root()):
            if base and os.path.exists(os.path.join(base, path)):
                path = os.path.join(base, path)
                break
    if not os.path.exists(path):
        return "log not found: %s" % path

    try:
        with open(path, errors="replace") as f:
            content = f.read()
    except OSError as e:
        return "cannot read %s: %s" % (path, e)

    pattern = args.get("grep")
    if pattern:
        matches = [l for l in content.splitlines() if pattern.lower() in l.lower()]
        return "%d line(s) matching %r in %s:\n%s" % (
            len(matches), pattern, path, clip("\n".join(matches)))

    tail = int(args.get("tail", 200))
    lines = content.splitlines()
    return "%s (%d lines, showing last %d):\n%s" % (
        path, len(lines), min(tail, len(lines)), clip("\n".join(lines[-tail:])))


def tool_list_logs(_args):
    entries = []
    for label, d in (("runs", runs_dir()), ("inbox", os.environ.get("XEMU_INBOX"))):
        if not d or not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            full = os.path.join(d, name)
            if os.path.isfile(full):
                entries.append("  [%s] %-40s %8d bytes  %s" % (
                    label, name, os.path.getsize(full),
                    time.strftime("%Y-%m-%d %H:%M",
                                  time.localtime(os.path.getmtime(full)))))
    return "\n".join(["Available logs and captures:"] + entries) if entries \
        else "No logs found. Set XEMU_INBOX to a directory where you drop logs."


TOOLS = [
    {"name": "xemu_status",
     "description": "Show server configuration, git branch, recent commits, "
                    "working tree state, and whether game media is configured.",
     "inputSchema": {"type": "object", "properties": {}},
     "handler": tool_status},
    {"name": "xemu_build",
     "description": "Rebuild xemu with ninja. Returns compiler errors on failure.",
     "inputSchema": {"type": "object", "properties": {
         "target": {"type": "string", "description": "ninja target"},
         "timeout": {"type": "integer", "description": "seconds"},
         "show_warnings": {"type": "boolean"}}},
     "handler": tool_build},
    {"name": "xemu_run",
     "description": "Launch xemu with configured media for a bounded time, "
                    "capture the log, and report notable lines. Use to check a "
                    "change boots and renders without crashing.",
     "inputSchema": {"type": "object", "properties": {
         "seconds": {"type": "integer", "description": "how long to run"},
         "dvd": {"type": "string", "description": "disc image, overrides XEMU_DVD"},
         "extra_args": {"type": "string", "description": "extra xemu arguments"},
         "allow_incomplete_media": {"type": "boolean",
                                    "description": "start even without a bootable set"}}},
     "handler": tool_run},
    {"name": "xemu_benchmark",
     "description": "Run the XEMU_BENCH harness N times and collect captures. "
                    "Requires bootable media; counters only advance in-game.",
     "inputSchema": {"type": "object", "properties": {
         "runs": {"type": "integer"}, "frames": {"type": "integer"},
         "warmup": {"type": "integer"}, "label": {"type": "string"},
         "out": {"type": "string", "description": "output directory"},
         "dvd": {"type": "string"}, "extra_args": {"type": "string"},
         "timeout_per_run": {"type": "integer"}}},
     "handler": tool_benchmark},
    {"name": "xemu_compare",
     "description": "Diff two sets of benchmark captures with significance "
                    "testing. Each side is a capture file or a directory of runs.",
     "inputSchema": {"type": "object", "properties": {
         "baseline": {"type": "string"}, "optimized": {"type": "string"},
         "all_counters": {"type": "boolean"}},
         "required": ["baseline", "optimized"]},
     "handler": tool_compare},
    {"name": "xemu_counters",
     "description": "Summarize NV2A counters from one capture. Pass 'names' to "
                    "check specific counters, e.g. SHADER_BIND_NOTDIRTY.",
     "inputSchema": {"type": "object", "properties": {
         "capture": {"type": "string"},
         "names": {"type": "array", "items": {"type": "string"}}},
         "required": ["capture"]},
     "handler": tool_counters},
    {"name": "xemu_read_log",
     "description": "Read a log file by path, or by name from the run directory "
                    "or XEMU_INBOX. Supports tailing and case-insensitive grep. "
                    "Use this to inspect logs the user drops in the inbox.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"}, "tail": {"type": "integer"},
         "grep": {"type": "string"}}, "required": ["path"]},
     "handler": tool_read_log},
    {"name": "xemu_list_logs",
     "description": "List logs and captures in the run directory and XEMU_INBOX.",
     "inputSchema": {"type": "object", "properties": {}},
     "handler": tool_list_logs},
]

HANDLERS = {t["name"]: t.pop("handler") for t in TOOLS}


# --------------------------------------------------------------------------
# MCP stdio plumbing (JSON-RPC 2.0, newline delimited)
# --------------------------------------------------------------------------

def respond(msg_id, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def handle(msg):
    method, msg_id = msg.get("method"), msg.get("id")

    if method == "initialize":
        respond(msg_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "xemu", "version": "1.0.0"},
        })
    elif method in ("notifications/initialized", "notifications/cancelled"):
        pass  # notifications take no response
    elif method == "tools/list":
        respond(msg_id, {"tools": TOOLS})
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        handler = HANDLERS.get(name)
        if not handler:
            respond(msg_id, error={"code": -32602, "message": "unknown tool: %s" % name})
            return
        try:
            text = handler(params.get("arguments") or {})
            respond(msg_id, {"content": [{"type": "text", "text": text}]})
        except Exception as e:  # surface failures as tool errors, not crashes
            respond(msg_id, {"content": [{"type": "text",
                                          "text": "%s failed: %s" % (name, e)}],
                             "isError": True})
    elif method == "ping":
        respond(msg_id, {})
    elif msg_id is not None:
        respond(msg_id, error={"code": -32601, "message": "unknown method: %s" % method})


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        try:
            handle(msg)
        except Exception as e:
            print("xemu-mcp: internal error: %s" % e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
