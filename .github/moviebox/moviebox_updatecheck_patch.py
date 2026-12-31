#!/usr/bin/env python3
"""Add hx.updatecheck.YudharnUpdateCheck to a patched MovieBox APK.

usage: moviebox_updatecheck_patch.py <patched-unsigned.apk> <checker-smali-dir> [patches.mpp]

The MovieBox patches install their runtime code as raw extension DEX payloads
(ijiami/boot.dex, moviebox/dashhook.dex and the settings menu dex). The Morphe
patcher compiles its own extension classes afterwards, and when the "Disable
Play Store updates" patch is enabled that compilation reuses the classes2.dex
and classes3.dex slots, silently overwriting boot.dex and dashhook.dex. The
final APK then lacks hx.Delegate and hx.menu.SettingsEntry even though the
patch step reports success.

This script restores whatever payload is missing from the patches bundle
(<patches.mpp>, passed as the third argument when present), injects the
update checker into hx.menu.SettingsEntry.installIfEnabled(Context), and
verifies that the assembled APK still contains every required class. It
fails hard when it cannot, because the MovieBox update checker and the
extension payload are required features of the released APK.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

BOOT_REL = "ijiami/boot.dex"
DASHHOOK_REL = "moviebox/dashhook.dex"

BOOT_CLASS_DESC = b"Lhx/Delegate;"
DASHHOOK_CLASS_DESC = b"Lhx/AppPatch;"
ENTRY_CLASS_DESC = b"Lhx/menu/SettingsEntry;"
CHECKER_CLASS_DESC = b"Lhx/updatecheck/YudharnUpdateCheck;"
ENTRY_REL = os.path.join("hx", "menu", "SettingsEntry.smali")
HOOK_TARGET = "Lhx/updatecheck/YudharnUpdateCheck;->install(Landroid/content/Context;)V"
HOOK_LINE = "invoke-static {p0}, " + HOOK_TARGET
CHECKER_REL = os.path.join("hx", "updatecheck", "YudharnUpdateCheck.smali")
METHOD_RE = re.compile(
    r"(?ms)^\.method[^\n]*\binstallIfEnabled\(Landroid/content/Context;\)V[^\n]*\n"
    r".*?^\.end method[ \t]*$"
)
DEX_NAME_RE = re.compile(r"^classes(\d*)\.dex$")


def note(msg):
    print("MovieBox update check: " + msg)


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        sys.stderr.write((r.stdout or "")[-4000:] + "\n" + (r.stderr or "")[-4000:] + "\n")
    return r.returncode


def tool(name, jar, *args):
    """Command line for a smali tool. CI installs the apt package, which ships
    the jars in /usr/share/java; a local override (MORPHE_MB_SMALI_BIN=<dir>)
    points at wrapper executables named `baksmali` / `smali` instead."""
    override = os.environ.get("MORPHE_MB_SMALI_BIN")
    if override:
        candidate = os.path.join(override, name)
        if os.path.exists(candidate):
            return [candidate, *args]
    path = os.path.join("/usr/share/java", jar)
    if os.path.exists(path):
        return ["java", "-Xmx3g", "-jar", path, *args]
    return [name, *args]


def baksmali(dex_file, out_dir):
    out = os.path.join(out_dir, "smali")
    os.makedirs(out, exist_ok=True)
    rc = run(tool("baksmali", "baksmali.jar", "d", "--api", "29", dex_file, "-o", out))
    return (rc, out)


def find_dex_with(apk, desc):
    """Return the dex entry inside the APK containing the class descriptor, or None."""
    with zipfile.ZipFile(apk) as z:
        for i in z.infolist():
            m = DEX_NAME_RE.fullmatch(i.filename)
            if not m:
                continue
            if desc in z.read(i.filename):
                return i.filename
    return None


def assemble_smali(tree, out_dex):
    """Assemble the smali tree into a standalone DEX file."""
    return run(list(tool("smali", "smali.jar", "a", "--api", "29")) + [tree, "-o", out_dex])


def copy_checker(tree, checker_dir):
    copied = 0
    for root, _, files in os.walk(checker_dir):
        for fn in files:
            if not fn.endswith(".smali"):
                continue
            src = os.path.join(root, fn)
            rel = os.path.relpath(src, checker_dir)
            dst = os.path.join(tree, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)
            copied += 1
    if copied == 0 or not os.path.isfile(os.path.join(tree, CHECKER_REL)):
        note("checker smali classes not found under " + checker_dir)
        sys.exit("MovieBox update check: " + CHECKER_REL + " is missing from the checker smali directory")


def hook_settings_entry(tree):
    """Call YudharnUpdateCheck.install from the start of SettingsEntry.installIfEnabled."""
    entry = os.path.join(tree, ENTRY_REL)
    if not os.path.isfile(entry):
        note("SettingsEntry.smali not present in the assembled tree")
        sys.exit("MovieBox update check: " + ENTRY_REL + " missing; the hook target does not exist")
    with open(entry, encoding="utf-8", errors="replace") as f:
        text = f.read()
    m = METHOD_RE.search(text)
    if not m:
        note("installIfEnabled(Context) not found in SettingsEntry.smali")
        sys.exit("MovieBox update check: SettingsEntry.installIfEnabled(Context) not found")
    if HOOK_TARGET in m.group(0):
        note("hook already present in SettingsEntry.installIfEnabled")
        return
    lines = m.group(0).splitlines(True)
    insert_at = None
    for i in range(1, len(lines) - 1):
        stripped = lines[i].strip()
        if stripped and not stripped.startswith((".", "#")):
            insert_at = i
            break
    if insert_at is None:
        insert_at = len(lines) - 1
    indent = re.match(r"^(\s*)", lines[insert_at]).group(1) if insert_at < len(lines) else ""
    if not indent:
        indent = "    "
    lines.insert(insert_at, indent + HOOK_LINE + "\n")
    new_text = text[:m.start()] + "".join(lines) + text[m.end():]
    with open(entry, "w", encoding="utf-8") as f:
        f.write(new_text)
    note("injected the update-check hook into SettingsEntry.installIfEnabled")


def mpp_read(mpp, name):
    with zipfile.ZipFile(mpp) as z:
        if name not in z.namelist():
            note("bundle lacks " + name)
            sys.exit("MovieBox update check: " + name + " is missing from the patches bundle")
        return z.read(name)


def main():
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    apk, checker_dir = sys.argv[1:3]
    mpp = sys.argv[3] if len(sys.argv) == 4 else None
    if mpp and not os.path.isfile(mpp):
        note("patches bundle not found at " + mpp)
        sys.exit("MovieBox update check: cannot read the patches bundle " + mpp)
    work = tempfile.mkdtemp(prefix="moviebox-updatecheck-")
    try:
        # The settings patch is what grafts the update-check row into MovieBox settings
        with zipfile.ZipFile(apk) as z:
            if "assets/hx_settings_menu" not in z.namelist():
                sys.exit("MovieBox update check: assets/hx_settings_menu is missing; the settings patch was not applied")

        # 1. Restore the boot dex (hx.Delegate) when the patcher's dex compilation clobbered it
        boot_in_apk = find_dex_with(apk, BOOT_CLASS_DESC)
        boot_payload = None
        if boot_in_apk is None:
            if mpp is None:
                sys.exit("MovieBox update check: hx.Delegate is missing from every dex and no patches bundle was given to restore ijiami/boot.dex")
            boot_payload = mpp_read(mpp, BOOT_REL)
            note("restoring " + BOOT_REL + " (" + str(len(boot_payload)) + " bytes) dropped by the patcher")
        else:
            note("hx.Delegate present in " + boot_in_apk)

        # 2. Prepare the dashhook dex with the checker merged in
        dash_in_apk = find_dex_with(apk, DASHHOOK_CLASS_DESC)
        dash_source = os.path.join(work, "dashhook.dex")
        if dash_in_apk is not None:
            with zipfile.ZipFile(apk) as z:
                open(dash_source, "wb").write(z.read(dash_in_apk))
            note("using the dashhook dex already in " + dash_in_apk)
        elif mpp is not None:
            open(dash_source, "wb").write(mpp_read(mpp, DASHHOOK_REL))
            note("restoring " + DASHHOOK_REL + " (" + str(len(open(dash_source, 'rb').read())) + " bytes) dropped by the patcher")
        else:
            sys.exit("MovieBox update check: hx.AppPatch is missing from every dex and no patches bundle was given to restore " + DASHHOOK_REL)

        tree = os.path.join(work, "dashhook-smali")
        rc, smali_tree = baksmali(dash_source, tree)
        if rc:
            sys.exit("MovieBox update check: baksmali failed on " + DASHHOOK_REL)
        copy_checker(smali_tree, checker_dir)
        hook_settings_entry(smali_tree)
        out_dex = os.path.join(work, "dashhook-checker.dex")
        if assemble_smali(smali_tree, out_dex):
            sys.exit("MovieBox update check: smali assembly failed for the dashhook dex")
        dash = open(out_dex, "rb").read()
        for desc in (DASHHOOK_CLASS_DESC, ENTRY_CLASS_DESC, CHECKER_CLASS_DESC):
            if desc not in dash:
                note("assembled dex lacks " + desc.decode())
                sys.exit("MovieBox update check: " + desc.decode() + " is missing from the assembled dashhook dex")
        note("assembled the dashhook dex with the update checker (" + str(len(dash)) + " bytes)")

        # 3. Write the restored payloads back into the APK. Dex entries are never
        #    compressed, and only names that do not already exist are added.
        with zipfile.ZipFile(apk) as z:
            infos = z.infolist()
            dex_numbers = sorted(int(m.group(1) or 0) for i in infos
                                 if (m := DEX_NAME_RE.fullmatch(i.filename)) and i.filename != "classes.dex")
            next_number = (max(dex_numbers) + 1) if dex_numbers else 2

            replace = {}
            new_entries = {}
            if dash_in_apk is not None:
                replace[dash_in_apk] = dash
                note("replacing " + dash_in_apk + " with the reassembled dashhook dex")
            else:
                new_entries["classes%d.dex" % next_number] = dash
                note("adding the dashhook dex as a new classes%d.dex" % next_number)
                next_number += 1
            if boot_payload is not None:
                new_entries["classes%d.dex" % next_number] = boot_payload
                note("adding the boot dex as a new classes%d.dex" % next_number)
                next_number += 1

            tmp = apk + ".uc.tmp"
            with zipfile.ZipFile(tmp, "w") as dst:
                for i in infos:
                    data = replace.get(i.filename, z.read(i.filename))
                    # DEX entries stay uncompressed; everything else keeps its compression
                    dst.writestr(i, data,
                                 compress_type=zipfile.ZIP_STORED if i.filename.endswith(".dex") else i.compress_type)
                for name, data in new_entries.items():
                    dst.writestr(name, data, compress_type=zipfile.ZIP_STORED)
            os.replace(tmp, apk)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # 4. Final verification of every class the runtime and the checker rely on
    with zipfile.ZipFile(apk) as z:
        apk_blob = b"".join(z.read(i.filename) for i in z.infolist() if i.filename.endswith(".dex"))
    for desc in (BOOT_CLASS_DESC, DASHHOOK_CLASS_DESC, ENTRY_CLASS_DESC, CHECKER_CLASS_DESC):
        if desc not in apk_blob:
            note("class " + desc.decode() + " is still missing after the update")
            sys.exit("MovieBox update check: " + desc.decode() + " was not written into the APK")
    note("update checker ready: " + ", ".join(d.decode() for d in (BOOT_CLASS_DESC, DASHHOOK_CLASS_DESC, ENTRY_CLASS_DESC, CHECKER_CLASS_DESC)))


if __name__ == "__main__":
    main()
