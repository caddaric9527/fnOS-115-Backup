#!/usr/bin/env python3
"""Fn115Backup - 飞牛 NAS 备份到 115 网盘的 Web 应用（仅依赖 Python 标准库）

针对 115 WebDAV 挂载特性设计：不支持 rename 覆盖与同名覆盖写，
因此采用「内容哈希寻址 + 唯一对象名 + 清单映射」实现真增量、误删找回与历史版本。
"""

import fnmatch
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "fn115backup"
DATA_DIR = os.environ.get("FN115_DATA_DIR", "/var/apps/fn115backup/var")
PORT = int(os.environ.get("FN115_PORT", "8379"))
BIND_HOST = os.environ.get("FN115_BIND_HOST", "127.0.0.1")
DEFAULT_DST = os.environ.get("FN115_DEFAULT_DST", "/vol02/1000-1-e79f45f7")
ALLOWED_ROOTS = [
    p.strip() for p in os.environ.get(
        "FN115_ALLOWED_ROOTS", "/vol1/1000,/vol1,/vol2,/vol3,/mnt"
    ).split(",") if p.strip()
]
SKIP_MOUNT_CHECK = os.environ.get("FN115_SKIP_MOUNT_CHECK", "0") == "1"
HOST_MOUNTS = os.environ.get("FN115_HOST_MOUNTS", "").strip()
HOST_DST = os.environ.get("FN115_HOST_DST", "").strip()
WWW_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "www"))

DEFAULT_EXCLUDES = [
    ".DS_Store", "Thumbs.db", "*.tmp", "@eaDir", ".@__thumb",
    "$RECYCLE.BIN", "System Volume Information", ".Trash-*",
]

CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
POINTER_PATH = os.path.join(DATA_DIR, "manifest_pointer.json")
LOG_DIR = os.path.join(DATA_DIR, "logs")
LOCK = threading.Lock()
CHUNK = 1024 * 1024
MTIME_TOLERANCE = 2.0

state = {"history": [], "last_scheduled_key": ""}
current_job = None
cancel_event = threading.Event()


def default_config():
    return {
        "sources": [],
        "dst_root": DEFAULT_DST,
        "backup_subdir": "FnOS-Backup",
        "schedule": {"enabled": False, "time": "03:00", "weekdays": [0, 1, 2, 3, 4, 5, 6]},
        "archive_keep_days": 0,
        "excludes": [],
        "webhook": "",
        "rsync_timeout": 60,
    }


def ensure_dirs():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)
    if not os.path.isfile(CONFIG_PATH):
        save_config(default_config())
    if not os.path.isfile(STATE_PATH):
        save_state()


def atomic_write(path, text):
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        base = default_config()
        base.update(cfg if isinstance(cfg, dict) else {})
        sch = base.get("schedule")
        if not isinstance(sch, dict):
            sch = default_config()["schedule"]
        base["schedule"] = sch
        return base
    except (OSError, ValueError):
        return default_config()


def save_config(cfg):
    atomic_write(CONFIG_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))


def load_state():
    global state
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            state = {
                "history": data.get("history", []) if isinstance(data.get("history"), list) else [],
                "last_scheduled_key": str(data.get("last_scheduled_key", "")),
            }
    except (OSError, ValueError):
        pass


def save_state():
    atomic_write(STATE_PATH, json.dumps(state, ensure_ascii=False, indent=2))


def within_roots(path, roots):
    if not path or not os.path.isabs(path):
        return False
    real = os.path.realpath(path)
    for root in roots:
        rr = os.path.realpath(root)
        if real == rr or real.startswith(rr + os.sep):
            return True
    return False


