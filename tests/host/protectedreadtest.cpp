// SPDX-License-Identifier: GPL-3.0-or-later

// Host test of reads and receives into a buffer that a zero-copy vm_copy left write-protected
// (memobj.h prepare_write). Linux drops a datagram whose copy faults, so a retry after the
// fault finds nothing (or waits for the next one), and ends a file's read at the first
// protected page with a short count.
//   scripts/test-host.sh
#include <sys/uio.h>

#include "syscalls.h"

// Whether the host lets the page be written, or -1.
static int host_writable(uint64_t at) {
  FILE* maps = fopen("/proc/self/maps", "r");
  if (!maps) return -1;
  char line[1024], prot[5];
  unsigned long long lo, hi;
  int writable = -1;
  while (writable < 0 && fgets(line, sizeof line, maps))
    if (sscanf(line, "%llx-%llx %4s", &lo, &hi, prot) == 3 && at >= lo && at < hi) writable = prot[1] == 'w';
  fclose(maps);
  return writable;
}

int main() {
  constexpr uint64_t kKiB = 1024, kSize = 256 * kKiB;
  start("protectedread");
  const uint64_t buf = guest_pages(kSize), copy = guest_pages(kSize), args = guest_pages(16 * kKiB);
  char* scratch = reinterpret_cast<char*>(args);
  memset(reinterpret_cast<void*>(buf), 'x', kSize);
  auto protect = [&](uint64_t at, uint64_t size) {
    expect("vm_copy", memobj::vm_copy(at, size, copy), 0);
    // It may copy the bytes instead, and then there is nothing to test.
    expect("the source is writable", host_writable(at), 0);
    expect("its last page is writable", host_writable(at + size - 1), 0);
  };

  // Datagrams: a local pair, whose receiver does not wait, so that a lost one is an error.
  expect("socketpair", result(call(B_socketpair, 1, SOCK_DGRAM, 0, args)), 0);
  int pair[2];
  memcpy(pair, scratch, sizeof pair);
  expect("nonblocking", result(call(B_fcntl, pair[0], 4 /*F_SETFL*/, 4 /*O_NONBLOCK*/)), 0);
  iovec* iov = reinterpret_cast<iovec*>(scratch + 256);
  *iov = {reinterpret_cast<void*>(buf), 64 * kKiB};
  struct Message {  // Darwin's struct msghdr
    uint64_t name;
    uint32_t name_len, pad;
    uint64_t iov;
    int32_t count, pad2;
    uint64_t control;
    uint32_t control_len, flags;
  }* message = reinterpret_cast<Message*>(scratch + 512);
  *message = {0, 0, 0, args + 256, 1, 0, 0, 0, 0};
  const char* names[] = {"read a datagram", "recvfrom a datagram", "recvmsg a datagram", "readv a datagram"};
  for (int how = 0; how < 4; ++how) {
    memcpy(scratch + 64, "hello", 5);
    expect("send", result(call(B_write, pair[1], args + 64, 5)), 5);
    protect(buf, 128 * kKiB);
    trap::Sys r = how == 0   ? call(B_read, pair[0], buf, 64 * kKiB)
                  : how == 1 ? call(B_recvfrom, pair[0], buf, 64 * kKiB)
                  : how == 2 ? call(B_recvmsg, pair[0], args + 512)
                             : call(B_readv, pair[0], args + 256, 1);
    expect(names[how], result(r), 5);
    expect("its bytes", memcmp(reinterpret_cast<void*>(buf), "hello", 5), 0);
  }

  // A file: the protection starts in the middle of the buffer.
  strcpy(scratch, "/file");
  const long long fd = result(call(B_open, args, 0x0602 /*O_RDWR|O_CREAT|O_TRUNC*/, 0644));
  expect("write the file", result(call(B_write, fd, buf, kSize)), kSize);
  *iov = {reinterpret_cast<void*>(buf), kSize};
  protect(buf + 64 * kKiB, 64 * kKiB);
  expect("pread a file", result(call(B_pread, fd, buf, kSize, 0)), kSize);
  protect(buf + 64 * kKiB, 64 * kKiB);
  expect("preadv a file", result(call(B_preadv, fd, args + 256, 1, 0)), kSize);
  for (bool vector : {false, true}) {
    expect("rewind", result(call(B_lseek, fd, 0, 0)), 0);
    protect(buf + 64 * kKiB, 64 * kKiB);
    expect(vector ? "readv a file" : "read a file",
           result(vector ? call(B_readv, fd, args + 256, 1) : call(B_read, fd, buf, kSize)), kSize);
  }
  return finish();
}
