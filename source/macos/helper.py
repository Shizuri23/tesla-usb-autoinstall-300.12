#!/usr/bin/env python3
"""特权辅助程序：只做一件事 —— 在整盘 N-2 扇区上做备份 / 写入 / 恢复 / 回读校验。

支持 macOS / Linux（/dev 设备节点）与 Windows（\\\\.\\PhysicalDriveN 物理磁盘）。
由 app.py 通过系统授权弹窗（macOS: osascript / Linux: pkexec / Windows: UAC）或管理员身份直接调用。
所有安全校验都会在这里独立重做一遍（不信任上层传入的参数）：
  * 设备逻辑块大小必须为 512 字节
  * 设备总扇区数必须与预检一致，目标扇区必须恰好为 N-2
  * 扇区 0 必须带 0x55AA 的 MBR 签名，禁止 GPT 保护性 MBR（0xEE）
  * 目标扇区不能落在 MBR 任何分区表项覆盖的范围内
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import gzip
import io
import re
import tarfile
import os
import platform
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

SECTOR = 512

DKIOCGETBLOCKCOUNT = 0x40086411  # _IOR('d', 17, uint64_t)  macOS
DKIOCGETBLOCKSIZE = 0x40046418   # _IOR('d', 24, uint32_t)  macOS
BLKGETSIZE64 = 0x80081272        # Linux
BLKSSZGET = 0x1268               # Linux


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_at(fd: int, offset: int, size: int) -> bytes:
    try:
        return os.pread(fd, size, offset)
    except (AttributeError, OSError):
        os.lseek(fd, offset, os.SEEK_SET)
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)


def _write_at(fd: int, offset: int, data: bytes) -> int:
    try:
        return os.pwrite(fd, data, offset)
    except (AttributeError, OSError):
        os.lseek(fd, offset, os.SEEK_SET)
        total = 0
        while total < len(data):
            n = os.write(fd, data[total:])
            if n <= 0:
                break
            total += n
        return total


def _win_open(path: str, write: bool):
    """Windows：用 CreateFileW 打开物理磁盘（写模式带 FILE_FLAG_WRITE_THROUGH），再包成 Python fd。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x00000080
    FILE_FLAG_WRITE_THROUGH = 0x80000000
    access = GENERIC_READ | (GENERIC_WRITE if write else 0)
    flags = FILE_ATTRIBUTE_NORMAL | (FILE_FLAG_WRITE_THROUGH if write else 0)
    handle = k32.CreateFileW(path, access, FILE_SHARE_READ | FILE_SHARE_WRITE, None,
                             OPEN_EXISTING, flags, None)
    if handle in (None, 0) or handle == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        raise OSError(err, f"CreateFileW 失败（WinError {err}）")
    try:
        fd_flags = (os.O_RDWR if write else os.O_RDONLY) | getattr(os, "O_BINARY", 0)
        return msvcrt.open_osfhandle(handle, fd_flags)
    except OSError:
        k32.CloseHandle(handle)
        raise


def _open_device(path: str, write: bool) -> int:
    """打开原始设备（或测试用普通文件），返回 fd。"""
    if platform.system() == "Windows" and path.startswith("\\\\.\\"):
        return _win_open(path, write)
    return os.open(path, os.O_RDWR if write else os.O_RDONLY)


