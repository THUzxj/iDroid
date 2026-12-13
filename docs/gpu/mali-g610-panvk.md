# The Mali-G610 through Mesa's PanVK on kbase

The Dimensity 8100's GPU, the Mali-G610 MC6, draws for iOS with Mesa's PanVK in place of Arm's
driver. The package carries PanVK, built from a community fork that adds a backend for Arm's own
kernel driver (kbase); `gpu-host --driver` loads it where the device's own driver is below
metal2vulkan's floor, as it loads Turnip on an Adreno 740
([adreno-740-turnip.md](adreno-740-turnip.md)). It is the PanVK the app's probe tries that
[mali-panvk.md](mali-panvk.md) describes, built here from pinned, patched sources rather than
passed in prebuilt (`PANVK=`, which still takes the place of this build's).

## Arm's driver is below the floor

On the test phone (Redmi K50, MediaTek Dimensity 8100; Mali-G610 MC6, a v10 "Valhall CSF" GPU;
Arm's driver r32p1, Vulkan 1.1; kbase r32p1 in the kernel) there is no Vulkan 1.2 or 1.3, and
the runtime refuses the device. With the CPU drawing, every Metal-only part of iOS is missing:
the default wallpaper (MercuryPosterExtension's poster) is black.

Arm's driver cannot be replaced in the kernel without root, but its kernel interface can be
driven from user space: the `panvk` source (`gpu/sources.lock`) is a fork of Mesa whose
`pan_kmod` has a kbase backend (`src/panfrost/lib/kmod/kbase_kmod.c`: CSF queue groups,
user-space ring buffers, SAME_VA memory). PanVK on it reports Vulkan 1.4 on the G610 and is
above the floor, once the fork's v10 build is on and `shaderOutputLayer` is reported
(`gpu/patches/panvk`).

## How PanVK is loaded

As Turnip: `libidroid_vulkan.so` (`gpu/host/vulkan_shim.c`) opens the system's loader through
libadrenotools with the driver in the package's library directory. The shim takes
`libvulkan_panfrost.so` where `/dev/mali0` (kbase's node) exists and the package carries it,
`libvulkan_freedreno.so` elsewhere (`IDROID_VULKAN_DRIVER_NAME` names another). The app tries
the device's own driver first, then the package's (`app/src/.../Gpu.java`), and remembers the
one that took the device (`files/gpu-driver`).

`scripts/build-gpu.sh panvk` builds it into `build/gpu/driver`, beside the `driver` part's shim
and hooks, and `scripts/build-apk.sh` packs it with its notices (`LICENSES-panvk.txt`: Mesa's
MIT, and the notices of every source built into it). The build first makes Mesa's own tools for
this machine (`mesa_clc` and the precompiler of the Mali's internal shaders), which need LLVM
and Clang with their development files, libclc and the SPIR-V LLVM translator. The APK workflow
builds it on Linux, in a Debian 13 container with LLVM 19's packages (the `panvk` job of
`.github/workflows/apk.yml`), and the `build` job packs it; `scripts/build-apk.sh` stops where
PanVK would go into the package without its notices.

The fork's device init takes v12 and v13 too, which this build has no driver for: those are
declined (`VK_ERROR_INCOMPATIBLE_DRIVER`), so a newer Mali whose own driver is below the floor
falls back to the CPU rather than crash the probe.

## What the fork needed (`gpu/patches/panvk`)

1. **The v10 driver.** The fork's own build makes the JM archs (6, 7, 9) alone.
2. **`shaderOutputLayer`** from v10, as upstream PanVK reports it.
3. **A dma-buf that does not seek.** MediaTek's gralloc heaps do not answer `lseek` with a size;
   kbase's import takes it from the kernel.
4. **The swapchain's buffers.** MediaTek's gralloc handle has an anon inode of its own
   (`anon_inode:gralloc_extra`) in `data[0]` and the dma-buf after it: the import takes the first
   fd that seeks.
5. **Host-pointer imports are mapped on the GPU.** metal2vulkan imports the guest's shared
   memory in place (`VK_EXT_external_memory_host`). kbase imports a user buffer without pinning
   its pages or entering them in the GPU's page tables until the region is acquired as an
   external resource, so the first command buffer that read one faulted (0xC3, a translation
   fault). The fault is reported only as a CSF event, which the backend's CQS waits never read:
   all three of the queue's CS streams stopped, each waiting on another's sync object, and every
   guest's command buffer stayed scheduled. `KBASE_IOCTL_STICKY_RESOURCE_MAP` fails there
   (EINVAL: nothing is pinned yet). A `BASE_KCPU_COMMAND_TYPE_MAP_IMPORT` on a KCPU queue of the
   backend's own pins the pages in the importing process's context and keeps the region mapped
   until `UNMAP_IMPORT`.
6. **Host-pointer imports are not coherent.** This kbase runs the G610 at `COHERENCY_NONE`
   (31): the GPU does not snoop the CPU's caches. PanVK offered a host pointer its host-coherent
   memory type too, and the import's flushes were no-ops (the BO was not `WB_MMAP`), so
   metal2vulkan never flushed and the GPU read stale memory where the guest had written. A host
   pointer now gets the cached, non-coherent type alone where the device is not IO-coherent, its
   flushes and invalidates are done in user space (`dc civac`), and metal2vulkan's non-coherent
   import path, which tracks what each command buffer reaches, takes PanVK as it takes Arm's
   driver (`gpu/patches/metal2vulkan`).
7. **No DRM syncobjs.** PanVK copied sync payloads through DRM syncobjs, which kbase has none
   of: every `vkQueueSignalReleaseImageANDROID` failed, no
   frame reached the window and gpu-host fell back to copying it on the CPU, which looked like a
   frozen screen. On kbase the runtime's own wait-and-signal copy is used.
8. **Linear swapchain buffers.** Android 13's MediaTek images offer only the HIDL mapper, so
   Mesa's fallback gralloc reports no buffer layout, and Arm's gralloc chose AFBC for the window's
   buffers: PanVK wrote them as linear and the window showed noise. Where the gralloc is the
   fallback one, the swapchain asks for `GRALLOC_USAGE_SW_READ_RARELY`, which keeps the
   buffers linear.
9. **Spills in helper invocations.** Scrolling Settings faulted the GPU within a minute: kbase
   reported a CSF fatal error on every queue group (exception 0xC1, a level-1 translation fault,
   on a read, at `0x80000000`), and the screen stopped changing. The faulting draw was a 28 KiB
   metal2vulkan fragment shader that spills its buffer pointers (push-constant bases with
   metal2vulkan's 2^31 bias) to thread-local storage. On Valhall a memory access skips helper
   invocations unless it is marked `FORCE`, and the fork's compiler left spills and refills
   unmarked: a helper lane's spill was never stored, its refill read memory never written (filled
   with `0x5a` beforehand, the fault moved to `0x5ada5a5a5e00`), and the load through it faulted.
   Only small triangles show it, which leave many 2×2 quads partly covered: the shader alone over
   one large triangle runs clean, over a 16×16 grid of them it faults on the first frame. Mesa's
   commit 33e678764 ("pan/bi: Restore VA_MEMORY_ACCESS_FORCE for spills and refills") is picked
   as it is.
10. **Attachment reads in a later pass.** The home screen's glass (the dock, the search pill,
    the band under the status bar) flickered: whole tiles of it came out saturated red and black,
    in some frames over most of the screen. Core Animation reads what it drew there through
    Metal's framebuffer fetch, which metal2vulkan lowers to `VK_EXT_shader_tile_image` reads on
    PanVK, and PanVK decodes the tile buffer with a conversion of each color attachment's format,
    handed to the shader at run time. It computed the conversions only when the input attachment
    map changed, and the map stays the identity from pass to pass, so a later pass in the same
    command buffer whose attachments differ in format (an `RGBA16Float` scratch target after the
    `BGRA8Unorm` framebuffer) decoded its tiles as the earlier pass's format. They are computed
    again whenever a render pass sets the attachments. Upstream PanVK computes them the same way.
    How often it shows varies from boot to boot, with the order Core Animation encodes its passes
    in: screenshots during the home screen's page swipes showed it in none to 5 of 6 frames. With
    the patch, none of 24 screenshots of the app switcher's glass showed it, nor did the home
    screen in use.

## Two samples render at four

Metal answers `supportsTextureSampleCount:2` on every GPU, and iOS's default poster
(MercuryPosterExtension, Celosia "timeOfDay") sets up its view with two samples; refused, it
ends its setup (`MTLDevice does not support sampleCount: 2`, `CommonError.setupFailed`) and the
wallpaper stays black. Mali before v12 has no two-sample pattern (PanVK reports
`VK_SAMPLE_COUNT_2_BIT` from v12 only).

`gpu/patches/metal2vulkan` renders two samples at four on a device whose color, depth and stencil
attachments all take four but not two (`DeviceProfile::vulkan_sample_count`): the textures, the
pipelines and a pass without attachments are made at four, the resolve averages four, and
`supportsTextureSampleCount:2` answers yes. The pipeline records
`PrecisionNote::SubstitutedSampleCount` (`metal2vulkan-degrade-substituted-sample-count`): an
edge covers in quarters where Metal covers in halves. A pipeline that could count Metal's samples
is refused, as it was: a fragment function that reads `[[sample_id]]` or `[[sample_mask]]`,
writes a sample mask, loops over its covered samples or interpolates at a sample, or private
sample masks. Sample positions are not offered at two (the device sets no locations at a count
it lacks).

## Known gaps

- `shaderOutputViewportIndex` is not reported (no v10 support), which the floor no longer needs.
- No `FragmentShaderPixelInterlock`: backboardd needs the usual `CA_DISABLE_*` options
  (`scripts/boot-gpu.sh`), or its `inplace_copy_lph` pipeline is refused and it restarts.
- The timestamps are uncalibrated (no `VK_EXT_calibrated_timestamps`): command buffers run
  untimed.
- Settings scrolls at 35 to 45 frames a second (ikernel's `--log frames`, over the panel link,
  a system booted some minutes before), each picture 11 to 16 ms after its swap; the
  reference phone shows 111 ([gpu/README.md](../../gpu/README.md)).
