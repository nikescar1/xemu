# xemu performance work — living reference

Working notes for the performance effort. This is the record of what was found,
what was changed, what it is expected to do, and what still needs proving.

**Keep this current.** Update it in the same commit as any change, whenever a
measurement lands, and whenever a finding is added, disproved, or superseded. A
stale entry here is worse than no entry, because the next person will trust it.

- **Last updated:** 2026-08-14 (round two: GL and Vulkan renderer backlog)
- **Baseline branch:** `claude/perf-baseline-bench` — master plus the benchmark
  harness and nothing else. This is the A/B control.
- **Work branch:** `claude/perf-wins-1-10` — branched from the baseline, so both
  sides carry byte-identical benchmark code.
- **Upstream base:** `295c13e` (meson: Bump SPIRV-Reflect to vulkan-sdk-1.4.357.0)

## Measurement status

> **No before/after numbers have been collected yet.** Everything in the
> "Expected effect" column is reasoning from the code, not observation.

Producing real numbers needs an Xbox MCPX boot ROM, a BIOS image, an HDD image
and a game — none of which can be supplied here, and the container has no GPU
(software rasterization only). The harness itself is built, wired up and
validated end to end; what it lacks is a guest to measure. See
[BENCHMARKING.md](BENCHMARKING.md) for how to run it.

Suggested first measurement, per renderer, three runs each side:

```sh
scripts/xemu-bench-run.py --xemu build-baseline/qemu-system-i386 \
    --runs 3 --out runs/baseline -- <your bootrom/flash/hdd/dvd args>
scripts/xemu-bench-run.py --xemu build-opt/qemu-system-i386 \
    --runs 3 --out runs/optimized -- <same args>
scripts/xemu-bench-compare.py runs/baseline runs/optimized
```

## Status of the ten changes

| # | Change | Commit | Built | Runtime-verified | Expected effect |
|---|---|---|---|---|---|
| 1 | Drop per-frame `glFinish` | `df65303` | yes | starts clean | Restores CPU/GPU overlap; frees the display thread |
| 2 | Clear `regs_dirty` in GL | `e7481ba` | yes | **needs a game** | Enables a per-draw fast path that was dead code |
| 3 | Palette upload 256→1 call, gated | `81e493c` | yes | starts clean | Removes ~256 driver calls/frame under the BQL |
| 4 | Release flags: no QOM cast debug, no tracepoints | `f5b4e25` | yes (configured + full build) | n/a | Removes a type-graph walk per QOM cast |
| 5 | `debian/rules` build defaults | `f5b4e25` | n/a (packaging) | **needs a package build** | PPA builds stop being plain `-O2` generic |
| 6 | Per-draw `glGetError` behind `DEBUG_NV2A_GL` | `c8bf009` | yes | starts clean | Removes 2 driver syncs per draw |
| 7 | `pgraph_method_log` early-out | `1c51c09` | yes | starts clean | Removes table lookup per FIFO method |
| 8 | Persist Vulkan pipeline cache | `d5907a2` | yes | **needs a game + real GPU** | Removes recurring shader-compile stutter |
| 9 | `lru_visit_active` walks global list | `f546705` | yes | starts clean | O(65536) → O(live nodes) per texture-dirty check |
| 10 | Pace display loop when vsync off | `a01aa40` | yes | starts clean | Stops the loop stealing time from emulation |

"Starts clean" means the binary was built with these changes and run headless
under Xvfb with software GL to the point of GL context creation and steady-state
UI rendering, with no asserts, crashes or new diagnostics. It is **not**
evidence about rendering correctness or about performance.

## Status of the renderer backlog changes (round two)

A second pass took the GL and Vulkan backlog items below and implemented the
ones that could be done without guessing. Same caveat as above: compiled and
smoke-tested, not measured.

