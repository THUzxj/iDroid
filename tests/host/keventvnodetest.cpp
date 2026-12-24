// SPDX-License-Identifier: GPL-3.0-or-later

// Host test of EVFILT_VNODE (kernel/kevent.cpp), through trap::bsd's kqueue, kevent and
// close: what DispatchSource.makeFileSystemObjectSource watches a file or a folder with.
//   scripts/test-host.sh
#include <fcntl.h>
#include <sys/inotify.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "../../kernel/proc.h"
#include "../../kernel/shm.h"
#include "../../kernel/trap.h"

namespace idroid {
char g_exe_path[1024];
}
// gpu.cpp's, asked by close: there is no GPU host here.
namespace idroid::gpu {
bool is_host_pidfd(int) { return false; }
}
// No guest memory here: the test's own addresses are the caller's.
namespace idroid::trap {
bool copy_in(void* dst, uint64_t src, size_t n) {
  memcpy(dst, reinterpret_cast<const void*>(src), n);
  return true;
}
bool copy_out(uint64_t dst, const void* src, size_t n) {
  memcpy(reinterpret_cast<void*>(dst), src, n);
  return true;
}
}  // namespace idroid::trap

using namespace idroid;

namespace {

enum : uint32_t { kDelete = 0x1, kWrite = 0x2, kExtend = 0x4, kAttrib = 0x8, kLink = 0x10, kRename = 0x20, kAll = 0x3f };
enum : uint16_t { kAdd = 0x1, kRemove = 0x2, kClear = 0x20 };
constexpr int16_t kVnode = -4;

struct Event {
  uint64_t ident;
  int16_t filter;
  uint16_t flags;
  uint32_t fflags;
  int64_t data;
  uint64_t udata;
};

int failures;
void check(bool ok, const char* what) {
  printf("%s %s\n", ok ? "ok" : "FAIL", what);
  if (!ok) ++failures;
}

trap::Sys call(int n, uint64_t a0 = 0, uint64_t a1 = 0, uint64_t a2 = 0, uint64_t a3 = 0, uint64_t a4 = 0,
               uint64_t a5 = 0) {
  static ucontext_t uc;
  trap::Ctx c{&uc, nullptr};
  uint64_t a[8] = {a0, a1, a2, a3, a4, a5};
  return trap::bsd(c, n, a);
}

int change(int kq, int fd, uint16_t flags, uint32_t notes) {
  Event e{static_cast<uint64_t>(fd), kVnode, flags, notes, 0, 7};
  return call(363, static_cast<uint64_t>(kq), reinterpret_cast<uint64_t>(&e), 1).err;
}

// The notes reported within `ms` until all of `want` have been, 0 if none.
uint32_t notes(int kq, uint32_t want, int ms) {
  uint32_t got = 0;
  for (;;) {
    Event e{};
    int64_t ts[2] = {ms / 1000, ms % 1000 * 1000000ll};
    trap::Sys r = call(363, static_cast<uint64_t>(kq), 0, 0, reinterpret_cast<uint64_t>(&e), 1,
                       reinterpret_cast<uint64_t>(ts));
    if (r.err || r.v0 != 1 || e.filter != kVnode || e.udata != 7) return got;
    got |= e.fflags;
    if ((got & want) == want) return got;
  }
}

}  // namespace

// Whether this process holds an inotify instance.
bool has_inotify() {
  for (int fd = 0; fd < 1024; ++fd) {
    char link[32], name[64] = "";
    snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
    if (readlink(link, name, sizeof name - 1) > 0 && strstr(name, "inotify")) return true;
  }
  return false;
}

