// SPDX-License-Identifier: GPL-3.0-or-later

// Host test of a connected UDP socket's association being dissolved, by connect to AF_UNSPEC or
// to a null address (which answer an error all the same, connect(2)) and by disconnectx(2):
// there is no peer after it, the socket has the port it had, and it takes a datagram from
// anyone. disconnectx of a TCP connection shuts it down.
//   scripts/test-host.sh
#include <poll.h>

#include "syscalls.h"

int main() {
  enum { sys_read = 3, sys_getpeername = 31, sys_getsockname = 32, sys_fcntl = 92, sys_socket = 97, sys_connect = 98,
         sys_bind = 104, sys_listen = 106, sys_accept = 30, sys_sendto = 133, sys_disconnectx = 448 };
  enum { darwin_inet6 = 30, eaddrnotavail = 49, eafnosupport = 47, enotconn = 57, eopnotsupp = 102, einval = 22 };
  start("disconnect");
  const uint64_t mem = guest_pages(16384);
  uint8_t* m = reinterpret_cast<uint8_t*>(mem);
  const uint64_t server = mem, self = mem + 64, other = mem + 128, none = mem + 192, len = mem + 256, data = mem + 320;
  for (bool v6 : {false, true}) {
    const uint32_t size = v6 ? 28 : 16;
    auto loopback = [&](uint64_t at) {
      memset(reinterpret_cast<void*>(at), 0, 32);
      uint8_t* p = reinterpret_cast<uint8_t*>(at);
      p[0] = size, p[1] = v6 ? darwin_inet6 : 2;
      if (v6) p[23] = 1;
      else p[4] = 127, p[7] = 1;
    };
    auto name = [&](int fd, uint64_t at, int which = sys_getsockname) {
      memcpy(reinterpret_cast<void*>(len), &size, sizeof size);
      return result(call(which, fd, at, len));
    };
    auto udp = [&] {
      const long long fd = result(call(sys_socket, v6 ? darwin_inet6 : 2, SOCK_DGRAM, 0));
      if (fd < 0) return -1;
      call(sys_fcntl, fd, 4 /*F_SETFL*/, 4 /*O_NONBLOCK*/);
      return static_cast<int>(fd);
    };
    const int a = udp(), b = udp();
    if (a < 0 || b < 0) {
      if (!v6) expect("socket", a, 0);
      continue;  // a host without IPv6
    }
    loopback(server);
    if (result(call(sys_bind, b, server, size))) {
      if (!v6) expect("bind", -1, 0);
      continue;
    }
    name(b, server);
    for (int how = 0; how < 3; ++how) {
      const int fd = udp();
      expect("connect", result(call(sys_connect, fd, server, size)), 0);
      name(fd, self);
      uint8_t port[2];
      memcpy(port, m + 66, 2);
      memset(m + 192, 0, 32);
      m[192] = size, m[193] = how ? (v6 ? darwin_inet6 : 2) : 0;
      if (how == 2) expect("disconnectx", result(call(sys_disconnectx, fd, 0, 0)), 0);
      else expect("connect to nowhere", result(call(sys_connect, fd, none, size)), how ? -eaddrnotavail : -eafnosupport);
      expect("its peer", name(fd, other, sys_getpeername), -enotconn);
      name(fd, self);
      expect("its port", memcmp(port, m + 66, 2), 0);
      expect("disconnectx again", result(call(sys_disconnectx, fd, 0, 0)), -enotconn);
      // From a socket that was not its peer.
      loopback(other);
      memcpy(m + 130, port, 2);
      memcpy(m + 320, "hello", 5);
      expect("send to it", result(call(sys_sendto, a, data, 5, 0, other, size)), 5);
      expect("what it receives", result(call(sys_read, fd, data, 100)), 5);
      expect("connect again", result(call(sys_connect, fd, server, size)), 0);
      expect("an association it has not", result(call(sys_disconnectx, fd, 7, 0)), -einval);
      close(fd);
    }
    close(a);
    close(b);
  }
  // TCP: both ends see the end.
  memset(m, 0, 64);
  m[0] = 16, m[1] = 2, m[4] = 127, m[7] = 1;
  const int l = static_cast<int>(result(call(sys_socket, 2, SOCK_STREAM, 0)));
  expect("bind TCP", result(call(sys_bind, l, server, 16)), 0);
  expect("listen", result(call(sys_listen, l, 1)), 0);
  const uint32_t size = 16;
  memcpy(m + 256, &size, sizeof size);
  call(sys_getsockname, l, server, len);
  const int c = static_cast<int>(result(call(sys_socket, 2, SOCK_STREAM, 0)));
  expect("connect TCP", result(call(sys_connect, c, server, 16)), 0);
  const int s = static_cast<int>(result(call(sys_accept, l, 0, 0)));
  expect("disconnectx TCP", result(call(sys_disconnectx, c, 0, 0)), 0);
  call(sys_fcntl, s, 4 /*F_SETFL*/, 4 /*O_NONBLOCK*/);
  pollfd end{s, POLLIN, 0};
  poll(&end, 1, 2000);
  expect("the other end reads", result(call(sys_read, s, data, 10)), 0);
  const int u = static_cast<int>(result(call(sys_socket, 1, SOCK_STREAM, 0)));
  expect("disconnectx of a local socket", result(call(sys_disconnectx, u, 0, 0)), -eopnotsupp);
  return finish();
}