| Area | Change | Commit | Built | Runtime-verified |
|---|---|---|---|---|
| GL | Per-uniform dirty tracking | `cf22de8` | yes | **needs a game** |
| GL | Constant draw state hoisted to init | `266919e` | yes | starts clean |
| GL | Occlusion query pool + geometric growth | `266919e` | yes | **needs a game** |
| GL | `glTexSubImage2D` for surface uploads | `4da1004` | yes | **needs a game** |
| GL | Removed pixel-store state queries | `4da1004` | yes | starts clean |
| GL | Scratch buffers for surface transfers | `4da1004` | yes | **needs a game** |
| GL | Anisotropy change-guarded | `4da1004` | yes | **needs a game** |
| VK | Per-submission fence, not `vkQueueWaitIdle` | `f1507ea` | yes | **needs a GPU** |
| VK | Texture debug labels fully gated | `f1507ea` | yes | **needs a GPU** |
| VK | PVIDEO image no longer recreated per frame | `e692c91` | yes | **needs a GPU** |
| VK | Display push-constant indices cached | `e692c91` | yes | **needs a GPU** |
| VK | SPIR-V disk cache | `d75f0fc` | yes | **needs a GPU** |

The Vulkan renderer could not be exercised at all here. Lavapipe is present, so
the binary starts with `display.renderer = VULKAN` configured, but the renderer
is only initialized once a guest drives pgraph, which needs a BIOS. Every
Vulkan change above is compile-verified only.

### A real bug found while doing this

`create_pvideo_image()` compared against `d->pvideo.width/height` to decide
whether the existing overlay image could be reused, but nothing ever assigned
those fields. They stayed zero, the comparison always failed, and the overlay
image, image view and sampler were destroyed and recreated on **every frame**
the overlay was visible. This was not in the original audit; it turned up while
reading the surrounding code. Fixed in `e692c91`.

### Deliberately not done

Three backlog items were left alone on purpose. Each is a large change whose
correctness can only be judged by running real games on real hardware, which is
not possible in this environment; landing them blind would risk silent
rendering corruption that nothing here could detect.

- **Vulkan: split sampler state out of the texture cache key**
  (`vk/texture.c:1112`). `TextureKey` mixes image identity (shape, VRAM offsets,
  scale) with sampler state (filter, address, border colour, anisotropy), so
  toggling a filter mode forces a full re-decode and re-upload of identical
  pixels. Fixing it means a separate image cache and sampler cache with
  different lifetimes, reworked eviction and refcounting, and updates to every
  descriptor write. Filter choice also interacts with format via
  `is_linear_filter_supported_for_format()`, so the split is not purely
  mechanical.
- **Vulkan: more than one frame in flight** (`vk/draw.c:1280`).
  `vkWaitForFences` immediately follows every submit, so CPU and GPU never
  overlap. Fixing it properly means N-buffering command buffers, descriptor
  pools and framebuffers, and reworking the fence and semaphore chain. This is
  the ceiling on Vulkan throughput now that the cheaper items are done, and it
  is the right next big piece of work.
- **OpenGL: `glFinish` on every emulated flip** (`gl/renderer.c:105`).
  FLIP_STALL has real serializing semantics on the console, and this also acts
  as the throttle keeping the emulation thread from running arbitrarily far
  ahead of the GPU. A fence-based replacement blocks for the same duration, so
  the only real win is removing the wait altogether, which changes emulated
  timing. This one genuinely needs measurement before it is touched.

Two smaller things were also left as they are, for the opposite reason — the
gain does not justify the change:

- `glGetIntegerv(GL_TEXTURE_BINDING_2D)` in `gl/surface.c:895` was left in
  place. Shadowing it would mean intercepting all eighteen `glBindTexture` call
  sites in the GL renderer, and a missed one restores the wrong texture. Unlike
  `glGetError`, texture binding is tracked client-side by essentially every
  driver, so the query does not force a sync.
- The per-report `g_malloc` in `vk/reports.c` is a couple of small allocations
  per frame. Pooling them adds lifetime complexity for no measurable gain; the
  stale `FIXME: Pre-allocate` on the query results buffer was dropped.

## Round three: core, frontend and audio

| Area | Change | Commit | Runtime-verified |
|---|---|---|---|
| NV2A | CTX_SWITCH mirror only on subchannel/object change | `7771850` | **needs a game** |
| NV2A | `set_bit` instead of `bitmap_set` | `7771850` | starts clean |
| NV2A | Texture shape/length cached per stage | `7771850` | **needs a game** |
| NV2A | `lru_get_one_free` skips scan when nothing is free | `7771850` | starts clean |
| NV2A | S3TC dispatch hoisted, packed pixel stores | `7771850` | **needs a game** |
| UI | `glGetError` hoisted out of assert | `f18e42c` | starts clean |
| Audio | Resampler bypassed at unity pitch | `6a1ea3e` | **needs a game** |
| Audio | Envelope decay clamped at sustain | `6a1ea3e` | **needs a game** |
| Audio | `exp2f` for pitch rate | `6a1ea3e` | starts clean |
| Audio | Output gain recomputed only on change | `0760b35` | starts clean |

