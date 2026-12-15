// SPDX-License-Identifier: GPL-3.0-or-later

package dev.idroid.panel;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * Immutable snapshot of an iOS Accessibility (AX) tree, normalized to 0..1 panel coordinates,
 * together with pure-Java mapping helpers used by {@link PanelAccessibilityProvider}.
 *
 * Kept free of Android framework types so mapping, dangerous-widget filtering, and coordinate
 * projection can be tested directly in host JVM unit tests.
 */
final class AxSnapshot {
    static final String ROLE_CONTAINER = "container";
    static final String ROLE_BUTTON = "button";
    static final String ROLE_TEXTFIELD = "textfield";
    static final String ROLE_SEARCHFIELD = "searchfield";
    static final String ROLE_SCROLL = "scroll";
    static final String ROLE_SWITCH = "switch";
    static final String ROLE_TEXT = "text";
    static final String ROLE_LINK = "link";
    static final String ROLE_TAB = "tab";

    private static final String[] DANGEROUS_KEYWORDS = {
            "抹掉所有内容",
            "还原所有设置",
            "退出登录",
            "删除 app",
            "删除app",
            "erase all content",
            "reset all settings",
            "sign out",
            "delete app",
            "remove app"
    };

    final long seq;
    final long timestampMs;
    final String bundleId;
    final String screenTitle;
    final List<Node> nodes;
    final List<Integer> rootIds;
    private final Map<Integer, Node> byId;
    private final long hash;

    AxSnapshot(long seq, long timestampMs, String bundleId, String screenTitle, List<Node> nodes) {
        this.seq = seq;
        this.timestampMs = timestampMs;
        this.bundleId = bundleId == null ? "" : bundleId;
        this.screenTitle = screenTitle == null ? "" : screenTitle;
        List<Node> copy = new ArrayList<Node>(nodes == null ? 0 : nodes.size());
        List<Integer> roots = new ArrayList<Integer>();
        Map<Integer, Node> index = new HashMap<Integer, Node>();
        if (nodes != null) {
            for (Node n : nodes) {
                if (n == null || n.id <= 0 || index.containsKey(n.id)) continue;
                copy.add(n);
                index.put(n.id, n);
                if (n.parentId == 0) roots.add(n.id);
            }
        }
        this.nodes = Collections.unmodifiableList(copy);
        this.rootIds = Collections.unmodifiableList(roots);
        this.byId = index;
        this.hash = computeHash(this.bundleId, this.screenTitle, copy);
    }

    Node node(int id) {
        return byId.get(id);
    }

    long structureHash() {
        return hash;
    }

    /**
     * Phase 0 mock snapshot for end-to-end validation of Android AccessibilityNodeProvider,
     * {@code adb shell uiautomator dump}, Fastbot, and DroidBot before guest AX capture is wired.
     */
    static AxSnapshot phase0Mock(int tapCount) {
        int count = Math.max(0, tapCount);
        String editLabel = count > 0 ? "Edit (" + count + ")" : "Edit";
        List<Node> list = Arrays.asList(
                new Node(1, 0, new int[]{2, 3, 4}, ROLE_CONTAINER, "PhotosRoot", "", "",
                        0.0f, 0.0f, 1.0f, 1.0f, false, true, false, true, false, false),
                new Node(2, 1, new int[0], ROLE_BUTTON, "Edit", editLabel, "",
                        0.72f, 0.08f, 0.94f, 0.14f, true, false, false, true, count > 0, false),
                new Node(3, 1, new int[0], ROLE_BUTTON, "Filters", "Filters", "",
                        0.10f, 0.80f, 0.45f, 0.88f, true, false, false, true, false, false),
                new Node(4, 1, new int[0], ROLE_BUTTON, "EraseAll", "抹掉所有内容", "",
                        0.55f, 0.80f, 0.90f, 0.88f, true, false, false, true, false, true)
        );
        return new AxSnapshot(count + 1L, 0L, "com.apple.mobileslideshow", "Photos (Mock)", list);
    }

    /**
     * Projects normalized panel coordinates (0..1) into Android absolute screen pixel bounds
     * {@code [left, top, right, bottom]}, clamped to the display bounds. Returns {@code null}
     * if the resulting rectangle has no positive area.
     */
    static int[] projectBounds(
            float x1, float y1, float x2, float y2,
            float panelLeft, float panelTop, float panelWidth, float panelHeight,
            int viewLocX, int viewLocY,
            int displayWidth, int displayHeight) {
        if (panelWidth <= 0f || panelHeight <= 0f || x2 <= x1 || y2 <= y1) return null;
        int left = viewLocX + Math.round(panelLeft + clamp01(x1) * panelWidth);
        int top = viewLocY + Math.round(panelTop + clamp01(y1) * panelHeight);
        int right = viewLocX + Math.round(panelLeft + clamp01(x2) * panelWidth);
        int bottom = viewLocY + Math.round(panelTop + clamp01(y2) * panelHeight);
        if (displayWidth > 0) {
            left = Math.max(0, Math.min(displayWidth, left));
            right = Math.max(0, Math.min(displayWidth, right));
        }
        if (displayHeight > 0) {
            top = Math.max(0, Math.min(displayHeight, top));
            bottom = Math.max(0, Math.min(displayHeight, bottom));
        }
        if (right <= left || bottom <= top) return null;
        return new int[]{left, top, right, bottom};
    }

    static boolean isDangerousText(String text) {
        if (text == null || text.isEmpty()) return false;
        String lower = text.toLowerCase(Locale.ROOT).trim();
        for (String kw : DANGEROUS_KEYWORDS) {
            if (lower.contains(kw)) return true;
        }
        return false;
    }

