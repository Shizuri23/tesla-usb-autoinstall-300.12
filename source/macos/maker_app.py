#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tesla 离线安装盘制作工具（macOS / Windows）

把任意 U 盘做成「Box 改装车机离线一键安装盘」：
  1) 格式化为 MBR + FAT32（尾部保留未分配，供 N-2 触发扇区使用）
  2) 拷贝离线安装负载 payload/（按 payload_manifest.json 逐文件 SHA-256 校验）
  3) 把离线引导命令写入整盘 N-2 扇区（备份原扇区 + 回读校验）

本地 Web 界面（只监听 127.0.0.1），双击启动脚本或 python3 maker_app.py 即可。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
PAYLOAD_DIR = BASE / "payload"
MANIFEST_PATH = BASE / "payload_manifest.json"
N2_PAYLOAD = BASE / "n2_payload.bin"
LVM_DIR = BASE / "lvm"
LVM_BASE_GZ = LVM_DIR / "base_128m.img.gz"
LVM_PB_DIR = LVM_DIR / "pb"
LVM_BASE_BYTES = 128 * 1024 * 1024
BACKUP_ROOT = BASE / "backups"
HELPER = BASE / "helper.py"

sys.path.insert(0, str(BASE))
import usb_core  # noqa: E402

CONFIRM_PHRASE = "FORMAT-USB"
MIN_DISK_BYTES = 256 * 1024 * 1024
MAX_DISK_BYTES = 512 * 1024 ** 3

JOB_LOCK = threading.Lock()
JOB = {
    "state": "idle",          # idle | running | done | error
    "mode": "n2",             # n2 = 旧固件 N-2 方式 | lvm = 2026.26.300.12 LVM 方式
    "job_id": "",
    "device_id": "",
    "device_name": "",
    "stage": "",
    "message": "",
    "logs": [],
    "started_at": 0.0,
    "finished_at": 0.0,
    "result": None,
    "error": "",
}