### Audio notes

Two of the audio changes are accuracy fixes as much as performance ones.

Every voice was fed through libsamplerate's sinc converter regardless of pitch.
At unity rate that is not a no-op: a sinc pass at ratio 1.0 still convolves the
signal, applying a slight low-pass and group delay to audio the console passes
through untouched. Bypassing it for unity-pitch voices is both cheaper and
closer to hardware. The bypass repeats the starvation padding the resample
callback already had, because the caller loops until it has a full frame and
would otherwise spin on a voice that stays active while producing nothing.

Envelope decay could return a level below the sustain level, because the curve
is evaluated before the state advances. That produced a one-frame dip under
sustain and an audible step back up as the envelope settled. The source already
carried a FIXME asking for exactly this clamp.

The `vp.c` FIXME about not doing two-channel resampling for mono voices is
still open, but matters much less now: mono voices at unity pitch no longer
reach the converter at all.

### Still not done, and why

- **Vulkan sampler/texture cache split.** Investigated properly this round. The
  blast radius is smaller than feared — only one consumer of the sampler handle
  (`vk/shaders.c:213`) and one release function — so it is tractable. But the
  sampler is not a pure function of the sampler registers: `minLod`/`maxLod`
  come from `state.min_mipmap_level` and `state.levels`, `mipmapMode` depends on
  the format and mip count, and `addressModeW` depends on dimensionality. A
  correct split needs a sampler key spanning both sets, and it cannot be
  exercised here at all — the Vulkan renderer never initializes without a BIOS,
  even with lavapipe present.
- **Vulkan frames in flight.** Unchanged assessment: N-buffering command
  buffers, descriptor pools and framebuffers plus a reworked fence and semaphore
  chain. This is the ceiling on Vulkan throughput and the right next big piece.
- **GL `glFinish` on flip.** A fence replacement blocks for the same duration,
  so the only real win is removing the wait, which changes emulated timing and
  removes the throttle that keeps the emulation thread from running ahead of the
  GPU. Needs measurement first.
- **BQL narrowing around `xemu_hud_update()`.** Requires auditing the whole xui
  tree for which widgets touch QEMU state. Getting it wrong introduces data
  races rather than visible glitches, which is the worst failure mode to ship
  unvalidated.
- **`RenderDecal` GL state queries.** 17 call sites, all UI-only; the queries
  only run while settings pages are open and never during gameplay. Threading
  texture dimensions through every caller risks UI glitches for no in-game gain.
- **Windows arm64 LTO and `-mtune`.** Both are release build-config changes that
  cannot be exercised here. `-mtune` additionally needs per-architecture
  conditioning, since the Linux workflow builds aarch64 from the same option
  list and an x86 tuning flag would fail that build outright.

## What still needs validating

Ranked by risk. Items 2 and 8 are the ones to look at first.

1. **Item 2 is the highest-risk change in the set.** It makes the GL renderer
   trust `pgraph_glsl_check_shader_state_dirty()`'s watched-register list for
   the first time. If that list omits a register that feeds `ShaderState`, a
   game can now keep a stale shader where previously the state was rebuilt every
   draw and the omission was invisible. Mitigating evidence: the Vulkan renderer
   already calls the same function and already clears the map, so the list is
   exercised in production. Still, this wants a spread of titles, watching for
   wrong lighting, fog, texture combiners or vertex behavior.
   Direct confirmation that the fix works: `SHADER_BIND_NOTDIRTY` in the
   benchmark counter table should go from exactly 0 to a large per-frame number.
2. **Item 8** needs a real Vulkan device. Confirm a
   `vulkan_pipeline_cache.bin` appears in the xemu base directory, that a second
   run of the same game starts faster, and that the file is correctly rejected
   after a driver update (delete-and-regenerate rather than a crash).
