// SPDX-License-Identifier: GPL-3.0-or-later

// What ends a kevent wait when a signal comes: a handler's (with SA_RESTART too), not an ignored
// or blocked one; and what an event that is there does.
#include <errno.h>
#include <pthread.h>
#include <string.h>
#include <sys/event.h>

#include "abi.h"

static volatile sig_atomic_t ran;
static void on_signal(int s) { (void)s; ++ran; }
static pthread_t waiter;

static void *sender(void *unused) {
  (void)unused;
  usleep(200000);
  pthread_kill(waiter, SIGUSR1);
  return NULL;
}

static void action(void (*handler)(int), int flags) {
  struct sigaction sa;
  memset(&sa, 0, sizeof sa);
  sa.sa_handler = handler;
  sa.sa_flags = flags;
  sigaction(SIGUSR1, &sa, NULL);
}

static void wait_one(const char *key, int q, int use64) {
  struct timespec limit = {.tv_sec = 1};
  struct kevent ev;
  struct kevent64_s ev64;
  pthread_t t;
  ran = 0;
  pthread_create(&t, NULL, sender, NULL);
  errno = 0;
  int n = use64 ? kevent64(q, NULL, 0, &ev64, 1, 0, &limit) : kevent(q, NULL, 0, &ev, 1, &limit);
  int err = n < 0 ? errno : 0;
  pthread_join(t, NULL);
  REC(key, "%d errno %d handler %d", n, err, (int)ran);
}

int main(void) {
  waiter = pthread_self();
  int q = kqueue(), q64 = kqueue();  // XNU keeps the two forms of the call to a queue each
  action(on_signal, 0);
  wait_one("handler", q, 0);
  wait_one("handler, kevent64", q64, 1);
  action(on_signal, SA_RESTART);
  wait_one("handler with SA_RESTART", q, 0);
  wait_one("handler with SA_RESTART, kevent64", q64, 1);
  action(SIG_IGN, 0);
  wait_one("ignored", q, 0);
  action(on_signal, 0);
  sigset_t set;
  sigemptyset(&set);
  sigaddset(&set, SIGUSR1);
  pthread_sigmask(SIG_BLOCK, &set, NULL);
  wait_one("blocked", q, 0);
  pthread_sigmask(SIG_UNBLOCK, &set, NULL);
  struct kevent ev;
  EV_SET(&ev, 1, EVFILT_USER, EV_ADD | EV_CLEAR, 0, 0, NULL);
  REC("add", "%d", kevent(q, &ev, 1, NULL, 0, NULL));
  EV_SET(&ev, 1, EVFILT_USER, 0, NOTE_TRIGGER, 0, NULL);
  REC("trigger", "%d", kevent(q, &ev, 1, NULL, 0, NULL));
  wait_one("event there before the signal", q, 0);
  wait_one("after the event", q, 0);
  ABI_END();
  return 0;
}
