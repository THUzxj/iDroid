#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later

"""Clean-room ad-hoc Mach-O code signer with XML entitlements for Linux cross-builds.

Appends or replaces an LC_CODE_SIGNATURE SuperBlob (CodeDirectory v0x20400 + SHA-256 page
hashes + XML entitlements blob 0xFADE7171) on a 64-bit arm64 Mach-O executable, matching
what iOS dyld and kernel/codesign.cpp expect.

Wire-format constants (magic numbers, load-command IDs, slot types) follow XNU's public
mach-o/loader.h and osfmk/kern/cs_blobs.h specifications.
"""

import hashlib
import plistlib
import struct
import sys

MH_MAGIC_64 = 0xFEEDFACF
LC_SEGMENT_64 = 0x19
LC_CODE_SIGNATURE = 0x1D

CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0
CSMAGIC_CODEDIRECTORY = 0xFADE0C02
CSMAGIC_EMBEDDED_ENTITLEMENTS = 0xFADE7171
CSMAGIC_EMBEDDED_DER_ENTITLEMENTS = 0xFADE7172
CSSLOT_CODEDIRECTORY = 0
CSSLOT_ENTITLEMENTS = 5
CSSLOT_DER_ENTITLEMENTS = 7
CS_VERSION = 0x20400
CS_ADHOC = 0x2
CS_HASHTYPE_SHA256 = 2
CS_HASH_SIZE = 32
CS_PAGE_LOG2 = 14
CS_PAGE_SIZE = 1 << CS_PAGE_LOG2
CS_EXECSEG_MAIN_BINARY = 1


def align16(v: int) -> int:
    return (v + 15) & ~15


def align_page(v: int) -> int:
    return (v + CS_PAGE_SIZE - 1) & ~(CS_PAGE_SIZE - 1)


def der_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    out = bytearray()
    while n:
        out.append(n & 0xFF)
        n >>= 8
    out.reverse()
    return bytes([0x80 | len(out)]) + bytes(out)


def der_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + der_len(len(body)) + body


