"""
hal_cpu.py - Hardware Abstraction Layer untuk CPU.
Hanya memakai Python Standard Library: ctypes, winreg, struct, os, re.

Sumber data:
  1. GetNativeSystemInfo        -> arsitektur, page size, revision  (struct SYSTEM_INFO)
  2. Registry HKLM\\HARDWARE\\DESCRIPTION\\System\\CentralProcessor\\0 -> nama, vendor, ~MHz
  3. GetLogicalProcessorInformation -> jumlah core & hierarki cache (parsing manual pakai struct)
  4. CallNtPowerInformation     -> clock saat ini (real-time)
  5. GetSystemTimes             -> beban CPU (%)
  6. IsProcessorFeaturePresent  -> fitur instruksi (SSE, AVX, ...)
"""
import ctypes
import functools
import os
import re
import struct
import winreg
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
powrprof = ctypes.WinDLL("powrprof")


# --------------------------------------------------------------------------
# 1. Struct SYSTEM_INFO (cerminan struct C di Windows API)
#    Urutan field & ukuran HARUS sama persis dengan versi C-nya.
# --------------------------------------------------------------------------
class SYSTEM_INFO(ctypes.Structure):
    _fields_ = [
        ("wProcessorArchitecture", wintypes.WORD),       # 2 byte
        ("wReserved", wintypes.WORD),                    # 2 byte
        ("dwPageSize", wintypes.DWORD),                  # 4 byte
        ("lpMinimumApplicationAddress", wintypes.LPVOID),  # 8 byte (x64)
        ("lpMaximumApplicationAddress", wintypes.LPVOID),  # 8 byte (x64)
        ("dwActiveProcessorMask", ctypes.c_size_t),      # DWORD_PTR = 8 byte (x64)
        ("dwNumberOfProcessors", wintypes.DWORD),        # 4 byte
        ("dwProcessorType", wintypes.DWORD),             # 4 byte
        ("dwAllocationGranularity", wintypes.DWORD),     # 4 byte
        ("wProcessorLevel", wintypes.WORD),              # 2 byte (= Family)
        ("wProcessorRevision", wintypes.WORD),           # 2 byte (= 0xMMSS: Model, Stepping)
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


kernel32.GetNativeSystemInfo.argtypes = [ctypes.POINTER(SYSTEM_INFO)]
kernel32.GetLogicalProcessorInformation.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetLogicalProcessorInformation.restype = wintypes.BOOL
kernel32.GetSystemTimes.argtypes = [ctypes.POINTER(FILETIME)] * 3
kernel32.GetSystemTimes.restype = wintypes.BOOL
kernel32.IsProcessorFeaturePresent.argtypes = [wintypes.DWORD]
kernel32.IsProcessorFeaturePresent.restype = wintypes.BOOL
powrprof.CallNtPowerInformation.argtypes = [
    ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong]
powrprof.CallNtPowerInformation.restype = ctypes.c_long

ARCH_NAMES = {0: "x86 (Intel 32-bit)", 9: "x64 (Intel 64)", 5: "ARM",
              12: "ARM64", 6: "Intel Itanium (IA-64)"}

CACHE_TYPE_NAMES = {0: "Unified", 1: "Instruction", 2: "Data", 3: "Trace"}

# (kode PF_*, nama) untuk IsProcessorFeaturePresent
FEATURES = [(3, "MMX"), (10, "SSE2"), (13, "SSE3"), (36, "SSSE3"), (37, "SSE4.1"),
            (38, "SSE4.2"), (39, "AVX"), (40, "AVX2"), (41, "AVX-512F"),
            (12, "NX"), (9, "PAE"), (21, "Virtualization")]


def _reg(root, path, name, default=None):
    """Baca satu nilai registry, kembalikan default kalau tidak ada."""
    try:
        with winreg.OpenKey(root, path) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return default


# --------------------------------------------------------------------------
# 2. Topologi core + cache lewat GetLogicalProcessorInformation (GLPI)
#
#    Windows mengembalikan ARRAY record. Satu record (x64) = 32 byte:
#      offset  0 : ProcessorMask  (ULONG_PTR, 8 byte)  -> bitmask logical CPU
#      offset  8 : Relationship   (DWORD,     4 byte)  -> 0 = core, 2 = cache
#      offset 12 : padding 4 byte (supaya union sejajar 8 byte)
#      offset 16 : union 16 byte -> untuk cache: Level(1) Assoc(1) LineSize(2) Size(4) Type(4)
#    Format struct Python:  "<QI4xBBHII4x"  (total 32 byte)
# --------------------------------------------------------------------------
@functools.lru_cache(maxsize=1)
def _glpi():
    result = {"cores": 0, "logical": 0, "caches": []}
    needed = wintypes.DWORD(0)
    kernel32.GetLogicalProcessorInformation(None, ctypes.byref(needed))  # tanya ukuran buffer
    if needed.value == 0:
        return result
    buf = ctypes.create_string_buffer(needed.value)
    if not kernel32.GetLogicalProcessorInformation(buf, ctypes.byref(needed)):
        return result

    fmt = "<QI4xBBHII4x" if ctypes.sizeof(ctypes.c_void_p) == 8 else "<IIBBHII4x"
    rec = struct.calcsize(fmt)          # 32 (x64) atau 24 (x86)
    agg = {}
    for off in range(0, needed.value, rec):
        mask, rel, level, assoc, line, size, ctype = struct.unpack_from(fmt, buf, off)
        if rel == 0:                    # RelationProcessorCore
            result["cores"] += 1
            result["logical"] += bin(mask).count("1")
        elif rel == 2:                  # RelationCache
            key = (level, ctype, size, assoc, line)
            agg[key] = agg.get(key, 0) + 1
    for (level, ctype, size, assoc, line), count in sorted(agg.items()):
        result["caches"].append({"level": level, "type": ctype, "size": size,
                                 "assoc": assoc, "line": line, "count": count})
    return result


def get_cache_info():
    """List cache: tiap item = {level, type, size(byte), assoc, line, count}."""
    return _glpi()["caches"]


# --------------------------------------------------------------------------
# 3. Info statis CPU
# --------------------------------------------------------------------------
def get_cpu_info():
    si = SYSTEM_INFO()
    kernel32.GetNativeSystemInfo(ctypes.byref(si))

    hk = winreg.HKEY_LOCAL_MACHINE
    path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
    name = re.sub(r"\s+", " ", str(_reg(hk, path, "ProcessorNameString", "Unknown"))).strip()
    vendor = str(_reg(hk, path, "VendorIdentifier", "Unknown"))
    base_mhz = int(_reg(hk, path, "~MHz", 0) or 0)
    ident = str(_reg(hk, path, "Identifier", ""))

    m = re.search(r"Family (\d+) Model (\d+) Stepping (\d+)", ident)
    family, model, stepping = (int(x) for x in m.groups()) if m else (si.wProcessorLevel, 0, 0)

    topo = _glpi()
    features = [nm for pf, nm in FEATURES if kernel32.IsProcessorFeaturePresent(pf)]

    return {
        "name": name, "vendor": vendor,
        "arch": ARCH_NAMES.get(si.wProcessorArchitecture, f"Unknown ({si.wProcessorArchitecture})"),
        "family": family, "model": model, "stepping": stepping,
        "revision": si.wProcessorRevision,
        "cores": topo["cores"] or si.dwNumberOfProcessors,
        "logical": topo["logical"] or si.dwNumberOfProcessors,
        "page_size": si.dwPageSize,
        "base_mhz": base_mhz,
        "features": features,
    }


# --------------------------------------------------------------------------
# 4. Data dinamis: clock saat ini
#    CallNtPowerInformation(ProcessorInformation=11) mengisi array struct
#    PROCESSOR_POWER_INFORMATION, 6 x ULONG (24 byte) per logical processor:
#    Number, MaxMhz, CurrentMhz, MhzLimit, MaxIdleState, CurrentIdleState
# --------------------------------------------------------------------------
def get_clock_info():
    n = os.cpu_count() or 1
    buf = ctypes.create_string_buffer(24 * n)
    status = powrprof.CallNtPowerInformation(11, None, 0, buf, len(buf))
    if status != 0:
        return None
    currents, max_mhz = [], 0
    for i in range(n):
        _num, mx, cur, _lim, _a, _b = struct.unpack_from("<6I", buf, i * 24)
        currents.append(cur)
        max_mhz = max(max_mhz, mx)
    return {"current": sum(currents) / len(currents), "max": max_mhz, "core0": currents[0]}


# --------------------------------------------------------------------------
# 5. Data dinamis: beban CPU
#    GetSystemTimes -> waktu idle, kernel, user (satuan 100 ns, total semua core).
#    Catatan: waktu kernel SUDAH termasuk idle.
#    beban% = (kernel + user - idle) / (kernel + user) * 100   (pakai selisih 2 sampel)
# --------------------------------------------------------------------------
def _ft(f):
    return (f.dwHighDateTime << 32) | f.dwLowDateTime


class CpuLoadMeter:
    def __init__(self):
        self._prev = self._read()

    @staticmethod
    def _read():
        idle, kern, user = FILETIME(), FILETIME(), FILETIME()
        kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
        return _ft(idle), _ft(kern), _ft(user)

    def sample(self):
        cur = self._read()
        d_idle, d_kern, d_user = (c - p for c, p in zip(cur, self._prev))
        self._prev = cur
        total = d_kern + d_user
        if total <= 0:
            return 0.0
        return max(0.0, min(100.0, (total - d_idle) * 100.0 / total))


if __name__ == "__main__":
    import pprint
    pprint.pprint(get_cpu_info())
    pprint.pprint(get_cache_info())
    pprint.pprint(get_clock_info())