def validate_config(cfg):
    """返回 (规范化后的配置, 错误列表)"""
    errs = []
    out = default_config()

    dst = str(cfg.get("dst_root", "")).strip()
    if not os.path.isabs(dst):
        errs.append("115 挂载路径必须是绝对路径")
    out["dst_root"] = dst.rstrip("/")

    subdir = str(cfg.get("backup_subdir", "FnOS-Backup")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff.-]{1,64}", subdir) or ".." in subdir:
        errs.append("备份目录名仅允许字母、数字、中文、下划线、点、连字符")
    out["backup_subdir"] = subdir

    sources = cfg.get("sources", [])
    if not isinstance(sources, list):
        sources = []
    clean_src = []
    for s in sources:
        s = str(s).strip().rstrip("/")
        if not os.path.isabs(s):
            errs.append("源目录必须是绝对路径: %s" % s)
            continue
        if s == out["dst_root"] or s.startswith(out["dst_root"] + "/") or out["dst_root"].startswith(s + "/"):
            errs.append("源目录与 115 挂载目录重叠: %s" % s)
            continue
        if not within_roots(s, ALLOWED_ROOTS):
            errs.append("源目录不在允许的存储范围内: %s" % s)
            continue
        if s not in clean_src:
            clean_src.append(s)
    out["sources"] = clean_src

    sch = cfg.get("schedule", {})
    t = str(sch.get("time", "03:00")).strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        errs.append("计划时间格式应为 HH:MM")
    wd = sch.get("weekdays", [0, 1, 2, 3, 4, 5, 6])
    if not isinstance(wd, list) or not all(isinstance(x, int) and 0 <= x <= 6 for x in wd):
        wd = [0, 1, 2, 3, 4, 5, 6]
    out["schedule"] = {"enabled": bool(sch.get("enabled")), "time": t, "weekdays": wd}

    try:
        keep = max(0, min(3650, int(cfg.get("archive_keep_days", 0))))
    except (ValueError, TypeError):
        keep = 0
    out["archive_keep_days"] = keep

    excludes = cfg.get("excludes", [])
    if not isinstance(excludes, list):
        excludes = []
    out["excludes"] = [str(x).strip() for x in excludes if str(x).strip() and "\n" not in str(x)][:50]

    hook = str(cfg.get("webhook", "")).strip()
    if hook and not hook.startswith(("http://", "https://")):
        errs.append("告警 Webhook 必须以 http:// 或 https:// 开头")
    out["webhook"] = hook

    try:
        out["rsync_timeout"] = max(10, min(3600, int(cfg.get("rsync_timeout", 60))))
    except (ValueError, TypeError):
        out["rsync_timeout"] = 60

    return out, errs


def check_mount(dst_root):
    info = {"ok": False, "reason": "", "fs": "", "probe": False}
    if not os.path.isdir(dst_root):
        info["reason"] = "挂载目录不存在: %s" % dst_root
        return info

    fs = ""
    use_host_table = bool(HOST_MOUNTS and os.path.isfile(HOST_MOUNTS))
    mount_table = HOST_MOUNTS if use_host_table else "/proc/mounts"
    check_target = (HOST_DST or dst_root) if use_host_table else dst_root
    try:
        with open(mount_table, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == check_target:
                    fs = parts[2]
                    break
    except OSError:
        pass
    info["fs"] = fs

    in_docker = os.path.exists("/.dockerenv")
    if use_host_table:
        if not fs or not any(k in fs.lower() for k in ("fuse", "dav", "rclone")):
            info["reason"] = "宿主 115 挂载未就绪 (%s=%s)，已阻止以防写入本地磁盘" % (check_target, fs or "未挂载")
            return info
    else:
        if fs and not any(k in fs.lower() for k in ("fuse", "dav", "rclone")):
            info["reason"] = "目标不是网盘挂载 (%s)，已阻止以防写入本地磁盘" % fs
            return info
        if not fs and not in_docker and not SKIP_MOUNT_CHECK:
            info["reason"] = "未检测到 %s 处于挂载状态，已阻止以防写入本地磁盘" % dst_root
            return info
    if SKIP_MOUNT_CHECK:
        info["ok"] = True
        info["reason"] = "测试模式：已跳过挂载表校验"
        return info

    probe = os.path.join(dst_root, ".fn115_probe_%d_%s" % (os.getpid(), uuid.uuid4().hex[:10]))
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        for attempt in range(2):
            try:
                with open(probe, "r", encoding="utf-8") as f:
                    info["probe"] = f.read().strip() == "ok"
            except OSError:
                info["probe"] = False
            if info["probe"]:
                break
            time.sleep(0.5)
        if not info["probe"]:
            info["reason"] = "挂载读回校验失败"
            return info
    except Exception as exc:
        info["reason"] = "115 挂载不可写或超时: %s" % exc
        return info
    finally:
        try:
            os.remove(probe)
        except OSError:
            pass

    info["ok"] = True
    return info


def send_alert(cfg, message):
    hook = cfg.get("webhook", "")
    if not hook:
        return
    payload = json.dumps({"msgtype": "text", "text": {"content": "Fn115Backup: " + message}}).encode("utf-8")
    req = urllib.request.Request(hook, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
    except (urllib.error.URLError, OSError):
        pass


def is_excluded(rel, excludes):
    parts = rel.split("/")
    for pat in list(DEFAULT_EXCLUDES) + list(excludes or []):
        pat = pat.strip()
        if not pat:
            continue
        if pat.endswith("/"):
            p = pat.rstrip("/")
            if p in parts or fnmatch.fnmatch(rel, pat + "*"):
                return True
        else:
            if "/" in pat:
                if fnmatch.fnmatch(rel, pat):
                    return True
            else:
                if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat) or pat in parts:
                    return True
    return False


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def safe_basename(name, limit=80):
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name)
    cleaned = cleaned.strip(". ") or "file"
    return cleaned[:limit]