def _win_disk_geometry(fd: int):
    """Windows：IOCTL_DISK_GET_DRIVE_GEOMETRY_EX 读取整盘字节数与每扇区字节数。"""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.DeviceIoControl.restype = wintypes.BOOL
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    IOCTL_DISK_GET_DRIVE_GEOMETRY_EX = 0x000700A0
    buf = ctypes.create_string_buffer(256)
    returned = wintypes.DWORD(0)
    ok = k32.DeviceIoControl(msvcrt.get_osfhandle(fd), IOCTL_DISK_GET_DRIVE_GEOMETRY_EX, None, 0,
                             buf, len(buf), ctypes.byref(returned), None)
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(err, f"DeviceIoControl(DISK_GEOMETRY_EX) 失败（WinError {err}）")
    _cyl, _media, _tracks, _spt, bytes_per_sector, disk_size = struct.unpack_from("<QIIIIQ", buf.raw, 0)
    if not bytes_per_sector:
        raise OSError(0, "设备报告的逻辑扇区大小为 0")
    return int(disk_size // bytes_per_sector), int(bytes_per_sector)


def _mac_diskutil_geometry(device: str):
    """macOS：ioctl 不可用时回退 diskutil，返回 (总扇区数, 逻辑块大小)。"""
    import plistlib
    did = os.path.basename(device)
    proc = subprocess.run(["diskutil", "info", "-plist", did], capture_output=True, timeout=25)
    info = plistlib.loads(proc.stdout)
    size = int(info.get("TotalSize") or 0)
    bs = int(info.get("DeviceBlockSize") or 512)
    if bs <= 0:
        bs = 512
    return int(size // bs), int(bs)


def device_geometry(fd: int, path: str):
    """返回 (总扇区数, 逻辑块大小)。/dev 与 \\\\.\\PhysicalDriveN 走 ioctl，普通文件按 512B 扇区计算（测试用）。"""
    sysname = platform.system()
    if path.startswith("/dev/") and sysname == "Darwin":
        import fcntl
        buf = bytearray(8)
        try:
            fcntl.ioctl(fd, DKIOCGETBLOCKCOUNT, buf, True)
            blocks = struct.unpack("Q", buf)[0]
            buf2 = bytearray(4)
            fcntl.ioctl(fd, DKIOCGETBLOCKSIZE, buf2, True)
            bs = struct.unpack("I", buf2)[0]
            return int(blocks), int(bs)
        except OSError:
            # 部分沙箱/受限运行时拦截了 DKIOCGETBLOCK* ioctl，回退 diskutil 几何信息
            return _mac_diskutil_geometry(path)
    if path.startswith("/dev/") and sysname == "Linux":
        import fcntl
        buf = bytearray(8)
        fcntl.ioctl(fd, BLKGETSIZE64, buf)
        total_bytes = struct.unpack("Q", buf)[0]
        buf2 = bytearray(4)
        fcntl.ioctl(fd, BLKSSZGET, buf2)
        bs = struct.unpack("I", buf2)[0]
        return int(total_bytes // bs), int(bs)
    if sysname == "Windows" and path.startswith("\\\\.\\"):
        return _win_disk_geometry(fd)
    st = os.fstat(fd)
    return st.st_size // SECTOR, SECTOR


def parse_mbr(sector0: bytes):
    """解析 MBR 的 4 个主分区表项；无 0x55AA 签名时返回 None。"""
    if len(sector0) < SECTOR or sector0[510:512] != b"\x55\xaa":
        return None
    parts = []
    for i in range(4):
        entry = sector0[446 + 16 * i: 446 + 16 * (i + 1)]
        parts.append({
            "index": i + 1,
            "status": entry[0],
            "type": entry[4],
            "start": int.from_bytes(entry[8:12], "little"),
            "count": int.from_bytes(entry[12:16], "little"),
        })
    return parts


def prepare_target(fd: int, device: str, sector: int, expected_n, result: dict):
    """独立复核设备几何 + MBR + 目标扇区安全性。返回总扇区数；失败时写入 result['error'] 并返回 None。"""
    try:
        n, bs = device_geometry(fd, device)
    except OSError as exc:
        result["stage"] = "geometry"
        result["error"] = f"读取设备几何信息失败：{exc}"
        return None
    result["total_sectors"] = n
    result["block_size"] = bs
    if bs != SECTOR:
        result["stage"] = "geometry"
        result["error"] = f"设备逻辑块大小为 {bs} 字节，需要 512 字节"
        return None
    if n <= 2:
        result["stage"] = "geometry"
        result["error"] = "设备扇区数异常，拒绝操作"
        return None
    if expected_n is not None and n != expected_n:
        result["stage"] = "geometry"
        result["error"] = f"设备容量与预检不一致（期望 {expected_n} 扇区，实际 {n} 扇区），请刷新设备列表后重试"
        return None
    if sector != n - 2:
        result["stage"] = "verify"
        result["error"] = f"目标扇区必须为整盘 N-2（N={n}，收到 {sector}），拒绝操作"
        return None
    result["stage"] = "verify"
    try:
        sector0 = _read_at(fd, 0, SECTOR)
    except OSError as exc:
        result["error"] = f"读取扇区 0 失败：{exc}"
        return None
    if len(sector0) != SECTOR:
        result["error"] = "读取扇区 0 失败：返回字节数不足"
        return None
    parts = parse_mbr(sector0)
    if parts is None:
        result["error"] = "扇区 0 不是有效的 MBR（缺少 0x55AA 签名），拒绝操作"
        return None
    for part in parts:
        if part["count"] <= 0:
            continue
        if part["type"] == 0xEE:
            result["error"] = "检测到 GPT 保护性分区（类型 0xEE），拒绝操作"
            return None
        if part["start"] <= sector < part["start"] + part["count"]:
            result["error"] = f"目标扇区 {sector} 位于 MBR 分区 {part['index']} 内（LBA {part['start']}+{part['count']}），拒绝操作"
            return None
    result["mbr_partitions"] = parts
    return n


def _sync(fd: int):
    try:
        os.fsync(fd)
    except OSError:
        pass


def cmd_write(args) -> dict:
    result = {"ok": False, "op": "write", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    try:
        payload = Path(args.payload_file).read_bytes()
    except OSError as exc:
        return fail("payload", f"读取负载文件失败：{exc}")
    if len(payload) != SECTOR:
        return fail("payload", f"负载长度必须为 512 字节，实际 {len(payload)} 字节")
    result["payload_sha256"] = sha256_hex(payload)

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, True)
    except OSError as exc:
        return fail("open", f"无法以读写方式打开设备：{exc.strerror or exc}")
    try:
        if prepare_target(fd, args.device, args.sector, args.expected_total_sectors, result) is None:
            return fail(result.get("stage", "verify"), result.get("error", "预检失败"))

        # 1) 备份原始 N-2 扇区（先写临时文件再原子替换，并回读校验 SHA-256）
        result["stage"] = "backup"
        try:
            original = _read_at(fd, args.sector * SECTOR, SECTOR)
        except OSError as exc:
            return fail("backup", f"读取原始 N-2 扇区失败：{exc}")
        if len(original) != SECTOR:
            return fail("backup", "读取原始 N-2 扇区失败：返回字节数不足")
        result["original_sha256"] = sha256_hex(original)

        backup_path = Path(args.backup_file)
        try:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = backup_path.with_name(backup_path.name + ".tmp")
            with open(tmp, "wb") as handle:
                handle.write(original)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, backup_path)
            try:
                os.chmod(backup_path, 0o600)
            except OSError:
                pass
            if sha256_hex(backup_path.read_bytes()) != result["original_sha256"]:
                return fail("backup", "备份文件回读校验失败")
        except OSError as exc:
            return fail("backup", f"写入备份文件失败：{exc}")
        result["backup_file"] = str(backup_path)
        result["backup_sha256"] = result["original_sha256"]

        # 2) 只写整盘 N-2 扇区
        result["stage"] = "write"
        try:
            wrote = _write_at(fd, args.sector * SECTOR, payload)
        except OSError as exc:
            return fail("write", f"写入 N-2 扇区失败：{exc}")
        if wrote != SECTOR:
            return fail("write", f"写入不完整：{wrote}/512 字节")
        _sync(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    # 3) 重新打开设备逐字节回读校验
    result["stage"] = "readback"
    try:
        fd2 = _open_device(args.device, False)
        try:
            readback = _read_at(fd2, args.sector * SECTOR, SECTOR)
        finally:
            os.close(fd2)
    except OSError as exc:
        return fail("readback", f"回读校验失败：{exc}")
    if len(readback) != SECTOR:
        return fail("readback", "回读校验失败：返回字节数不足")
    result["readback_sha256"] = sha256_hex(readback)
    result["readback_ok"] = readback == payload
    if not result["readback_ok"]:
        return fail("readback", "回读内容与负载不一致，校验失败")
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def cmd_restore(args) -> dict:
    result = {"ok": False, "op": "restore", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    try:
        original = Path(args.restore_file).read_bytes()
    except OSError as exc:
        return fail("payload", f"读取备份文件失败：{exc}")
    if len(original) != SECTOR:
        return fail("payload", f"备份文件长度必须为 512 字节，实际 {len(original)} 字节")
    digest = sha256_hex(original)
    result["expected_sha256"] = args.expected_sha256 or digest
    result["backup_sha256"] = digest
    if args.expected_sha256 and digest != args.expected_sha256.lower():
        return fail("payload", "备份文件 SHA-256 与记录不一致，拒绝恢复")

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, True)
    except OSError as exc:
        return fail("open", f"无法以读写方式打开设备：{exc.strerror or exc}")
    try:
        if prepare_target(fd, args.device, args.sector, args.expected_total_sectors, result) is None:
            return fail(result.get("stage", "verify"), result.get("error", "预检失败"))
        result["stage"] = "write"
        try:
            wrote = _write_at(fd, args.sector * SECTOR, original)
        except OSError as exc:
            return fail("write", f"写回原扇区失败：{exc}")
        if wrote != SECTOR:
            return fail("write", f"写回不完整：{wrote}/512 字节")
        _sync(fd)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    result["stage"] = "readback"
    try:
        fd2 = _open_device(args.device, False)
        try:
            readback = _read_at(fd2, args.sector * SECTOR, SECTOR)
        finally:
            os.close(fd2)
    except OSError as exc:
        return fail("readback", f"回读校验失败：{exc}")
    if len(readback) != SECTOR:
        return fail("readback", "回读校验失败：返回字节数不足")
    result["readback_sha256"] = sha256_hex(readback)
    result["readback_ok"] = readback == original and result["readback_sha256"] == result["expected_sha256"]
    if not result["readback_ok"]:
        return fail("readback", "回读内容与备份不一致，校验失败")
    result["restored_sha256"] = result["readback_sha256"]
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def cmd_inspect(args) -> dict:
    """只读检查：读取整盘 N-2 扇区并返回十六进制内容（不做任何写入）。"""
    result = {"ok": False, "op": "inspect", "device": args.device, "sector": args.sector,
              "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    result["stage"] = "open"
    try:
        fd = _open_device(args.device, False)
    except OSError as exc:
        return fail("open", f"无法打开设备：{exc.strerror or exc}")
    try:
        try:
            n, bs = device_geometry(fd, args.device)
        except OSError as exc:
            return fail("geometry", f"读取设备几何信息失败：{exc}")
        result["total_sectors"] = n
        result["block_size"] = bs
        if bs != SECTOR:
            return fail("geometry", f"设备逻辑块大小为 {bs} 字节，需要 512 字节")
        if n <= 2:
            return fail("geometry", "设备扇区数异常，拒绝操作")
        if args.expected_total_sectors is not None and n != args.expected_total_sectors:
            return fail("geometry", f"设备容量与预检不一致（期望 {args.expected_total_sectors} 扇区，实际 {n} 扇区），请刷新设备列表后重试")
        if args.sector != n - 2:
            return fail("verify", f"目标扇区必须为整盘 N-2（N={n}，收到 {args.sector}）")
        try:
            data = _read_at(fd, args.sector * SECTOR, SECTOR)
        except OSError as exc:
            return fail("read", f"读取 N-2 扇区失败：{exc}")
        if len(data) != SECTOR:
            return fail("read", "读取 N-2 扇区失败：返回字节数不足")
        result["sector_hex"] = data.hex()
        result["sha256"] = sha256_hex(data)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    result["stage"] = "done"
    result["ok"] = True
    result["finished_at"] = now_iso()
    return result


def _powershell_exe() -> str:
    import shutil
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if exe:
        return exe
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.exists():
        return str(candidate)
    raise RuntimeError("未找到 powershell.exe（Windows 10/11 系统自带）")


def cmd_dismount(args) -> dict:
    """Windows：在管理员权限下移除该磁盘所有卷的盘符（临时卸载，重新插拔后恢复），不会写磁盘数据。"""
    result = {"ok": False, "op": "dismount", "disk": args.disk, "stage": "init", "started_at": now_iso()}

    def fail(stage: str, message: str) -> dict:
        result["stage"] = stage
        result["error"] = message
        result["finished_at"] = now_iso()
        return result

    if platform.system() != "Windows":
        return fail("platform", "dismount 仅在 Windows 下使用")
    disk = int(args.disk)
    if disk < 0:
        return fail("args", "磁盘编号无效")
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "$ProgressPreference = 'SilentlyContinue'\n"
        "$disk = %d\n"
        "try {\n"
        "  $parts = @(Get-Partition -DiskNumber $disk -ErrorAction Stop | Where-Object { $_.DriveLetter })\n"
        "  if ($parts.Count -eq 0) { Write-Output 'NO_VOLUMES'; exit 0 }\n"
        "  $letters = @()\n"
        "  foreach ($p in $parts) {\n"
        "    $letter = [string]$p.DriveLetter\n"
        "    Remove-PartitionAccessPath -DiskNumber $disk -PartitionNumber $p.PartitionNumber -AccessPath ($letter + ':\\') -ErrorAction Stop\n"
        "    $letters += $letter\n"
        "  }\n"
        "  Write-Output ('DISMISSED:' + ($letters -join ','))\n"
        "} catch { Write-Output ('ERROR:' + $_.Exception.Message); exit 1 }\n"
    ) % disk
    try:
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        proc = subprocess.run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                              capture_output=True, text=True, timeout=90)
    except Exception as exc:  # noqa: BLE001
        return fail("exec", f"卸载失败：{exc}")
    out = (proc.stdout or "").strip()
    if "NO_VOLUMES" in out:
        result.update(ok=True, letters=[], message="该磁盘当前没有已挂载的卷", finished_at=now_iso())
        return result
    if "DISMISSED:" in out:
        tail = out.split("DISMISSED:", 1)[1].strip().splitlines()[0]
        letters = [x.strip() for x in tail.split(",") if x.strip()]
        result.update(ok=True, letters=letters,
                      message="已卸载该磁盘上的卷（盘符已临时移除，重新插拔 U 盘后恢复）", finished_at=now_iso())
        return result
    message = out or (proc.stderr or "").strip() or "卸载失败"
    if "ERROR:" in message:
        message = message.split("ERROR:", 1)[1].strip()
    return fail("dismount", message)


def cmd_reformat(args) -> dict:
    """AI 协助修复：把「确认是外置 USB 且非系统盘」的 U 盘重建为 MBR + 4G FAT32（尾部留空）。

    仅在用户明确勾选确认后由 /api/ai-assist 调用；这里独立复核可移动 / 非系统 / 容量上限。
    """
    result = {"ok": False, "op": "reformat", "stage": "init", "started_at": now_iso()}
    if args.confirm_phrase != "FORMAT-USB":
        result.update(stage="confirm", error="缺少用户明确确认，已拒绝格式化")
        return result
    sysname = platform.system()
    try:
        if sysname == "Darwin":
            node = args.device
            import re
            if not re.fullmatch(r"/dev/disk\d+", node or ""):
                result.update(stage="args", error="设备节点格式无效")
                return result
            info = subprocess.run(["diskutil", "info", "-plist", node], capture_output=True, timeout=30)
            text = info.stdout.decode("utf-8", "replace")
            if (info.returncode != 0 or re.search(r"<key>Internal</key>\s*<true/>", text)
                    or re.search(r"<key>RemovableMedia</key>\s*<false/>", text)):
                result.update(stage="verify", error="该设备不是可移动外置磁盘，已拒绝格式化")
                return result
            if not (re.search(r"<key>RemovableMedia</key>\s*<true/>", text)
                    or re.search(r"<key>External</key>\s*<true/>", text)):
                result.update(stage="verify", error="无法确认该设备为外置 U 盘，已拒绝格式化")
                return result
            subprocess.run(["diskutil", "unmountDisk", node], capture_output=True, timeout=40)
            proc = subprocess.run(
                ["diskutil", "partitionDisk", node, "1", "MBR", "MS-DOS FAT32", "TESLA", "4G"],
                capture_output=True, text=True, timeout=180)
            if proc.returncode != 0:
                result.update(stage="diskutil", error=(proc.stderr or proc.stdout or "格式化失败").strip()[:400])
                return result
            result.update(ok=True, stage="done", message="已重建为 MBR / FAT32 4G，尾部保持未分配",
                          finished_at=now_iso())
            return result
        if sysname == "Windows":
            disk = int(args.disk)
            ps = (
                "$ErrorActionPreference='Stop'\n"
                "$d = Get-Disk -Number %d -ErrorAction Stop\n"
                "if ($d.IsSystem -or $d.IsBoot -or $d.IsReadOnly) { Write-Output 'ERROR:系统盘或只读盘，拒绝操作'; exit 1 }\n"
                "if ($d.BusType -ne 'USB' -and $d.BusType -ne 'SD') { Write-Output 'ERROR:非 USB 可移动磁盘，拒绝操作'; exit 1 }\n"
                "if ($d.Size -gt 512GB) { Write-Output 'ERROR:磁盘过大，疑似内置硬盘，拒绝操作'; exit 1 }\n"
                "$lines = @('select disk %d','clean','convert mbr','create partition primary size=4096','format fs=fat32 quick label=TESLA','exit')\n"
                "$crlf = ([string][char]13) + ([string][char]10)\n"
                "$dp = ($lines -join $crlf) + $crlf\n"
                "$f = Join-Path $env:TEMP ('tesla_dp_' + [guid]::NewGuid().ToString('N') + '.txt')\n"
                "[IO.File]::WriteAllText($f, $dp)\n"
                "try { diskpart /s $f | Out-Null; if ($LASTEXITCODE -ne 0) { Write-Output 'ERROR:diskpart 执行失败'; exit 1 }; Write-Output 'REFORMATTED' }\n"
                "finally { Remove-Item -LiteralPath $f -Force -ErrorAction SilentlyContinue }\n"
            ) % (disk, disk)
            encoded = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
            proc = subprocess.run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                  capture_output=True, text=True, timeout=240)
            out = (proc.stdout or proc.stderr or "").strip()
            if proc.returncode != 0 or "REFORMATTED" not in out:
                result.update(stage="diskpart", error=out.replace("ERROR:", "").strip()[:400] or "格式化失败")
                return result
            result.update(ok=True, stage="done", message="已重建为 MBR / FAT32 4096MB，尾部保持未分配",
                          finished_at=now_iso())
            return result
        result.update(stage="platform", error="当前系统不支持自动重建分区，请按提示手动执行")
    except Exception as exc:  # noqa: BLE001
        result.update(stage="exception", error=f"格式化失败：{exc}")
    return result


def _copy_payload_verified(payload_dir: str, manifest_path: str, dest_root: str, result: dict):
    """把 payload 目录按清单拷到目标卷根，并逐个文件回读校验 SHA-256。返回 (文件数, 字节数)。"""
    import json
    import shutil

    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"读取负载清单失败：{exc}") from exc
    files = manifest.get("files") or {}
    if not isinstance(files, dict) or not files:
        raise RuntimeError("负载清单为空")
    verified = 0
    total = 0
    dest = Path(dest_root)
    for rel, meta in files.items():
        rel_norm = str(rel).replace("\\", "/")
        parts = Path(rel_norm).parts
        if rel_norm.startswith("/") or ".." in parts:
            raise RuntimeError(f"负载清单包含非法路径：{rel}")
        src = Path(payload_dir) / rel_norm
        if not src.is_file():
            raise RuntimeError(f"负载文件缺失：{rel_norm}")
        target = dest / rel_norm
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
        digest = hashlib.sha256()
        size = 0
        with open(target, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
        if size != int(meta.get("size") or -1) or digest.hexdigest() != str(meta.get("sha256") or ""):
            raise RuntimeError(f"复制到 U 盘后校验失败：{rel_norm}")
        verified += 1
        total += size
    return verified, total


def _pick_part_mb(total_bytes: int) -> int:
    """FAT32 分区大小（MB）：留 ≥64MiB 尾部未分配给 N-2，并限制在 32000MiB 内（Windows FAT32 上限）。"""
    total_mb = int(total_bytes // (1024 * 1024))
    if total_mb < 320:
        raise RuntimeError("U 盘容量过小（至少需要约 320MB）")
    part_mb = min(total_mb - 64, 32000)
    if part_mb < 256:
        raise RuntimeError("U 盘容量过小")
    return int(part_mb)


def _raw_write_n2(raw_device: str, total_sectors: int, payload: bytes, backup_file: str, result: dict):
    """写整盘 N-2 扇区 + 备份原始扇区 + 回读校验（复用既有 prepare_target / _read_at / _write_at）。"""
    fd = _open_device(raw_device, True)
    try:
        sector = total_sectors - 2
        if prepare_target(fd, raw_device, sector, total_sectors, result) is None:
            raise RuntimeError(result.get("error") or "写入前预检失败")
        original = _read_at(fd, sector * SECTOR, SECTOR)
        if len(original) != SECTOR:
            raise RuntimeError("读取原始 N-2 扇区失败")
        result["original_sha256"] = sha256_hex(original)
        bp = Path(backup_file)
        bp.parent.mkdir(parents=True, exist_ok=True)
        with open(bp, "wb") as handle:
            handle.write(original)
            handle.flush()
            os.fsync(handle.fileno())
        if sha256_hex(bp.read_bytes()) != result["original_sha256"]:
            raise RuntimeError("备份文件校验失败")
        result["backup_file"] = str(bp)
        wrote = _write_at(fd, sector * SECTOR, payload)
        if wrote != SECTOR:
            raise RuntimeError(f"N-2 写入不完整：{wrote}/512 字节")
        _sync(fd)
        result["sector"] = sector
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    fd2 = _open_device(raw_device, False)
    try:
        readback = _read_at(fd2, (total_sectors - 2) * SECTOR, SECTOR)
    finally:
        try:
            os.close(fd2)
        except OSError:
            pass
    if readback != payload:
        raise RuntimeError("N-2 扇区回读校验失败（内容不一致）")
    result["readback_ok"] = True
    result["payload_sha256"] = sha256_hex(payload)


def cmd_make(args) -> dict:
    """一次性把外置 U 盘做成离线安装盘：格式化(MBR+FAT32, 留尾部) → 拷负载 → 写 N-2 触发命令。

    所有安全校验在这里独立重做（不信任调用方）：仅 USB 外置盘、非系统盘、512B 扇区、容量上限、尾部留空。
    """
    result = {"ok": False, "op": "make", "stage": "init", "started_at": now_iso()}
    if args.confirm_phrase != "FORMAT-USB":
        result.update(stage="confirm", error="缺少用户明确确认（FORMAT-USB），已拒绝操作")
        return result
    sysname = platform.system()
    payload_dir = args.payload_dir
    manifest_path = args.manifest
    payload_file = args.payload_file
    backup_file = args.backup_file

    def fail(stage: str, message: str) -> dict:
        result.update(stage=stage, error=message, finished_at=now_iso())
        prog(stage, message)
        return result

    _progress_file = getattr(args, "progress_file", "") or ""

    def prog(stage: str, message: str = ""):
        result["stage"] = stage
        if message:
            result["message"] = message
        if _progress_file:
            try:
                with open(_progress_file, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"t": time.time(), "stage": stage, "message": message}, ensure_ascii=False) + "\n")
            except OSError:
                pass

    try:
        payload = Path(payload_file).read_bytes()
        if len(payload) != SECTOR:
            return fail("payload", f"N-2 负载必须为 512 字节，实际 {len(payload)} 字节")
        if not Path(payload_dir).is_dir():
            return fail("payload", "负载目录不存在")
        if not Path(manifest_path).is_file():
            return fail("payload", "负载清单不存在")
    except OSError as exc:
        return fail("payload", f"读取负载失败：{exc}")

    try:
        if sysname == "Darwin":
            import plistlib
            import re
            node = args.device or ""
            if not re.fullmatch(r"/dev/disk\d+", node):
                return fail("args", "设备节点格式无效")
            proc = subprocess.run(["diskutil", "info", "-plist", node], capture_output=True, timeout=30)
            if proc.returncode != 0:
                return fail("precheck", "无法读取该磁盘信息")
            info = plistlib.loads(proc.stdout)
            bus = str(info.get("BusProtocol") or "")
            if info.get("Internal") or "Disk Image" in bus or str(info.get("VirtualOrPhysical") or "") == "Virtual":
                return fail("precheck", "不是外置 USB 磁盘（内置/虚拟磁盘已拒绝）")
            removable = bool(info.get("RemovableMedia") or info.get("Removable")
                             or info.get("RemovableMediaOrExternalDevice"))
            if not (bus.upper().startswith("USB") or removable):
                return fail("precheck", "无法确认该设备为 USB 外置磁盘，已拒绝")
            total_bytes = int(info.get("TotalSize") or 0)
            block_size = int(info.get("DeviceBlockSize") or 0)
            if block_size != SECTOR:
                return fail("precheck", f"设备逻辑块大小 {block_size}B，需要 512B")
            if total_bytes < 256 * 1024 * 1024:
                return fail("precheck", "U 盘容量过小（至少 256MB）")
            if total_bytes > 512 * 1024 ** 3:
                return fail("precheck", "磁盘超过 512GB，疑似硬盘，已拒绝")

            part_mb = _pick_part_mb(total_bytes)
            result.update(device=node, total_bytes=total_bytes, part_mb=part_mb, platform="macos")

            prog("format", "正在格式化 U 盘（MBR + FAT32，尾部保留未分配）")
            subprocess.run(["diskutil", "unmountDisk", "force", node], capture_output=True, timeout=60)
            fmt = subprocess.run(
                ["diskutil", "partitionDisk", node, "2", "MBR", "MS-DOS FAT32", "TESLA",
                 f"{part_mb}M", "Free Space", "FREE", "0"],
                capture_output=True, text=True, timeout=300)
            if fmt.returncode != 0:
                return fail("format", (fmt.stderr or fmt.stdout or "格式化失败").strip()[:500])

            prog("mount", "正在等待 U 盘挂载")
            mount_point = ""
            mount_dev = node + "s1"
            for _ in range(30):
                time.sleep(1)
                p = subprocess.run(["diskutil", "info", "-plist", mount_dev], capture_output=True, timeout=20)
                if p.returncode == 0:
                    try:
                        pinfo = plistlib.loads(p.stdout)
                        mp = str(pinfo.get("MountPoint") or "")
                        if mp:
                            mount_point = mp
                            break
                    except Exception:  # noqa: BLE001
                        pass
            if not mount_point:
                return fail("mount", "格式化后未能找到挂载卷（/Volumes/TESLA）")
            result["mount_point"] = mount_point

            prog("copy", "正在复制安装负载到 U 盘并逐文件校验")
            count, total = _copy_payload_verified(payload_dir, manifest_path, mount_point, result)
            result.update(files_copied=count, bytes_copied=total)

            prog("write_n2", "正在写入 N-2 触发扇区并回读校验")
            subprocess.run(["diskutil", "unmountDisk", "force", node], capture_output=True, timeout=60)
            raw_device = node.replace("/dev/disk", "/dev/rdisk")
            fd = _open_device(raw_device, False)
            try:
                total_sectors, bs = device_geometry(fd, raw_device)
            finally:
                os.close(fd)
            if bs != SECTOR:
                return fail("geometry", f"设备逻辑块大小 {bs}B，需要 512B")
            _raw_write_n2(raw_device, total_sectors, payload, backup_file, result)
            result["total_sectors"] = total_sectors
            result["target_sector"] = total_sectors - 2

            prog("remount", "正在重新挂载 U 盘")
            subprocess.run(["diskutil", "mountDisk", node], capture_output=True, timeout=60)
            result.update(ok=True, stage="done", finished_at=now_iso(),
                          message="制作完成：MBR/FAT32 分区 + 安装负载 + N-2 触发扇区（已回读校验）")
            return result

        if sysname == "Windows":
            disk = args.disk
            if disk is None or int(disk) < 0:
                return fail("args", "磁盘编号无效")
            disk = int(disk)
            ps_probe = (
                "$ErrorActionPreference='Stop'\n"
                "$d = Get-Disk -Number %d -ErrorAction Stop\n"
                "$parts = @(Get-Partition -DiskNumber %d -ErrorAction SilentlyContinue | Where-Object { $_.DriveLetter })\n"
                "$obj = [pscustomobject]@{ bus=[string]$d.BusType; size=[int64]$d.Size; sector=[int]$d.LogicalSectorSize;"
                " system=[bool]$d.IsSystem; boot=[bool]$d.IsBoot; ro=[bool]$d.IsReadOnly;"
                " letter=($(if ($parts.Count -gt 0) { [string]$parts[0].DriveLetter } else { '' })) }\n"
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                "Write-Output ($obj | ConvertTo-Json -Compress)\n"
            ) % (disk, disk)
            enc = base64.b64encode(ps_probe.encode("utf-16-le")).decode("ascii")
            probe = subprocess.run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                                   capture_output=True, text=True, timeout=60)
            if probe.returncode != 0:
                return fail("precheck", (probe.stderr or probe.stdout or "读取磁盘信息失败").strip()[:400])
            try:
                probe_lines = [ln for ln in (probe.stdout or "").strip().splitlines() if ln.strip()]
                info = json.loads(probe_lines[-1].lstrip("\ufeff"))
            except Exception:  # noqa: BLE001
                return fail("precheck", "无法解析磁盘信息")
            if str(info.get("bus") or "").upper() != "USB":
                return fail("precheck", "不是 USB 外置磁盘，已拒绝")
            if info.get("system") or info.get("boot") or info.get("ro"):
                return fail("precheck", "系统盘/启动盘/只读盘，已拒绝")
            total_bytes = int(info.get("size") or 0)
            if int(info.get("sector") or 0) != SECTOR:
                return fail("precheck", f"设备逻辑扇区 {info.get('sector')}B，需要 512B")
            if total_bytes < 256 * 1024 * 1024 or total_bytes > 512 * 1024 ** 3:
                return fail("precheck", "磁盘容量不在允许范围（256MB~512GB）")

            part_mb = _pick_part_mb(total_bytes)
            result.update(device="disk%d" % disk, disk=disk, total_bytes=total_bytes, part_mb=part_mb, platform="windows")

            prog("format", "正在格式化 U 盘（MBR + FAT32，尾部保留未分配）")
            lines = ["select disk %d" % disk, "clean", "convert mbr",
                     "create partition primary size=%d" % part_mb,
                     "format fs=fat32 quick label=TESLA", "assign", "exit"]
            dp = "\r\n".join(lines) + "\r\n"
            fd_tmp, dp_path = tempfile.mkstemp(prefix="tesla_dp_", suffix=".txt")
            os.close(fd_tmp)
            try:
                Path(dp_path).write_text(dp, encoding="ascii")
                dp_proc = subprocess.run(["diskpart", "/s", dp_path], capture_output=True, text=True, timeout=420)
            finally:
                try:
                    os.unlink(dp_path)
                except OSError:
                    pass
            if dp_proc.returncode != 0:
                return fail("format", (dp_proc.stdout or dp_proc.stderr or "diskpart 格式化失败").strip()[-400:])

            prog("mount", "正在等待 U 盘挂载")
            letter = ""
            part_no = 1
            for _ in range(30):
                time.sleep(1)
                ps_letter = (
                    "$ErrorActionPreference='SilentlyContinue'\n"
                    "$p = @(Get-Partition -DiskNumber %d | Where-Object { $_.DriveLetter } | Sort-Object PartitionNumber)\n"
                    "if ($p.Count -gt 0) { Write-Output (([string]$p[0].DriveLetter) + ',' + ([string]$p[0].PartitionNumber)) }\n"
                ) % disk
                e2 = base64.b64encode(ps_letter.encode("utf-16-le")).decode("ascii")
                lp = subprocess.run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", e2],
                                    capture_output=True, text=True, timeout=40)
                out = (lp.stdout or "").strip()
                if "," in out:
                    letter = out.split(",")[0].strip().rstrip(":").upper()
                    try:
                        part_no = int(out.split(",")[1].strip())
                    except Exception:  # noqa: BLE001
                        part_no = 1
                    if letter:
                        break
            if not letter:
                return fail("mount", "格式化后未找到盘符")
            mount_point = letter + ":\\"
            result["mount_point"] = mount_point

            prog("copy", "正在复制安装负载到 U 盘并逐文件校验")
            count, total = _copy_payload_verified(payload_dir, manifest_path, mount_point, result)
            result.update(files_copied=count, bytes_copied=total)

            prog("write_n2", "正在写入 N-2 触发扇区并回读校验")
            # 卸掉盘符再写物理盘（避免文件系统缓存/占用）
            ps_dismount = (
                "$ErrorActionPreference='Stop'\n"
                "Remove-PartitionAccessPath -DiskNumber %d -PartitionNumber %d -AccessPath '%s:\\' -ErrorAction SilentlyContinue\n"
                "Write-Output 'DISMISSED'\n"
            ) % (disk, part_no, letter)
            e3 = base64.b64encode(ps_dismount.encode("utf-16-le")).decode("ascii")
            subprocess.run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", e3],
                           capture_output=True, text=True, timeout=60)
            time.sleep(2)

            raw_device = "\\\\.\\PhysicalDrive%d" % disk
            fd = _open_device(raw_device, False)
            try:
                total_sectors, bs = device_geometry(fd, raw_device)
            finally:
                os.close(fd)
            if bs != SECTOR:
                return fail("geometry", f"设备逻辑块大小 {bs}B，需要 512B")
            _raw_write_n2(raw_device, total_sectors, payload, backup_file, result)
            result["total_sectors"] = total_sectors
            result["target_sector"] = total_sectors - 2

            prog("remount", "正在重新挂载 U 盘")
            ps_mount = (
                "$ErrorActionPreference='SilentlyContinue'\n"
                "Add-PartitionAccessPath -DiskNumber %d -PartitionNumber %d -AssignDriveLetter\n"
                "Start-Sleep -Seconds 1\n"
                "$p = @(Get-Partition -DiskNumber %d | Where-Object { $_.DriveLetter } | Sort-Object PartitionNumber)\n"
                "if ($p.Count -gt 0) { Write-Output ([string]$p[0].DriveLetter) }\n"
            ) % (disk, part_no, disk)
            e4 = base64.b64encode(ps_mount.encode("utf-16-le")).decode("ascii")
            mp = subprocess.run([_powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", e4],
                                capture_output=True, text=True, timeout=60)
            new_letter = (mp.stdout or "").strip().splitlines()[-1].strip().rstrip(":").upper() if (mp.stdout or "").strip() else letter
            result.update(ok=True, stage="done", finished_at=now_iso(), mount_point=(new_letter + ":\\") if new_letter else mount_point,
                          message="制作完成：MBR/FAT32 分区 + 安装负载 + N-2 触发扇区（已回读校验）")
            return result

        return fail("platform", f"当前系统（{sysname}）不支持制作，请用 macOS 或 Windows")
    except subprocess.TimeoutExpired:
        return fail(result.get("stage", "timeout"), "操作超时")
    except Exception as exc:  # noqa: BLE001
        return fail(result.get("stage", "exception"), f"制作失败：{exc}")


# ============================================================
# 新固件（2026.26.300.12）「LVM PV」离线模式
#   整盘 raw 布局（无分区表）：
#     LBA 0            512B loader（lvm pvscan 解析 PV 时由 udev 以 root 执行）
#     LBA 1..20        B_66030 伪造 LVM2 PV 元数据（基底镜像）
#     LBA 131072       agent 脚本（16 扇区，≤8KiB）
#     LBA 131328       车机安装结果状态扇区（agent 回写）
#     LBA 131584       车机安装日志（最多 64KiB，agent 回写）
#     LBA 262144       离线负载 tar（install.sh/bundle(签名) + tesla-autoinstall/…）
# ============================================================
LVM_AGENT_LBA = 131072
LVM_AGENT_MAX = 16 * SECTOR
LVM_STATUS_LBA = 131328
LVM_MARKER_LBA = 131329  # loader 执行标记：车机执行 LBA 0 引导脚本时写入 'L'（与社区 128MiB 在线版镜像同位置）
LVM_LOG_LBA = 131584
LVM_LOG_MAX = 65536
LVM_PAYLOAD_LBA = 262144
LVM_OTHER_RC_LBA = 262272  # 第三方 128MiB 在线版镜像（plaidbox_install_usb.img）写 rc 的位置：128MiB + 64KiB
LVM_BASE_BYTES = 128 * 1024 * 1024  # 与 B_66030 基底镜像一致（PV label device_size）
# LBA 1..20（20 个扇区）的 B_66030 PV 元数据块 SHA-256，校验 U 盘时用于确认伪造 PV 完整
LVM_PV_BLOB_SHA256 = "35b9c58a419de0c1e46089c35027f77d004e9cc3b4de5a1d05a4d6332e19b117"

LVM_INSTALL_PATCH_OLD = '''    plaidbox_download_resumable "$BUNDLE_URL" "$BUNDLE_TGZ" 1 "$BASE_URL"
    plaidbox_download_resumable "$SIG_URL" "$SIG_B64" 0 "$BASE_URL"'''
LVM_INSTALL_PATCH_NEW = '''    cp "${PLAIDBOX_OFFLINE_DIR:-/tmp/plaidbox-usb-offline}/bundle.tar.gz" "$BUNDLE_TGZ"
    cp "${PLAIDBOX_OFFLINE_DIR:-/tmp/plaidbox-usb-offline}/bundle.tar.gz.sig" "$SIG_B64"'''

LVM_LOADER_TEMPLATE = """#!/bin/sh
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
D="$0"
[ -b "$D" ] || D=/dev/sda
export D
printf L | dd of="$D" bs=512 seek=131329 conv=notrunc,sync,fsync 2>/dev/null
if [ -x /usr/bin/setsid ];then
  ( dd if="$D" bs=512 skip=131072 count=16 2>/dev/null|head -c {agent_bytes}|/usr/bin/setsid /bin/sh ) </dev/null >/dev/null 2>&1&
else
  ( dd if="$D" bs=512 skip=131072 count=16 2>/dev/null|head -c {agent_bytes}|/bin/sh ) </dev/null >/dev/null 2>&1&
fi
exit 0
"""

LVM_AGENT_TEMPLATE = """#!/bin/sh
# TESLA-LVM-USB-AGENT  (Tesla 2026.26.300.12 offline installer: PlaidBox first, then tesla-autoinstall)
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
D="${{D:-/dev/sda}}"
LOG=/tmp/tesla-lvm-agent.log
STATUS_LBA={status_lba}
LOG_LBA={log_lba}
PAYLOAD_LBA={payload_lba}
PAYLOAD_BYTES={payload_bytes}
T=/tmp/tesla-lvm-pb

: > "$LOG"
{{
  echo "=== TESLA LVM USB AGENT $(date 2>/dev/null) ==="
  echo "D=$D"
  id 2>&1
  uname -a 2>&1
  echo "firmware=$(cat /etc/customer-version 2>/dev/null)"
  echo "platform=$(cat /etc/product-platform 2>/dev/null)"
}} >> "$LOG"

# Save progress: status sector (LBA {status_lba}) + log (LBA {log_lba}) on the USB
put_status() {{
  rc=$1; s1=$2; s2=$3; st=$4
  {{
    echo "TESLA_LVM_USB_RESULT rc=$rc stage1=$s1 stage2=$s2 stage=$st"
    echo "time=$(date 2>/dev/null)"
    echo "D=$D"
    id 2>&1
    echo "firmware=$(cat /etc/customer-version 2>/dev/null)"
    tail -n 12 "$LOG" 2>/dev/null
  }} > /tmp/.tesla_lvm_status 2>/dev/null
  dd if=/tmp/.tesla_lvm_status of="$D" bs=512 seek=$STATUS_LBA conv=notrunc,sync,fsync 2>/dev/null
  head -c {log_max} "$LOG" 2>/dev/null | dd of="$D" bs=512 seek=$LOG_LBA conv=notrunc,sync,fsync 2>/dev/null
  sync
}}

# Make sure D is our USB (agent marker at LBA {agent_lba}); otherwise scan /dev/sd?
if ! dd if="$D" bs=512 skip={agent_lba} count=1 2>/dev/null | grep -q "TESLA-LVM-USB-AGENT"; then
  for cand in /dev/sd?; do
    [ -b "$cand" ] || continue
    if dd if="$cand" bs=512 skip={agent_lba} count=1 2>/dev/null | grep -q "TESLA-LVM-USB-AGENT"; then
      D="$cand"
      break
    fi
  done
fi
echo "D_resolved=$D" >> "$LOG"

# Read the payload tar straight from the USB (1MiB blocks, no 365MB temp copy)
SKIP_MB=$(( PAYLOAD_LBA / 2048 ))
BLK=$(( (PAYLOAD_BYTES + 1048575) / 1048576 ))
read_payload() {{ dd if="$D" bs=1048576 skip=$SKIP_MB count=$BLK 2>/dev/null | head -c "$PAYLOAD_BYTES"; }}

put_status 99 pending pending agent-start

# stage1: PlaidBox (already installed -> quick reactivate popup unless FORCE_REINSTALL_PB=1; else offline official install)
CTL=/opt/games/usr/appstore/bin/appstore-ctl.sh
HOOK=/opt/games/usr/appstore/bin/plaidbox-boot-hook.sh
FORCE_REINSTALL_PB={force_reinstall_pb}
rc1=0
if [ -f "$CTL" ] && [ "$FORCE_REINSTALL_PB" != 1 ]; then
  echo "--- stage1 skipped (PlaidBox already installed) ---" >> "$LOG"
  if [ -f "$HOOK" ]; then
    echo "--- stage1: reactivate PlaidBox popup ---" >> "$LOG"
    /bin/bash "$HOOK" --popup >> "$LOG" 2>&1
    echo "boot-hook rc=$?" >> "$LOG"
  fi
else
  put_status 99 pending pending stage1
  rm -rf "$T"
  mkdir -p "$T"
  echo "--- stage1: extract offline PlaidBox installer ---" >> "$LOG"
  read_payload | tar -xf - -C "$T" install.sh bundle.tar.gz bundle.tar.gz.sig >> "$LOG" 2>&1
  if [ -f "$T/install.sh" ]; then
    if [ "$FORCE_REINSTALL_PB" = 1 ]; then
      echo "--- stage1: offline PlaidBox force reinstall (--reinstall --force) ---" >> "$LOG"
      ( cd "$T" && PLAIDBOX_OFFLINE_DIR="$T" PLAIDBOX_NO_CF_PREFER=1 /bin/bash "$T/install.sh" --popup --reinstall --force ) >> "$LOG" 2>&1
    else
      echo "--- stage1: offline PlaidBox install ---" >> "$LOG"
      ( cd "$T" && PLAIDBOX_OFFLINE_DIR="$T" PLAIDBOX_NO_CF_PREFER=1 /bin/bash "$T/install.sh" --popup ) >> "$LOG" 2>&1
    fi
    rc1=$?
  else
    echo "stage1 failed: installer not found in payload" >> "$LOG"
    rc1=1
  fi
  echo "stage1 rc=$rc1" >> "$LOG"
fi

# stage2: extract tesla-autoinstall payload to /home/tesla/u and run run.sh
rc2=0
if [ "$rc1" = 0 ]; then
  put_status 99 "$rc1" pending stage2
  echo "--- stage2: tesla-autoinstall ---" >> "$LOG"
  mkdir -p /home/tesla/u
  read_payload | tar -xf - -C /home/tesla/u README.txt run.sh config core.tar.gz apviz-models.tar.gz pkgs packs >> "$LOG" 2>&1
  chmod 755 /home/tesla/u/run.sh 2>/dev/null
  put_status 99 "$rc1" running stage2-run
  /bin/sh /home/tesla/u/run.sh >> "$LOG" 2>&1
  rc2=$?
  echo "stage2 rc=$rc2" >> "$LOG"
  tail -n 40 /home/tesla/u/install.log >> "$LOG" 2>/dev/null
else
  echo "--- stage2 skipped (PlaidBox not installed) ---" >> "$LOG"
  rc2=1
fi
rm -rf "$T"

rc=$rc1
[ "$rc" = 0 ] && rc=$rc2
put_status "$rc" "$rc1" "$rc2" done
exit 0
"""



def _lvm_sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def lvm_build_payload_tar(pb_dir, payload_dir, out_tar) -> int:
    """把 PlaidBox 离线安装器（已打本地离线补丁）+ payload/ 打包成扁平 tar（供车机 tar -xf 按名解出）。"""
    import io
    import tarfile
    from pathlib import Path as _P

    pb_dir = _P(pb_dir)
    payload_dir = _P(payload_dir)
    install_src = (pb_dir / "install.sh").read_text(encoding="utf-8")
    if install_src.count(LVM_INSTALL_PATCH_OLD) != 1:
        raise RuntimeError("PlaidBox install.sh 结构与预期不符，无法生成本地离线版本")
    patched = install_src.replace(LVM_INSTALL_PATCH_OLD, LVM_INSTALL_PATCH_NEW).encode("utf-8")
    auto = payload_dir / "tesla-autoinstall"
    if not (auto.is_dir() and (auto / "run.sh").is_file()):
        raise RuntimeError("payload/tesla-autoinstall 负载不完整（缺少 run.sh）")
    with tarfile.open(out_tar, "w") as tf:
        def add_bytes(name, data, mode):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = int(time.time())
            ti.mode = mode
            ti.uid = ti.gid = 0
            tf.addfile(ti, io.BytesIO(data))
        add_bytes("install.sh", patched, 0o755)
        add_bytes("bundle.tar.gz", (pb_dir / "pb_bundle.tar.gz").read_bytes(), 0o644)
        add_bytes("bundle.tar.gz.sig", (pb_dir / "pb_bundle.tar.gz.sig").read_bytes(), 0o644)
        readme = payload_dir / "README.txt"
        if readme.is_file():
            tf.add(readme, arcname="README.txt")
        for item in sorted(auto.iterdir()):
            tf.add(item, arcname=item.name)
    return os.path.getsize(out_tar)


def lvm_assemble_image(base_gz, payload_tar, out_image, reinstall_pb: bool = False) -> dict:
    """基底 128MiB 镜像 + loader(LBA0) + agent(LBA131072) + 负载(LBA262144) → 整盘镜像文件。"""
    import gzip

    with gzip.open(base_gz, "rb") as fh:
        base = fh.read()
    if len(base) != LVM_BASE_BYTES:
        raise RuntimeError(f"LVM 基底镜像大小异常：{len(base)} != {LVM_BASE_BYTES}")
    payload_size = os.path.getsize(payload_tar)
    if payload_size <= 0:
        raise RuntimeError("离线负载为空")
    agent = LVM_AGENT_TEMPLATE.format(
        payload_bytes=payload_size,
        agent_lba=LVM_AGENT_LBA,
        status_lba=LVM_STATUS_LBA,
        log_lba=LVM_LOG_LBA,
        payload_lba=LVM_PAYLOAD_LBA,
        log_max=LVM_LOG_MAX,
        force_reinstall_pb=1 if reinstall_pb else 0,
    ).encode("ascii")
    if len(agent) > LVM_AGENT_MAX:
        raise RuntimeError(f"agent 脚本过长：{len(agent)} > {LVM_AGENT_MAX} 字节")
    loader = LVM_LOADER_TEMPLATE.format(agent_bytes=len(agent)).encode("ascii")
    if len(loader) > SECTOR:
        raise RuntimeError(f"loader 脚本过长：{len(loader)} > {SECTOR} 字节")
    img = bytearray(base)
    img[0:SECTOR] = loader + b"\x00" * (SECTOR - len(loader))
    off = LVM_AGENT_LBA * SECTOR
    img[off:off + LVM_AGENT_MAX] = agent + b"\x00" * (LVM_AGENT_MAX - len(agent))
    pad = (-payload_size) % SECTOR
    with open(out_image, "wb") as out:
        out.write(img)
        with open(payload_tar, "rb") as src:
            while True:
                chunk = src.read(4 * 1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        if pad:
            out.write(b"\x00" * pad)
        out.flush()
        os.fsync(out.fileno())
    return {
        "agent_bytes": len(agent),
        "loader_bytes": len(loader),
        "payload_lba": LVM_PAYLOAD_LBA,
        "status_lba": LVM_STATUS_LBA,
        "log_lba": LVM_LOG_LBA,
        "base_sha256": sha256_hex(base),
    }


def cmd_make_lvm(args) -> dict:
    """2026.26.300.12 专用：整盘 raw 写入 LVM 触发镜像（基底 PV + loader + agent + 离线负载）。仅 macOS 版工具使用。"""
    import re as _re

    result = {"ok": False, "op": "make_lvm", "mode": "lvm", "stage": "init", "started_at": now_iso()}
    _progress_file = getattr(args, "progress_file", "") or ""

    def prog(stage: str, message: str = ""):
        result["stage"] = stage
        if message:
            result["message"] = message
        if _progress_file:
            try:
                with open(_progress_file, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"t": time.time(), "stage": stage, "message": message}, ensure_ascii=False) + "\n")
            except OSError:
                pass

    def fail(stage: str, message: str) -> dict:
        result.update(stage=stage, error=message, finished_at=now_iso())
        prog(stage, message)
        return result

    if args.confirm_phrase != "FORMAT-USB":
        return fail("confirm", "缺少用户明确确认（FORMAT-USB），已拒绝操作")

    try:
        if platform.system() != "Darwin":
            return fail("platform", "LVM 模式暂只支持 macOS 版工具；Windows 请用 Windows 版制作工具")
        from pathlib import Path as _P

        device = args.device or ""
        if not _re.fullmatch(r"/dev/disk\d+", device):
            return fail("args", "设备节点格式无效")
        base_gz = _P(args.base)
        pb_dir = _P(args.pb_dir)
        payload_dir = _P(args.payload_dir)
        for asset in (base_gz, pb_dir / "install.sh", pb_dir / "pb_bundle.tar.gz", pb_dir / "pb_bundle.tar.gz.sig"):
            if not asset.is_file():
                return fail("assets", f"缺少 LVM 模式资产：{asset.name}（请确认工具目录完整）")
        work = _P(args.work_dir)
        work.mkdir(parents=True, exist_ok=True)
        tar_path = work / "lvm_payload.tar"
        image_path = work / "lvm_image.img"

        prog("payload", "正在打包离线安装负载（PlaidBox 离线包 + 车机功能负载，约 350MB）…")
        payload_bytes = lvm_build_payload_tar(pb_dir, payload_dir, tar_path)
        result["payload_bytes"] = payload_bytes

        prog("image", "正在组装 LVM 触发镜像（128MiB PV 基底 + loader + agent + 负载）…")
        reinstall_pb = bool(getattr(args, "reinstall_plaidbox", False))
        meta = lvm_assemble_image(base_gz, tar_path, image_path, reinstall_pb=reinstall_pb)
        result["reinstall_plaidbox"] = reinstall_pb
        result.update(meta)
        img_size = image_path.stat().st_size
        result["image_bytes"] = img_size

        prog("precheck", "正在复核目标 U 盘…")
        import plistlib

        proc = subprocess.run(["diskutil", "info", "-plist", device], capture_output=True, timeout=30)
        if proc.returncode != 0:
            return fail("precheck", "无法读取该磁盘信息")
        info = plistlib.loads(proc.stdout)
        bus = str(info.get("BusProtocol") or "")
        if info.get("Internal") or "Disk Image" in bus or str(info.get("VirtualOrPhysical") or "") == "Virtual":
            return fail("precheck", "不是外置 USB 磁盘（内置/虚拟磁盘已拒绝）")
        removable = bool(info.get("RemovableMedia") or info.get("Removable")
                         or info.get("RemovableMediaOrExternalDevice"))
        if not (bus.upper().startswith("USB") or removable):
            return fail("precheck", "无法确认该设备为 USB 外置磁盘，已拒绝")
        total_bytes = int(info.get("TotalSize") or 0)
        if total_bytes < img_size + 16 * 1024 * 1024:
            return fail("precheck", f"U 盘容量不足：镜像需要 {img_size // 1048576}MB，该盘只有 {total_bytes // 1048576}MB")
        result.update(device=device, total_bytes=total_bytes, platform="macos",
                      payload_sha256=_lvm_sha256_file(tar_path))

        prog("write", "正在整盘写入 U 盘（raw，请勿拔盘、不要关闭窗口）…")
        subprocess.run(["diskutil", "unmountDisk", "force", device], capture_output=True, timeout=120)
        raw = device.replace("/dev/disk", "/dev/rdisk")
        time.sleep(1)
        fd = _open_device(raw, True)
        try:
            off = 0
            with open(image_path, "rb") as fh:
                while True:
                    chunk = fh.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    n = _write_at(fd, off, chunk)
                    if n != len(chunk):
                        raise RuntimeError(f"写入不完整：{n}/{len(chunk)} 字节（偏移 {off}）")
                    off += len(chunk)
            _sync(fd)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

        prog("verify", "正在回读校验写入内容（SHA-256）…")
        h = hashlib.sha256()
        fd = _open_device(raw, False)
        try:
            off = 0
            while off < img_size:
                want = min(4 * 1024 * 1024, img_size - off)
                chunk = _read_at(fd, off, want)
                if len(chunk) != want:
                    raise RuntimeError(f"回读字节数不足（{len(chunk)}/{want}，偏移 {off}）")
                h.update(chunk)
                off += want
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        local_sha = _lvm_sha256_file(image_path)
        if h.hexdigest() != local_sha:
            return fail("verify", "回读校验失败：U 盘内容与镜像不一致，请重新插拔 U 盘后再试")
        result.update(image_sha256=local_sha, readback_ok=True)

        prog("eject", "正在弹出 U 盘…")
        subprocess.run(["diskutil", "eject", device], capture_output=True, timeout=60)
        result.update(ok=True, stage="done", finished_at=now_iso(),
                      message="制作完成：2026.26.300.12 LVM 离线安装盘（已回读校验）。车机 P 档插上等 1~2 分钟自动安装")
        return result
    except subprocess.TimeoutExpired:
        return fail(result.get("stage", "timeout"), "操作超时")
    except Exception as exc:  # noqa: BLE001
        return fail(result.get("stage", "exception"), f"制作失败：{exc}")