// `polled`: the host has no inotify instance left, and the files are looked at instead.
int run(bool polled) {
  const char* tmp = getenv("TMPDIR");
  if (!tmp || !*tmp) tmp = access("/data/local/tmp", W_OK) == 0 ? "/data/local/tmp" : "/tmp";
  char dir[512], file[600], moved[600], sub[600];
  snprintf(dir, sizeof dir, "%s/keventvnode-XXXXXX", tmp);
  if (!mkdtemp(dir)) {
    perror("mkdtemp");
    return 1;
  }
  snprintf(file, sizeof file, "%s/a", dir);
  snprintf(moved, sizeof moved, "%s/b", dir);
  snprintf(sub, sizeof sub, "%s/c", dir);
  const int kWait = 5000, kQuiet = polled ? 2500 : 200;

  int kq = static_cast<int>(call(362).v0);
  int d = open(dir, O_RDONLY | O_DIRECTORY);
  check(change(kq, d, kAdd | kClear, kWrite) == 0, "a folder is watched");
  check(notes(kq, kWrite, kQuiet) == 0, "an untouched folder is quiet");
  int f = open(file, O_CREAT | O_RDWR, 0644);
  check(notes(kq, kWrite, kWait) == kWrite, "a file made in the folder is a write of the folder");
  check(notes(kq, kWrite, kQuiet) == 0, "and is told once (EV_CLEAR)");
  if (write(f, "x", 1) != 1) return 1;
  check(notes(kq, kWrite, kQuiet) == 0, "a write to a file in the folder is none of the folder");

  int kq2 = static_cast<int>(call(362).v0);
  check(change(kq2, f, kAdd | kClear, kAll) == 0, "a file is watched");
  if (write(f, "more", 4) != 4) return 1;
  check(notes(kq2, kWrite | kExtend, kWait) == (kWrite | kExtend), "a write past its end: written and extended");
  if (pwrite(f, "y", 1, 0) != 1) return 1;
  check(notes(kq2, kWrite, kWait) == kWrite, "a write inside it: written alone");
  fchmod(f, 0600);
  check(notes(kq2, kAttrib, kWait) == kAttrib, "chmod: attributes");
  if (rename(file, moved) != 0) return 1;
  check(notes(kq2, kRename, kWait) & kRename, "rename");
  check(notes(kq, kWrite, kWait) == kWrite, "the folder of a renamed file is written");
  // Android's policy lets neither adb's shell nor an app make a hard link.
  if (link(moved, file) == 0) {
    check(notes(kq2, kLink, kWait) & kLink, "a second name: the link count");
    unlink(file);
    check(!(notes(kq2, kLink, kWait) & kDelete), "one of two names gone is no deletion");
  } else {
    printf("skip a second name: %s\n", strerror(errno));
  }
  unlink(moved);
  check(notes(kq2, kDelete, kWait) & kDelete, "the last name gone, the file still open: deleted");
  notes(kq, kWrite, kQuiet);

  // Notes not asked for, a changed set of them, and a watch taken away.
  check(change(kq, d, kAdd | kClear, kDelete) == 0, "the folder is watched for its deletion alone");
  mkdir(sub, 0755);
  check(notes(kq, kWrite, kQuiet) == 0, "a folder made in it is not told then");
  check(change(kq, d, kAdd | kClear, kWrite) == 0 && change(kq2, d, kAdd | kClear, kWrite) == 0,
        "the folder is watched from two queues");
  rmdir(sub);
  check(notes(kq, kWrite, kWait) == kWrite && notes(kq2, kWrite, kWait) == kWrite, "both are told");
  check(change(kq, d, kRemove, 0) == 0, "one watch is deleted");
  mkdir(sub, 0755);
  check(notes(kq2, kWrite, kWait) == kWrite && notes(kq, kWrite, kQuiet) == 0, "the other one stays");
  check(call(6, static_cast<uint64_t>(d)).err == 0, "the folder's descriptor is closed");
  rmdir(sub);
  check(notes(kq2, kWrite, kQuiet) == 0, "and its watch is gone with it");
  check(change(kq2, d, kAdd, kWrite) == EBADF, "a closed descriptor is EBADF");

  // Written right after it is made and watched: the host's file times may not have moved.
  constexpr int kNew = 20;
  int kq3 = static_cast<int>(call(362).v0), fresh[kNew], told = 0;
  for (int i = 0; i < kNew; ++i) {
    snprintf(file, sizeof file, "%s/n%d", dir, i);
    fresh[i] = open(file, O_CREAT | O_EXCL | O_RDWR, 0644);
    if (fresh[i] < 0 || change(kq3, fresh[i], kAdd | kClear, kWrite | kExtend) != 0 || write(fresh[i], "x", 1) != 1)
      return 1;
  }
  while (told < kNew && notes(kq3, kWrite | kExtend, kWait) == (kWrite | kExtend)) ++told;
  printf("%d of %d new files told\n", told, kNew);
  check(told == kNew, "a write right after a new file is watched");
  for (int i = 0; i < kNew; ++i) {
    snprintf(file, sizeof file, "%s/n%d", dir, i);
    unlink(file);
    call(6, static_cast<uint64_t>(fresh[i]));
  }

  call(6, static_cast<uint64_t>(f));
  rmdir(sub);
  rmdir(dir);
  return 0;
}

// Whose watches may use the instances that the services leave (proc::watch_files).
void user_programs() {
  const char* tool = "/usr/bin/perl";
  check(proc::user_program("/private/var/containers/Bundle/Application/1/A.app/A", false, false), "iOS: an app");
  check(!proc::user_program("/usr/libexec/trustd", false, false), "iOS: a service is none");
  check(!proc::user_program(tool, false, true), "iOS: a terminal makes none");
  check(proc::user_program("/Applications/A.app/Contents/MacOS/A", true, false), "macOS: an app");
  check(proc::user_program("/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal", true, false),
        "macOS: an app of the system's");
  check(proc::user_program("/Users/u/Applications/A.app/Contents/MacOS/A", true, false), "macOS: a home folder's app");
  check(!proc::user_program("/System/Applications/W.app/Contents/PlugIns/W.appex/Contents/MacOS/W", true, false),
        "macOS: a widget is none");
  check(!proc::user_program("/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock", true, false),
        "macOS: the desktop's own is none");
  check(proc::user_program(tool, true, true) && !proc::user_program(tool, true, false),
        "macOS: a tool is, in a terminal alone");
}

int main() {
  user_programs();
  shm::init();
  proc::init_first(getpid());
  if (run(false)) return 1;
  // One kept would serve the second run too, which then polls nothing.
  check(!has_inotify(), "the instance goes with the last watch");
  int held = 0, last = 0;
  while (held < 512 && (last = inotify_init1(IN_CLOEXEC)) >= 0) ++held;
  if (last < 0) {
    puts("no inotify instance is left:");
    if (run(true)) return 1;
  } else {
    puts("skip polling: this host allows more inotify instances");
  }
  if (failures) return 1;
  puts("done");
  return 0;
}
