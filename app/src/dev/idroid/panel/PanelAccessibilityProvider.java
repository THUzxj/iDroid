// SPDX-License-Identifier: GPL-3.0-or-later

package dev.idroid.panel;

import android.graphics.Rect;
import android.graphics.RectF;
import android.os.Bundle;
import android.os.Looper;
import android.os.SystemClock;
import android.util.DisplayMetrics;
import android.view.View;
import android.view.ViewParent;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityNodeProvider;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.Locale;

/**
 * Exposes an {@link AxSnapshot} of the guest iOS UI as an Android virtual accessibility tree
 * rooted at {@link PanelView}, so {@code uiautomator dump}, Fastbot, Kea2, DroidBot, Maestro,
 * and Mobile MCP can inspect and target controls inside the iOS surface.
 */
final class PanelAccessibilityProvider extends AccessibilityNodeProvider {
    private static final long STALE_QUERY_MS = 150;
    private static final long FRAME_REFRESH_MS = 500;
    private static final long TAP_SETTLE_MS = 180;
    private static final long SNAPSHOT_MAX_AGE_MS = 10_000L;

    private final PanelView panel;
    private final boolean mockMode;
    private final Runnable refreshImmediate;
    private final LongConsumer refreshDelayed;
    private volatile AxSnapshot snapshot;
    private volatile long lastNotifiedHash;
    private volatile long lastSnapshotAtMs;
    private int mockTapCount;  // main thread: counts taps on mock buttons in Phase 0

    interface LongConsumer {
        void accept(long value);
    }

    PanelAccessibilityProvider(PanelView panel, boolean mockMode,
                               Runnable refreshImmediate, LongConsumer refreshDelayed) {
        this.panel = panel;
        this.mockMode = mockMode;
        this.refreshImmediate = refreshImmediate;
        this.refreshDelayed = refreshDelayed;
        if (mockMode) {
            AxSnapshot initial = AxSnapshot.phase0Mock(0);
            this.snapshot = initial;
            this.lastNotifiedHash = initial.structureHash();
            this.lastSnapshotAtMs = SystemClock.uptimeMillis();
        }
    }

    static PanelAccessibilityProvider forPhase0Mock(PanelView panel) {
        return new PanelAccessibilityProvider(panel, true, null, null);
    }

    static PanelAccessibilityProvider forLiveBridge(
            PanelView panel, Runnable refreshImmediate, LongConsumer refreshDelayed) {
        return new PanelAccessibilityProvider(panel, false, refreshImmediate, refreshDelayed);
    }

    void setSnapshot(AxSnapshot next) {
        this.snapshot = next;
        this.lastSnapshotAtMs = next == null ? 0L : SystemClock.uptimeMillis();
        long nextHash = next == null ? 0L : next.structureHash();
        if (nextHash != lastNotifiedHash) {
            lastNotifiedHash = nextHash;
            notifySubtreeChanged();
        }
    }

    /** Returns the current snapshot only while it is still fresh (or in offline mock mode). */
    private AxSnapshot freshSnapshot() {
        AxSnapshot snap = snapshot;
        if (snap == null) return null;
        if (!mockMode) {
            long ts = lastSnapshotAtMs;
            if (ts == 0L || SystemClock.uptimeMillis() - ts > SNAPSHOT_MAX_AGE_MS) {
                return null;
            }
        }
        return snap;
    }

    boolean isMockMode() {
        return mockMode;
    }

    AxSnapshot snapshot() {
        return snapshot;
    }