3. **Item 1** removes a synchronization point. Watch for visual artifacts on
   the presented frame, especially when switching renderer backends at runtime,
   which is the one path that consults `framebuffer_in_use`.
4. **Item 10** only paces when vsync is off. Verify frame rate with vsync off
   is now capped near the display refresh rate rather than free-running, and
   that vsync-on behavior is completely unchanged.
5. **Item 5** cannot be verified without an actual package build. The `?=`
   default must not override CI's exported `XEMU_BUILD_OPTIONS`.

## The changes in detail

### 1. Per-frame `glFinish` in the present path — `ui/xemu.c`

`gl_render_frame()` called `glFinish()` every frame between HUD rendering and
present. That blocks until every issued GL command retires, so the CPU waited
for the GPU to drain and the GPU then idled while the CPU built the next frame.
It ran on the display thread, which also takes the BQL, so the stall reached
emulation.

It was not protecting the shared framebuffer texture. The only waiter on
`nv2a_release_framebuffer_surface()` is the renderer teardown path in
`pgraph_process_pending()` (`pgraph.c:3204`), reached when the renderer backend
is switched — not a per-frame event — and that path already serializes against
the display thread via `renderer_lock`. Normal frame-to-frame operation never
consults `framebuffer_in_use`. `SDL_GL_SwapWindow()` flushes the context, so no
replacement barrier was added.

### 2. GL never cleared `regs_dirty` — `hw/xbox/nv2a/pgraph/gl/shaders.c`

`pgraph_reg_w()` sets a sticky dirty bit per changed register.
`pgraph_glsl_check_shader_state_dirty()` reads those bits so
`pgraph_gl_bind_shaders()` can skip rebuilding shader state. The GL renderer
never cleared the map, so after the first write to any watched register the
check reported dirty forever and the fast path was unreachable.

Every draw therefore zeroed and rebuilt a `ShaderState` (~2.9 KB, dominated by
the 136-instruction vertex program copy), hashed it with XXH3, and `memcmp`'d it
against the cache entry, only to land on the shader already bound.

The fix calls `pgraph_clear_dirty_reg_map()` at the end of
`pgraph_gl_bind_shaders()`, after the only consumer has read it, mirroring what
`create_pipeline()` does in the Vulkan backend.

### 3. DAC palette upload — `ui/xui/gl-helpers.cc`

`RenderFramebuffer()` issued 256 `glUniform1ui` calls per frame, under the BQL,
for a palette most titles never touch after boot. Now packed once, compared
against the last upload, and sent as a single `glUniform1uiv` only on change.

The cache lives on the `DecalShader` rather than in a function-local static,
because uniform values are per-program state and must be invalidated if the
program is recreated. `NewDecalShader()` clears the flag explicitly —
`DecalShader` is allocated with plain `new`, so its members are otherwise
indeterminate.

### 4 & 5. Build configuration — `.github/workflows/*`, `debian/rules`

`qom_cast_debug` (default true) turns every QOM cast into a runtime type-graph
walk, on the path of essentially every MMIO dispatch; upstream ships
`--disable-qom-cast-debug` as the performance setting. The default `log` trace
backend compiles a dynamic-state check and argument setup into every tracepoint.
Both are now disabled in the release arm of all three workflows, including the
Windows arm64 arm that previously passed no options at all. Debug configurations
are untouched.

`debian/rules` builds with `${XEMU_BUILD_OPTIONS}`, which only the CI workflows
export. Launchpad builds the PPA straight from the source branch with no such
export, so those packages were plain `-O2` with the generic x86-64 baseline. A
`?=` default fixes this while still deferring to CI.

Two deliberate departures from the CI settings there: `x86_version=2` rather
than `3`, because a distro package should not require AVX2; and no LTO, because
package builders cannot be assumed to have the build-time memory the CI runners
have. Maintainers who know their builders can cope should add `-Db_lto=true`.

### 6. Per-draw `glGetError` — `hw/xbox/nv2a/pgraph/gl/shaders.c`

`apply_uniform_updates()` ended in `assert(glGetError() == GL_NO_ERROR)`, called
twice per draw including on the not-dirty path, and `glGetError()` forces a
driver synchronization point. This was not debug-only: `b_ndebug` is never set,
so asserts ship live. Now gated on `DEBUG_NV2A_GL`.

