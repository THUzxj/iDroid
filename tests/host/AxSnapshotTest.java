// SPDX-License-Identifier: GPL-3.0-or-later

package dev.idroid.panel;

import java.util.Arrays;
import java.util.Collections;

public final class AxSnapshotTest {
    private static void check(boolean ok, String msg) {
        if (!ok) throw new AssertionError(msg);
    }

    public static void main(String[] args) {
        // 1. Phase 0 mock snapshot structure and dynamic tap updates
        AxSnapshot s0 = AxSnapshot.phase0Mock(0);
        check("com.apple.mobileslideshow".equals(s0.bundleId), "bundleId");
        check(s0.rootIds.size() == 1 && s0.rootIds.get(0) == 1, "single root");
        check(s0.nodes.size() == 4, "node count");

        AxSnapshot.Node root = s0.node(1);
        AxSnapshot.Node edit = s0.node(2);
        AxSnapshot.Node filters = s0.node(3);
        AxSnapshot.Node erase = s0.node(4);
        check(root != null && edit != null && filters != null && erase != null, "all nodes present");
        check("android.widget.ScrollView".equals(root.androidClassName()), "root class");
        check("android.widget.Button".equals(edit.androidClassName()), "edit class");
        check("Edit".equals(edit.displayText()), "initial edit text");
        check(edit.effectiveEnabled() && edit.effectiveClickable(), "edit clickable");
        check(filters.effectiveEnabled() && filters.effectiveClickable(), "filters clickable");
        check(!erase.effectiveEnabled() && !erase.effectiveClickable(), "dangerous node disabled");
        check("dev.idroid.panel:id/com_apple_mobileslideshow__Edit"
                .equals(edit.viewIdResourceName("dev.idroid.panel", s0.bundleId)), "resource id");
        check("com.apple.mobileslideshow / Photos (Mock)"
                .equals(root.contentDescription(s0.bundleId, s0.screenTitle)), "root contentDescription");

        AxSnapshot s1 = AxSnapshot.phase0Mock(1);
        check("Edit (1)".equals(s1.node(2).displayText()), "updated edit text");
        check(s0.structureHash() != s1.structureHash(), "hash changes on tap");
        check(s0.structureHash() == AxSnapshot.phase0Mock(0).structureHash(), "hash deterministic");

        // 2. Role mapping priority and text/value rules
        AxSnapshot.Node search = new AxSnapshot.Node(10, 0, null, AxSnapshot.ROLE_SEARCHFIELD,
                "SearchBar", "Search", "cats", 0.1f, 0.1f, 0.9f, 0.2f,
                true, false, true, true, false, false);
        check("android.widget.EditText".equals(search.androidClassName()), "searchfield class");
        check("cats".equals(search.displayText()), "editable prefers value");

        AxSnapshot.Node toggle = new AxSnapshot.Node(11, 0, null, AxSnapshot.ROLE_SWITCH,
                "", "Wi-Fi", "On", 0.1f, 0.2f, 0.9f, 0.3f,
                true, false, false, true, false, false);
        check("android.widget.Switch".equals(toggle.androidClassName()), "switch class");
        check("dev.idroid.panel:id/com_apple_Preferences__Wi_Fi_11"
                .equals(toggle.viewIdResourceName("dev.idroid.panel", "com.apple.Preferences")), "fallback label id");

        AxSnapshot.Node label = new AxSnapshot.Node(12, 0, null, AxSnapshot.ROLE_TEXT,
                "Title", "Settings", "", 0.0f, 0.0f, 0.5f, 0.1f,
                false, false, false, true, false, false);
        check("android.widget.TextView".equals(label.androidClassName()), "text class");

        // 3. Dangerous keyword filtering even when dangerous flag is false
        for (String bad : Arrays.asList("Erase All Content and Settings", "Sign Out", "删除 App", "还原所有设置")) {
            AxSnapshot.Node n = new AxSnapshot.Node(20, 0, null, AxSnapshot.ROLE_BUTTON,
                    "btn", bad, "", 0.1f, 0.1f, 0.5f, 0.2f,
                    true, false, false, true, false, false);
            check(n.isDangerous(), "keyword dangerous: " + bad);
            check(!n.effectiveClickable() && !n.effectiveEnabled(), "keyword blocked: " + bad);
        }

        // 4. Coordinate projection (letterboxed panel + view offset + clamping)
        int[] b = AxSnapshot.projectBounds(
                0.5f, 0.25f, 1.0f, 0.75f,
                40f, 100f, 1000f, 2000f,
                10, 20,
                1080, 2400);
        check(b != null, "valid bounds");
        check(b[0] == 550 && b[1] == 620 && b[2] == 1050 && b[3] == 1620,
                "projected bounds: " + Arrays.toString(b));

        // Clamping to display size
        int[] clamped = AxSnapshot.projectBounds(
                0.0f, 0.0f, 1.0f, 1.0f,
                -50f, -20f, 1200f, 2500f,
                0, 0,
                1080, 2400);
        check(clamped != null && clamped[0] == 0 && clamped[1] == 0
                && clamped[2] == 1080 && clamped[3] == 2400, "clamped bounds");

        // Zero-area or off-screen rect rejected
        check(AxSnapshot.projectBounds(0.5f, 0.5f, 0.5f, 0.8f, 0f, 0f, 1000f, 2000f, 0, 0, 1080, 2400) == null,
                "zero-width rejected");
        check(AxSnapshot.projectBounds(0.0f, 0.0f, 1.0f, 1.0f, 0f, 0f, 0f, 2000f, 0, 0, 1080, 2400) == null,
                "zero panel width rejected");

        // Duplicate / invalid IDs ignored safely
        AxSnapshot dup = new AxSnapshot(1, 0, "com.example.app", "", Collections.singletonList(
                new AxSnapshot.Node(0, 0, null, AxSnapshot.ROLE_BUTTON, "bad", "bad", "",
                        0f, 0f, 1f, 1f, true, false, false, true, false, false)));
        check(dup.nodes.isEmpty(), "non-positive id skipped");

        // 5. Rotation mapping (visual 0..1 -> portrait digitizer 0..1)
        float[] r0 = AxSnapshot.mapVisualToDigitizer(0.2f, 0.8f, 0);
        check(Math.abs(r0[0] - 0.2f) < 1e-5f && Math.abs(r0[1] - 0.8f) < 1e-5f, "rot 0");
        float[] r1 = AxSnapshot.mapVisualToDigitizer(0.2f, 0.8f, 1);
        check(Math.abs(r1[0] - 0.2f) < 1e-5f && Math.abs(r1[1] - 0.2f) < 1e-5f, "rot 90");
        float[] r2 = AxSnapshot.mapVisualToDigitizer(0.2f, 0.8f, 2);
        check(Math.abs(r2[0] - 0.8f) < 1e-5f && Math.abs(r2[1] - 0.2f) < 1e-5f, "rot 180");
        float[] r3 = AxSnapshot.mapVisualToDigitizer(0.2f, 0.8f, 3);
        check(Math.abs(r3[0] - 0.8f) < 1e-5f && Math.abs(r3[1] - 0.8f) < 1e-5f, "rot 270");

        // 6. Wire JSON parsing (matching guest/axbridge/idroid-axbridge.c output)
        String wireJson = "{\"seq\":7,\"timestampMs\":1797318362858,\"pid\":167,\"screen\":[390.0,844.0],"
                + "\"bundleId\":\"com.apple.Preferences\",\"screenTitle\":\"\\u8bbe\\u7f6e\","
                + "\"nodes\":["
                + "{\"id\":1,\"parentId\":0,\"children\":[2,3],\"role\":\"container\",\"identifier\":\"com.apple.Preferences\","
                + "\"label\":\"\",\"value\":\"\",\"rect\":[0.0,0.0,1.0,1.0],"
                + "\"clickable\":false,\"scrollable\":true,\"editable\":false,\"enabled\":true,\"selected\":false,\"dangerous\":false},"
                + "{\"id\":2,\"parentId\":1,\"children\":[],\"role\":\"button\",\"identifier\":\"WiFi\","
                + "\"label\":\"Wi-Fi\\n\\\"HKU\\\"\",\"value\":\"On\",\"rect\":[0.041,0.4119,0.959,0.4787],"
                + "\"clickable\":true,\"scrollable\":false,\"editable\":false,\"enabled\":true,\"selected\":false,\"dangerous\":false},"
                + "{\"id\":3,\"parentId\":1,\"children\":[],\"role\":\"button\",\"identifier\":\"Reset\","
                + "\"label\":\"Erase All Content\",\"value\":\"\",\"rect\":[0.041,0.5,0.959,0.56],"
                + "\"clickable\":true,\"scrollable\":false,\"editable\":false,\"enabled\":true,\"selected\":false,\"dangerous\":false}"
                + "]}\n";
        AxSnapshot parsed = AxSnapshot.parseJson(wireJson);
        check(parsed != null, "parsed non-null");
        check(parsed.seq == 7L && parsed.timestampMs == 1797318362858L, "seq/timestamp");
        check("com.apple.Preferences".equals(parsed.bundleId), "parsed bundleId");
        check("设置".equals(parsed.screenTitle), "unicode escape title");
        check(parsed.nodes.size() == 3 && parsed.rootIds.size() == 1 && parsed.rootIds.get(0) == 1, "parsed tree");
        AxSnapshot.Node wifi = parsed.node(2);
        check(wifi != null && "Wi-Fi\n\"HKU\"".equals(wifi.label) && wifi.effectiveClickable(), "escaped wifi label");
        check(Math.abs(wifi.x1 - 0.041f) < 1e-4f && Math.abs(wifi.y2 - 0.4787f) < 1e-4f, "parsed rect");
        AxSnapshot.Node reset = parsed.node(3);
        check(reset != null && reset.isDangerous() && !reset.effectiveClickable() && !reset.effectiveEnabled(),
                "parsed dangerous node blocked");

        // Malformed inputs fail cleanly without throwing
        check(AxSnapshot.parseJson(null) == null, "null json");
        check(AxSnapshot.parseJson("") == null, "empty json");
        check(AxSnapshot.parseJson("{bad") == null, "truncated json");
        check(AxSnapshot.parseJson("{\"seq\":1} trailing") == null, "trailing json");

        // 7. Literal "0" AX identifier fallback produces unique per-node resource IDs
        AxSnapshot.Node zeroAscii = new AxSnapshot.Node(12, 1, null, AxSnapshot.ROLE_BUTTON,
                "0", "Safari", "", 0.1f, 0.8f, 0.25f, 0.9f,
                true, false, false, true, false, false);
        AxSnapshot.Node zeroCjk = new AxSnapshot.Node(13, 1, null, AxSnapshot.ROLE_BUTTON,
                "0", "设置", "", 0.3f, 0.8f, 0.45f, 0.9f,
                true, false, false, true, false, false);
        String ridAscii = zeroAscii.viewIdResourceName("dev.idroid.panel", "com.apple.springboard");
        String ridCjk = zeroCjk.viewIdResourceName("dev.idroid.panel", "com.apple.springboard");
        check("dev.idroid.panel:id/com_apple_springboard__Safari_12".equals(ridAscii), "zero ident ascii: " + ridAscii);
        check("dev.idroid.panel:id/com_apple_springboard__node_13".equals(ridCjk), "zero ident cjk: " + ridCjk);
        check(!ridAscii.equals(ridCjk), "distinct ids for siblings with identifier=0");

        System.out.println("AxSnapshot OK");
    }
}
