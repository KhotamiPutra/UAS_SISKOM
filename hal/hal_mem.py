"""
hal_mem.py - Hardware Abstraction Layer untuk RAM.

  * Real-time  : GlobalMemoryStatusEx (struct MEMORYSTATUSEX) via ctypes
  * Detail DIMM: subprocess -> PowerShell Get-CimInstance Win32_PhysicalMemory
                 (fallback ke wmic untuk Windows lama), lalu di-parse manual.
"""
import ctypes
import json
import subprocess
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


# --------------------------------------------------------------------------
# Struct MEMORYSTATUSEX = 4 + 4 + 7 x 8 = 64 byte
# --------------------------------------------------------------------------
class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),                    # wajib diisi sizeof(struct) dulu!
        ("dwMemoryLoad", wintypes.DWORD),                # % RAM terpakai (0-100)
        ("ullTotalPhys", ctypes.c_ulonglong),            # total RAM fisik (byte)
        ("ullAvailPhys", ctypes.c_ulonglong),            # RAM yang masih kosong (byte)
        ("ullTotalPageFile", ctypes.c_ulonglong),        # commit limit (RAM + pagefile)
        ("ullAvailPageFile", ctypes.c_ulonglong),        # commit yang masih tersedia
        ("ullTotalVirtual", ctypes.c_ulonglong),         # ruang alamat virtual proses
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),  # selalu 0
    ]


kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL


def get_memory_status():
    ms = MEMORYSTATUSEX()
    ms.dwLength = ctypes.sizeof(ms)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
        raise ctypes.WinError(ctypes.get_last_error())
    return {
        "total": ms.ullTotalPhys,
        "avail": ms.ullAvailPhys,
        "used": ms.ullTotalPhys - ms.ullAvailPhys,
        "load": ms.dwMemoryLoad,
        "commit_total": ms.ullTotalPageFile,
        "commit_avail": ms.ullAvailPageFile,
    }


# --------------------------------------------------------------------------
# Helper menjalankan command native Windows
# --------------------------------------------------------------------------
def run_cmd(args, timeout=15):
    """Jalankan command, kembalikan stdout (string kosong kalau gagal)."""
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # jangan munculkan jendela hitam
        out = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                             creationflags=flags)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def run_powershell(command, timeout=15):
    return run_cmd(["powershell", "-NoProfile", "-NonInteractive", "-Command", command], timeout)


# Kode SMBIOSMemoryType -> nama tipe RAM
SMBIOS_MEM_TYPE = {20: "DDR", 21: "DDR2", 24: "DDR3", 26: "DDR4", 27: "LPDDR",
                   28: "LPDDR2", 29: "LPDDR3", 30: "LPDDR4", 34: "DDR5", 35: "LPDDR5"}

_PS_DIMM = ("Get-CimInstance Win32_PhysicalMemory | Select-Object DeviceLocator,BankLabel,"
            "Capacity,Speed,ConfiguredClockSpeed,SMBIOSMemoryType,Manufacturer,PartNumber | "
            "ConvertTo-Json -Compress")


def _norm(d):
    """Samakan format data dari PowerShell dan wmic."""
    cap = int(d.get("Capacity") or 0)
    typ = int(d.get("SMBIOSMemoryType") or 0)
    speed = int(d.get("ConfiguredClockSpeed") or d.get("Speed") or 0)
    return {
        "slot": d.get("DeviceLocator") or d.get("BankLabel") or "?",
        "capacity": cap,
        "type": SMBIOS_MEM_TYPE.get(typ, f"Type {typ}" if typ else "?"),
        "speed": speed,                                   # MT/s
        "maker": (d.get("Manufacturer") or "").strip(),
        "part": (d.get("PartNumber") or "").strip(),
    }


def _via_powershell():
    raw = run_powershell(_PS_DIMM)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if isinstance(data, dict):        # kalau cuma 1 DIMM, hasilnya objek, bukan list
        data = [data]
    return [_norm(d) for d in data]


def _via_wmic():
    out = run_cmd(["wmic", "memorychip", "get",
                   "DeviceLocator,Capacity,Speed,SMBIOSMemoryType,Manufacturer,PartNumber",
                   "/format:csv"])
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    header = lines[0].split(",")
    return [_norm(dict(zip(header, ln.split(",")))) for ln in lines[1:]]


def get_dimm_info():
    """List DIMM terpasang. Kosong kalau kedua cara gagal."""
    return _via_powershell() or _via_wmic() or []


if __name__ == "__main__":
    import pprint
    pprint.pprint(get_memory_status())
    pprint.pprint(get_dimm_info())