def der_encode_value(val) -> bytes:
    if isinstance(val, bool):
        return der_tlv(0x01, b"\xff" if val else b"\x00")
    if isinstance(val, int):
        if val == 0:
            return der_tlv(0x02, b"\x00")
        b = val.to_bytes((val.bit_length() + 8) // 8, "big", signed=True)
        return der_tlv(0x02, b)
    if isinstance(val, str):
        return der_tlv(0x0C, val.encode("utf-8"))
    if isinstance(val, list):
        return der_tlv(0x30, b"".join(der_encode_value(x) for x in val))
    if isinstance(val, dict):
        items = [
            der_tlv(0x30, der_tlv(0x0C, k.encode("utf-8")) + der_encode_value(val[k]))
            for k in sorted(val.keys())
        ]
        return der_tlv(0xB0, b"".join(items))
    raise SystemExit(f"unsupported entitlement value type: {type(val)}")


def encode_der_entitlements(ent_xml: bytes) -> bytes:
    # CoreEntitlements DER schema: [APPLICATION 16] (0x70) { INTEGER(1), SET { SEQUENCE(UTF8String, val)... } }
    doc = plistlib.loads(ent_xml)
    body = der_tlv(0x02, b"\x01") + der_encode_value(doc)
    payload = der_tlv(0x70, body)
    return struct.pack(">2I", CSMAGIC_EMBEDDED_DER_ENTITLEMENTS, 8 + len(payload)) + payload


def sign_macho(bin_path: str, ident: str, ent_path: str | None) -> None:
    data = bytearray(open(bin_path, "rb").read())
    magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, reserved = struct.unpack_from(
        "<8I", data, 0
    )
    if magic != MH_MAGIC_64:
        raise SystemExit(f"{bin_path}: not a 64-bit Mach-O")

    off = 32
    linkedit_off = None
    text_seg = None
    codesig_off = None
    codesig_dataoff = None

    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<2I", data, off)
        if cmd == LC_SEGMENT_64:
            segname = bytes(data[off + 8 : off + 24]).split(b"\0", 1)[0]
            vmaddr, vmsize, fileoff, filesize = struct.unpack_from("<4Q", data, off + 24)
            if segname == b"__TEXT":
                text_seg = (fileoff, filesize)
            elif segname == b"__LINKEDIT":
                linkedit_off = (off, vmaddr, vmsize, fileoff, filesize)
        elif cmd == LC_CODE_SIGNATURE:
            codesig_off = off
            codesig_dataoff, _ = struct.unpack_from("<2I", data, off + 8)
        off += cmdsize

    if linkedit_off is None or text_seg is None:
        raise SystemExit(f"{bin_path}: missing __TEXT or __LINKEDIT segment")

    # Trim any prior signature payload so we can rewrite cleanly.
    if codesig_off is not None and codesig_dataoff is not None and codesig_dataoff <= len(data):
        code_limit = codesig_dataoff
        del data[code_limit:]
    else:
        code_limit = align16(len(data))
        if len(data) < code_limit:
            data.extend(b"\0" * (code_limit - len(data)))

    ent_blob = b""
    der_blob = b""
    if ent_path:
        ent_xml = open(ent_path, "rb").read()
        ent_blob = struct.pack(">2I", CSMAGIC_EMBEDDED_ENTITLEMENTS, 8 + len(ent_xml)) + ent_xml
        der_blob = encode_der_entitlements(ent_xml)

    ident_bytes = ident.encode("utf-8") + b"\0"
    n_special_slots = CSSLOT_DER_ENTITLEMENTS if der_blob else (CSSLOT_ENTITLEMENTS if ent_blob else 0)
    n_code_slots = (code_limit + CS_PAGE_SIZE - 1) // CS_PAGE_SIZE
    cd_header_size = 88
    ident_offset = cd_header_size
    hash_offset = ident_offset + len(ident_bytes) + n_special_slots * CS_HASH_SIZE
    cd_size = hash_offset + n_code_slots * CS_HASH_SIZE

    n_blobs = 1 + (1 if ent_blob else 0) + (1 if der_blob else 0)
    sb_header_size = 12 + n_blobs * 8
    cd_blob_off = sb_header_size
    ent_blob_off = cd_blob_off + cd_size
    der_blob_off = ent_blob_off + len(ent_blob)
    total_sig_size = der_blob_off + len(der_blob)

    # Update Mach-O load commands BEFORE hashing pages!
    if codesig_off is None:
        # Insert LC_CODE_SIGNATURE if absent.
        if 32 + sizeofcmds + 16 > text_seg[1]:
            raise SystemExit(f"{bin_path}: no header padding for LC_CODE_SIGNATURE")
        codesig_off = 32 + sizeofcmds
        ncmds += 1
        sizeofcmds += 16
        struct.pack_into("<2I", data, 16, ncmds, sizeofcmds)
    struct.pack_into("<4I", data, codesig_off, LC_CODE_SIGNATURE, 16, code_limit, total_sig_size)

    le_cmd_off, le_vmaddr, le_vmsize, le_fileoff, _ = linkedit_off
    new_le_filesize = (code_limit + total_sig_size) - le_fileoff
    new_le_vmsize = max(le_vmsize, align_page(new_le_filesize))
    struct.pack_into("<4Q", data, le_cmd_off + 24, le_vmaddr, new_le_vmsize, le_fileoff, new_le_filesize)

    # Compute SHA-256 page hashes over the updated binary up to code_limit.
    code_hashes = bytearray()
    for page_off in range(0, code_limit, CS_PAGE_SIZE):
        chunk = data[page_off : min(page_off + CS_PAGE_SIZE, code_limit)]
        code_hashes.extend(hashlib.sha256(chunk).digest())

    # Special slots are stored in reverse order: slot -N .. slot -1 immediately before hash_offset.
    special_hashes = bytearray()
    if n_special_slots:
        for slot in range(n_special_slots, 0, -1):
            if slot == CSSLOT_DER_ENTITLEMENTS and der_blob:
                special_hashes.extend(hashlib.sha256(der_blob).digest())
            elif slot == CSSLOT_ENTITLEMENTS and ent_blob:
                special_hashes.extend(hashlib.sha256(ent_blob).digest())
            else:
                special_hashes.extend(b"\0" * CS_HASH_SIZE)

    # Exact 88-byte CodeDirectory v0x20400 header matching guest/installer/adhoc_sign.h:
    # 0..35: magic, length, version, flags, hashOffset, identOffset, nSpecialSlots, nCodeSlots, codeLimit
    # 36..39: hashSize, hashType, platform, pageSize
    # 40..55: spare2, scatterOffset, teamOffset, spare3
    # 56..87: codeLimit64, execSegBase, execSegLimit, execSegFlags
    cd_header = struct.pack(
        ">9I4B4I4Q",
        CSMAGIC_CODEDIRECTORY,
        cd_size,
        CS_VERSION,
        CS_ADHOC,
        hash_offset,
        ident_offset,
        n_special_slots,
        n_code_slots,
        code_limit,
        CS_HASH_SIZE,
        CS_HASHTYPE_SHA256,
        0,
        CS_PAGE_LOG2,
        0,
        0,
        0,
        0,
        0,
        text_seg[0],
        text_seg[1],
        CS_EXECSEG_MAIN_BINARY,
    )
    assert len(cd_header) == cd_header_size

    sb = bytearray(struct.pack(">3I", CSMAGIC_EMBEDDED_SIGNATURE, total_sig_size, n_blobs))
    sb.extend(struct.pack(">2I", CSSLOT_CODEDIRECTORY, cd_blob_off))
    if ent_blob:
        sb.extend(struct.pack(">2I", CSSLOT_ENTITLEMENTS, ent_blob_off))
    if der_blob:
        sb.extend(struct.pack(">2I", CSSLOT_DER_ENTITLEMENTS, der_blob_off))
    sb.extend(cd_header)
    sb.extend(ident_bytes)
    sb.extend(special_hashes)
    sb.extend(code_hashes)
    sb.extend(ent_blob)
    sb.extend(der_blob)
    assert len(sb) == total_sig_size

    data.extend(sb)
    with open(bin_path, "wb") as f:
        f.write(data)


if __name__ == "__main__":
    if len(sys.argv) < 3 or len(sys.argv) > 4:
        raise SystemExit("usage: sign_entitlements.py BINARY IDENT [ENTITLEMENTS.PLIST]")
    sign_macho(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else None)
