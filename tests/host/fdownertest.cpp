// SPDX-License-Identifier: GPL-3.0-or-later

// Host test of FIOASYNC, F_SETOWN and F_GETOWN (and their ioctls) on a socket: what nginx asks
// of the channel to each worker before it forks one, and gives the worker up if refused.
//   scripts/test-host.sh
#include "syscalls.h"

int main() {
  enum { sys_getpid = 20, sys_ioctl = 54, sys_dup = 41, sys_fcntl = 92, sys_socketpair = 135 };
  enum : uint64_t { fioasync = 0x8004667d, fiosetown = 0x8004667c, fiogetown = 0x4004667b };
  enum { f_getown = 5, f_setown = 6 };
  start("fdowner");
  const uint64_t mem = guest_pages(16384);
  int* m = reinterpret_cast<int*>(mem);
  expect("socketpair", result(call(sys_socketpair, 1, SOCK_STREAM, 0, mem)), 0);
  const int fd = m[0];
  const long long self = result(call(sys_getpid));
  m[4] = 1;
  expect("FIOASYNC on", result(call(sys_ioctl, fd, fioasync, mem + 16)), 0);
  expect("no owner", result(call(sys_fcntl, fd, f_getown)), 0);
  expect("F_SETOWN", result(call(sys_fcntl, fd, f_setown, self)), 0);
  expect("F_GETOWN", result(call(sys_fcntl, fd, f_getown)), self);
  const long long alias = result(call(sys_dup, fd));
  expect("F_GETOWN of a duplicate", result(call(sys_fcntl, alias, f_getown)), self);
  // Data that arrives must not end the process.
  expect("write", write(m[1], "x", 1), 1);
  usleep(50000);
  m[4] = 0;
  expect("FIOSETOWN nobody", result(call(sys_ioctl, fd, fiosetown, mem + 16)), 0);
  m[4] = 7;
  expect("FIOGETOWN", result(call(sys_ioctl, fd, fiogetown, mem + 16)), 0);
  expect("its owner", m[4], 0);
  m[4] = 0;
  expect("FIOASYNC off", result(call(sys_ioctl, fd, fioasync, mem + 16)), 0);
  expect("F_SETOWN of a closed descriptor", result(call(sys_fcntl, 700, f_setown, self)), -9);
  expect("FIOASYNC of a closed descriptor", result(call(sys_ioctl, 700, fioasync, mem + 16)), -9);
  return finish();
}