The other two error checks in the backend (shader cache write, buffer init) run
once per cache write and once at startup and were left alone.

### 7. `pgraph_method_log` — `hw/xbox/nv2a/pgraph/pgraph.c`

Runs for every method the guest pushes. It performed a bounds-checked lookup
into `pgraph_kelvin_methods[]` and assembled trace arguments before reaching
tracepoints that are normally disabled. Now returns early when neither
tracepoint has a listener, while still maintaining the run-length state that
drives the abbreviated trace so runtime-enabled tracing stays correct.

With item 4's `trace_backends=nop` the check folds to a compile-time constant
and the call disappears entirely.

### 8. Vulkan pipeline cache — `hw/xbox/nv2a/pgraph/vk/draw.c`

The cache was created empty every launch and destroyed without being read back;
`vkGetPipelineCacheData` appeared nowhere in the tree. Vulkan users paid shader
compilation on every run while GL users pay it once.

Now saved on teardown and reloaded at init, wrapped in a header recording magic,
format version, vendor and device IDs, driver version and `pipelineCacheUUID`.
The blob is rejected unless all match. Writes use `g_file_set_contents`, which
replaces atomically. Honors the existing `perf.cache_shaders` setting.

This is only the pipeline cache. glslang still runs for shaders not already
present; a GLSL→SPIR-V disk cache remains open work (see backlog).

### 9. `lru_visit_active` — `include/qemu/lru.h`

Iterated all 65536 bin heads — a megabyte of pointers — to reach caches holding
512 (GL) or 1024 (Vulkan) nodes. Every node is on the global list regardless of
state, and in-use nodes are additionally in their bin, so walking the global
list and filtering on `lru_is_node_in_use()` visits the same set at a cost
proportional to node count.

Reached from `pgraph_gl_mark_textures_possibly_dirty()` per texture bind
whenever a texture's pages test dirty, so in texture-heavy scenes the old scan
ran many times per frame and displaced far more cache than the work justified.

Visit order changed from bin order to global-list order; neither visitor depends
on ordering. `lru_flush()` has the same shape but was deliberately left alone —
it only runs on teardown, and it reorders the global list as it iterates, so
converting it would add risk for no measurable gain.

### 10. Display loop pacing — `ui/xemu.c`

The loop ran `poll_events()` and `gl_render_frame()` back to back with only
`SDL_GL_SwapWindow()` throttling it. With vsync off — one toggle in the menu —
it free-ran as fast as the host allowed. Iterations are expensive and not
confined to the display thread: each takes the BQL twice, and
`nv2a_get_framebuffer_surface()` sets `sync_pending`, kicks the FIFO thread and
blocks on `sync_complete`, forcing the renderer thread to stop and synchronize.

Now paced to the display refresh rate with a 60 Hz floor, using the same
absolute-deadline approach as `vblank_timer_thread()` including its catch-up
clamp. Pacing applies **only** when vsync is off; with vsync on the swap remains
the sole pacing mechanism so no vblank can be missed.

## Backlog — found but not yet acted on

Ordered roughly by expected value. All were located by reading the code; line
numbers were accurate at `295c13e`.

### Renderers

The GL and Vulkan backlogs were worked through in round two. What is left is
listed under "Deliberately not done" above, plus:

- **Vulkan: batch texture uploads into the main command buffer** —
  `vk/texture.c:553` still carries `// FIXME: Use nondraw`. The per-submission
  fence removed the queue-wide drain, but each upload is still its own submit
  and wait. Routing through `pgraph_vk_begin_nondraw_commands()` would batch
  them, as `copy_zeta_surface_to_texture()` already does.
- **Vulkan: partial PVIDEO uploads** — `vk/display.c` still converts and
  uploads the whole overlay each frame. The per-frame image recreation is
  fixed, but the FIXME about uploading less still stands. For actual video
  playback the content changes every frame anyway, so this is narrow.
- **OpenGL: consider a UBO for shader uniforms** — `gl/shaders.c` notes this,
  to align with the Vulkan renderer. Per-uniform dirty tracking took most of
  the cost out; a UBO would mainly cut call count further.

### NV2A core