    static String sanitizeIdPart(String raw, String fallback) {
        if (raw == null || raw.isEmpty()) return fallback;
        StringBuilder sb = new StringBuilder(raw.length());
        for (int i = 0; i < raw.length(); i++) {
            char c = raw.charAt(i);
            if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')
                    || (c >= '0' && c <= '9') || c == '_') {
                sb.append(c);
            } else {
                sb.append('_');
            }
        }
        return sb.length() == 0 ? fallback : sb.toString();
    }

    private static float clamp01(float v) {
        if (Float.isNaN(v)) return 0f;
        return Math.max(0f, Math.min(1f, v));
    }

    private static long computeHash(String bundleId, String screenTitle, List<Node> nodes) {
        long h = 1125899906842597L;
        h = mix(h, bundleId);
        h = mix(h, screenTitle);
        for (Node n : nodes) {
            h = 31L * h + n.id;
            h = 31L * h + n.parentId;
            h = mix(h, n.role);
            h = mix(h, n.identifier);
            h = mix(h, n.label);
            h = mix(h, n.value);
            h = 31L * h + Math.round(n.x1 * 1000f);
            h = 31L * h + Math.round(n.y1 * 1000f);
            h = 31L * h + Math.round(n.x2 * 1000f);
            h = 31L * h + Math.round(n.y2 * 1000f);
            int flags = (n.effectiveClickable() ? 1 : 0)
                    | (n.scrollable ? 2 : 0)
                    | (n.editable ? 4 : 0)
                    | (n.effectiveEnabled() ? 8 : 0)
                    | (n.selected ? 16 : 0);
            h = 31L * h + flags;
        }
        return h;
    }

    private static long mix(long h, String s) {
        h = 31L * h + (s == null ? 0 : s.hashCode());
        return h;
    }

    static final class Node {
        final int id;
        final int parentId;
        final int[] children;
        final String role;
        final String identifier;
        final String label;
        final String value;
        final float x1, y1, x2, y2;
        final boolean clickable;
        final boolean scrollable;
        final boolean editable;
        final boolean enabled;
        final boolean selected;
        final boolean dangerous;

        Node(
                int id, int parentId, int[] children,
                String role, String identifier, String label, String value,
                float x1, float y1, float x2, float y2,
                boolean clickable, boolean scrollable, boolean editable,
                boolean enabled, boolean selected, boolean dangerous) {
            this.id = id;
            this.parentId = parentId;
            this.children = children == null ? new int[0] : Arrays.copyOf(children, children.length);
            this.role = role == null ? "" : role;
            this.identifier = identifier == null ? "" : identifier;
            this.label = label == null ? "" : label;
            this.value = value == null ? "" : value;
            this.x1 = clamp01(x1);
            this.y1 = clamp01(y1);
            this.x2 = clamp01(x2);
            this.y2 = clamp01(y2);
            this.clickable = clickable;
            this.scrollable = scrollable;
            this.editable = editable;
            this.enabled = enabled;
            this.selected = selected;
            this.dangerous = dangerous;
        }

        boolean isDangerous() {
            return dangerous
                    || isDangerousText(label)
                    || isDangerousText(value)
                    || isDangerousText(identifier);
        }

        boolean effectiveEnabled() {
            return enabled && !isDangerous();
        }

        boolean effectiveClickable() {
            return clickable && enabled && !isDangerous();
        }

        boolean hasArea() {
            return x2 > x1 && y2 > y1;
        }

        boolean containsNormalized(float nx, float ny) {
            return nx >= x1 && nx <= x2 && ny >= y1 && ny <= y2;
        }

        float centerX() {
            return (x1 + x2) * 0.5f;
        }

        float centerY() {
            return (y1 + y2) * 0.5f;
        }

        String androidClassName() {
            String r = role.toLowerCase(Locale.ROOT);
            if (editable || ROLE_TEXTFIELD.equals(r) || ROLE_SEARCHFIELD.equals(r)) {
                return "android.widget.EditText";
            }
            if (ROLE_SWITCH.equals(r)) {
                return "android.widget.Switch";
            }
            if (ROLE_BUTTON.equals(r) || ROLE_LINK.equals(r) || ROLE_TAB.equals(r)) {
                return "android.widget.Button";
            }
            if (scrollable || ROLE_SCROLL.equals(r)) {
                return "android.widget.ScrollView";
            }
            if (ROLE_TEXT.equals(r)) {
                return "android.widget.TextView";
            }
            return "android.view.View";
        }

        /**
         * Embeds the iOS bundleId into the Android resource ID so single-Activity tools
         * (Fastbot / DroidBot) can distinguish pages across different iOS apps.
         */
        String viewIdResourceName(String androidPackage, String bundleId) {
            String pkg = (androidPackage == null || androidPackage.isEmpty())
                    ? "dev.idroid.panel" : androidPackage;
            String bundlePart = sanitizeIdPart(bundleId, "ios");
            String nodePart = sanitizeIdPart(identifier, "node_" + id);
            return pkg + ":id/" + bundlePart + "__" + nodePart;
        }

        String displayText() {
            if (editable) {
                return !value.isEmpty() ? value : label;
            }
            return !label.isEmpty() ? label : value;
        }

        String contentDescription(String bundleId, String screenTitle) {
            if (!label.isEmpty()) return label;
            if (!value.isEmpty()) return value;
            if (parentId == 0) {
                if (!screenTitle.isEmpty() && !bundleId.isEmpty()) {
                    return bundleId + " / " + screenTitle;
                }
                if (!screenTitle.isEmpty()) return screenTitle;
                if (!bundleId.isEmpty()) return bundleId;
            }
            return "";
        }
    }
}
