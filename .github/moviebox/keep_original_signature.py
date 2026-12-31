#!/usr/bin/env python3
"""Copy the APK Signing Block (v2/v3) from a stock APK into a patched, unsigned APK.

usage: keep_original_signature.py <stock.apk|.apkm|.xapk|.apks> <patched-unsigned.apk> <out.apk>
"""
import hashlib
import io
import struct
import sys
import zipfile

MAGIC = b"APK Sig Block 42"
SCHEMES = {0x7109871a: "v2", 0xf05368c0: "v3", 0x1b93ad61: "v3.1"}


def locate(d):
    eocd = d.rfind(b"PK\x05\x06", max(0, len(d) - 65557))
    if eocd < 0:
        sys.exit("not a zip file")
    cd = struct.unpack_from("<I", d, eocd + 16)[0]
    z64 = None
    if cd == 0xFFFFFFFF:
        loc = d.rfind(b"PK\x06\x07", 0, eocd)
        z64 = struct.unpack_from("<Q", d, loc + 8)[0]
        cd = struct.unpack_from("<Q", d, z64 + 48)[0]
    start = cd
    if d[cd - 16:cd] == MAGIC:
        size = struct.unpack_from("<Q", d, cd - 24)[0]
        start = cd - size - 8
    return start, cd, eocd, z64


def base_apk(path):
    d = open(path, "rb").read()
    if path.endswith(".apk"):
        return d
    with zipfile.ZipFile(io.BytesIO(d)) as z:
        apks = [i for i in z.infolist() if i.filename.endswith(".apk")]
        base = [i for i in apks if i.filename.split("/")[-1] == "base.apk"]
        main = base[0] if base else max(apks, key=lambda i: i.file_size)
        return z.read(main)


def u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def lp(b, o):
    n = u32(b, o)
    return b[o + 4:o + 4 + n], o + 4 + n


def pairs_of(d):
    start, cd, _, _ = locate(d)
    if start == cd:
        return {}
    out = {}
    off = start + 8
    end = cd - 24
    while off < end:
        ln = struct.unpack_from("<Q", d, off)[0]
        off += 8
        pid = u32(d, off)
        out[pid] = d[off + 4:off + ln]
        off += ln
    return out


def signer_cert(value):
    """First signer's X.509 certificate of a v2/v3/v3.1 scheme block."""
    seq, _ = lp(value, 0)
    signer, _ = lp(seq, 0)
    signed, _ = lp(signer, 0)
    _, o = lp(signed, 0)          # digests
    certs, _ = lp(signed, o)
    cert, _ = lp(certs, 0)
    return cert


def verify(out, stock_block):
    # Structural guard: the output must carry the stock block unchanged and at least one
    # v2/v3/v3.1 scheme with parseable signer certificate. The digest cannot match the
    # modified contents (that is how "original signature" APKs work), so failure here means
    # the block was misplaced or the stock APK switched to a scheme we cannot carry.
    d = open(out, "rb").read()
    start, cd, _, _ = locate(d)
    if d[start:cd] != stock_block:
        sys.exit("verification failed: the APK Signing Block in the output differs from the stock APK")
    pairs = pairs_of(d)
    certs = []
    for pid, name in SCHEMES.items():
        if pid in pairs:
            certs.append((name, signer_cert(pairs[pid])))
    if not certs:
        sys.exit("verification failed: no v2/v3/v3.1 signature scheme in the output")
    for name, cert in certs:
        print(f"signature {name}: verifier cert sha256={hashlib.sha256(cert).hexdigest()}")
    print("signature block verified: copied unchanged from the stock APK; contents digest "
          "mismatch is expected (installing needs signature verification disabled, e.g. CorePatch)")


def main():
    stock, patched, out = sys.argv[1:4]
    s = base_apk(stock)
    s_start, s_cd, _, _ = locate(s)
    if s_start == s_cd:
        sys.exit("stock APK has no v2/v3 signing block")
    block = s[s_start:s_cd]

    p = open(patched, "rb").read()
    p_start, p_cd, _, _ = locate(p)
    p = p[:p_start] + p[p_cd:]          # drop an existing block, if any
    _, cd, eocd, z64 = locate(p)

    new = bytearray(p[:cd] + block + p[cd:])
    shift = len(block)
    new_cd = cd + shift
    struct.pack_into("<I", new, eocd + shift + 16, min(new_cd, 0xFFFFFFFF))
    if z64 is not None:
        struct.pack_into("<Q", new, z64 + shift + 48, new_cd)
        loc = bytes(new).rfind(b"PK\x06\x07", 0, eocd + shift)
        struct.pack_into("<Q", new, loc + 8, z64 + shift)

    open(out, "wb").write(new)
    print(f"signing block copied ({len(block)} bytes) -> {out}")
    verify(out, block)


if __name__ == "__main__":
    main()