def cmd_inspect_lvm(args) -> dict:
    """读取车机回写到 U 盘的安装结果（状态扇区 + 日志），只读。"""
    import re as _re

    result = {"ok": False, "op": "inspect_lvm", "stage": "init"}
    try:
        device = args.device or ""
        if platform.system() != "Darwin" or not _re.fullmatch(r"/dev/disk\d+", device):
            result.update(stage="args", error="设备节点无效或当前平台不支持")
            return result
        raw = device.replace("/dev/disk", "/dev/rdisk")
        fd = _open_device(raw, False)
        try:
            status = _read_at(fd, LVM_STATUS_LBA * SECTOR, SECTOR)
            log = _read_at(fd, LVM_LOG_LBA * SECTOR, LVM_LOG_MAX)
            st_text = status.rstrip(b"\x00").decode("utf-8", "replace")
            lg_text = log.rstrip(b"\x00").decode("utf-8", "replace")
            # 兼容第三方 128MiB 在线版镜像（plaidbox_install_usb.img）：rc 在 LBA 262272、日志在 LBA 262144
            if not st_text.strip() and not lg_text.strip():
                rc_raw = _read_at(fd, LVM_OTHER_RC_LBA * SECTOR, SECTOR)
                rc_text = rc_raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
                if rc_text.startswith("rc="):
                    st_text = rc_text
                    fl_raw = _read_at(fd, LVM_PAYLOAD_LBA * SECTOR, LVM_LOG_MAX)
                    lg_text = fl_raw.rstrip(b"\x00").decode("utf-8", "replace")
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        result.update(ok=True, stage="done",
                      status=st_text,
                      log=lg_text)
    except Exception as exc:  # noqa: BLE001
        result.update(stage="exception", error=f"读取失败：{exc}")
    return result


