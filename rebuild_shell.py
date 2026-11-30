#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""安全重建 llama-shell（onedir）。

11-30 主人令：每次更新引擎重建 PyInstaller 会清掉 dist\\llama-shell\\ 整目录，
用户数据（gui_presets.json / gui_state.json / llama-shell-config.json）随之丢失。
本脚本 = 备份 → PyInstaller 重建 → 恢复用户文件 → 校验，重建前后用户数据零丢失。

用法：venv python D:\\llama-shell-work\\src\\rebuild_shell.py
"""
import glob
import hashlib
import os
import shutil
import subprocess
import sys

VENV = r"D:\llama-shell-work\venv\Scripts\python"
SRC = r"D:\llama-shell-work\src"
SPEC = os.path.join(SRC, "llama-shell.spec")
DIST_APP = os.path.join(SRC, "dist", "llama-shell")
BACKUP = r"D:\llama-shell-work\user-data-backup"

# 已知用户文件 + 兜底规则（顶层任何 *.json，_internal 除外）
KNOWN = ["gui_presets.json", "gui_state.json", "llama-shell-config.json"]


def md5(p):
    with open(p, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def user_files():
    out = [os.path.join(DIST_APP, k) for k in KNOWN if os.path.exists(os.path.join(DIST_APP, k))]
    for p in glob.glob(os.path.join(DIST_APP, "*.json")):
        if p not in out:
            out.append(p)
    return out


def main():
    files = user_files()
    print(f"[1/4] 备份用户文件 -> {BACKUP}")
    if files:
        os.makedirs(BACKUP, exist_ok=True)
        for p in files:
            dst = os.path.join(BACKUP, os.path.basename(p))
            shutil.copy2(p, dst)
            print(f"  backed: {os.path.basename(p)} ({os.path.getsize(p)}B, md5 {md5(dst)[:8]})")
    else:
        print("  (无用户文件，跳过备份)")

    print("[2/4] PyInstaller 重建 (onedir)")
    r = subprocess.run([VENV, "-m", "PyInstaller", "--noconfirm", SPEC], cwd=SRC)
    if r.returncode != 0:
        print("!! 构建失败，用户文件未被触碰（备份仍在）", file=sys.stderr)
        sys.exit(1)

    print("[3/4] 恢复用户文件")
    for p in files:
        src = os.path.join(BACKUP, os.path.basename(p))
        shutil.copy2(src, p)
        print(f"  restored: {os.path.basename(p)}")

    print("[4/4] 校验")
    bad = []
    for p in files:
        src = os.path.join(BACKUP, os.path.basename(p))
        if md5(p) != md5(src):
            bad.append(os.path.basename(p))
    if bad:
        print(f"!! 校验失败: {bad}", file=sys.stderr)
        sys.exit(1)
    print(f"REBUILD_OK 用户文件 {len(files)} 个完整恢复: " + ", ".join(os.path.basename(p) for p in files))
    print("提示: 出货前仍需核对 dist 内 llama-shell-config.json 的引擎路径键（vanilla_bin/ik_bin 指向当前版本目录）")


if __name__ == "__main__":
    main()