def human_bytes(n: int) -> str:
    n = float(n or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while n >= 1024 and idx < len(units) - 1:
        n /= 1024.0
        idx += 1
    return f"{int(n)} B" if idx == 0 else f"{n:.1f} {units[idx]}"


def load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def payload_info() -> dict:
    try:
        manifest = load_manifest()
        total = int(manifest.get("total_bytes") or 0)
        files = manifest.get("files") or {}
        need = total + 96 * 1024 * 1024  # 尾部 64MB 未分配 + 余量
        return {
            "ok": True,
            "files": len(files),
            "bytes": total,
            "bytes_human": human_bytes(total),
            "need_bytes": need,
            "need_human": human_bytes(need),
            "created_at": manifest.get("created_at") or "",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读取负载清单失败：{exc}", "files": 0, "bytes": 0,
                "bytes_human": "?", "need_bytes": 0, "need_human": "?", "created_at": ""}


def lvm_info(payload_bytes: int) -> dict:
    """2026.26.300.12 LVM 模式资产检查与容量估算。"""
    missing = [x.name for x in (LVM_BASE_GZ, LVM_PB_DIR / "install.sh", LVM_PB_DIR / "pb_bundle.tar.gz",
                                LVM_PB_DIR / "pb_bundle.tar.gz.sig") if not x.is_file()]
    if missing:
        return {"ok": False, "error": "缺少 LVM 模式资产：" + "、".join(missing), "need_bytes": 0, "need_human": "?"}
    est = LVM_BASE_BYTES + int(payload_bytes or 0) + 4 * 1024 * 1024
    return {"ok": True, "error": "", "need_bytes": est + 16 * 1024 * 1024,
            "need_human": human_bytes(est), "est_bytes": est}


def list_devices(payload_bytes: int):
    try:
        devices = usb_core.enumerate_devices()
        error = ""
    except Exception as exc:  # noqa: BLE001
        return [], f"枚举 USB 设备失败：{exc}"
    out = []
    n2_need = payload_bytes + 96 * 1024 * 1024 if payload_bytes else 0
    lvm_need = LVM_BASE_BYTES + payload_bytes + 24 * 1024 * 1024 if payload_bytes else 0
    need = max(n2_need, lvm_need)
    for d in devices:
        size = int(d.get("size_bytes") or 0)
        reasons = []
        if int(d.get("sector_size") or 0) != 512:
            reasons.append(f"逻辑扇区 {d.get('sector_size')}B，需要 512B")
        if size < MIN_DISK_BYTES:
            reasons.append("容量过小（至少 256MB）")
        if size > MAX_DISK_BYTES:
            reasons.append("容量超过 512GB，疑似硬盘，已拒绝")
        if need and size < need:
            reasons.append(f"容量不足以容纳安装负载（至少需要 {human_bytes(need)}）")
        total_mb = size // (1024 * 1024)
        part_mb = min(max(total_mb - 64, 0), 32000)
        out.append({
            "id": d.get("id"),
            "node": d.get("node"),
            "name": d.get("name") or d.get("id"),
            "bus": d.get("bus") or "USB",
            "size_bytes": size,
            "size_human": human_bytes(size),
            "sector_size": d.get("sector_size"),
            "scheme": d.get("scheme") or "",
            "mounted": bool(d.get("mounted")),
            "mount_points": list(d.get("mount_points") or []),
            "can_make": len(reasons) == 0,
            "reasons": reasons,
            "part_mb": part_mb,
            "part_human": human_bytes(part_mb * 1024 * 1024) if part_mb > 0 else "-",
        })
    out.sort(key=lambda x: str(x.get("id")))
    return out, error


def snapshot() -> dict:
    with JOB_LOCK:
        job = dict(JOB)
        job["logs"] = list(JOB["logs"])[-80:]
    if job["state"] == "running" and job["started_at"]:
        job["elapsed"] = int(time.time() - job["started_at"])
    elif job["started_at"] and job["finished_at"]:
        job["elapsed"] = int(job["finished_at"] - job["started_at"])
    else:
        job["elapsed"] = 0
    return job


def _append_log(line: str):
    with JOB_LOCK:
        JOB["logs"].append(f"{time.strftime('%H:%M:%S')}  {line}")
        if len(JOB["logs"]) > 400:
            JOB["logs"] = JOB["logs"][-200:]


def _tail_progress(path: Path, stop_event: threading.Event):
    """读取 helper 写入的 progress.jsonl，实时刷新阶段。"""
    pos = 0
    while not stop_event.is_set():
        try:
            if path.exists():
                with open(path, "r", encoding="utf-8") as fh:
                    fh.seek(pos)
                    for raw in fh:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            item = json.loads(raw)
                        except Exception:  # noqa: BLE001
                            continue
                        with JOB_LOCK:
                            if JOB["state"] == "running":
                                JOB["stage"] = str(item.get("stage") or JOB["stage"])
                                if item.get("message"):
                                    JOB["message"] = str(item["message"])
                                    JOB["logs"].append(f"{time.strftime('%H:%M:%S')}  {item['message']}")
                    pos = fh.tell()
        except OSError:
            pass
        stop_event.wait(0.35)


def _device_number(device_id: str) -> int:
    digits = "".join(ch for ch in str(device_id) if ch.isdigit())
    return int(digits) if digits else -1


def _eject(device: dict):
    sysname = platform.system()
    node = device.get("node") or ""
    if sysname == "Darwin":
        proc = subprocess.run(["diskutil", "eject", node], capture_output=True, text=True, timeout=60)
        if proc.returncode == 0:
            return True, "已安全弹出，可以拔下 U 盘"
        return False, (proc.stderr or proc.stdout or "弹出失败").strip()[:200]
    if sysname == "Windows":
        disk = _device_number(device.get("id"))
        script = (
            "$ErrorActionPreference='Stop'\n"
            "$sh = New-Object -ComObject Shell.Application\n"
            "$p = @(Get-Partition -DiskNumber %d -ErrorAction SilentlyContinue | Where-Object { $_.DriveLetter } | Select-Object -First 1)\n"
            "if ($p.Count -gt 0) { $sh.Namespace(17).ParseName(([string]$p[0].DriveLetter + ':\\')).InvokeVerb('Eject'); Write-Output 'EJECTED' }\n"
            "else { Write-Output 'NO_VOLUME' }\n"
        ) % disk
        import base64
        enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        try:
            proc = subprocess.run([usb_core._powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                                  capture_output=True, text=True, timeout=60)
        except Exception as exc:  # noqa: BLE001
            return False, f"弹出失败：{exc}"
        out = (proc.stdout or proc.stderr or "").strip()
        if "EJECTED" in out or "NO_VOLUME" in out:
            return True, "已请求弹出，稍等几秒即可拔下 U 盘"
        return False, out[:200] or "弹出失败（可手动使用系统安全删除硬件）"
    return False, "当前系统不支持自动弹出，请手动推出 U 盘"


def _stage_copy_tree(src: Path, dst: Path) -> None:
    """把目录复制进暂存区（macOS 优先用 APFS clonefile：瞬间完成、不多占空间）。"""
    if platform.system() == "Darwin":
        try:
            proc = subprocess.run(["cp", "-Rc", str(src), str(dst)], capture_output=True, timeout=180)
            if proc.returncode == 0 and dst.exists():
                return
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst)


def _run_make_job(device: dict, job_id: str, workdir: Path, mode: str = "n2", reinstall_pb: bool = False):
    # workdir = 工具目录下 backups/<job_id>，用来持久保存原扇区备份；
    # 真正交给提权 helper 的工作目录 / 输入文件在 macOS 上会先暂存到 /private/tmp：
    # 提权出来的 root 进程受 TCC 限制读不到「桌面 / 文稿 / 下载」里的文件
    # （否则报错 python3: can't open file '.../helper.py': [Errno 1] Operation not permitted）。
    persist_dir = workdir
    stage_dir = None
    if platform.system() == "Darwin":
        stage_dir = Path(tempfile.mkdtemp(prefix=f"tesla-make-{job_id}-", dir="/private/tmp"))
        priv_work = stage_dir / "work"
        priv_work.mkdir(parents=True, exist_ok=True)
    else:
        priv_work = persist_dir
    progress_file = priv_work / "progress.jsonl"
    result_file = priv_work / "result.json"
    backup_file = priv_work / "original_sector.bin"
    stop_event = threading.Event()
    tailer = threading.Thread(target=_tail_progress, args=(progress_file, stop_event), daemon=True)
    tailer.start()
    try:
        if mode == "lvm":
            if stage_dir is not None:
                payload_arg = stage_dir / "payload"
                base_arg = stage_dir / "base_128m.img.gz"
                pb_arg = stage_dir / "pb"
                _stage_copy_tree(PAYLOAD_DIR, payload_arg)
                shutil.copyfile(LVM_BASE_GZ, base_arg)
                _stage_copy_tree(LVM_PB_DIR, pb_arg)
            else:
                payload_arg, base_arg, pb_arg = PAYLOAD_DIR, LVM_BASE_GZ, LVM_PB_DIR
            args = [
                "make-lvm",
                "--device", str(device.get("node") or ""),
                "--base", str(base_arg),
                "--pb-dir", str(pb_arg),
                "--payload-dir", str(payload_arg),
                "--work-dir", str(priv_work),
                "--confirm-phrase", CONFIRM_PHRASE,
                "--progress-file", str(progress_file),
                "--result-file", str(result_file),
            ]
            if reinstall_pb:
                args.append("--reinstall-plaidbox")
        else:
            if stage_dir is not None:
                payload_arg = stage_dir / "payload"
                manifest_arg = stage_dir / "payload_manifest.json"
                n2_arg = stage_dir / "n2_payload.bin"
                _stage_copy_tree(PAYLOAD_DIR, payload_arg)
                shutil.copyfile(MANIFEST_PATH, manifest_arg)
                shutil.copyfile(N2_PAYLOAD, n2_arg)
            else:
                payload_arg, manifest_arg, n2_arg = PAYLOAD_DIR, MANIFEST_PATH, N2_PAYLOAD
            args = [
                "make",
                "--device", str(device.get("node") or ""),
                "--payload-dir", str(payload_arg),
                "--manifest", str(manifest_arg),
                "--payload-file", str(n2_arg),
                "--backup-file", str(backup_file),
                "--confirm-phrase", CONFIRM_PHRASE,
                "--progress-file", str(progress_file),
                "--result-file", str(result_file),
            ]
            if platform.system() == "Windows":
                args += ["--disk", str(_device_number(device.get("id")))]
        with JOB_LOCK:
            JOB["stage"] = "precheck"
            JOB["mode"] = mode
            JOB["message"] = ("正在打包 LVM 离线镜像并准备管理员授权…" if mode == "lvm"
                              else "正在校验负载与准备管理员授权…")
            JOB["logs"].append(f"{time.strftime('%H:%M:%S')}  [" + ("300.12 LVM" if mode == "lvm" else "N-2 旧固件") +
                               f"] 开始制作 {device.get('name')}（{device.get('id')}），请在弹出的授权窗口允许")
        rc, message = usb_core.run_privileged_helper(args, timeout=1800)
        result = None
        if result_file.exists():
            try:
                result = json.loads(result_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                result = None
        if result is None:
            result = {"ok": False, "error": message or f"helper 未返回结果（退出码 {rc}）"}
        if stage_dir is not None and result.get("ok"):
            # 暂存区会被清理，把原扇区备份（N-2 恢复用）和结果搬回工具目录 backups/<job_id>/
            try:
                if backup_file.is_file():
                    shutil.copyfile(backup_file, persist_dir / "original_sector.bin")
                    result["backup_file"] = f"backups/{job_id}/original_sector.bin"
                (persist_dir / "result.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as exc:
                _append_log(f"保存备份文件失败：{exc}")
        if result.get("ok"):
            # 制作完成后保持挂载，由界面提供“弹出”按钮；这里记录成功
            with JOB_LOCK:
                JOB.update(state="done", stage="done", message=result.get("message") or "制作完成",
                           result=result, error="", finished_at=time.time())
            if mode == "lvm":
                _append_log("制作完成：LVM 镜像 " + str(result.get("image_bytes")) + " 字节（负载 " +
                            str(result.get("payload_bytes")) + " 字节），回读校验 " +
                            ("通过" if result.get("readback_ok") else "未知"))
            else:
                _append_log("制作完成：N-2 扇区 " + str(result.get("target_sector")) +
                            "，回读校验 " + ("通过" if result.get("readback_ok") else "未知"))
        else:
            err = str(result.get("error") or message or "制作失败")
            with JOB_LOCK:
                JOB.update(state="error", stage=str(result.get("stage") or "error"), message=err,
                           result=result, error=err, finished_at=time.time())
            _append_log("制作失败：" + err)
    except Exception as exc:  # noqa: BLE001
        with JOB_LOCK:
            JOB.update(state="error", error=f"内部错误：{exc}", message=f"内部错误：{exc}", finished_at=time.time())
        _append_log(f"内部错误：{exc}")
    finally:
        stop_event.set()
        tailer.join(timeout=2)
        if stage_dir is not None:
            shutil.rmtree(stage_dir, ignore_errors=True)


def start_make(device_id: str, mode: str = "n2", reinstall_pb: bool = False):
    mode = "lvm" if str(mode).lower() == "lvm" else "n2"
    with JOB_LOCK:
        if JOB["state"] == "running":
            return False, "已有制作任务正在进行，请等待完成"
    info = payload_info()
    if not info.get("ok"):
        return False, info.get("error") or "负载清单不可用"
    if mode == "lvm":
        li = lvm_info(info.get("bytes") or 0)
        if not li.get("ok"):
            return False, li.get("error") or "LVM 模式资产不完整"
    else:
        if not N2_PAYLOAD.is_file() or N2_PAYLOAD.stat().st_size != 512:
            return False, "缺少 n2_payload.bin 或长度不是 512 字节"
    devices, err = list_devices(info["bytes"])
    if err:
        return False, err
    device = next((d for d in devices if d["id"] == device_id), None)
    if not device:
        return False, "未找到该 U 盘，请重新插拔后刷新"
    if not device["can_make"]:
        return False, "该 U 盘不满足制作条件：" + "；".join(device["reasons"])
    job_id = time.strftime("%Y%m%d_%H%M%S")
    workdir = BACKUP_ROOT / job_id
    workdir.mkdir(parents=True, exist_ok=True)
    with JOB_LOCK:
        JOB.update(state="running", mode=mode, job_id=job_id, device_id=device_id,
                   device_name=device.get("name") or device_id,
                   stage="precheck", message="准备中…", logs=[], started_at=time.time(), finished_at=0.0,
                   result=None, error="")
    threading.Thread(target=_run_make_job, args=(device, job_id, workdir, mode, reinstall_pb), daemon=True).start()
    return True, ""


def inspect_lvm(device: dict) -> dict:
    """读取车机回写到 U 盘的 LVM 模式安装结果（状态扇区 + 日志），只读。"""
    # 放在 /private/tmp（不受 TCC 保护），避免提权后的 root 进程读写 $TMPDIR 受限
    tmpdir = Path(tempfile.mkdtemp(prefix="tesla-inspect-", dir="/private/tmp"))
    result_file = tmpdir / "inspect.json"
    args = ["inspect-lvm", "--device", str(device.get("node") or ""), "--result-file", str(result_file)]
    try:
        rc, message = usb_core.run_privileged_helper(args, timeout=180)
        res = None
        if result_file.exists():
            try:
                res = json.loads(result_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                res = None
        if res is None:
            res = {"ok": False, "error": message or f"读取失败（退出码 {rc}）"}
        return res
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def verify_lvm(device: dict) -> dict:
    """只读校验 U 盘上的 300.12 LVM 镜像（PV 元数据 / loader / agent / 负载 / 车机执行记录）。"""
    # 放在 /private/tmp（不受 TCC 保护），避免提权后的 root 进程读写 $TMPDIR 受限
    tmpdir = Path(tempfile.mkdtemp(prefix="tesla-verify-", dir="/private/tmp"))
    result_file = tmpdir / "verify.json"
    args = ["verify-lvm", "--device", str(device.get("node") or ""), "--result-file", str(result_file)]
    try:
        rc, message = usb_core.run_privileged_helper(args, timeout=180)
        res = None
        if result_file.exists():
            try:
                res = json.loads(result_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                res = None
        if res is None:
            res = {"ok": False, "error": message or f"校验失败（退出码 {rc}）"}
        return res
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tesla 离线安装盘制作工具</title>
<style>
  :root {
    --bg: #f4f5f7; --card: #ffffff; --ink: #16181d; --muted: #6b7280; --line: #e5e7eb;
    --accent: #e11d2e; --accent-ink: #fff; --ok: #15803d; --ok-bg: #ecfdf3;
    --warn: #b45309; --warn-bg: #fffbeb; --err: #b91c1c; --err-bg: #fef2f2;
    --blue: #1d4ed8; --blue-bg: #eff6ff;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; }
  body {
    background: var(--bg); color: var(--ink);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB",
                 "Microsoft YaHei", "Segoe UI", Roboto, sans-serif;
    font-size: 14px; line-height: 1.55; -webkit-font-smoothing: antialiased;
  }
  .wrap { max-width: 1080px; margin: 0 auto; padding: 26px 20px 48px; }
  header { display: flex; align-items: center; gap: 14px; margin-bottom: 6px; }
  .logo { width: 44px; height: 44px; border-radius: 12px; background: #111318; color: #fff;
          display: flex; align-items: center; justify-content: center; font-weight: 800; font-size: 22px; letter-spacing: -1px; }
  h1 { font-size: 21px; margin: 0; font-weight: 700; letter-spacing: 0.2px; }
  .sub { color: var(--muted); font-size: 13px; margin-top: 2px; }
  .steps { display: flex; flex-wrap: wrap; gap: 8px; margin: 16px 0 20px; }
  .step { background: var(--card); border: 1px solid var(--line); border-radius: 999px;
          padding: 6px 12px; font-size: 12.5px; color: #374151; display: flex; gap: 7px; align-items: center; }
  .step b { display: inline-flex; width: 18px; height: 18px; border-radius: 50%; background: #111318; color: #fff;
            align-items: center; justify-content: center; font-size: 11px; font-weight: 700; }
  .grid { display: grid; grid-template-columns: 1.08fr 0.92fr; gap: 18px; align-items: start; }
  @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 18px; box-shadow: 0 1px 2px rgba(16,24,40,.04); }
  .card + .card { margin-top: 16px; }
  .card h2 { font-size: 14.5px; margin: 0 0 12px; display: flex; align-items: center; justify-content: space-between; gap: 10px; }
  .btn { appearance: none; border: 1px solid var(--line); background: #fff; color: var(--ink);
         border-radius: 9px; padding: 8px 14px; font-size: 13.5px; cursor: pointer; font-weight: 600; }
  .btn:hover { background: #f9fafb; }
  .btn:disabled { opacity: .45; cursor: not-allowed; }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-ink); padding: 12px 18px; font-size: 15px; width: 100%; border-radius: 11px; }
  .btn.primary:hover { background: #c8182a; }
  .btn.small { padding: 5px 10px; font-size: 12.5px; font-weight: 500; }
  .devlist { display: flex; flex-direction: column; gap: 10px; }
  .dev { border: 1.5px solid var(--line); border-radius: 12px; padding: 12px 14px; cursor: pointer; transition: border-color .15s, background .15s; display: flex; gap: 12px; align-items: flex-start; }
  .dev:hover { background: #fafafa; }
  .dev.sel { border-color: #111318; background: #fbfbfc; }
  .dev.dis { opacity: .62; cursor: not-allowed; }
  .radio { width: 17px; height: 17px; border-radius: 50%; border: 2px solid #9ca3af; flex: 0 0 auto; margin-top: 2px; position: relative; }
  .dev.sel .radio { border-color: var(--accent); }
  .dev.sel .radio::after { content: ""; position: absolute; inset: 3px; border-radius: 50%; background: var(--accent); }
  .dev .name { font-weight: 650; font-size: 14.5px; word-break: break-all; }
  .dev .meta { color: var(--muted); font-size: 12.5px; margin-top: 3px; }
  .tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 7px; }
  .tag { font-size: 11.5px; padding: 2px 8px; border-radius: 999px; background: #f3f4f6; color: #374151; font-weight: 500; }
  .tag.g { background: var(--ok-bg); color: var(--ok); }
  .tag.r { background: var(--err-bg); color: var(--err); }
  .tag.b { background: var(--blue-bg); color: var(--blue); }
  .empty { color: var(--muted); text-align: center; padding: 26px 8px; font-size: 13.5px; }
  .warnbox { background: var(--warn-bg); border: 1px solid #fde68a; color: #78350f; border-radius: 10px; padding: 10px 12px; font-size: 12.8px; margin: 4px 0 12px; }
  .errbox { background: var(--err-bg); border: 1px solid #fecaca; color: var(--err); border-radius: 10px; padding: 10px 12px; font-size: 13px; margin: 10px 0 0; white-space: pre-wrap; word-break: break-word; }
  .okbox { background: var(--ok-bg); border: 1px solid #bbf7d0; color: #14532d; border-radius: 10px; padding: 12px 14px; font-size: 13px; margin-top: 10px; }
  .okbox b { font-size: 14px; }
  .check { display: flex; gap: 9px; align-items: flex-start; font-size: 13px; margin: 8px 0 14px; cursor: pointer; user-select: none; }
  .check input { margin-top: 2px; width: 15px; height: 15px; accent-color: var(--accent); }
  .payload-list { list-style: none; padding: 0; margin: 0; font-size: 13px; }
  .payload-list li { display: flex; gap: 8px; padding: 5px 0; border-bottom: 1px dashed #eef0f2; color: #374151; }
  .payload-list li:last-child { border-bottom: none; }
  .payload-list .dot { color: var(--ok); font-weight: 700; flex: 0 0 auto; }
  .kv { display: flex; justify-content: space-between; gap: 12px; font-size: 12.8px; color: #4b5563; padding: 3px 0; }
  .kv b { color: var(--ink); font-weight: 600; }
  .progress { margin-top: 14px; }
  .stages { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
  .st { font-size: 11.8px; padding: 3px 9px; border-radius: 999px; background: #f3f4f6; color: #6b7280; }
  .st.cur { background: #111318; color: #fff; animation: pulse 1.3s infinite; }
  .st.done { background: var(--ok-bg); color: var(--ok); }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: .55; } }
  .msg { font-size: 13px; color: #374151; margin: 6px 0; }
  pre.log { background: #0f1115; color: #d1d5db; border-radius: 10px; padding: 10px 12px; font-size: 11.8px;
            line-height: 1.55; max-height: 170px; overflow: auto; margin: 10px 0 0; white-space: pre-wrap; word-break: break-all;
            font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .foot { color: var(--muted); font-size: 12.3px; margin-top: 22px; line-height: 1.8; }
  .foot b { color: #374151; }
  .badge { font-size: 11.5px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }
  .badge.run { background: var(--blue-bg); color: var(--blue); }
  .badge.ok { background: var(--ok-bg); color: var(--ok); }
  .badge.err { background: var(--err-bg); color: var(--err); }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .grow { flex: 1; }
  .tabs { display: flex; gap: 10px; margin: 16px 0 18px; flex-wrap: wrap; }
  .tab { appearance: none; border: 1.5px solid var(--line); background: #fff; border-radius: 12px; padding: 10px 16px;
         cursor: pointer; text-align: left; font-family: inherit; color: #374151; line-height: 1.35; }
  .tab b { display: block; font-size: 14.5px; color: var(--ink); font-weight: 700; }
  .tab span { display: block; font-size: 12px; color: var(--muted); margin-top: 2px; }
  .tab.on { border-color: var(--accent); background: #fff7f8; box-shadow: 0 0 0 1px var(--accent) inset; }
  .tab.on b { color: var(--accent); }
  .panel { display: none; }
  .panel.on { display: block; }
  .inspect { margin-top: 14px; padding-top: 12px; border-top: 1px dashed var(--line); }
  .inspect pre.log { max-height: 260px; }
  .support-box { background: #f9fafb; border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; font-size: 12.5px; color: #4b5563; margin-top: 10px; line-height: 1.7; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="logo">T</div>
    <div>
      <h1>Tesla 离线安装盘 · 制作工具</h1>
      <div class="sub">把任意 U 盘做成 Box 改装车机「一键自动安装盘」 · macOS 版</div>
    </div>
  </header>

  <div class="steps">
    <div class="step"><b>1</b> 插入 U 盘</div>
    <div class="step"><b>2</b> 在下面选中它</div>
    <div class="step"><b>3</b> 勾选确认并点「开始制作」</div>
    <div class="step"><b>4</b> 完成后弹出 U 盘，插到车机</div>
  </div>

  <div class="tabs">
    <button class="tab on" id="tabN2" type="button"><b>旧固件 · 2026.26.200.11</b><span>N-2 扇区方式 · U 盘做成 FAT32 安装盘（已验证）</span></button>
    <button class="tab" id="tabLvm" type="button"><b>新固件 · 2026.26.300.12</b><span>LVM 触发方式 · 整盘镜像（先装 PlaidBox 再装全部功能）</span></button>
  </div>

  <div class="grid">
    <div>
      <div class="card">
        <h2>检测到的 USB 设备
          <button class="btn small" id="refreshBtn">刷新</button>
        </h2>
        <div id="devErr" class="errbox" style="display:none"></div>
        <div class="devlist" id="devlist"><div class="empty">正在检测 U 盘…</div></div>
        <div class="meta" id="platInfo" style="color:var(--muted);font-size:12px;margin-top:10px"></div>
      </div>

      <div class="panel on" id="panelN2">
      <div class="card" id="makeCard">
        <h2>开始制作（旧固件 · N-2 方式）</h2>
        <div class="warnbox">
          制作会把所选 U 盘 <b>整个清空</b> 并重新格式化为 MBR + FAT32，写入离线安装负载（<span id="payloadSize">…</span>）和 N-2 触发指令。
          请确认里面没有重要数据。制作过程约 1~3 分钟，需要管理员授权。
        </div>
        <label class="check" id="confirmWrap">
          <input type="checkbox" id="confirmChk">
          <span>我确认已选中的 U 盘里没有需要保留的数据，同意清空并制作安装盘</span>
        </label>
        <button class="btn primary" id="makeBtn" disabled>开始制作</button>
        <div id="progressWrap" class="progress" style="display:none">
          <div class="stages" id="stages"></div>
          <div class="msg" id="stageMsg"></div>
          <div class="msg" id="elapsed" style="color:var(--muted)"></div>
          <pre class="log" id="logBox"></pre>
        </div>
        <div id="resultWrap"></div>
      </div>
      </div>

      <div class="panel" id="panelLvm">
        <div class="card" id="lvmCard">
          <h2>开始制作（新固件 · 2026.26.300.12 · LVM 方式）</h2>
          <div class="warnbox">
            适配 <b>2026.26.300.12（INFOZ，lvm2 2.03.31 / B_66030）</b>：把 U 盘<b>整盘重写</b>为 LVM2 PV 触发镜像（无分区表）：<br>
            ① 前 128MB 伪造 LVM2 PV 元数据（车机 udev 自动以 root 调 pvscan 时触发并执行 U 盘上的引导脚本）；<br>
            ② 引导脚本 → root 代理 → <b>先离线安装 PlaidBox v2.9.9（官方 ECDSA 签名校验）</b>，再<b>自动装全部功能</b>（自定义车模 / SR / AllPlay / 补丁 / 6 个应用包，即旧固件那套负载）；<br>
            ③ 制作约 1~3 分钟，U 盘需要 ≥ 约 <span id="lvmNeed">…</span> 空间，U 盘原有分区和文件<b>全部消失</b>。
          </div>
          <label class="check" id="lvmReinstallWrap">
            <input type="checkbox" id="lvmReinstallPbChk">
            <span><b>强制覆盖重装 PlaidBox v2.9.9</b>（即使车机已装过也不跳过，离线重新安装并保留已装应用与配置）</span>
          </label>
          <label class="check" id="lvmConfirmWrap">
            <input type="checkbox" id="lvmConfirmChk">
            <span>我确认已选中的 U 盘里没有需要保留的数据，同意整盘清空并写入 300.12 LVM 安装镜像</span>
          </label>
          <button class="btn primary" id="lvmMakeBtn" disabled>开始制作（300.12 LVM 安装盘）</button>
          <div id="lvmProgressWrap" class="progress" style="display:none">
            <div class="stages" id="lvmStages"></div>
            <div class="msg" id="lvmStageMsg"></div>
            <div class="msg" id="lvmElapsed" style="color:var(--muted)"></div>
            <pre class="log" id="lvmLogBox"></pre>
          </div>
          <div id="lvmResultWrap"></div>
          <div class="inspect">
            <button class="btn small" id="inspectBtn">读取车机安装结果</button>
            <button class="btn small" id="verifyBtn">校验 U 盘镜像</button>
            <div id="inspectWrap"></div>
            <div id="verifyWrap"></div>
          </div>
          <div class="support-box">
            <b>车机上怎么用（300.12）：</b>P 档驻车、屏幕亮着 → 把这支 U 盘<b>插上即可</b>（不用拔出）→ 等 1~2 分钟自动安装，屏幕会弹 PlaidBox 安装进度 → 装完拔下 U 盘插回电脑，点「读取车机安装结果」查看状态与日志。<br>
            <b>仅适配</b> 2026.26.300.12（B_66030 / lvm2 2.03.31 / 内核无 DISKSEQ）；OTA 升级或其它版本请改用旧固件栏或等适配更新。补丁按旧固件字节逐点校验，300.12 上不匹配的会自动跳过，不会刷坏车机。
          </div>
        </div>
      </div>
    </div>

    <div>
      <div class="card">
        <h2>会装进别人车机的内容</h2>
        <ul class="payload-list">
          <li><span class="dot">✓</span><span>PlaidBox 商店启用 + 开机自启，6 个离线应用包：<b>顶栏胶囊 sys.hud</b>、<b>工具箱 tesla.toolbox</b>、<b>Tailscale</b>、<b>ZeroTier</b>、<b>Root Cockpit</b>、<b>车机 WiFi 热点</b></span></li>
          <li><span class="dot">✓</span><span>功能补丁：<b>自动换挡</b>、<b>智能召唤 1000m</b>、<b>车侧实时摄像头 + 远程哨兵直播</b>、<b>哨兵模式</b>、<b>行车观影</b>、<b>喇叭音效</b>、<b>AI 远光灯</b>（按 2026.26.200.11 字节逐点校验，不匹配自动跳过）</span></li>
          <li><span class="dot">✓</span><span><b>车辆模型管理器 + F1 SF-26 等自定义车模</b> + 解除 P 档切换限制 + <b>换档锁定自定义车模</b></span></li>
          <li><span class="dot">✓</span><span><b>AllPlay 无线 CarPlay</b>（重启后自动恢复）</span></li>
          <li><span class="dot">✓</span><span>侧载图标同步，防止图标消失；装完后每次车机重启插拔 U 盘即可离线恢复全部功能</span></li>
          <li style="color:var(--muted)"><span class="dot" style="color:#9ca3af">–</span><span>Grok 默认不装（依赖个人 Mac 后端，已从负载移除）；<b>SR 显示增强</b>补丁产物已随盘安装（默认自定义车模生效），把 config 里 INCLUDE_SR=1 再插拔一次 U 盘即切到 SR</span></li>
        </ul>
      </div>

      <div class="card">
        <h2>制作完成后怎么用（写在 U 盘 README.txt）</h2>
        <div style="font-size:13px;color:#374151;line-height:1.9">
          <b>第一次装（全新 Box 车机）：</b><br>
          ① P 档驻车、屏幕亮着；② U 盘插上车机等 5 秒；③ <b>拔出</b>（这一步触发引导）；④ <b>马上插回去保持插着</b>；⑤ 等 3~6 分钟自动装完（期间黑屏重启属正常）。<br>
          <b>之后每次车机重启恢复：</b>插上 5 秒再拔出，等约 1 分钟（屏幕闪一下重启桌面）即可。
        </div>
        <div class="kv" style="margin-top:10px"><span>只适用于</span><b>PlaidBox（Box 商店）改装车机</b></div>
        <div class="kv"><span>无商店的普通车机</span><b>脚本检测到后直接退出，不会乱改</b></div>
      </div>
      <div class="card">
        <h2>本工具</h2>
        <div class="kv"><span>运行平台</span><b id="kvPlat">-</b></div>
        <div class="kv"><span>管理员授权</span><b id="kvElev">-</b></div>
        <div class="kv"><span>负载文件数 / 大小</span><b id="kvPayload">-</b></div>
        <div class="kv"><span>负载清单生成时间</span><b id="kvBuilt">-</b></div>
        <div class="kv"><span>300.12 LVM 模式</span><b id="kvLvm">-</b></div>
      </div>
    </div>
  </div>

  <div class="foot">
    <b>注意：</b>① 本工具只枚举 USB 外置存储，内置硬盘/系统盘不会出现在列表中，后台也会再次独立复核；② 制作会格式化 U 盘，请提前备份；③ 原 N-2 扇区会备份在本工具目录 backups/ 下；
    ④ 功能补丁与固件版本绑定（默认面向 2026.26.200.11 INFOZ），其它固件逐点校验失败会自动跳过，不会刷坏车机。
  </div>
</div>

<script>
const STAGES = [
  ["precheck", "校验负载"],
  ["format", "格式化 U 盘"],
  ["mount", "等待挂载"],
  ["copy", "拷贝负载并校验"],
  ["write_n2", "写入触发扇区"],
  ["remount", "重新挂载"],
  ["done", "完成"]
];
const LVM_STAGES = [
  ["payload", "打包离线负载"],
  ["image", "组装 LVM 镜像"],
  ["precheck", "复核 U 盘"],
  ["write", "整盘写入 U 盘"],
  ["verify", "回读校验"],
  ["eject", "弹出 U 盘"],
  ["done", "完成"]
];
const $ = (id) => document.getElementById(id);
let selected = null;
let devices = [];
let payload = null;
let lvm = null;
let lvmOk = false;
let jobState = "idle";
let busy = false;
let lastKey = "";

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function renderDevices() {
  const box = $("devlist");
  box.innerHTML = "";
  if (!devices.length) {
    box.appendChild(el("div", "empty", "没有检测到 USB 外设。请插好 U 盘后点右上角「刷新」。"));
    return;
  }
  devices.forEach(d => {
    const card = el("div", "dev" + (selected === d.id ? " sel" : "") + (d.can_make ? "" : " dis"));
    card.onclick = () => { if (!d.can_make || busy) return; selected = d.id; renderDevices(); updateMakeBtn(); };
    const radio = el("div", "radio");
    const body = el("div", "grow");
    body.appendChild(el("div", "name", d.name + "  ·  " + d.size_human));
    body.appendChild(el("div", "meta", d.id + " · " + d.bus + " · 分区表 " + (d.scheme || "未识别") +
      (d.mounted ? (" · 已挂载 " + (d.mount_points.join(", ") || "")) : " · 未挂载")));
    const tags = el("div", "tags");
    if (d.can_make) {
      tags.appendChild(el("span", "tag g", "可制作"));
      tags.appendChild(el("span", "tag", "将格式化为 " + d.part_human + " FAT32（尾部留空）"));
    } else {
      tags.appendChild(el("span", "tag r", "不可用"));
      d.reasons.forEach(r => tags.appendChild(el("span", "tag r", r)));
    }
    if (d.sector_size) tags.appendChild(el("span", "tag b", "扇区 " + d.sector_size + "B"));
    body.appendChild(tags);
    card.appendChild(radio);
    card.appendChild(body);
    box.appendChild(card);
  });
  // 自动选中第一个可用设备
  if (selected && !devices.some(d => d.id === selected)) selected = null;
  if (!selected) {
    const first = devices.find(d => d.can_make);
    if (first) { selected = first.id; renderDevices(); }
  }
  updateMakeBtn();
}

function updateMakeBtn() {
  const can = selected && devices.some(d => d.id === selected && d.can_make) && !busy;
  $("makeBtn").disabled = !(can && $("confirmChk").checked);
  $("lvmMakeBtn").disabled = !(can && $("lvmConfirmChk").checked && lvmOk);
  $("inspectBtn").disabled = !(selected && !busy);
  $("verifyBtn").disabled = !(selected && !busy);
}

function jobLogs(job) {
  if (Array.isArray(job.logs)) return job.logs;
  if (job.logs === null || job.logs === undefined || job.logs === "") return [];
  return [String(job.logs)];
}

function renderStageList(wrapId, stages, stage, state) {
  const wrap = $(wrapId);
  wrap.innerHTML = "";
  let curIdx = stages.findIndex(s => s[0] === stage);
  if (state === "done") curIdx = stages.length;
  stages.forEach((s, i) => {
    let cls = "st";
    if (state === "done" || i < curIdx) cls += " done";
    else if (i === curIdx) cls += " cur";
    wrap.appendChild(el("span", cls, (state === "done" || i < curIdx ? "✓ " : "") + s[1]));
  });
}

function renderStages(stage, state) {
  renderStageList("stages", STAGES, stage, state);
}

function renderJobLvm(job) {
  if (job.state !== "idle") $("lvmProgressWrap").style.display = "block";
  if (job.state === "running") {
    renderStageList("lvmStages", LVM_STAGES, job.stage, "running");
    $("lvmStageMsg").textContent = job.message || "制作中…";
    $("lvmElapsed").textContent = "已用时 " + (job.elapsed || 0) + " 秒 · 正在处理 U 盘，请勿拔盘、不要关闭授权窗口";
    $("lvmLogBox").textContent = jobLogs(job).join("\n");
    $("lvmLogBox").scrollTop = $("lvmLogBox").scrollHeight;
    $("lvmResultWrap").innerHTML = "";
    $("lvmMakeBtn").disabled = true;
    $("refreshBtn").disabled = true;
    document.querySelectorAll(".dev").forEach(e => e.classList.add("dis"));
    return;
  }
  $("refreshBtn").disabled = false;
  if (job.state === "done" && job.result) {
    renderStageList("lvmStages", LVM_STAGES, "done", "done");
    $("lvmStageMsg").textContent = "制作完成";
    $("lvmElapsed").textContent = "用时 " + (job.elapsed || 0) + " 秒";
    $("lvmLogBox").textContent = jobLogs(job).join("\n");
    const r = job.result;
    const wrap = $("lvmResultWrap");
    wrap.innerHTML = "";
    const box = el("div", "okbox");
    box.innerHTML = "<b>✓ 2026.26.300.12 LVM 离线安装盘制作完成（已回读校验）</b><br>" +
      "整盘镜像 " + ((r.image_bytes || 0) / 1048576).toFixed(0) + " MB（PV 基底 128MB + 离线负载 " + ((r.payload_bytes || 0) / 1048576).toFixed(0) + " MB）<br>" +
      "负载落点：LBA " + (r.payload_lba ?? "-") + " · 状态扇区 LBA " + (r.status_lba ?? "-") + " · 日志 LBA " + (r.log_lba ?? "-") + "<br>" +
      "镜像 SHA-256：" + String(r.image_sha256 || "").slice(0, 16) + "…（回读一致）<br><br>" +
      "<b>下一步：</b>拔下 U 盘 → 车机 P 档驻车、屏幕亮着 → 直接插上 U 盘（不用拔出）→ 等 1~2 分钟自动安装（屏幕会弹 PlaidBox 安装进度）→ 装完拔下 U 盘插回电脑，点下面「读取车机安装结果」看日志。";
    wrap.appendChild(box);
    const row = el("div", "row");
    row.style.marginTop = "10px";
    const ej = el("button", "btn", "安全弹出 U 盘");
    ej.onclick = async () => {
      ej.disabled = true;
      try {
        const res = await fetch("/api/eject", { method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({ device_id: r.device || job.device_id }) }).then(r => r.json());
        ej.textContent = res.ok ? (res.message || "已弹出") : ("弹出失败：" + (res.error || ""));
      } catch (e) { ej.textContent = "弹出失败：" + e; }
    };
    row.appendChild(ej);
    wrap.appendChild(row);
    return;
  }
  if (job.state === "error") {
    renderStageList("lvmStages", LVM_STAGES, job.stage, "error");
    $("lvmStageMsg").textContent = "制作失败";
    $("lvmElapsed").textContent = "用时 " + (job.elapsed || 0) + " 秒";
    $("lvmLogBox").textContent = jobLogs(job).join("\n");
    $("lvmResultWrap").innerHTML = "";
    const box = el("div", "errbox");
    box.textContent = "制作失败：" + (job.error || "未知错误") + "\n重新插拔 U 盘后点「刷新」再试一次。";
    $("lvmResultWrap").appendChild(box);
    return;
  }
}

function renderJob(job) {
  jobState = job.state;
  busy = job.state === "running";
  if (job.mode === "lvm") {
    renderJobLvm(job);
    updateMakeBtn();
    return;
  }
  if (job.state !== "idle") $("progressWrap").style.display = "block";
  if (job.state === "running") {
    renderStages(job.stage, "running");
    $("stageMsg").textContent = job.message || "制作中…";
    $("elapsed").textContent = "已用时 " + (job.elapsed || 0) + " 秒 · 请保持授权窗口/终端打开，不要拔 U 盘";
    $("logBox").textContent = jobLogs(job).join("\n");
    $("logBox").scrollTop = $("logBox").scrollHeight;
    $("resultWrap").innerHTML = "";
    $("makeBtn").disabled = true;
    $("refreshBtn").disabled = true;
    document.querySelectorAll(".dev").forEach(e => e.classList.add("dis"));
    return;
  }
  $("refreshBtn").disabled = false;
  if (job.state === "done" && job.result) {
    renderStages("done", "done");
    $("stageMsg").textContent = "制作完成";
    $("elapsed").textContent = "用时 " + (job.elapsed || 0) + " 秒";
    $("logBox").textContent = jobLogs(job).join("\n");
    const r = job.result;
    const wrap = $("resultWrap");
    wrap.innerHTML = "";
    const box = el("div", "okbox");
    box.innerHTML = "<b>✓ 安装盘制作完成（已回读校验）</b><br>" +
      "文件 " + (r.files_copied ?? "-") + " 个 / " + ((r.bytes_copied || 0) / 1048576).toFixed(1) + " MB 已拷贝到 U 盘<br>" +
      "N-2 触发扇区：" + (r.target_sector ?? "-") + "（SHA-256 回读一致）<br>" +
      "原扇区备份：" + (r.backup_file || "backups/ 下") + "<br>" +
      "挂载点：" + (r.mount_point || "-") + "<br><br>" +
      "<b>下一步：</b>先点下面按钮安全弹出 U 盘 → 拿到 Box 车机上：P 档 → 插 5 秒 → 拔出 → 插回保持插着等 3~6 分钟自动装完。";
    wrap.appendChild(box);
    const row = el("div", "row");
    row.style.marginTop = "10px";
    const ej = el("button", "btn", "安全弹出 U 盘");
    ej.onclick = async () => {
      ej.disabled = true;
      try {
        const res = await fetch("/api/eject", { method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({ device_id: r.device || job.device_id }) }).then(r => r.json());
        ej.textContent = res.ok ? (res.message || "已弹出") : ("弹出失败：" + (res.error || ""));
      } catch (e) { ej.textContent = "弹出失败：" + e; }
    };
    row.appendChild(ej);
    wrap.appendChild(row);
    return;
  }
  if (job.state === "error") {
    renderStages(job.stage, "error");
    $("stageMsg").textContent = "制作失败";
    $("elapsed").textContent = "用时 " + (job.elapsed || 0) + " 秒";
    $("logBox").textContent = jobLogs(job).join("\n");
    $("resultWrap").innerHTML = "";
    const box = el("div", "errbox");
    box.textContent = "制作失败：" + (job.error || "未知错误") + "\n可重新插拔 U 盘后点「刷新」再试一次。";
    $("resultWrap").appendChild(box);
    return;
  }
}

async function fetchState() {
  try {
    const s = await fetch("/api/state").then(r => r.json());
    payload = s.payload;
    $("kvPlat").textContent = s.platform || "-";
    $("kvElev").textContent = s.elevation || "-";
    $("payloadSize").textContent = payload.bytes_human;
    $("kvPayload").textContent = payload.files + " 个 / " + payload.bytes_human;
    $("kvBuilt").textContent = payload.created_at || "-";
    lvm = s.lvm || {ok: false};
    lvmOk = !!lvm.ok;
    $("lvmNeed").textContent = lvm.ok ? lvm.need_human : "?";
    $("kvLvm").textContent = lvm.ok ? ("可用 · 镜像约 " + lvm.need_human) : (lvm.error || "不可用");
    $("platInfo").textContent = "本机：" + (s.platform || "") + " · " + (s.elevation || "");
    const key = JSON.stringify(s.devices.map(d => [d.id, d.size_bytes, d.mounted, d.can_make]));
    if (key !== lastKey) {
      lastKey = key;
      devices = s.devices || [];
      renderDevices();
    }
    if (s.device_error) { $("devErr").style.display = "block"; $("devErr").textContent = s.device_error; }
    else { $("devErr").style.display = "none"; }
    renderJob(s.job);
    updateMakeBtn();
  } catch (e) {
    // 服务退出或重启中，静默忽略
  }
}

function setMode(m) {
  $("tabN2").classList.toggle("on", m === "n2");
  $("tabLvm").classList.toggle("on", m === "lvm");
  $("panelN2").classList.toggle("on", m === "n2");
  $("panelLvm").classList.toggle("on", m === "lvm");
}
$("tabN2").onclick = () => setMode("n2");
$("tabLvm").onclick = () => setMode("lvm");
$("refreshBtn").onclick = () => { lastKey = ""; fetchState(); };
$("confirmChk").onchange = updateMakeBtn;
$("lvmConfirmChk").onchange = updateMakeBtn;
$("lvmMakeBtn").onclick = async () => {
  if (!selected) return;
  const dev = devices.find(d => d.id === selected);
  if (!dev) return;
  const reinstallPb = $("lvmReinstallPbChk").checked;
  if (!confirm("即将把整盘清空写入 2026.26.300.12 LVM 安装镜像" + (reinstallPb ? "（含强制覆盖重装 PlaidBox）" : "") + "：\n" + dev.name + "（" + dev.size_human + "，" + dev.id + "）\n\n确定继续制作吗？")) return;
  $("lvmMakeBtn").disabled = true;
  try {
    const res = await fetch("/api/make", { method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ device_id: selected, mode: "lvm", reinstall_pb: reinstallPb, confirm: true, phrase: "FORMAT-USB" }) }).then(r => r.json());
    if (!res.ok) { alert("无法开始：" + (res.error || "")); }
  } catch (e) { alert("请求失败：" + e); }
  fetchState();
};
$("inspectBtn").onclick = async () => {
  if (!selected) return;
  const w = $("inspectWrap");
  w.innerHTML = "";
  w.appendChild(el("div", "msg", "正在读取 U 盘上的车机安装结果（可能弹出管理员授权）…"));
  try {
    const res = await fetch("/api/inspect", { method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ device_id: selected }) }).then(r => r.json());
    w.innerHTML = "";
    if (!res.ok) { w.appendChild(el("div", "errbox", "读取失败：" + (res.error || "未知错误"))); return; }
    const st = String(res.status || "").trim();
    const lg = String(res.log || "").trim();
    if (!st && !lg) {
      w.appendChild(el("div", "msg", "这支 U 盘上还没有车机安装记录：请先按说明在车机上插入安装，再插回电脑读取。"));
      return;
    }
    if (st) {
      const b = el("div", "okbox");
      b.style.whiteSpace = "pre-wrap";
      b.textContent = st;
      w.appendChild(b);
    }
    if (lg) {
      const pre = el("pre", "log", lg);
      pre.style.maxHeight = "260px";
      w.appendChild(pre);
    }
  } catch (e) {
    w.innerHTML = "";
    w.appendChild(el("div", "errbox", "读取失败：" + e));
  }
};
$("verifyBtn").onclick = async () => {
  if (!selected) return;
  const w = $("verifyWrap");
  w.innerHTML = "";
  w.appendChild(el("div", "msg", "正在只读校验 U 盘上的 300.12 LVM 镜像（可能弹出管理员授权）…"));
  try {
    const res = await fetch("/api/verify-lvm", { method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ device_id: selected }) }).then(r => r.json());
    w.innerHTML = "";
    if (!res.ok) { w.appendChild(el("div", "errbox", "校验失败：" + (res.error || "未知错误"))); return; }
    const verdict = String(res.verdict || "");
    let boxCls = "warnbox", prefix = "! ";
    if (!res.image_ok && !res.foreign) { boxCls = "errbox"; prefix = "✗ "; }
    else if (res.triggered) {
      const first = (String(res.status || "").split("\n")[0] || "");
      const okRun = /rc=0\b/.test(first);
      boxCls = okRun ? "okbox" : "errbox";
      prefix = okRun ? "✓ " : "✗ ";
    }
    const vbox = el("div", boxCls);
    vbox.style.whiteSpace = "pre-wrap";
    vbox.textContent = prefix + verdict;
    w.appendChild(vbox);
    const list = el("div", "");
    list.style.marginTop = "8px";
    (res.checks || []).forEach(c => {
      const row = el("div", "");
      row.style.cssText = "display:flex;gap:8px;font-size:12.5px;line-height:1.7;color:#374151";
      const mark = el("span", "", c.ok ? "✓" : "✗");
      mark.style.cssText = "flex:none;font-weight:700;color:" + (c.ok ? "var(--ok)" : "var(--err)");
      const txt = el("span", "", "");
      const nm = el("b", "", c.name + "：");
      txt.appendChild(nm);
      txt.appendChild(document.createTextNode(c.detail || ""));
      row.appendChild(mark);
      row.appendChild(txt);
      list.appendChild(row);
    });
    w.appendChild(list);
    const st = String(res.status || "").trim();
    const lg = String(res.log || "").trim();
    if (st) {
      const b = el("div", "okbox");
      b.style.whiteSpace = "pre-wrap";
      b.style.marginTop = "8px";
      b.textContent = st;
      w.appendChild(b);
    }
    if (lg) {
      const pre = el("pre", "log", lg);
      pre.style.maxHeight = "260px";
      w.appendChild(pre);
    }
  } catch (e) {
    w.innerHTML = "";
    w.appendChild(el("div", "errbox", "校验失败：" + e));
  }
};
$("makeBtn").onclick = async () => {
  if (!selected) return;
  const dev = devices.find(d => d.id === selected);
  if (!dev) return;
  if (!confirm("即将清空并格式化：\n" + dev.name + "（" + dev.size_human + "，" + dev.id + "）\n\n确定继续制作安装盘吗？")) return;
  $("makeBtn").disabled = true;
  try {
    const res = await fetch("/api/make", { method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ device_id: selected, mode: "n2", confirm: true, phrase: "FORMAT-USB" }) }).then(r => r.json());
    if (!res.ok) { alert("无法开始：" + (res.error || "")); }
  } catch (e) { alert("请求失败：" + e); }
  fetchState();
};

fetchState();
setInterval(fetchState, 1200);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "TeslaUsbMaker/1.0"

    def log_message(self, fmt, *args):  # 安静一点
        return

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 1_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/state":
            info = payload_info()
            devices, err = list_devices(info.get("bytes") or 0)
            self._json({
                "ok": True,
                "platform": usb_core.platform_label(),
                "elevation": usb_core.elevation_info().get("label"),
                "devices": devices,
                "device_error": err,
                "payload": info,
                "lvm": lvm_info(info.get("bytes") or 0),
                "job": snapshot(),
            })
            return
        if path == "/api/status":
            self._json({"ok": True, "job": snapshot()})
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._read_json()
        if path == "/api/make":
            if body.get("phrase") != CONFIRM_PHRASE or body.get("confirm") is not True:
                self._json({"ok": False, "error": "缺少确认（需勾选确认并提交 FORMAT-USB）"})
                return
            device_id = str(body.get("device_id") or "")
            ok, err = start_make(device_id, str(body.get("mode") or "n2"), reinstall_pb=bool(body.get("reinstall_pb")))
            self._json({"ok": ok, "error": err})
            return
        if path == "/api/inspect":
            info = payload_info()
            devices, _ = list_devices(info.get("bytes") or 0)
            device_id = str(body.get("device_id") or "")
            base_id = os.path.basename(device_id)
            device = next((d for d in devices
                           if d["id"] in (device_id, base_id) or d.get("node") == device_id), None)
            if not device:
                self._json({"ok": False, "error": "未找到该 U 盘（插好 U 盘后点「刷新」）"})
                return
            self._json(inspect_lvm(device))
            return
        if path == "/api/verify-lvm":
            info = payload_info()
            devices, _ = list_devices(info.get("bytes") or 0)
            device_id = str(body.get("device_id") or "")
            base_id = os.path.basename(device_id)
            device = next((d for d in devices
                           if d["id"] in (device_id, base_id) or d.get("node") == device_id), None)
            if not device:
                self._json({"ok": False, "error": "未找到该 U 盘（插好 U 盘后点「刷新」）"})
                return
            self._json(verify_lvm(device))
            return
        if path == "/api/eject":
            info = payload_info()
            devices, _ = list_devices(info.get("bytes") or 0)
            device_id = str(body.get("device_id") or "")
            base_id = os.path.basename(device_id)
            device = next((d for d in devices
                           if d["id"] in (device_id, base_id) or d.get("node") == device_id), None)
            if not device:
                self._json({"ok": False, "error": "未找到该设备（可能已被弹出）"})
                return
            ok, msg = _eject(device)
            self._json({"ok": ok, "message": msg, "error": "" if ok else msg})
            return
        self._json({"ok": False, "error": "未知接口"}, 404)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def find_port(preferred: int = 8788) -> int:
    import socket
    for port in range(preferred, preferred + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Tesla 离线安装盘制作工具")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)

    for need, label in ((PAYLOAD_DIR, "payload 目录"), (MANIFEST_PATH, "payload_manifest.json"), (N2_PAYLOAD, "n2_payload.bin")):
        if not need.exists():
            print(f"缺少 {label}：{need}\n请保持工具目录完整（payload/、payload_manifest.json、n2_payload.bin 与之同级）。")
            return 1

    port = args.port or find_port(8788)
    httpd = Server(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"Tesla 离线安装盘制作工具已启动：{url}")
    print("关闭本终端窗口或按 Ctrl+C 可退出。")
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