def cmd_verify_lvm(args) -> dict:
    """只读校验 U 盘上的 300.12 LVM 镜像：PV 元数据 / loader / agent / 负载 / 车机执行记录。"""
    import re as _re

    result = {"ok": False, "op": "verify_lvm", "stage": "init", "image_ok": False, "triggered": False,
              "loader_ran": False, "foreign": False,
              "checks": [], "verdict": "", "status": "", "log": ""}

    def chk(name: str, ok: bool, detail: str) -> bool:
        result["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    try:
        device = args.device or ""
        if platform.system() != "Darwin" or not _re.fullmatch(r"/dev/disk\d+", device):
            result.update(stage="args", error="设备节点无效或当前平台不支持")
            return result
        raw = device.replace("/dev/disk", "/dev/rdisk")
        fd = _open_device(raw, False)
        try:
            def rd(lba: int, count: int = 1) -> bytes:
                return _read_at(fd, lba * SECTOR, count * SECTOR)
            lba0 = rd(0)
            pv = rd(1, 20)
            ag = rd(LVM_AGENT_LBA, 16)
            st_raw = rd(LVM_STATUS_LBA)
            mk_raw = rd(LVM_MARKER_LBA)
            log_raw = rd(LVM_LOG_LBA, LVM_LOG_MAX // SECTOR)
            rc_raw = rd(LVM_OTHER_RC_LBA)
            fl_raw = rd(LVM_PAYLOAD_LBA, LVM_LOG_MAX // SECTOR)
            pl = rd(LVM_PAYLOAD_LBA)
            try:
                dev_bytes = os.lseek(fd, 0, os.SEEK_END)
            except OSError:
                dev_bytes = 0
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

        # 1) loader（LBA 0）
        loader = lba0.split(b"\x00", 1)[0].decode("ascii", "replace")
        m_agent = _re.search(r"head -c (\d+)", loader)
        agent_expected = int(m_agent.group(1)) if m_agent else 0
        loader_basic = loader.startswith("#!/bin/sh") and "skip=131072" in loader
        loader_ok = loader_basic and agent_expected > 0

        # 2) PV 元数据（LBA 1..20）
        pv_sha = hashlib.sha256(pv).hexdigest()
        pv_ok = (b"LABELONE" in pv[:512]) and (pv_sha == LVM_PV_BLOB_SHA256)
        if pv_ok:
            pv_detail = "B_66030 PV 元数据校验一致（sha256 %s…）" % pv_sha[:16]
        else:
            pv_detail = "PV 元数据不符：LABELONE=%s，sha256 %s…（应为 %s…）" % (
                "有" if b"LABELONE" in pv[:512] else "无", pv_sha[:16], LVM_PV_BLOB_SHA256[:16])

        # 3) agent（LBA 131072）
        agent_text = ag.split(b"\x00", 1)[0].decode("ascii", "replace")
        agent_len = len(agent_text)
        m_pb = _re.search(r"PAYLOAD_BYTES=(\d+)", agent_text)
        payload_bytes = int(m_pb.group(1)) if m_pb else 0
        agent_marker = "TESLA-LVM-USB-AGENT" in agent_text
        agent_ok = agent_marker and payload_bytes > 0 and (agent_expected == 0 or agent_len == agent_expected)
        # 其他工具做的 LVM 镜像（同一个 B_66030 PV + 同一个 loader/stage-2 位置，但没有本工具的 agent 标记）：
        #   * 128MiB 在线版（plaidbox_install_usb.img）：curl 在线装/重激活 PlaidBox，rc 写 LBA 262272、日志写 LBA 262144
        #   * Bruce-Ming 官方离线镜像：gzip 负载，状态写 LBA 131328（PLAIDBOX_USB_RESULT）
        foreign = pv_ok and loader_basic and (not agent_marker)

        # 4) 离线负载（LBA 262144）
        first_name = pl[:100].split(b"\x00", 1)[0].decode("ascii", "replace")
        payload_ok = (pl[257:262] == b"ustar") and (first_name == "install.sh") and payload_bytes > 0
        need_end = LVM_PAYLOAD_LBA * SECTOR + payload_bytes if payload_bytes > 0 else 0
        size_ok = (dev_bytes <= 0) or (need_end > 0 and dev_bytes >= need_end)

        # 5) 车机执行记录：loader 触发标记（LBA 131329 'L'）与安装结果
        status = st_raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
        log_text = log_raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
        loader_ran = mk_raw[:1] == b"L"
        triggered = status.startswith("TESLA_LVM_USB_RESULT")
        rc_text = rc_raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
        fl_text = fl_raw.split(b"\x00", 1)[0].decode("utf-8", "replace").strip()

        if foreign:
            gz_payload = pl[:2] == b"\x1f\x8b"
            if gz_payload:
                kind = "第三方离线版 LVM 镜像（Bruce-Ming 官方预构建镜像：仅离线装 PlaidBox，不含本工具的功能负载）"
                triggered = status.startswith("PLAIDBOX_USB_RESULT")
                payload_detail = "gzip 离线负载（第三方 PlaidBox 安装包）"
                agent_detail = "第三方 stage-2（%d 字节）：离线装 PlaidBox（PLAIDBOX-USB-AGENT），不含本工具功能" % agent_len
            else:
                kind = "第三方 128MiB 在线版 LVM 镜像（在线安装/重激活 PlaidBox，需要车机联网，不含离线负载与功能）"
                triggered = rc_text.startswith("rc=")
                status, log_text = rc_text, fl_text
                payload_detail = "无（128MiB 在线版镜像，需要车机联网）"
                agent_detail = "第三方 stage-2（%d 字节）：已装 PlaidBox 时重激活，否则 curl 在线安装；不含本工具功能" % agent_len
            chk("引导脚本（LBA 0）", True,
                "第三方 LVM loader（%d 字节，从 LBA 131072 读 stage-2 交给 sh 执行）" % len(loader.encode("ascii", "replace")))
            chk("LVM2 PV 元数据（LBA 1~20）", pv_ok, pv_detail)
            chk("root 代理脚本（LBA 131072）", True, agent_detail)
            chk("离线负载（LBA 262144）", True, payload_detail)
            chk("车机触发标记（LBA 131329）", loader_ran or triggered,
                "有（车机已执行 loader）" if loader_ran else ("无（该版本 loader 不写此标记，但车机已执行）" if triggered else "无：车机没有执行 loader"))
            chk("车机执行记录", triggered, (status.splitlines()[0] if triggered else "空：车机还没有回写结果"))
            if triggered:
                first = status.splitlines()[0]
                if _re.search(r"rc=0\b", first):
                    verdict = ("这是%s：车机已触发并执行成功（%s）。它不含本工具的离线功能负载；"
                               "要装车模/SR/应用等功能，请用本工具 300.12 栏制作的离线镜像。" % (kind, first))
                else:
                    verdict = "这是%s：车机已触发但返回非 0（%s），请看下方日志。" % (kind, first)
            elif loader_ran:
                verdict = ("这是%s：车机已执行 loader（已拿到 root，LBA 131329 有 'L' 标记），但还没有写回结果 —— "
                           "可能还在安装（保持 U 盘插着再等 1~2 分钟再读取）。" % kind)
            else:
                verdict = ("这是%s：镜像结构正常，但车机端没有任何执行记录 —— 是车机没有触发。"
                           "请确认：① 车机固件是 2026.26.300.12；② P 档驻车、屏幕亮着；③ U 盘直接插车机 USB 口（不要用 HUB），插上等 2 分钟。" % kind)
            result.update(ok=True, stage="done", device=device, image_ok=False, foreign=True,
                          triggered=triggered, loader_ran=loader_ran,
                          verdict=verdict, status=status, log=log_text)
            return result

        if loader_ok:
            loader_detail = "loader %d 字节，读取 LBA 131072 的 agent %d 字节" % (len(loader.encode("ascii", "replace")), agent_expected)
        else:
            loader_detail = "不是 LVM 引导脚本（扇区开头：%r）" % loader[:48]
        if agent_ok:
            agent_detail = "agent %d 字节，声明负载 %d 字节" % (agent_len, payload_bytes)
        else:
            agent_detail = "agent 异常：标记=%s，长度 %d（loader 期望 %d），PAYLOAD_BYTES=%d" % (
                "有" if agent_marker else "无", agent_len, agent_expected, payload_bytes)
        if payload_ok and size_ok:
            payload_detail = "tar 头正常（首个条目 install.sh），负载 %d 字节，结束于 %d 字节" % (payload_bytes, need_end)
        elif not payload_ok:
            payload_detail = "tar 头异常：ustar=%r，首个条目 %r" % (pl[257:262], first_name[:40])
        else:
            payload_detail = "U 盘容量不足：负载结束于 %d 字节，U 盘只有 %d 字节" % (need_end, dev_bytes)

        chk("引导脚本（LBA 0）", loader_ok, loader_detail)
        chk("LVM2 PV 元数据（LBA 1~20）", pv_ok, pv_detail)
        chk("root 代理脚本（LBA 131072）", agent_ok, agent_detail)
        chk("离线负载（LBA 262144）", payload_ok and size_ok, payload_detail)
        chk("车机执行记录（LBA 131328）", triggered,
            (status.splitlines()[0] if triggered else "空：车机还没有回写安装结果"))
        chk("车机触发标记（LBA 131329）", loader_ran or triggered,
            "有（车机已执行 loader）" if loader_ran else ("无（标记被结果覆盖，但车机已执行）" if triggered else "无：车机没有执行 loader"))
        image_ok = loader_ok and pv_ok and agent_ok and payload_ok and size_ok

        if not image_ok:
            looks_fat = (lba0[510:512] == b"\x55\xaa") or (b"FAT" in lba0[:512])
            if looks_fat and not loader_ok and not pv_ok:
                verdict = "这支 U 盘是普通 FAT32/MBR 盘（或旧固件 N-2 安装盘），不是 300.12 LVM 镜像 —— 可能选错了盘，或用的是旧固件栏制作。"
            else:
                verdict = "镜像不完整（上面的 ✗ 项有问题）：这支 U 盘不是有效的 2026.26.300.12 LVM 安装盘，请重新制作。"
        elif triggered:
            first = status.splitlines()[0]
            if _re.search(r"rc=0\b", first):
                verdict = "镜像完整，车机已执行成功（%s）。" % first
            elif ("stage=" in first) and ("stage=done" not in first):
                verdict = ("镜像完整，车机已触发，安装进行中（%s）—— root 已拿到，代理正在装；"
                           "保持 U 盘插着，等 3~8 分钟后再点「校验 U 盘镜像」看结果。" % first)
            else:
                verdict = "镜像完整，车机已执行但返回非 0（%s），请看下方日志。" % first
        elif loader_ran:
            verdict = ("镜像完整，车机已执行引导脚本（已拿到 root，LBA 131329 有 'L' 标记），但安装代理还没有写回结果 —— "
                       "可能还在安装（离线装 PlaidBox + 功能约 3~8 分钟）：保持 U 盘插着再等几分钟；"
                       "若很久仍只有 'L' 标记，说明代理脚本中途失败，请把 U 盘插回电脑点「读取车机安装结果」保存日志反馈。")
        else:
            verdict = ("镜像完整无误，但车机端没有任何执行记录 —— U 盘没问题，是车机没有触发。"
                       "请确认：① 车机固件是 2026.26.300.12（200.x 旧固件没有 69-dm-lvm.rules，插上不会有任何反应）；"
                       "② P 档驻车、屏幕亮着；③ U 盘直接插车机 USB 口（不要用 HUB），插上等 2 分钟。")

        result.update(ok=True, stage="done", device=device, image_ok=image_ok, triggered=triggered,
                      loader_ran=loader_ran, foreign=False, verdict=verdict, status=status, log=log_text)
    except Exception as exc:  # noqa: BLE001
        result.update(stage="exception", error=f"校验失败：{exc}")
    return result

def _write_result(result_file: str, result: dict) -> None:
    if not result_file:
        return
    try:
        path = Path(result_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def _chown_tree(path: Path, uid: int, gid: int) -> None:
    """把 root 在暂存区创建的文件归还给普通用户，便于上层清理 /private/tmp 暂存目录。"""
    try:
        os.chown(path, uid, gid)
    except OSError:
        return
    if path.is_dir() and not path.is_symlink():
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    os.chown(os.path.join(root, name), uid, gid)
                except OSError:
                    pass


def _release_ownership(args) -> None:
    """以 root 运行结束后，把结果 / 进度 / 备份 / 工作目录的所有权交还给创建它们的普通用户。"""
    if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    work = getattr(args, "work_dir", "") or ""
    if work:
        p = Path(work)
        try:
            st = p.stat()
            uid, gid = st.st_uid, st.st_gid
            if uid == 0:  # 工作目录本身是 root 建的，就按它的上级目录属主交还
                pst = p.parent.stat()
                uid, gid = pst.st_uid, pst.st_gid
            _chown_tree(p, uid, gid)
        except OSError:
            pass
    for name in ("result_file", "progress_file", "backup_file"):
        val = getattr(args, name, "") or ""
        if not val:
            continue
        p = Path(val)
        try:
            st = p.parent.stat()
            if p.exists() or p.is_symlink():
                os.chown(p, st.st_uid, st.st_gid)
        except OSError:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Tesla USB Root privileged helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_write = sub.add_parser("write", help="备份原始 N-2 扇区并写入负载")
    p_write.add_argument("--device", required=True)
    p_write.add_argument("--sector", required=True, type=int)
    p_write.add_argument("--expected-total-sectors", required=True, type=int)
    p_write.add_argument("--payload-file", required=True)
    p_write.add_argument("--backup-file", required=True)
    p_write.add_argument("--result-file", default="")

    p_restore = sub.add_parser("restore", help="把备份的原始扇区写回 N-2 并校验")
    p_restore.add_argument("--device", required=True)
    p_restore.add_argument("--sector", required=True, type=int)
    p_restore.add_argument("--expected-total-sectors", required=True, type=int)
    p_restore.add_argument("--restore-file", required=True)
    p_restore.add_argument("--expected-sha256", default="")
    p_restore.add_argument("--result-file", default="")

    p_inspect = sub.add_parser("inspect", help="只读检查整盘 N-2 扇区（返回十六进制内容与 SHA-256）")
    p_inspect.add_argument("--device", required=True)
    p_inspect.add_argument("--sector", required=True, type=int)
    p_inspect.add_argument("--expected-total-sectors", required=True, type=int)
    p_inspect.add_argument("--result-file", default="")

    p_dismount = sub.add_parser("dismount", help="Windows：临时移除该磁盘所有卷的盘符（卸载卷）")
    p_dismount.add_argument("--disk", required=True, type=int)
    p_dismount.add_argument("--result-file", default="")

    p_reformat = sub.add_parser("reformat", help="AI 协助：仅对外置 U 盘重建 MBR + 4G FAT32（尾部留空）")
    p_reformat.add_argument("--device", default="")
    p_reformat.add_argument("--disk", default="")
    p_reformat.add_argument("--confirm-phrase", default="")
    p_reformat.add_argument("--result-file", default="")

    p_make = sub.add_parser("make", help="一次性制作离线安装盘：格式化 + 拷负载 + 写 N-2 触发扇区")
    p_make.add_argument("--device", default="")
    p_make.add_argument("--disk", default="")
    p_make.add_argument("--payload-dir", required=True)
    p_make.add_argument("--manifest", required=True)
    p_make.add_argument("--payload-file", required=True)
    p_make.add_argument("--backup-file", required=True)
    p_make.add_argument("--confirm-phrase", default="")
    p_make.add_argument("--progress-file", default="")
    p_make.add_argument("--result-file", default="")

    p_lvm = sub.add_parser("make-lvm", help="2026.26.300.12：整盘 raw 写入 LVM 触发镜像（基底 PV + loader + agent + 离线负载）")
    p_lvm.add_argument("--device", required=True)
    p_lvm.add_argument("--base", required=True, help="lvm/base_128m.img.gz")
    p_lvm.add_argument("--pb-dir", required=True, help="lvm/pb（PlaidBox 离线安装器与签名包）")
    p_lvm.add_argument("--payload-dir", required=True, help="payload/（车机功能负载）")
    p_lvm.add_argument("--work-dir", required=True, help="临时/工作目录（打包 tar 与镜像）")
    p_lvm.add_argument("--reinstall-plaidbox", action="store_true", help="强制离线覆盖重装 PlaidBox（--reinstall --force，不跳过已装）")
    p_lvm.add_argument("--confirm-phrase", default="")
    p_lvm.add_argument("--progress-file", default="")
    p_lvm.add_argument("--result-file", default="")

    p_ilvm = sub.add_parser("inspect-lvm", help="只读读取车机回写到 U 盘的 LVM 模式安装结果与日志")
    p_ilvm.add_argument("--device", required=True)
    p_ilvm.add_argument("--result-file", default="")

    p_vlvm = sub.add_parser("verify-lvm", help="只读校验 U 盘上的 300.12 LVM 镜像（PV 元数据 / loader / agent / 负载 / 车机执行记录）")
    p_vlvm.add_argument("--device", required=True)
    p_vlvm.add_argument("--result-file", default="")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "write":
            result = cmd_write(args)
        elif args.command == "restore":
            result = cmd_restore(args)
        elif args.command == "inspect":
            result = cmd_inspect(args)
        elif args.command == "reformat":
            result = cmd_reformat(args)
        elif args.command == "make":
            result = cmd_make(args)
        elif args.command == "make-lvm":
            result = cmd_make_lvm(args)
        elif args.command == "inspect-lvm":
            result = cmd_inspect_lvm(args)
        elif args.command == "verify-lvm":
            result = cmd_verify_lvm(args)
        else:
            result = cmd_dismount(args)
    except Exception as exc:  # noqa: BLE001 - 任何异常都要落到 result 文件里
        result = {"ok": False, "op": args.command, "stage": "exception", "error": f"内部错误：{exc}"}
    _write_result(args.result_file, result)
    _release_ownership(args)
    try:
        print(json.dumps({"ok": bool(result.get("ok"))}, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - 以隐藏窗口启动时 stdout 可能不可用
        pass
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
