// SPDX-License-Identifier: GPL-3.0-or-later

package dev.idroid.panel;

import android.content.Context;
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
 * Disabled by default for regular users: unless a developer/tester explicitly creates the
 * authoritative opt-in flag ({@code files/ax-bridge}) in the app's private data directory, no
 * {@code AxLink} thread, socket, or virtual accessibility provider is created and normal runtime
 * performance is unaffected.
 *
 * When explicitly enabled, fetches normalized JSON snapshots over the Unix domain socket at
 * {@code <device-home>/root/private/var/idroid/ax.sock} on a dedicated background thread so
 * {@link PanelAccessibilityProvider} never blocks the Android main or Binder threads.
 */
final class AxLink {
    interface Listener {
        /** Delivers a newly fetched snapshot, or {@code null} when the bridge disconnects/stalls. */
        void onSnapshot(AxSnapshot snapshot);
    }

    private static final String TAG = "iDroidAxLink";
    private static final long MIN_REFRESH_MS = 150;
    private static final long GPU_FRAME_REFRESH_MS = 500;
    private static final long PERIODIC_REFRESH_MS = 1500;
    private static final long RECONNECT_BACKOFF_MS = 500;
    private static final int MAX_CONSECUTIVE_FAILURES = 3;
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
    private long lastFetchAt;
    private long lastGpuFrames;
    private int consecutiveFailures;
    private boolean hasPublishedSnapshot;
    private volatile LocalSocket activeSocket;

    AxLink(File socketPath, Listener listener) {
        this.socketPath = socketPath;
        this.listener = listener;
    }

    static File socketFile(Context context) {
        return new File(Device.current(context).home(context), "root/private/var/idroid/ax.sock");
    }

    static File appEnableFlag(Context context) {
        return new File(context.getFilesDir(), "ax-bridge");
    }

    static File appMockFlag(Context context) {
        return new File(context.getFilesDir(), "ax-bridge-mock");
    }

    /** Authoritative opt-in check: only files/ax-bridge in app-private storage activates live mode. */
    static boolean isLiveEnabled(Context context) {
        return appEnableFlag(context).exists();
    }

    /** Authoritative opt-in check for Phase 0 offline mock mode (never forwards input to iOS). */
    static boolean isMockEnabled(Context context) {
        return appMockFlag(context).exists();
    }

    synchronized void start() {
        if (!stopped && worker != null && worker.isAlive()) return;
        stopped = false;
        synchronized (wake) {
            refreshWanted = true;
            scheduledAt = 0L;
            nextAllowedAt = 0L;
            lastFetchAt = 0L;
            lastGpuFrames = DisplayLink.frames();
            consecutiveFailures = 0;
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

            long beforeFetch = SystemClock.uptimeMillis();
            long gpuFrames = DisplayLink.frames();
            synchronized (wake) {
                refreshWanted = false;
                if (scheduledAt != 0L && beforeFetch >= scheduledAt) {
                    scheduledAt = 0L;
                }
                lastGpuFrames = gpuFrames;
            }

            AxSnapshot snap = fetchOnce();
            long now = SystemClock.uptimeMillis();
            if (snap != null) {
                synchronized (wake) {
                    lastFetchAt = now;
                    nextAllowedAt = now + MIN_REFRESH_MS;
                    consecutiveFailures = 0;
                    hasPublishedSnapshot = true;
                }
                listener.onSnapshot(snap);
            } else {
                boolean invalidate = false;
                synchronized (wake) {
                    lastFetchAt = now;
                    nextAllowedAt = now + RECONNECT_BACKOFF_MS;
                    if (scheduledAt == 0L) scheduledAt = nextAllowedAt;
                    consecutiveFailures++;
                    if (hasPublishedSnapshot
                            && (!socketPath.exists() || consecutiveFailures >= MAX_CONSECUTIVE_FAILURES)) {
                        hasPublishedSnapshot = false;
                        invalidate = true;
                    }
                }
                if (invalidate) {
                    Log.w(TAG, "clearing stale accessibility snapshot after bridge disconnect");
                    listener.onSnapshot(null);
                }
            }
        }
    }

    private long computeWaitMs() {
        long now = SystemClock.uptimeMillis();
        long gpuFrames = DisplayLink.frames();
        synchronized (wake) {
            if (refreshWanted) {
                return Math.max(0L, nextAllowedAt - now);
            }
            if (scheduledAt != 0L) {
                long due = Math.max(scheduledAt, nextAllowedAt);
                return Math.max(0L, due - now);
            }
            if (lastFetchAt == 0L) {
                return Math.max(0L, nextAllowedAt - now);
            }
            // Hardware-rendered frames (DisplayLink) bypass PanelView.onFrame; detect GPU frame
            // progression via DisplayLink.frames() and also enforce a real periodic fallback deadline.
            long interval = (gpuFrames != lastGpuFrames) ? GPU_FRAME_REFRESH_MS : PERIODIC_REFRESH_MS;
            long due = Math.max(lastFetchAt + interval, nextAllowedAt);
            long remaining = due - now;
            if (remaining <= 0L) return 0L;
            return DisplayLink.LOADED ? Math.min(remaining, GPU_FRAME_REFRESH_MS) : remaining;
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