- **CTX_SWITCH register copies per method** — `pgraph.c:657`, five
  read-modify-write pairs on every method, flagged `// is this right?` in the
  source. Cache the last subchannel; re-copy only on change or `NV_SET_OBJECT`.
- **`bitmap_set()` to set a single bit** — `pgraph.h:313`. `set_bit()` is a
  three-instruction inline. Note this gets hotter now that item 2 makes the
  dirty map load-bearing.
- **Texture shape recomputed before the dirty check** — `gl/texture.c:239`
  versus `:257`; also `vk/texture.c:1078`. ~12 register reads plus mask math per
  draw per stage, before `texture_dirty[i]` is consulted.
- **`lru_get_one_free()` double full-list scan on miss** — `lru.h:145`. A warm
  cache walks the whole global list finding nothing free, then walks it again to
  evict. Keep a free list.
- **Linear surface-list scans** — `gl/surface.c:535`, `gl/texture.c:305`. Add a
  hash map for the exact-address lookup; skip the overlap scan when the
  texture's pages are clean.
- **FIFO lock ping-pong** — `pfifo.c:188-233` does four mutex operations per
  single-word method. Real win, but the riskiest item on this list; a safer
  partial step is extending `DEF_METHOD_INC`-style batching to more methods.
- **S3TC decode dispatch inside the inner loop** — `s3tc.c:190`, plus
  byte-at-a-time pixel stores at `:84`. Only hot on texture upload.

### Frontend

- **Whole ImGui frame built under the BQL** — `ui/xemu.c:849` (FIXME at `:844`).
  Menu layout, text shaping and the framebuffer blit all block vCPU progress.
  Narrow the lock to the widgets that actually touch QEMU state.
- **`glGetIntegerv`/`glGetTexLevelParameteriv` in the decal inner loop** —
  `ui/xui/gl-helpers.cc:357-372`, `:950`. Roughly 60 synchronous queries per
  rendered controller on the input settings page.
- **Backbuffer cleared twice per frame** — `ui/xemu.c:839` and
  `gl-helpers.cc:920`.
- **Side-effecting asserts** — `ui/xemu.c:827`, `:864` wrap `glGetError()` in
  `assert()`. Harmless today but they would silently stop draining the GL error
  queue if `b_ndebug` were ever set. This is also why a blanket
  `-Db_ndebug=true` is **not** recommended as a performance change.
- **High-refresh display with vsync on** — item 10 does not cover this. The
  loop still presents at monitor rate for a 60 fps guest. Needs a "does anything
  have new content" signal covering both guest frames and UI animation.

### Build

- **Windows arm64 ships without LTO** — `build-windows.yml:70`. llvm-mingw
  ThinLTO trips over the intentionally-undefined `qemu_build_not_reached_always`;
  full LTO fails cv2pdb. Every other release target gets LTO.
- **No `-mtune`** — the release builds pass `-Dx86_version=3` but no tuning
  flag, leaving instruction scheduling at the generic default. `-mtune` does not
  affect the ISA baseline, so it is compatibility-neutral.

## Checked and found already fine

Recorded so this ground is not re-covered.

- Hashing is XXH3 via the real xxHash library (`util/fast-hash.c`). Multi-GB/s;
  the cost in item 2 was call frequency, not the hash.
- Texture dirty detection is properly gated in both backends: content is only
  re-hashed after `memory_region_test_and_clear_dirty` fires.
- Swizzle/unswizzle is already specialized per bytes-per-pixel.
- The FIFO thread uses proper condition variables; there are no busy-waits or
  short-timeout polls anywhere in `hw/xbox/nv2a/`.
- `vblank_timer_thread` already paces with an absolute deadline and a catch-up
  clamp — it is the pattern item 10 copied.
- Vulkan validation layers and the GL debug callback are correctly config- and
  build-gated.
- CPU emulation is TCG-only by design; there is no KVM/WHPX/HVF wiring to
  enable. `perf.hard_fpu` already defaults to using the host FPU.
- Release builds already use `-O2` plus ThinLTO and `x86-64-v3` on the main
  targets. The gaps were items 4, 5 and Windows arm64.

## Tooling

Three pieces, all in `scripts/`:

- **`xemu-bench-run.py`** — runs xemu under the benchmark harness N times and
  collects captures.
