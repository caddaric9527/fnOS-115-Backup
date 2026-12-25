#!/usr/bin/env python3
"""构建飞牛 fnOS .fpk 安装包：优先调用官方 fnpack，缺失时按公开格式打包"""
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "dist")
STAGE_FILES = ["manifest", "ICON.PNG", "ICON_256.PNG", "cmd", "config", "wizard", "app"]


def parse_manifest(path):
    data = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip()
    return data


def stage_copy(stage):
    for name in STAGE_FILES:
        src = os.path.join(ROOT, name)
        dst = os.path.join(stage, name)
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
    for dirpath, dirnames, filenames in os.walk(os.path.join(stage, "cmd")):
        for fn in filenames:
            os.chmod(os.path.join(dirpath, fn), 0o755)


def pack_builtin(stage, version, platform):
    app_dir = os.path.join(stage, "app")
    app_tgz = os.path.join(stage, "app.tgz")
    with tarfile.open(app_tgz, "w:gz") as tf:
        for dirpath, dirnames, filenames in os.walk(app_dir):
            dirnames.sort()
            filenames.sort()
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                arc = os.path.relpath(full, app_dir).replace(os.sep, "/")
                tf.add(full, arcname=arc)

    with open(app_tgz, "rb") as f:
        md5 = hashlib.md5(f.read()).hexdigest()
    mf_path = os.path.join(stage, "manifest")
    with open(mf_path, "r", encoding="utf-8") as f:
        lines = [ln.rstrip("\n") for ln in f if not ln.strip().startswith("checksum")]
    with open(mf_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\nchecksum               = " + md5 + "\n")
    shutil.rmtree(app_dir)

    fpk = os.path.join(OUT, "fn115backup-%s-%s.fpk" % (version, platform))
    with tarfile.open(fpk, "w:gz") as tf:
        for item in sorted(os.listdir(stage)):
            full = os.path.join(stage, item)
            if os.path.isdir(full):
                for dirpath, dirnames, filenames in os.walk(full):
                    dirnames.sort()
                    filenames.sort()
                    for fn in filenames:
                        f2 = os.path.join(dirpath, fn)
                        arc = os.path.relpath(f2, stage).replace(os.sep, "/")
                        ti = tf.gettarinfo(f2, arcname=arc)
                        if "cmd/" in arc:
                            ti.mode = 0o755
                        with open(f2, "rb") as fh:
                            tf.addfile(ti, fh)
            else:
                ti = tf.gettarinfo(full, arcname=item)
                with open(full, "rb") as fh:
                    tf.addfile(ti, fh)
    return fpk


def main():
    os.makedirs(OUT, exist_ok=True)
    meta = parse_manifest(os.path.join(ROOT, "manifest"))
    version, platform = meta.get("version", "1.0.0"), meta.get("platform", "x86")
    stage = tempfile.mkdtemp(prefix="fn115backup-fpk-")
    try:
        stage_copy(stage)
        fnpack = os.environ.get("FNPACK_BIN") or shutil.which("fnpack")
        fpk = None
        if fnpack:
            print("使用官方 fnpack:", fnpack)
            before = set(os.listdir(OUT))
            subprocess.run([fnpack, "build", "-d", stage], cwd=OUT, check=True)
            for f in os.listdir(OUT):
                if f.endswith(".fpk") and f not in before:
                    fpk = os.path.join(OUT, f)
                    break
        if fpk is None:
            print("未检测到 fnpack，使用内置打包器（按公开 .fpk 结构生成）")
            fpk = pack_builtin(stage, version, platform)
        sha = hashlib.sha256()
        with open(fpk, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                sha.update(chunk)
        print("产物:", fpk)
        print("SHA-256:", sha.hexdigest())
        print("校验:", verify(fpk))
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def verify(fpk):
    with tarfile.open(fpk, "r:gz") as tf:
        names = tf.getnames()
        required = ["manifest", "app.tgz", "ICON.PNG", "ICON_256.PNG", "config/privilege", "config/resource", "wizard/install", "cmd/main"]
        missing = [r for r in required if r not in names]
        if missing:
            return "FAIL 缺少: " + ", ".join(missing)
        with tarfile.open(fileobj=tf.extractfile("app.tgz"), mode="r:gz") as inner:
            inner_names = inner.getnames()
            for r in ["server/app.py", "www/index.html", "ui/config", "ui/images/icon_64.png"]:
                if r not in inner_names:
                    return "FAIL app.tgz 缺少: " + r
        mf = tf.extractfile("manifest").read().decode("utf-8")
        checksum = ""
        for ln in mf.splitlines():
            if ln.strip().startswith("checksum"):
                checksum = ln.split("=", 1)[1].strip()
        actual = hashlib.md5(tf.extractfile("app.tgz").read()).hexdigest()
        if checksum != actual:
            return "FAIL checksum 不匹配"
        return "OK (%d 个成员, checksum 匹配)" % len(names)


if __name__ == "__main__":
    main()
