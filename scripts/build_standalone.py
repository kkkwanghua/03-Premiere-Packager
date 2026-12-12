#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Premiere Packager 自包含 macOS .app 构建脚本（纯标准库，无需 PyInstaller / Node.js / tkinterdnd2）。
将目标 Python 运行时、Tcl/Tk、应用字节码、图标与原生 Mach-O C 启动器打包为离线 .app。

用法：
  python3 scripts/build_standalone.py --python /path/to/python3.13 [--arch x86_64|arm64] [--output ...]
"""
from __future__ import annotations

import argparse
import compileall
import glob
import os
from pathlib import Path
import py_compile
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from version import __version__

APP_DISPLAY_NAME = "Premiere Packager"
BUNDLE_ID = "com.kkkwanghua.premiereprojectpackager"
APP_MODULES = ("main.py", "prproj_gui.py", "prproj_core.py", "drop_target.py", "version.py")
PRUNE_NAMES = {
    "site-packages", "ensurepip", "idlelib", "test", "turtledemo",
    "pydoc_data", "lib2to3", "__pycache__",
}

C_LAUNCHER_TEMPLATE = r'''
#include <limits.h>
#include <libgen.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    char raw_path[PATH_MAX];
    uint32_t size = sizeof(raw_path);
    if (_NSGetExecutablePath(raw_path, &size) != 0) {
        fprintf(stderr, "Failed to resolve executable path\n");
        return 1;
    }
    char resolved[PATH_MAX];
    if (!realpath(raw_path, resolved)) {
        strncpy(resolved, raw_path, sizeof(resolved) - 1);
        resolved[sizeof(resolved) - 1] = '\0';
    }
    char *macos_dir = dirname(resolved);
    char contents_dir[PATH_MAX];
    snprintf(contents_dir, sizeof(contents_dir), "%s/..", macos_dir);
    char contents_real[PATH_MAX];
    if (!realpath(contents_dir, contents_real)) {
        strncpy(contents_real, contents_dir, sizeof(contents_real) - 1);
        contents_real[sizeof(contents_real) - 1] = '\0';
    }

    char resources[PATH_MAX], pyhome[PATH_MAX], tcl_lib[PATH_MAX], tk_lib[PATH_MAX];
    char pypath[PATH_MAX], pybin[PATH_MAX], entry[PATH_MAX];
    snprintf(resources, sizeof(resources), "%s/Resources", contents_real);
    snprintf(pyhome, sizeof(pyhome), "%s/runtime", resources);
    snprintf(tcl_lib, sizeof(tcl_lib), "%s/runtime/lib/__TCL_DIR__", resources);
    snprintf(tk_lib, sizeof(tk_lib), "%s/runtime/lib/__TK_DIR__", resources);
    snprintf(pypath, sizeof(pypath), "%s/app", resources);
    snprintf(pybin, sizeof(pybin), "%s/runtime/bin/__PY_BIN__", resources);
    snprintf(entry, sizeof(entry), "%s/app/__ENTRY__", resources);

    setenv("PYTHONHOME", pyhome, 1);
    setenv("TCL_LIBRARY", tcl_lib, 1);
    setenv("TK_LIBRARY", tk_lib, 1);
    setenv("PYTHONPATH", pypath, 1);

    char **new_argv = (char **)calloc((size_t)(argc + 2), sizeof(char *));
    if (!new_argv) return 1;
    new_argv[0] = pybin;
    new_argv[1] = entry;
    for (int i = 1; i < argc; i++) {
        new_argv[i + 1] = argv[i];
    }
    new_argv[argc + 1] = NULL;
    execv(pybin, new_argv);
    perror("execv python failed");
    return 127;
}
'''


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and r.returncode != 0:
        print("CMD FAIL:", " ".join(cmd))
        if r.stdout:
            print(r.stdout[-800:])
        if r.stderr:
            print(r.stderr[-800:])
        raise SystemExit(1)
    return r


def detect_macho_arches(path: str) -> list[str]:
    CPU_ARCH_ABI64 = 0x01000000
    ARCH_NAMES = {7 | CPU_ARCH_ABI64: "x86_64", 12 | CPU_ARCH_ABI64: "arm64"}
    try:
        with open(path, "rb") as f:
            hdr = f.read(64)
        if len(hdr) < 12:
            return []
        magic_be = struct.unpack_from(">I", hdr, 0)[0]
        magic_le = struct.unpack_from("<I", hdr, 0)[0]
        if magic_be in (0xcafebabe, 0xcafebabf):
            is64 = magic_be == 0xcafebabf
            nfat = struct.unpack_from(">I", hdr, 4)[0]
            esize = 32 if is64 else 20
            with open(path, "rb") as f:
                buf = f.read(8 + nfat * esize)
            out = []
            for i in range(nfat):
                ctype = struct.unpack_from(">i", buf, 8 + i * esize)[0] & 0xffffffff
                if ctype in ARCH_NAMES:
                    out.append(ARCH_NAMES[ctype])
            return out
        if magic_le == 0xfeedfacf:
            ctype = struct.unpack_from("<i", hdr, 4)[0] & 0xffffffff
            return [ARCH_NAMES.get(ctype, f"0x{ctype:x}")]
    except OSError:
        return []
    return []


def find_python_root(extracted: str) -> tuple[str, str, str]:
    for c in (extracted, os.path.join(extracted, "python"), os.path.join(extracted, "cpython")):
        bin_dir = os.path.join(c, "bin")
        if not os.path.isdir(bin_dir):
            continue
        bins = sorted(
            p for p in glob.glob(os.path.join(bin_dir, "python3.*"))
            if re.fullmatch(r"python3\.\d+", os.path.basename(p)) and os.path.isfile(p)
        )
        if bins:
            pybin = bins[-1]
            pyver = os.path.basename(pybin).replace("python", "")
            return c, pybin, pyver
    raise SystemExit(f"未找到 python3.x 可执行文件于 {extracted}")


def detect_tk_dirs(pyroot: str) -> tuple[list[str], list[str], list[str]]:
    libdir = os.path.join(pyroot, "lib")
    all_tcl = sorted({
        os.path.basename(p) for p in glob.glob(os.path.join(libdir, "tcl[0-9]*"))
        if os.path.isdir(p)
    })
    tcl_dirs = [d for d in all_tcl if os.path.isfile(os.path.join(libdir, d, "init.tcl"))] or all_tcl
    tk_dirs = sorted({
        os.path.basename(p) for p in glob.glob(os.path.join(libdir, "tk[0-9]*"))
        if os.path.isdir(p) and os.path.isfile(os.path.join(p, "tk.tcl"))
    })
    dylibs = [os.path.basename(p) for p in glob.glob(os.path.join(libdir, "*.dylib"))]
    tk_dylibs = [d for d in dylibs if d.startswith("libtcl") or d.startswith("libtk")]
    return tcl_dirs, tk_dirs, tk_dylibs


def write_launcher(macos_dir: str, pybin_name: str, entry_name: str, tcl_dir: str, tk_dir: str, arch: str) -> str:
    launcher = os.path.join(macos_dir, "launcher")
    clang = shutil.which("clang")
    if clang:
        src = (
            C_LAUNCHER_TEMPLATE
            .replace("__TCL_DIR__", tcl_dir)
            .replace("__TK_DIR__", tk_dir)
            .replace("__PY_BIN__", pybin_name)
            .replace("__ENTRY__", entry_name)
        )
        with tempfile.TemporaryDirectory(prefix="packager_launcher_") as td:
            cfile = os.path.join(td, "launcher.c")
            Path(cfile).write_text(src, encoding="utf-8")
            r = subprocess.run([clang, "-O2", "-arch", arch, cfile, "-o", launcher], capture_output=True, text=True)
            if r.returncode == 0:
                os.chmod(launcher, 0o755)
                return "c"

    content = f'''#!/bin/bash
RESOURCES="$(cd "$(dirname "$0")/../Resources" && pwd)"
export PYTHONHOME="$RESOURCES/runtime"
export TCL_LIBRARY="$RESOURCES/runtime/lib/{tcl_dir}"
export TK_LIBRARY="$RESOURCES/runtime/lib/{tk_dir}"
export PYTHONPATH="$RESOURCES/app"
exec "$RESOURCES/runtime/bin/{pybin_name}" "$RESOURCES/app/{entry_name}" "$@"
'''
    Path(launcher).write_text(content, encoding="utf-8")
    os.chmod(launcher, os.stat(launcher).st_mode | stat.S_IEXEC)
    return "shell"


def write_info_plist(contents_dir: str, arch: str) -> None:
    min_sys = "11.0" if arch == "arm64" else "10.15"
    plist = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>{APP_DISPLAY_NAME}</string>
    <key>CFBundleDisplayName</key>
    <string>{APP_DISPLAY_NAME}</string>
    <key>CFBundleExecutable</key>
    <string>launcher</string>
    <key>CFBundleIconFile</key>
    <string>PremiereProjectPackager.icns</string>
    <key>CFBundleIdentifier</key>
    <string>{BUNDLE_ID}</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>{__version__}</string>
    <key>CFBundleVersion</key>
    <string>{__version__}</string>
    <key>LSMinimumSystemVersion</key>
    <string>{min_sys}</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>LSUIElement</key>
    <false/>
    <key>NSRemovableVolumesUsageDescription</key>
    <string>需要访问外置磁盘以复制Premiere工程素材</string>
    <key>NSNetworkVolumesUsageDescription</key>
    <string>需要访问网络磁盘以复制Premiere工程素材</string>
</dict>
</plist>
'''
    Path(contents_dir, "Info.plist").write_text(plist, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="构建 Premiere Packager 自包含 macOS .app")
    parser.add_argument("--python", required=True, help="目标架构 Python 根目录")
    parser.add_argument("--arch", choices=("x86_64", "arm64"), help="目标架构（默认自动探测）")
    parser.add_argument("--output", help="输出 .app 路径（默认 dist/Premiere Packager-v<version>.app）")
    parser.add_argument("--no-pyc", action="store_true", help="保留 .py 源码不编译 .pyc")
    parser.add_argument("--no-sign", action="store_true", help="跳过 ad-hoc 签名")
    args = parser.parse_args()

    pyroot, pybin, pyver = find_python_root(args.python)
    pybin_name = os.path.basename(pybin)
    arches = detect_macho_arches(pybin)
    arch = args.arch or (arches[0] if arches else "")
    if arch not in ("x86_64", "arm64"):
        raise SystemExit(f"无法确定架构（检测到 {arches}），请指定 --arch")

    host_pyver = f"{sys.version_info.major}.{sys.version_info.minor}"
    if not args.no_pyc and host_pyver != pyver:
        raise SystemExit(
            f"运行本脚本的 Python 版本 ({host_pyver}) 与目标运行时 ({pyver}) 不一致，请使用 {pybin} 运行本脚本。"
        )

    app_path = (
        Path(args.output)
        if args.output
        else (ROOT / "dist" / f"{APP_DISPLAY_NAME}-v{__version__}.app")
    )
    app_path = app_path.resolve()
    contents = app_path / "Contents"
    macos = contents / "MacOS"
    resources = contents / "Resources"
    runtime = resources / "runtime"
    app_code = resources / "app"

    print(f"构建 {app_path.name}  v{__version__} ({arch}, Python {pyver})...")
    tcl_dirs, tk_dirs, tk_dylibs = detect_tk_dirs(pyroot)
    if not tcl_dirs or not tk_dirs:
        raise SystemExit(f"未在 {pyroot}/lib 下探测到 Tcl/Tk 目录")
    tcl_dir, tk_dir = tcl_dirs[0], tk_dirs[0]

    if app_path.exists():
        shutil.rmtree(app_path)
    for d in (macos, resources, runtime / "bin", runtime / "lib", app_code):
        d.mkdir(parents=True, exist_ok=True)

    # 1. 打包应用代码
    print("  [1/5] 打包应用代码 ...")
    for mod in APP_MODULES:
        src_mod = ROOT / mod
        if not src_mod.is_file():
            raise SystemExit(f"缺少应用文件：{src_mod}")
        if args.no_pyc:
            shutil.copy2(src_mod, app_code / mod)
        else:
            py_compile.compile(str(src_mod), cfile=str(app_code / f"{src_mod.stem}.pyc"), doraise=True)
    entry_name = "main.py" if args.no_pyc else "main.pyc"

    # 2. 复制 Python 与 Tcl/Tk 运行时
    print("  [2/5] 复制 Python 与 Tcl/Tk 运行时 ...")
    shutil.copy2(pybin, runtime / "bin" / pybin_name)
    os.chmod(runtime / "bin" / pybin_name, 0o755)
    libpython = os.path.join(pyroot, "lib", f"libpython{pyver}.dylib")
    shutil.copy2(libpython, runtime / "lib" / os.path.basename(libpython))
    for dylib in tk_dylibs:
        shutil.copy2(os.path.join(pyroot, "lib", dylib), runtime / "lib" / dylib)

    stdlib_src = os.path.join(pyroot, "lib", f"python{pyver}")
    stdlib_dst = str(runtime / "lib" / f"python{pyver}")
    # 若源 stdlib 已经预编译成 .pyc（无 .py 源码），直接完整复制；否则排除旧 .pyc 后统一编译
    has_py_sources = any(
        f.endswith(".py")
        for _, _, files in os.walk(stdlib_src)
        for f in files
    )
    rsync_cmd = ["rsync", "-a"]
    for n in sorted(PRUNE_NAMES):
        rsync_cmd += ["--exclude", n]
    rsync_cmd += ["--exclude", f"config-{pyver}-darwin"]
    if has_py_sources:
        rsync_cmd += ["--exclude", "*.pyc"]
    rsync_cmd += [stdlib_src + "/", stdlib_dst + "/"]
    run(rsync_cmd)

    all_tk_dirs = set(tcl_dirs) | set(tk_dirs)
    for pattern in ("tcl[0-9]*", "itcl*", "thread*"):
        for p in glob.glob(os.path.join(pyroot, "lib", pattern)):
            if os.path.isdir(p):
                all_tk_dirs.add(os.path.basename(p))
    for d in sorted(all_tk_dirs):
        src_d = os.path.join(pyroot, "lib", d)
        if os.path.isdir(src_d):
            run(["rsync", "-a", src_d + "/", str(runtime / "lib" / d) + "/"])

    # 3. 图标 / 启动器 / Info.plist
    print("  [3/5] 写入图标 / 启动器 / Info.plist ...")
    dst_icns = resources / "PremiereProjectPackager.icns"
    existing_icns = ROOT / "assets" / "PremiereProjectPackager.icns"
    if existing_icns.is_file():
        shutil.copy2(existing_icns, dst_icns)
    else:
        try:
            subprocess.run([sys.executable, str(ROOT / "scripts" / "generate_icon_assets.py")], check=True, capture_output=True)
            if existing_icns.is_file():
                shutil.copy2(existing_icns, dst_icns)
        except Exception:
            pass

    mode = write_launcher(str(macos), pybin_name, entry_name, tcl_dir, tk_dir, arch)
    print(f"  启动器类型: {mode}")
    write_info_plist(str(contents), arch)

    # 4. pyc 化 stdlib（仅当源运行时含 .py 源码时执行）
    print("  [4/5] 字节码化 stdlib ...")
    if not args.no_pyc and has_py_sources:
        ok = compileall.compile_dir(stdlib_dst, quiet=1, force=True, legacy=True)
        if not ok:
            raise SystemExit("stdlib 编译失败")
        removed = 0
        for dp, _, fn in os.walk(stdlib_dst):
            for f in fn:
                if f.endswith(".py"):
                    os.remove(os.path.join(dp, f))
                    removed += 1
        print(f"  已移除 {removed} 个 stdlib .py 文件")
    elif not has_py_sources:
        print("  源运行时已完成字节码化，跳过重复编译")

    # 5. ad-hoc 签名
    print("  [5/5] 签名与整理 ...")
    if not args.no_sign and sys.platform == "darwin":
        run(["xattr", "-cr", str(app_path)], check=False)
        run(["codesign", "--force", "--deep", "--sign", "-", str(app_path)])

    size = run(["du", "-sh", str(app_path)]).stdout.strip()
    print(f"BUILD_OK  v{__version__}  ({arch})  {size}")


if __name__ == "__main__":
    main()