    /** Notifies Android's AccessibilityInteractionClient to invalidate its cached subtree. */
    void notifySubtreeChanged() {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            sendSubtreeEvent();
        } else {
            panel.post(this::sendSubtreeEvent);
        }
    }

    @SuppressWarnings("deprecation")  // AccessibilityEvent.obtain(int) is needed for minSdk 26
    private void sendSubtreeEvent() {
        if (!panel.isAttachedToWindow()) return;
        ViewParent parent = panel.getParent();
        if (parent == null) return;
        AccessibilityEvent event = AccessibilityEvent.obtain(
                AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED);
        event.setPackageName(panel.getContext().getPackageName());
        event.setClassName(PanelView.class.getName());
        event.setContentChangeTypes(AccessibilityEvent.CONTENT_CHANGE_TYPE_SUBTREE);
        event.setSource(panel);
        parent.requestSendAccessibilityEvent(panel, event);
    }

    /**
     * Handles a completed tap at normalized panel coordinates: updates the Phase 0 mock tree,
     * or schedules a post-interaction refresh in live bridge mode.
     */
    void onPanelTap(float nx, float ny) {
        if (!mockMode) {
            if (refreshDelayed != null) refreshDelayed.accept(TAP_SETTLE_MS);
            return;
        }
        AxSnapshot snap = snapshot;
        if (snap == null) return;
        for (int i = snap.nodes.size() - 1; i >= 0; i--) {
            AxSnapshot.Node n = snap.nodes.get(i);
            if (n.effectiveClickable() && n.containsNormalized(nx, ny)) {
                Runnable update = () -> {
                    mockTapCount++;
                    setSnapshot(AxSnapshot.phase0Mock(mockTapCount));
                };
                if (Looper.myLooper() == Looper.getMainLooper()) update.run();
                else panel.post(update);
                return;
            }
        }
    }

    /** Throttled refresh hook invoked when new guest frames arrive in live mode. */
    void onFrameUpdated() {
        if (mockMode || refreshImmediate == null) return;
        if (SystemClock.uptimeMillis() - lastSnapshotAtMs >= FRAME_REFRESH_MS) {
            refreshImmediate.run();
        }
    }

    @Override
    public AccessibilityNodeInfo createAccessibilityNodeInfo(int virtualViewId) {
        AxSnapshot snap = freshSnapshot();
        if (virtualViewId == HOST_VIEW_ID) {
            if (!mockMode && refreshImmediate != null
                    && (snap == null || SystemClock.uptimeMillis() - lastSnapshotAtMs >= STALE_QUERY_MS)) {
                refreshImmediate.run();
            }
            return createHostNode(snap);
        }
        if (snap == null) return null;
        AxSnapshot.Node node = snap.node(virtualViewId);
        if (node == null || !node.hasArea()) return null;
        return createVirtualNode(snap, node);
    }

    @SuppressWarnings("deprecation")  // AccessibilityNodeInfo.obtain(View) is needed for minSdk 26
    private AccessibilityNodeInfo createHostNode(AxSnapshot snap) {
        AccessibilityNodeInfo host = AccessibilityNodeInfo.obtain(panel);
        panel.onInitializeAccessibilityNodeInfo(host);
        String pkg = panel.getContext().getPackageName();
        host.setPackageName(pkg);
        host.setClassName(PanelView.class.getName());
        host.setVisibleToUser(panel.isShown());
        Rect hostBounds = new Rect();
        host.getBoundsInScreen(hostBounds);
        if (hostBounds.isEmpty() && panel.getWidth() > 0 && panel.getHeight() > 0) {
            int[] loc = new int[2];
            panel.getLocationOnScreen(loc);
            host.setBoundsInScreen(new Rect(loc[0], loc[1], loc[0] + panel.getWidth(), loc[1] + panel.getHeight()));
        }
        if (snap != null) {
            for (int rootId : snap.rootIds) {
                AxSnapshot.Node root = snap.node(rootId);
                if (root != null && projectNodeBounds(root) != null) {
                    host.addChild(panel, rootId);
                }
            }
        }
        return host;
    }

    @SuppressWarnings("deprecation")  // AccessibilityNodeInfo.obtain(View, int) is needed for minSdk 26
    private AccessibilityNodeInfo createVirtualNode(AxSnapshot snap, AxSnapshot.Node node) {
        int[] b = projectNodeBounds(node);
        if (b == null) return null;
        String pkg = panel.getContext().getPackageName();
        AccessibilityNodeInfo info = AccessibilityNodeInfo.obtain(panel, node.id);
        // Fastbot filters out nodes whose packageName differs from the target app package.
        info.setPackageName(pkg);
        info.setClassName(node.androidClassName());
        info.setViewIdResourceName(node.viewIdResourceName(pkg, snap.bundleId));
        info.setSource(panel, node.id);
        info.setParent(panel, node.parentId == 0 ? HOST_VIEW_ID : node.parentId);
        info.setBoundsInScreen(new Rect(b[0], b[1], b[2], b[3]));
        info.setVisibleToUser(panel.isShown());
        info.setEnabled(node.effectiveEnabled());
        info.setClickable(node.effectiveClickable());
        // Keep synthetic full-screen root containers non-scrollable so model-based explorers
        // (Fastbot) prioritize tapping real iOS controls over full-screen edge drags.
        boolean exposeScroll = node.scrollable && node.parentId != 0;
        info.setScrollable(exposeScroll);
        info.setEditable(node.editable);
        info.setFocusable(node.editable || node.effectiveClickable());
        info.setSelected(node.selected);

        String text = node.displayText();
        if (!text.isEmpty()) info.setText(text);
        String desc = node.contentDescription(snap.bundleId, snap.screenTitle);
        if (!desc.isEmpty()) info.setContentDescription(desc);

        if (node.effectiveClickable()) {
            info.addAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_CLICK);
        }
        // Gesture-based explorers inspect info.isScrollable(); omit ACTION_SCROLL_* until
        // performAction implements synthetic drag forwarding for those actions.
        for (int childId : node.children) {
            AxSnapshot.Node child = snap.node(childId);
            if (child != null && projectNodeBounds(child) != null) {
                info.addChild(panel, childId);
            }
        }
        return info;
    }

    private int[] projectNodeBounds(AxSnapshot.Node node) {
        RectF panelRect = new RectF();
        panel.screen(panelRect);
        if (panelRect.width() <= 0f || panelRect.height() <= 0f) {
            // Fall back to view bounds before surfaceChanged/layoutScreen completes.
            int w = panel.getWidth(), h = panel.getHeight();
            if (w <= 0 || h <= 0) return null;
            panelRect.set(0f, 0f, w, h);
        }
        int[] loc = new int[2];
        panel.getLocationOnScreen(loc);
        DisplayMetrics dm = panel.getResources().getDisplayMetrics();
        int maxW = Math.max(dm != null ? dm.widthPixels : 0, loc[0] + panel.getWidth());
        int maxH = Math.max(dm != null ? dm.heightPixels : 0, loc[1] + panel.getHeight());
        return AxSnapshot.projectBounds(
                node.x1, node.y1, node.x2, node.y2,
                panelRect.left, panelRect.top, panelRect.width(), panelRect.height(),
                loc[0], loc[1],
                maxW, maxH);
    }

    @Override
    public List<AccessibilityNodeInfo> findAccessibilityNodeInfosByText(String text, int virtualViewId) {
        AxSnapshot snap = freshSnapshot();
        if (snap == null || text == null || text.isEmpty()) return Collections.emptyList();
        String needle = text.toLowerCase(Locale.ROOT);
        List<AccessibilityNodeInfo> matches = new ArrayList<AccessibilityNodeInfo>();
        for (AxSnapshot.Node n : snap.nodes) {
            if (virtualViewId != HOST_VIEW_ID && n.id != virtualViewId) continue;
            if (n.label.toLowerCase(Locale.ROOT).contains(needle)
                    || n.value.toLowerCase(Locale.ROOT).contains(needle)) {
                AccessibilityNodeInfo info = createVirtualNode(snap, n);
                if (info != null) matches.add(info);
            }
        }
        return matches;
    }

    @Override
    public boolean performAction(int virtualViewId, int action, Bundle arguments) {
        if (virtualViewId == HOST_VIEW_ID) {
            return panel.performAccessibilityAction(action, arguments);
        }
        AxSnapshot snap = freshSnapshot();
        if (snap == null) return false;
        AxSnapshot.Node node = snap.node(virtualViewId);
        if (node == null || !node.effectiveEnabled()) return false;
        if (action == AccessibilityNodeInfo.ACTION_CLICK && node.effectiveClickable()) {
            panel.tapNormalized(node.centerX(), node.centerY());
            return true;
        }
        return false;
    }
}
