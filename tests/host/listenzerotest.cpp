// SPDX-License-Identifier: GPL-3.0-or-later

// Host test of listen(fd, 0): XNU makes that the longest queue, so several connections may wait
// for an accept.
//   scripts/test-host.sh
#include "syscalls.h"

int main() {
  enum { sys_fcntl = 92, sys_socket = 97, sys_connect = 98, sys_bind = 104, sys_listen = 106 };
  start("listenbacklog");
  const uint64_t mem = guest_pages(16384);
  uint8_t* address = reinterpret_cast<uint8_t*>(mem);
  for (int backlog : {0, -1, 5}) {
    memset(address, 0, 106);
    address[0] = 106, address[1] = 1;
    snprintf(reinterpret_cast<char*>(address + 2), 20, "/socket%d", backlog);
    const long long l = result(call(sys_socket, 1, SOCK_STREAM, 0));
    expect("bind", result(call(sys_bind, l, mem, 106)), 0);
    expect("listen", result(call(sys_listen, l, static_cast<uint64_t>(static_cast<int64_t>(backlog)))), 0);
    for (int i = 0; i < 5; ++i) {
      const long long c = result(call(sys_socket, 1, SOCK_STREAM, 0));
      call(sys_fcntl, c, 4 /*F_SETFL*/, 4 /*O_NONBLOCK*/);
      expect("connect", result(call(sys_connect, c, mem, 106)), 0);
    }
  }
  return finish();
}
