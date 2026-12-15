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

    /**
     * Converts visual normalized coordinates (u, v in 0..1 across the currently displayed
     * orientation) into iOS portrait digitizer coordinates matching PanelView.mapToPanel().
     */
    static float[] mapVisualToDigitizer(float u, float v, int quarterTurns) {
        float cu = clamp01(u);
        float cv = clamp01(v);
        switch (quarterTurns & 3) {
            case 1:  return new float[]{1f - cv, cu};
            case 2:  return new float[]{1f - cu, 1f - cv};
            case 3:  return new float[]{cv, 1f - cu};
            default: return new float[]{cu, cv};
        }
    }

    /**
     * Parses a JSON snapshot emitted by {@code guest/axbridge/idroid-axbridge}.
     * Returns {@code null} if the payload is empty or malformed.
     */
    static AxSnapshot parseJson(String json) {
        if (json == null || json.isEmpty()) return null;
        try {
            JsonParser p = new JsonParser(json);
            return p.parseSnapshot();
        } catch (RuntimeException ignored) {
            return null;
        }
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
            String rawIdent = (identifier == null || identifier.isEmpty() || "0".equals(identifier))
                    ? "" : identifier;
            String nodePart;
            if (!rawIdent.isEmpty()) {
                nodePart = sanitizeIdPart(rawIdent, "node_" + id);
            } else if (label != null && !label.isEmpty()) {
                String lbl = sanitizeIdPart(label, "");
                // Keep unique node id suffix so sibling nodes with identical/non-ASCII labels stay distinct.
                nodePart = (lbl.isEmpty() || lbl.replace("_", "").isEmpty())
                        ? "node_" + id : lbl + "_" + id;
            } else {
                nodePart = "node_" + id;
            }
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

    /** Minimal zero-dependency JSON parser for AxSnapshot wire payloads (host-JVM testable). */
    private static final class JsonParser {
        private final String s;
        private final int n;
        private int i;

        JsonParser(String s) {
            this.s = s;
            this.n = s.length();
        }

        AxSnapshot parseSnapshot() {
            skipWs();
            if (!consume('{')) return null;
            long seq = 0L;
            long timestampMs = 0L;
            String bundleId = "";
            String screenTitle = "";
            List<Node> nodes = new ArrayList<Node>();

            skipWs();
            if (!peek('}')) {
                for (;;) {
                    String key = readString();
                    skipWs();
                    expect(':');
                    if ("seq".equals(key)) {
                        seq = readLong();
                    } else if ("timestampMs".equals(key)) {
                        timestampMs = readLong();
                    } else if ("bundleId".equals(key)) {
                        bundleId = readNullableString();
                    } else if ("screenTitle".equals(key)) {
                        screenTitle = readNullableString();
                    } else if ("nodes".equals(key)) {
                        readNodes(nodes);
                    } else {
                        skipValue();
                    }
                    skipWs();
                    if (consume(',')) continue;
                    break;
                }
            }
            expect('}');
            skipWs();
            if (i != n) throw new IllegalArgumentException("trailing JSON");
            return new AxSnapshot(seq, timestampMs, bundleId, screenTitle, nodes);
        }

        private void readNodes(List<Node> out) {
            skipWs();
            if (consumeNull()) return;
            expect('[');
            skipWs();
            if (!peek(']')) {
                for (;;) {
                    Node node = readNode();
                    if (node != null) out.add(node);
                    skipWs();
                    if (consume(',')) continue;
                    break;
                }
            }
            expect(']');
        }

        private Node readNode() {
            skipWs();
            if (consumeNull()) return null;
            expect('{');
            int id = 0;
            int parentId = 0;
            int[] children = new int[0];
            String role = "";
            String identifier = "";
            String label = "";
            String value = "";
            float x1 = 0f, y1 = 0f, x2 = 0f, y2 = 0f;
            boolean clickable = false, scrollable = false, editable = false;
            boolean enabled = true, selected = false, dangerous = false;

            skipWs();
            if (!peek('}')) {
                for (;;) {
                    String key = readString();
                    skipWs();
                    expect(':');
                    if ("id".equals(key)) id = (int) readLong();
                    else if ("parentId".equals(key)) parentId = (int) readLong();
                    else if ("children".equals(key)) children = readIntArray();
                    else if ("role".equals(key)) role = readNullableString();
                    else if ("identifier".equals(key)) identifier = readNullableString();
                    else if ("label".equals(key)) label = readNullableString();
                    else if ("value".equals(key)) value = readNullableString();
                    else if ("rect".equals(key)) {
                        float[] r = readFloatArray4();
                        x1 = r[0]; y1 = r[1]; x2 = r[2]; y2 = r[3];
                    } else if ("clickable".equals(key)) clickable = readBoolean();
                    else if ("scrollable".equals(key)) scrollable = readBoolean();
                    else if ("editable".equals(key)) editable = readBoolean();
                    else if ("enabled".equals(key)) enabled = readBoolean();
                    else if ("selected".equals(key)) selected = readBoolean();
                    else if ("dangerous".equals(key)) dangerous = readBoolean();
                    else skipValue();
                    skipWs();
                    if (consume(',')) continue;
                    break;
                }
            }
            expect('}');
            return new Node(id, parentId, children, role, identifier, label, value,
                    x1, y1, x2, y2, clickable, scrollable, editable, enabled, selected, dangerous);
        }

        private int[] readIntArray() {
            skipWs();
            if (consumeNull()) return new int[0];
            expect('[');
            List<Integer> vals = new ArrayList<Integer>();
            skipWs();
            if (!peek(']')) {
                for (;;) {
                    vals.add((int) readLong());
                    skipWs();
                    if (consume(',')) continue;
                    break;
                }
            }
            expect(']');
            int[] out = new int[vals.size()];
            for (int k = 0; k < vals.size(); k++) out[k] = vals.get(k);
            return out;
        }

        private float[] readFloatArray4() {
            skipWs();
            if (consumeNull()) return new float[4];
            expect('[');
            float[] out = new float[4];
            int idx = 0;
            skipWs();
            if (!peek(']')) {
                for (;;) {
                    float v = (float) readDouble();
                    if (idx < 4) out[idx++] = v;
                    skipWs();
                    if (consume(',')) continue;
                    break;
                }
            }
            expect(']');
            return out;
        }

        private String readNullableString() {
            skipWs();
            if (consumeNull()) return "";
            return readString();
        }

        private String readString() {
            skipWs();
            expect('"');
            StringBuilder sb = new StringBuilder();
            while (i < n) {
                char c = s.charAt(i++);
                if (c == '"') return sb.toString();
                if (c == '\\') {
                    if (i >= n) throw new IllegalArgumentException("unterminated escape");
                    char e = s.charAt(i++);
                    switch (e) {
                        case '"':  sb.append('"'); break;
                        case '\\': sb.append('\\'); break;
                        case '/':  sb.append('/'); break;
                        case 'b':  sb.append('\b'); break;
                        case 'f':  sb.append('\f'); break;
                        case 'n':  sb.append('\n'); break;
                        case 'r':  sb.append('\r'); break;
                        case 't':  sb.append('\t'); break;
                        case 'u':
                            if (i + 4 > n) throw new IllegalArgumentException("bad unicode escape");
                            int cp = Integer.parseInt(s.substring(i, i + 4), 16);
                            sb.append((char) cp);
                            i += 4;
                            break;
                        default:
                            throw new IllegalArgumentException("bad escape: " + e);
                    }
                } else {
                    sb.append(c);
                }
            }
            throw new IllegalArgumentException("unterminated string");
        }

        private long readLong() {
            String tok = readNumberToken();
            if (tok.indexOf('.') >= 0 || tok.indexOf('e') >= 0 || tok.indexOf('E') >= 0) {
                return (long) Double.parseDouble(tok);
            }
            return Long.parseLong(tok);
        }

        private double readDouble() {
            return Double.parseDouble(readNumberToken());
        }

        private String readNumberToken() {
            skipWs();
            int start = i;
            if (i < n && s.charAt(i) == '-') i++;
            while (i < n) {
                char c = s.charAt(i);
                if ((c >= '0' && c <= '9') || c == '.' || c == 'e' || c == 'E' || c == '+' || c == '-') {
                    i++;
                } else {
                    break;
                }
            }
            if (i == start) throw new IllegalArgumentException("expected number at " + start);
            return s.substring(start, i);
        }

        private boolean readBoolean() {
            skipWs();
            if (s.startsWith("true", i)) { i += 4; return true; }
            if (s.startsWith("false", i)) { i += 5; return false; }
            throw new IllegalArgumentException("expected boolean at " + i);
        }

        private boolean consumeNull() {
            if (s.startsWith("null", i)) { i += 4; return true; }
            return false;
        }

        private void skipValue() {
            skipWs();
            if (i >= n) throw new IllegalArgumentException("unexpected EOF");
            char c = s.charAt(i);
            if (c == '"') {
                readString();
            } else if (c == '{') {
                i++;
                skipWs();
                if (!peek('}')) {
                    for (;;) {
                        readString();
                        skipWs();
                        expect(':');
                        skipValue();
                        skipWs();
                        if (consume(',')) continue;
                        break;
                    }
                }
                expect('}');
            } else if (c == '[') {
                i++;
                skipWs();
                if (!peek(']')) {
                    for (;;) {
                        skipValue();
                        skipWs();
                        if (consume(',')) continue;
                        break;
                    }
                }
                expect(']');
            } else if (c == 't' || c == 'f') {
                readBoolean();
            } else if (c == 'n') {
                if (!consumeNull()) throw new IllegalArgumentException("expected null at " + i);
            } else {
                readNumberToken();
            }
        }

        private void skipWs() {
            while (i < n) {
                char c = s.charAt(i);
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') i++;
                else break;
            }
        }

        private boolean peek(char c) {
            return i < n && s.charAt(i) == c;
        }

        private boolean consume(char c) {
            if (i < n && s.charAt(i) == c) { i++; return true; }
            return false;
        }

        private void expect(char c) {
            if (!consume(c)) throw new IllegalArgumentException("expected '" + c + "' at " + i);
        }
    }
}
