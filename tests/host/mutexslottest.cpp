// SPDX-License-Identifier: GPL-3.0-or-later

// Host test of psynch_mutexwait and psynch_mutexdrop with more mutexes than a table could
// hold: neither may fail for want of a place, and no handoff may be lost, whether it comes
// before its waiter or after, or wakes a thread that is being ended.
//   scripts/test-host.sh
#include <sys/syscall.h>

#include <atomic>
#include <thread>
#include <vector>

#include "../../kernel/signals.h"
#include "syscalls.h"

// Waits for n to come to want, a minute at most: with a handoff lost it never does. The
// threads still in the call then end with the process.
static void await(const char* what, const std::atomic<int>& n, int want) {
  for (int i = 0; i < 60000 && n != want; ++i) usleep(1000);
  expect(what, n, want);
  if (n != want) exit(1);
}

int main() {
  start("mutexslot");
  const uint64_t base = 0x200000000ull;  // only names: the calls do not read the mutex
  int failed = 0;
  for (int i = 0; i < 20000 && !failed; ++i) {
    const uint64_t m = base + 64ull * i;
    failed = call(B_psynch_mutexdrop, m).err;
    if (!failed) failed = call(B_psynch_mutexwait, m).err;
    if (failed) printf("mutex %d: error %d\n", i, failed);
  }
  expect("a handoff kept for its waiter", failed, 0);
  // Several threads at several mutexes, each handoff taken by one waiter.
  constexpr int kMutexes = 5, kRounds = 20000;
  std::atomic<int> errors{0}, taken{0}, finished{0};
  std::vector<std::thread> threads;
  for (int t = 0; t < 4; ++t) {
    threads.emplace_back([&, t] {
      for (int i = 0; i < kRounds; ++i)
        if (call(B_psynch_mutexwait, base + 64ull * ((i + t) % kMutexes)).err) ++errors;
        else ++taken;
      ++finished;
    });
    threads.emplace_back([&, t] {
      for (int i = 0; i < kRounds; ++i)
        if (call(B_psynch_mutexdrop, base + 64ull * ((i + t) % kMutexes)).err) ++errors;
      ++finished;
    });
  }
  await("threads that finished", finished, 8);
  for (auto& t : threads) t.join();
  expect("errors", errors, 0);
  expect("handoffs", taken, 4 * kRounds);

  // The longest waiter is being ended (thread_terminate) as the handoff comes: the next has it.
  const uint64_t m = base - 64;
  std::atomic<ThreadHost*> first{nullptr};
  std::atomic<int> tids[2]{}, answers[2]{-1, -1}, returned{0};
  std::thread waiters[2];
  for (int t = 0; t < 2; ++t) {
    waiters[t] = std::thread([&, t] {
      ThreadHost* self = thread_prepare();
      if (t == 0) first = self;
      tids[t] = gettid();
      answers[t] = call(B_psynch_mutexwait, m).err;
      ++returned;
    });
    while (!tids[t]) usleep(1000);
    // Until it sleeps in the call.
    char name[64], text[64] = "", futex[16];
    snprintf(futex, sizeof futex, "%d ", static_cast<int>(SYS_futex));
    snprintf(name, sizeof name, "/proc/self/task/%d/syscall", tids[t].load());
    for (int i = 0; i < 2000 && strncmp(text, futex, strlen(futex)); ++i) {
      usleep(1000);
      FILE* f = fopen(name, "r");
      if (!f) break;
      if (!fgets(text, sizeof text, f)) text[0] = 0;
      fclose(f);
    }
    usleep(50000);
  }
  __atomic_store_n(&first.load()->terminating, 1, __ATOMIC_RELEASE);
  expect("a drop", call(B_psynch_mutexdrop, m).err, 0);
  await("waiters that returned", returned, 2);
  expect("the ended thread's wait", answers[0], darwin::EINTR_);
  expect("the next waiter's", answers[1], 0);
  for (auto& t : waiters) t.join();
  return finish();
}
