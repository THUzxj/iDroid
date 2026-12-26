// SPDX-License-Identifier: GPL-3.0-or-later
package dev.idroid.panel;

enum Device {
    PHONE;
    final String model = "iPhone14,7";
    final String[] members = {"Firmware/all_flash/tree.im4p", "app.dmg", "os.dmg.aea", "system.dmg.aea"};
    final long[] installWeights = {1, 1, 1, 1, 1};

    static Device current(android.content.Context c) { return PHONE; }
    String deviceTree() { return "tree.im4p"; }
}
