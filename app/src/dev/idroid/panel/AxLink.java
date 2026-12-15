// SPDX-License-Identifier: GPL-3.0-or-later

package dev.idroid.panel;

import android.content.Context;
import android.content.Intent;
import android.net.LocalSocket;
import android.net.LocalSocketAddress;
import android.os.SystemClock;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;

/**
 * Strictly opt-in asynchronous client for the guest iOS accessibility bridge ({@code guest/axbridge}).
 *
 * Disabled by default for regular users: unless a developer/tester explicitly creates the opt-in
 * flag ({@code files/ax-bridge} or {@code root/private/var/idroid/ax-bridge-enabled}) or launches
 * with {@code --ez ax_bridge true}, no {@code AxLink} thread, socket, or virtual accessibility
 * provider is created and normal runtime performance is unaffected.
 *
 * When explicitly enabled, fetches normalized JSON snapshots over the Unix domain socket at
 * {@code root/private/var/idroid/ax.sock} on a dedicated background thread so
 * {@link PanelAccessibilityProvider} never blocks the Android main or Binder threads.
 */
final class AxLink {
    interface Listener {
        void onSnapshot(AxSnapshot snapshot);
    }

    private static final String TAG = "iDroidAxLink";
    private static final long MIN_REFRESH_MS = 150;
    private static final long RECONNECT_BACKOFF_MS = 500;
    private static final int SOCKET_TIMEOUT_MS = 4000;
    private static final int MAX_PAYLOAD_BYTES = 512 * 1024;

    private final File socketPath;
    private final Listener listener;
    private final Object wake = new Object();

    private Thread worker;
    private volatile boolean stopped = true;
    private boolean refreshWanted;
    private long nextAllowedAt;
    private long scheduledAt;  // 0 when no delayed refresh is scheduled
    private volatile LocalSocket activeSocket;

    AxLink(File socketPath, Listener listener) {
        this.socketPath = socketPath;
        this.listener = listener;
    }

    static File socketFile(Context context) {
        return new File(Device.current(context).home(context), "root/private/var/idroid/ax.sock");
    }

    static File guestEnableFlag(Context context) {
        return new File(Device.current(context).home(context), "root/private/var/idroid/ax-bridge-enabled");
    }

    static boolean isLiveEnabled(Context context, Intent intent) {
        return new File(context.getFilesDir(), "ax-bridge").exists()
                || guestEnableFlag(context).exists()
                || (intent != null && intent.getBooleanExtra("ax_bridge", false));
    }

    /** Creates the guest wake-up flag so a dormant idroid-axbridge starts serving snapshots. */
    static void ensureGuestFlag(Context context) {
        File flag = guestEnableFlag(context);
        if (flag.exists()) return;
        File dir = flag.getParentFile();
        if (dir != null) dir.mkdirs();
        try {
            flag.createNewFile();
        } catch (IOException e) {
            Log.w(TAG, "cannot create guest ax-bridge flag: " + e.getMessage());
        }
    }

    synchronized void start() {
        if (!stopped && worker != null && worker.isAlive()) return;
        stopped = false;
        synchronized (wake) {
            refreshWanted = true;
            scheduledAt = 0L;
            nextAllowedAt = 0L;
        }
        worker = new Thread(this::runLoop, "iDroidAxLink");
        worker.setDaemon(true);
        worker.start();
    }

    synchronized void stop() {
        stopped = true;
        LocalSocket s = activeSocket;
        if (s != null) {
            try { s.close(); } catch (IOException ignored) { }
        }
        synchronized (wake) {
            wake.notifyAll();
        }
        worker = null;
    }

    /** Non-blocking request to refresh the snapshot as soon as the throttle window allows. */
    void requestRefresh() {
        if (stopped) return;
        synchronized (wake) {
            refreshWanted = true;
            wake.notifyAll();
        }
    }

    /** Schedules a single refresh after {@code delayMs} (e.g. after a touch settles). */
    void requestDelayedRefresh(long delayMs) {
        if (stopped) return;
        long target = SystemClock.uptimeMillis() + Math.max(0L, delayMs);
        synchronized (wake) {
            if (scheduledAt == 0L || target < scheduledAt) {
                scheduledAt = target;
                wake.notifyAll();
            }
        }
    }

    private void runLoop() {
        while (!stopped) {
            long waitMs = computeWaitMs();
            if (waitMs > 0L) {
                synchronized (wake) {
                    if (!stopped) {
                        try {
                            wake.wait(waitMs);
                        } catch (InterruptedException ignored) {
                        }
                    }
                }
                continue;
            }

            synchronized (wake) {
                refreshWanted = false;
                if (scheduledAt != 0L && SystemClock.uptimeMillis() >= scheduledAt) {
                    scheduledAt = 0L;
                }
            }

            AxSnapshot snap = fetchOnce();
            long now = SystemClock.uptimeMillis();
            if (snap != null) {
                synchronized (wake) {
                    nextAllowedAt = now + MIN_REFRESH_MS;
                }
                listener.onSnapshot(snap);
            } else {
                synchronized (wake) {
                    nextAllowedAt = now + RECONNECT_BACKOFF_MS;
                    // Keep retrying until the guest daemon comes up.
                    if (scheduledAt == 0L) scheduledAt = nextAllowedAt;
                }
            }
        }
    }

    private long computeWaitMs() {
        long now = SystemClock.uptimeMillis();
        synchronized (wake) {
            if (refreshWanted) {
                return Math.max(0L, nextAllowedAt - now);
            }
            if (scheduledAt != 0L) {
                long due = Math.max(scheduledAt, nextAllowedAt);
                return Math.max(0L, due - now);
            }
            // Idle wait until a refresh is requested (or periodic fallback every 1500 ms).
            return 1500L;
        }
    }

    private AxSnapshot fetchOnce() {
        if (!socketPath.exists()) return null;
        LocalSocket sock = new LocalSocket();
        activeSocket = sock;
        try {
            sock.connect(new LocalSocketAddress(socketPath.getPath(), LocalSocketAddress.Namespace.FILESYSTEM));
            sock.setSoTimeout(SOCKET_TIMEOUT_MS);
            InputStream in = sock.getInputStream();
            ByteArrayOutputStream out = new ByteArrayOutputStream(4096);
            byte[] buf = new byte[4096];
            int total = 0;
            int n;
            while ((n = in.read(buf)) > 0) {
                total += n;
                if (total > MAX_PAYLOAD_BYTES) return null;
                out.write(buf, 0, n);
            }
            if (total == 0) return null;
            String json = new String(out.toByteArray(), StandardCharsets.UTF_8);
            return AxSnapshot.parseJson(json);
        } catch (IOException ignored) {
            return null;
        } finally {
            activeSocket = null;
            try { sock.close(); } catch (IOException ignored) { }
        }
    }
}
