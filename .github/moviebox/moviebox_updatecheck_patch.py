#!/usr/bin/env python3
"""Add hx.updatecheck.YudharnUpdateCheck to a patched MovieBox APK.

usage: moviebox_updatecheck_patch.py <patched-unsigned.apk> <checker-smali-dir>

The patched APK contains hx.menu.SettingsEntry (from the hxreborn moviebox patches).
Its static installIfEnabled(Context) method is hooked to call YudharnUpdateCheck.install(Context),
and the checker classes from <checker-smali-dir> are merged into the same dex. Fails hard if the
hook class or method cannot be found, because the MovieBox update checker is a required feature.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ENTRY_REL = os.path.join("hx", "menu", "SettingsEntry.smali")
ENTRY_CLASS_DESC = b"Lhx/menu/SettingsEntry;"
HOOK_TARGET = "Lhx/updatecheck/YudharnUpdateCheck;->install(Landroid/content/Context;)V"
HOOK_LINE = "invoke-static {p0}, " + HOOK_TARGET
CHECKER_REL = os.path.join("hx", "updatecheck", "YudharnUpdateCheck.smali")
METHOD_RE = re.compile(
    r"(?ms)^\.method[^\n]*\binstallIfEnabled\(Landroid/content/Context;\)V[^\n]*\n"
    r".*?^\.end method[ \t]*$"
)


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print((r.stdout or "")[-4000:])
        print((r.stderr or "")[-4000:], file=sys.stderr)
    return r.returncode


def tool(name, jar, *args):
    path = os.path.join("/usr/share/java", jar)
    if os.path.exists(path):
        return ["java", "-Xmx3g", "-jar", path, *args]
    return [name, *args]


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
    expected = os.path.join(tree, CHECKER_REL)
    if copied == 0 or not os.path.isfile(expected):
        sys.exit("MovieBox update check: YudharnUpdateCheck smali classes not found in " + checker_dir)
    return copied


def inject_hook(entry_text):
    m = METHOD_RE.search(entry_text)
    if not m:
        sys.exit("MovieBox update check: SettingsEntry.installIfEnabled(Context) not found in extension dex")
    block = m.group(0)
    if "YudharnUpdateCheck" in block:
        return entry_text, False
    lines = block.splitlines(True)
    insert_at = None
    for i in range(1, len(lines) - 1):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("."):
            continue
        insert_at = i
        break
    if insert_at is None:
        insert_at = len(lines) - 1
        for i in range(1, len(lines) - 1):
            if lines[i].strip().startswith(".locals") or lines[i].strip().startswith(".registers"):
                insert_at = i + 1
                break
    indent = re.match(r"^(\s*)", lines[insert_at]).group(1) if insert_at < len(lines) else "    "
    if not indent:
        indent = "    "
    lines.insert(insert_at, indent + HOOK_LINE + "\n")
    return entry_text[:m.start()] + "".join(lines) + entry_text[m.end():], True


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    apk, checker_dir = sys.argv[1:3]
    work = tempfile.mkdtemp(prefix="moviebox-updatecheck-")
    try:
        with zipfile.ZipFile(apk) as z:
            if "assets/hx_settings_menu" not in z.namelist():
                sys.exit("MovieBox update check: assets/hx_settings_menu is missing; patches settings patch was not applied")
            infos = z.infolist()
            dexes = [(i.filename, i.file_size) for i in infos
                     if re.fullmatch(r"classes\d*\.dex", i.filename)]
            if not dexes:
                sys.exit("MovieBox update check: no classes*.dex in APK")
            patched_dex = None
            patched_name = None
            for name, _ in sorted(dexes, key=lambda x: x[1]):
                data = z.read(name)
                has_entry = ENTRY_CLASS_DESC in data
                print(f"MovieBox update check: examining {name} ({len(data)} bytes), ENTRY_CLASS_DESC present: {has_entry}")
                if not has_entry:
                    # Debug: still try to baksmali the smallest dex to see what's in it
                    if len(data) < 1000000:  # only for small dexes
                        dex_dir = os.path.join(work, "dex-" + name)
                        tree = os.path.join(dex_dir, "tree")
                        os.makedirs(dex_dir, exist_ok=True)
                        in_dex = os.path.join(dex_dir, "in.dex")
                        with open(in_dex, "wb") as f:
                            f.write(data)
                        if run(tool("baksmali", "baksmali.jar", "d", "--api", "29", in_dex, "-o", tree)) == 0:
                            all_smali = []
                            for root, _, files in os.walk(tree):
                                for fn in files:
                                    if fn.endswith(".smali"):
                                        all_smali.append(os.path.join(root, fn))
                            print(f"MovieBox update check: {name} has {len(all_smali)} smali files")
                            for p in all_smali:
                                if "Settings" in p or "menu" in p or "hx" in p:
                                    print(f"  -> {p}")
                    continue
                dex_dir = os.path.join(work, "dex-" + name)
                tree = os.path.join(dex_dir, "tree")
                os.makedirs(dex_dir, exist_ok=True)
                in_dex = os.path.join(dex_dir, "in.dex")
                with open(in_dex, "wb") as f:
                    f.write(data)
                if run(tool("baksmali", "baksmali.jar", "d", "--api", "29", in_dex, "-o", tree)):
                    print("baksmali failed for " + name + ", trying the next dex", file=sys.stderr)
                    continue
                entry_path = os.path.join(tree, ENTRY_REL)
                if not os.path.isfile(entry_path):
                    continue
                with open(entry_path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                new_text, inserted = inject_hook(text)
                if inserted:
                    with open(entry_path, "w", encoding="utf-8") as f:
                        f.write(new_text)
                copy_checker(tree, checker_dir)
                out_dex = os.path.join(dex_dir, "out.dex")
                if run(tool("smali", "smali.jar", "a", "--api", "29", tree, "-o", out_dex)):
                    sys.exit("MovieBox update check: smali assembly failed for " + name)
                with open(out_dex, "rb") as f:
                    patched_dex = f.read()
                if b"Lhx/updatecheck/YudharnUpdateCheck;" not in patched_dex:
                    sys.exit("MovieBox update check: checker class missing from assembled dex")
                patched_name = name
                print(f"MovieBox update checker injected into {name} (hook {'added' if inserted else 'already present'})")
                break
            if patched_dex is None:
                sys.exit("MovieBox update check: hx/menu/SettingsEntry not found in any dex; cannot hook update checker")
            tmp = apk + ".uc.tmp"
            with zipfile.ZipFile(tmp, "w") as dst:
                for info in infos:
                    data = patched_dex if info.filename == patched_name else z.read(info.filename)
                    dst.writestr(info, data, compress_type=info.compress_type)
        os.replace(tmp, apk)
        print(f"MovieBox update checker ready in {patched_name}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