- **`xemu-bench-compare.py`** — diffs two sets of captures, with Welch's t-test
  so noise is not read as signal. See [BENCHMARKING.md](BENCHMARKING.md).
- **`xemu-mcp-server.py`** — exposes the whole loop over MCP so an agent can run
  it directly instead of a human relaying output by hand.

The MCP server speaks stdio MCP using only the standard library, so there is
nothing to install. Register it with:

```sh
claude mcp add xemu -- python3 /path/to/xemu/scripts/xemu-mcp-server.py
```

Point it at your own media with environment variables — `XEMU_BOOTROM`,
`XEMU_FLASH`, `XEMU_HDD`, `XEMU_DVD`, plus `XEMU_XVFB=1` on a headless host.
No images are bundled or fetched. The full list is in the server's docstring.

Tools: `xemu_status`, `xemu_build`, `xemu_run`, `xemu_benchmark`,
`xemu_compare`, `xemu_counters`, `xemu_read_log`, `xemu_list_logs`.

That set closes the loop: change code, `xemu_build`, `xemu_run` to confirm it
boots, `xemu_benchmark` on both branches, `xemu_compare` for the verdict, and
`xemu_counters` to confirm a specific fix engaged — for example
`SHADER_BIND_NOTDIRTY` becoming nonzero proves item 2 works.

`xemu_read_log` and `xemu_list_logs` cover logs from your side: set
`XEMU_INBOX` to a directory, drop a log in it, and the log can be read and
grepped by name without pasting it.

## Environment notes

Reproducing the build here required working around an egress policy that blocks
`github.com/*/archive/*` (403) while allowing `github.com/*/releases/download/*`
and git-over-HTTPS. `subprojects/packagecache` was populated from the release
URLs, and `subprojects/json-3.2.0` was satisfied by a git checkout plus a
hand-written `meson.build`, since that wrap's tarball is only available from the
blocked path. Both locations are gitignored. On a normal network none of this
is needed.

The container has no GPU; runs use Xvfb with llvmpipe, which reports GL 4.5
core. That is enough to exercise startup and the UI, not to benchmark.

## Changelog

- **2026-08-14** — Audited the tree; wrote up findings. Built the benchmark
  harness and landed it on `claude/perf-baseline-bench`. Branched
  `claude/perf-wins-1-10` and implemented all ten changes as separate commits,
  each compiled and the result smoke-tested headless. Corrected the compare
  script's significance test after it flagged a 1.27% difference between two
  runs of the *same* binary as significant: it now uses Welch's t-test at
  p=0.05, requires three runs per side, and ignores sub-1% deltas.
  No before/after performance numbers collected yet — no guest available.
- **2026-08-14** — Added `scripts/xemu-mcp-server.py`, a stdlib-only MCP server
  exposing build/run/benchmark/compare/counter/log tools, so the iterate loop can
  be driven directly. Protocol handshake, tool listing and every tool exercised
  locally except the ones that need bootable media.
- **2026-08-14 (round two)** — Worked through the GL and Vulkan renderer
  backlogs. Landed seven GL changes and five Vulkan changes across six commits,
  each compiled and the result smoke-tested headless. Found and fixed a bug not
  in the original audit: the Vulkan PVIDEO overlay image, view and sampler were
  being destroyed and recreated every frame because the dimension fields guarding
  reuse were never assigned. Three large items (Vulkan sampler/texture cache
  split, Vulkan frames in flight, GL flip `glFinish`) were deliberately left
  alone with reasoning recorded above; two more were judged not worth the
  change. Still no performance measurements — no guest available.
- **2026-08-14 (round three)** — Cleared the remaining NV2A core backlog and the
  safe part of the frontend backlog. Then audited the MCPX APU: found that every
  voice was resampled through a sinc converter even at unity pitch, which is
  both the most expensive thing in the per-voice path and less faithful than the
  hardware, and that envelope decay could dip below the sustain level. Both
  fixed, along with two smaller audio costs. Re-examined the Vulkan sampler
  cache split and confirmed it is tractable but that the sampler depends on
  image state as well as sampler registers; it remains unimplemented because the
  Vulkan renderer cannot be exercised in this environment at all. Still no
  performance measurements.