def base_remote(cfg):
    return os.path.join(cfg["dst_root"], cfg["backup_subdir"])


def objects_dir(base):
    return os.path.join(base, "objects")


def manifests_dir(base):
    return os.path.join(base, "manifests")


def history_dir(base):
    return os.path.join(manifests_dir(base), "history")


def read_json_unique(path):
    """读取唯一命名文件，带一次 WebDAV 缓存重试"""
    for _ in range(2):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            time.sleep(0.5)
    return None


def write_json_unique(path, data):
    """写唯一命名文件（不覆盖、不重命名），并读回校验"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    back = read_json_unique(path)
    if back is None or back.get("version") != data.get("version"):
        raise OSError("清单写入读回校验失败: %s" % os.path.basename(path))
    return path


def unique_stamp():
    return datetime.now().strftime("%Y-%m-%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]


def load_pointer():
    try:
        with open(POINTER_PATH, "r", encoding="utf-8") as f:
            return str(json.load(f).get("manifest", ""))
    except (OSError, ValueError, TypeError):
        return ""


def save_pointer(rel_name):
    atomic_write(POINTER_PATH, json.dumps({"manifest": rel_name}, ensure_ascii=False))


def find_latest_manifest(base):
    mdir = manifests_dir(base)
    if not os.path.isdir(mdir):
        return ""
    names = sorted(n for n in os.listdir(mdir) if re.fullmatch(r"state_[\d-]+_\d{6}_[0-9a-f]{6}\.json", n))
    return "manifests/" + names[-1] if names else ""


def load_current_manifest(base):
    rel = load_pointer()
    if not rel:
        rel = find_latest_manifest(base)
    if not rel:
        return "", None
    data = read_json_unique(os.path.join(base, rel))
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return "", None
    return rel, data


def new_job(job_type, cfg):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return {
        "id": uuid.uuid4().hex[:8],
        "type": job_type,
        "start": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "end": None,
        "status": "running",
        "exit_code": None,
        "sources": [],
        "lines": [],
        "log_file": os.path.join(LOG_DIR, "%s-%s.log" % (job_type, stamp)),
    }


def append_line(job, line):
    line = line.rstrip("\r\n")
    job["lines"].append(line)
    if len(job["lines"]) > 600:
        del job["lines"][:-600]
    try:
        with open(job["log_file"], "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def finish_job(job, exit_code, cfg):
    global current_job
    job["end"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    job["exit_code"] = exit_code
    job["status"] = "ok" if exit_code == 0 else ("warn" if exit_code == 24 else "error")
    append_line(job, "[完成] 状态=%s, 退出码=%s" % (job["status"], exit_code))
    rec = {k: v for k, v in job.items() if k != "lines"}
    rec["preview"] = job["lines"][-30:]
    state["history"].insert(0, rec)
    state["history"] = state["history"][:40]
    save_state()
    if job["status"] == "error":
        send_alert(cfg, "任务 %s 失败 (exit %s)，请查看日志" % (job["id"], exit_code))
    with LOCK:
        current_job = None


def write_object(src, dst, expected_size):
    """直接写入唯一对象名，不使用临时文件与 rename（115 WebDAV 限制）"""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    written = 0
    with open(src, "rb") as f_in, open(dst, "wb") as f_out:
        while True:
            if cancel_event.is_set():
                raise InterruptedError("用户取消")
            b = f_in.read(CHUNK)
            if not b:
                break
            f_out.write(b)
            written += len(b)
    if written != expected_size:
        raise OSError("写入字节数不符: %d != %d" % (written, expected_size))
    for _ in range(2):
        try:
            if os.path.getsize(dst) == expected_size:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    raise OSError("对象大小读回校验失败: %s" % os.path.basename(dst))


def cleanup_history(base, keep_days, job):
    if keep_days <= 0:
        return
    hdir = history_dir(base)
    if not os.path.isdir(hdir):
        return
    cutoff = time.time() - keep_days * 86400
    for name in sorted(os.listdir(hdir)):
        if not re.fullmatch(r"history_[\d-]+_\d{6}_[0-9a-f]{6}\.json", name):
            continue
        full = os.path.join(hdir, name)
        try:
            if os.path.getmtime(full) < cutoff:
                os.remove(full)
                append_line(job, "[清理] 旧清单快照: %s" % name)
        except OSError as exc:
            append_line(job, "[警告] 清理快照失败 %s: %s" % (name, exc))


def worker_backup(cfg, job, dry_run):
    mount = check_mount(cfg["dst_root"])
    if not mount["ok"]:
        append_line(job, "[错误] %s" % mount["reason"])
        finish_job(job, 1, cfg)
        return
    append_line(job, "[挂载] OK (%s, %s)" % (cfg["dst_root"], mount["fs"] or "docker-bind"))
    append_line(job, "[内核] 内容寻址增量同步（115 WebDAV 适配：唯一对象名，无 rename/覆盖）")

    base = base_remote(cfg)
    for d in (objects_dir(base), history_dir(base)):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as exc:
            append_line(job, "[错误] 创建 115 备份目录失败: %s" % exc)
            finish_job(job, 1, cfg)
            return

    old_rel, old_manifest = load_current_manifest(base)
    if old_manifest:
        append_line(job, "[清单] 基线: %s (%d 个文件)" % (old_rel, len(old_manifest["files"])))
    else:
        append_line(job, "[清单] 首次备份，无基线")

    old_files = old_manifest["files"] if old_manifest else {}
    new_files = {}
    stats = {"uploaded": 0, "uploaded_bytes": 0, "skipped": 0, "reused": 0, "errors": 0}
    job["sources"] = list(cfg["sources"])

    for src in cfg["sources"]:
        if cancel_event.is_set():
            append_line(job, "[中止] 用户取消")
            stats["errors"] += 1
            break
        if not os.path.isdir(src):
            append_line(job, "[跳过] 源目录不存在: %s" % src)
            continue
        append_line(job, "[扫描] %s" % src)
        for root, dirs, files in os.walk(src):
            if cancel_event.is_set():
                break
            dirs[:] = [d for d in dirs if not is_excluded(os.path.relpath(os.path.join(root, d), src) + "/", cfg["excludes"])]
            for fn in files:
                if cancel_event.is_set():
                    break
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, src)
                if is_excluded(rel, cfg["excludes"]):
                    continue
                try:
                    st = os.stat(full)
                except OSError as exc:
                    append_line(job, "[警告] 跳过 %s: %s" % (rel, exc))
                    stats["errors"] += 1
                    continue
                old = old_files.get(full)
                if old and old.get("size") == st.st_size and abs(float(old.get("mtime", 0)) - st.st_mtime) < MTIME_TOLERANCE:
                    new_files[full] = old
                    stats["skipped"] += 1
                    continue
                try:
                    sha = sha256_file(full)
                except OSError as exc:
                    append_line(job, "[警告] 读取失败 %s: %s" % (rel, exc))
                    stats["errors"] += 1
                    continue
                obj_rel = os.path.join("objects", sha[:2], sha + "_" + safe_basename(fn))
                if old and old.get("sha") == sha:
                    new_files[full] = {
                        "sha": sha, "size": st.st_size, "mtime": st.st_mtime,
                        "object": old.get("object") or obj_rel.replace(os.sep, "/"),
                    }
                    stats["reused"] += 1
                    continue
                obj_abs = os.path.join(base, obj_rel)
                obj_rel_str = obj_rel.replace(os.sep, "/")
                exists_ok = False
                try:
                    exists_ok = os.path.isfile(obj_abs) and os.path.getsize(obj_abs) == st.st_size
                except OSError:
                    exists_ok = False
                if not exists_ok and not dry_run:
                    try:
                        write_object(full, obj_abs, st.st_size)
                        exists_ok = True
                    except OSError as exc:
                        append_line(job, "[错误] 上传失败 %s: %s" % (rel, exc))
                        stats["errors"] += 1
                        continue
                if dry_run:
                    append_line(job, "[演练上传] %s (%d B) -> %s" % (rel, st.st_size, obj_rel_str))
                else:
                    append_line(job, "[上传] %s (%d B) -> %s" % (rel, st.st_size, obj_rel_str))
                stats["uploaded"] += 1
                stats["uploaded_bytes"] += st.st_size
                new_files[full] = {
                    "sha": sha, "size": st.st_size, "mtime": st.st_mtime,
                    "object": obj_rel_str,
                }

    deleted = sorted(set(old_files) - set(new_files))
    for p in deleted:
        append_line(job, "[本地已删除] %s（旧版本仍保留在 115 对象库与历史清单中）" % p)

    append_line(job, "[统计] 上传 %d 个 (%s)，未变 %d 个，复用 %d 个，源端删除 %d 个，错误 %d 个" % (
        stats["uploaded"], human_size(stats["uploaded_bytes"]),
        stats["skipped"], stats["reused"], len(deleted), stats["errors"],
    ))

    if dry_run:
        append_line(job, "[演练完成] 未修改任何文件")
        finish_job(job, 0 if stats["errors"] == 0 else 1, cfg)
        return

    if old_manifest:
        hist_path = os.path.join(history_dir(base), "history_" + unique_stamp() + ".json")
        try:
            write_json_unique(hist_path, old_manifest)
            append_line(job, "[快照] 旧清单已存档: %s" % os.path.basename(hist_path))
        except OSError as exc:
            append_line(job, "[警告] 存档旧清单失败: %s" % exc)

    manifest = {
        "version": 2,
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "sources": list(cfg["sources"]),
        "files": new_files,
        "stats": {"files": len(new_files), "bytes": sum(v.get("size", 0) for v in new_files.values())},
    }
    rel_name = "manifests/state_" + unique_stamp() + ".json"
    try:
        write_json_unique(os.path.join(base, rel_name), manifest)
        save_pointer(rel_name)
    except OSError as exc:
        append_line(job, "[错误] 写入清单失败: %s" % exc)
        finish_job(job, 1, cfg)
        return
    append_line(job, "[清单] 已保存: %s" % rel_name)
    cleanup_history(base, cfg["archive_keep_days"], job)
    finish_job(job, 0 if stats["errors"] == 0 else 1, cfg)


def worker_restore(cfg, job, dry_run, restore_source, manifest_name):
    base = base_remote(cfg)
    rel, manifest = ("", None)
    if manifest_name:
        candidate = manifest_name if manifest_name.startswith("manifests/") else "manifests/" + manifest_name
        if re.fullmatch(r"manifests/(state|history/history)_[\d-]+_\d{6}_[0-9a-f]{6}\.json", candidate):
            data = read_json_unique(os.path.join(base, candidate))
            if isinstance(data, dict) and isinstance(data.get("files"), dict):
                rel, manifest = candidate, data
    if manifest is None:
        rel, manifest = load_current_manifest(base)
    if manifest is None:
        append_line(job, "[错误] 未找到可用清单，请先执行一次备份")
        finish_job(job, 1, cfg)
        return
    append_line(job, "[恢复] 使用清单: %s" % rel)

    prefix = restore_source.rstrip("/") + "/"
    items = [(p, v) for p, v in manifest["files"].items() if restore_source == p or p.startswith(prefix)]
    if not items:
        append_line(job, "[错误] 该目录在清单中没有文件")
        finish_job(job, 1, cfg)
        return
    restore_arc = os.path.join(DATA_DIR, "restore_archive", datetime.now().strftime("%Y%m%d-%H%M%S"))
    ok_count = 0
    err_count = 0
    for p, meta in items:
        if cancel_event.is_set():
            append_line(job, "[中止] 用户取消")
            err_count += 1
            break
        obj = os.path.join(base, meta["object"])
        if dry_run:
            append_line(job, "[演练恢复] %s <- %s (%s)" % (p, meta["object"], human_size(meta.get("size", 0))))
            ok_count += 1
            continue
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if os.path.isfile(p):
                bak = os.path.join(restore_arc, p.lstrip("/").replace(":", "_"))
                os.makedirs(os.path.dirname(bak), exist_ok=True)
                shutil.copy2(p, bak)
            with open(obj, "rb") as f_in, open(p, "wb") as f_out:
                while True:
                    b = f_in.read(CHUNK)
                    if not b:
                        break
                    f_out.write(b)
            ok_count += 1
            append_line(job, "[恢复] %s (%s)" % (p, human_size(meta.get("size", 0))))
        except OSError as exc:
            err_count += 1
            append_line(job, "[错误] 恢复失败 %s: %s" % (p, exc))
    append_line(job, "[统计] 恢复 %d 个，失败 %d 个" % (ok_count, err_count))
    if dry_run:
        append_line(job, "[演练完成] 未修改本地文件")
    finish_job(job, 0 if err_count == 0 else 1, cfg)


def worker(cfg, job, dry_run, restore_source, manifest_name):
    try:
        if job["type"] == "restore":
            worker_restore(cfg, job, dry_run, restore_source, manifest_name)
        else:
            worker_backup(cfg, job, dry_run)
    except Exception as exc:
        append_line(job, "[异常] %s: %s" % (type(exc).__name__, exc))
        finish_job(job, 1, cfg)


def start_job(cfg, job_type="backup", dry_run=False, restore_source=None, manifest_name=""):
    global current_job
    with LOCK:
        if current_job is not None:
            return {"ok": False, "reason": "已有任务正在运行"}
        cancel_event.clear()
        job = new_job(job_type, cfg)
        current_job = job
        threading.Thread(
            target=worker, args=(cfg, job, dry_run, restore_source, manifest_name), daemon=True
        ).start()
        return {"ok": True, "reason": "任务已启动"}


def stop_job():
    with LOCK:
        running = current_job is not None
    if running:
        cancel_event.set()
        return {"ok": True, "reason": "已发送中止信号"}
    return {"ok": False, "reason": "当前没有运行中的任务"}


def human_size(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return "%.1f %s" % (n, u)
        n /= 1024
    return "%.1f TB" % n


def scheduler_loop():
    while True:
        time.sleep(15)
        try:
            cfg = load_config()
            sch = cfg.get("schedule", {})
            if not sch.get("enabled"):
                continue
            now = datetime.now()
            if now.strftime("%H:%M") != sch.get("time"):
                continue
            if now.weekday() not in sch.get("weekdays", []):
                continue
            key = now.strftime("%Y-%m-%d") + ":" + sch["time"]
            if state.get("last_scheduled_key") == key:
                continue
            with LOCK:
                if current_job is not None:
                    continue
            state["last_scheduled_key"] = key
            save_state()
            start_job(cfg, "backup", False)
        except Exception:
            pass


def manifest_brief(cfg):
    base = base_remote(cfg)
    rel, data = load_current_manifest(base)
    out = {
        "name": rel,
        "updated": data.get("updated", "") if data else "",
        "files": len(data.get("files", {})) if data else 0,
        "bytes": data.get("stats", {}).get("bytes", 0) if data else 0,
        "history": [],
    }
    hdir = history_dir(base)
    if os.path.isdir(hdir):
        names = sorted(
            (n for n in os.listdir(hdir) if re.fullmatch(r"history_[\d-]+_\d{6}_[0-9a-f]{6}\.json", n)),
            reverse=True,
        )[:20]
        out["history"] = [{"name": "manifests/history/" + n, "stamp": n[8:23]} for n in names]
    return out


def public_state():
    with LOCK:
        job = current_job
    running = None
    if job is not None:
        running = {k: v for k, v in job.items() if k != "lines"}
        running["lines"] = job["lines"][-80:]
    cfg = load_config()
    return {
        "config": cfg,
        "running": running,
        "history": state.get("history", [])[:20],
        "mount": check_mount(cfg["dst_root"]),
        "manifest": manifest_brief(cfg),
        "allowed_roots": ALLOWED_ROOTS,
        "now": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "Fn115Backup/2.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def _path(self):
        parsed = urllib.parse.urlparse(self.path)
        p = parsed.path
        prefix = "/app/" + APP_NAME
        if p.startswith(prefix):
            p = p[len(prefix):] or "/"
        return p, parsed.query

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0 or length > 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def do_GET(self):
        path, query = self._path()
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(WWW_DIR, "index.html"), "r", encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/state":
                return self._send(200, public_state())
            if path == "/api/check":
                cfg = load_config()
                return self._send(200, {
                    "mount": check_mount(cfg["dst_root"]),
                    "manifest": manifest_brief(cfg),
                    "data_dir": DATA_DIR,
                })
            if path == "/api/browse":
                params = urllib.parse.parse_qs(query)
                req = params.get("path", [""])[0]
                roots = ALLOWED_ROOTS
                if not req:
                    return self._send(200, {"ok": True, "path": "", "items": [
                        {"name": os.path.basename(r), "path": r, "dir": True, "mount": False}
                        for r in roots if os.path.isdir(r)
                    ]})
                if not within_roots(req, roots) or not os.path.isdir(req):
                    return self._send(200, {"ok": False, "reason": "目录不存在或不在允许范围内"})
                items = []
                try:
                    for name in sorted(os.listdir(req)):
                        if name.startswith("."):
                            continue
                        full = os.path.join(req, name)
                        if os.path.isdir(full):
                            items.append({"name": name, "path": full, "dir": True})
                        if len(items) >= 200:
                            break
                except OSError as exc:
                    return self._send(200, {"ok": False, "reason": str(exc)})
                return self._send(200, {"ok": True, "path": req, "items": items})
            if path == "/api/logs":
                params = urllib.parse.parse_qs(query)
                jid = params.get("id", [""])[0]
                with LOCK:
                    job = current_job
                if job is not None and job["id"] == jid:
                    return self._send(200, {"ok": True, "lines": job["lines"]})
                for rec in state.get("history", []):
                    if rec.get("id") == jid:
                        lf = rec.get("log_file", "")
                        lines = []
                        if os.path.isfile(lf):
                            with open(lf, "r", encoding="utf-8", errors="replace") as f:
                                lines = f.read().splitlines()[-400:]
                        return self._send(200, {"ok": True, "lines": lines})
                return self._send(200, {"ok": False, "reason": "未找到该任务"})
            return self._send(404, {"ok": False, "reason": "Not Found"})
        except Exception as exc:
            return self._send(500, {"ok": False, "reason": "%s: %s" % (type(exc).__name__, exc)})

    def do_POST(self):
        path, _ = self._path()
        try:
            body = self._body()
            if path == "/api/config":
                cfg, errs = validate_config(body)
                if errs:
                    return self._send(200, {"ok": False, "errors": errs})
                save_config(cfg)
                return self._send(200, {"ok": True, "config": cfg})
            if path == "/api/run":
                cfg = load_config()
                if not cfg["sources"]:
                    return self._send(200, {"ok": False, "reason": "请先添加要备份的源目录"})
                return self._send(200, start_job(cfg, "backup", bool(body.get("dry_run"))))
            if path == "/api/stop":
                return self._send(200, stop_job())
            if path == "/api/restore":
                cfg = load_config()
                src = str(body.get("source", "")).strip().rstrip("/")
                if src not in cfg["sources"]:
                    return self._send(200, {"ok": False, "reason": "只能恢复已配置的源目录"})
                return self._send(200, start_job(
                    cfg, "restore", bool(body.get("dry_run", True)),
                    restore_source=src, manifest_name=str(body.get("manifest", "")).strip()
                ))
            return self._send(404, {"ok": False, "reason": "Not Found"})
        except Exception as exc:
            return self._send(500, {"ok": False, "reason": "%s: %s" % (type(exc).__name__, exc)})


def main():
    ensure_dirs()
    load_state()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    srv = ThreadingHTTPServer((BIND_HOST, PORT), Handler)
    sys.stderr.write("Fn115Backup listening on %s:%d (data=%s)\n" % (BIND_HOST, PORT, DATA_DIR))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
