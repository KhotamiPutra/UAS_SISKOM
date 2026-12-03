"""
hal_board_gpu.py - Hardware Abstraction Layer untuk Motherboard, BIOS, dan GPU.

  * Motherboard/BIOS : winreg  HKLM\\HARDWARE\\DESCRIPTION\\System\\BIOS
  * GPU              : winreg  HKLM\\SYSTEM\\CurrentControlSet\\Control\\Class\\{4d36e968-...}
                       (VRAM dibaca dari nilai biner 'qwMemorySize' pakai struct.unpack)
                       fallback: PowerShell Get-CimInstance Win32_VideoController
  * Display          : GetSystemMetrics + GetDeviceCaps (ctypes, user32/gdi32)
"""
import ctypes
import json
import struct
import winreg

from .hal_mem import run_powershell

HKLM = winreg.HKEY_LOCAL_MACHINE
BIOS_PATH = r"HARDWARE\DESCRIPTION\System\BIOS"
GPU_CLASS = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"


def _query(key, name):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def get_board_info():
    out = {}
    wanted = {
        "board_maker": "BaseBoardManufacturer", "board_model": "BaseBoardProduct",
        "board_version": "BaseBoardVersion", "bios_vendor": "BIOSVendor",
        "bios_version": "BIOSVersion", "bios_date": "BIOSReleaseDate",
        "sys_maker": "SystemManufacturer", "sys_model": "SystemProductName",
    }
    try:
        with winreg.OpenKey(HKLM, BIOS_PATH) as key:
            for k, reg_name in wanted.items():
                val = _query(key, reg_name)
                out[k] = str(val).strip() if val else "-"
    except OSError:
        out = {k: "-" for k in wanted}
    return out


def _vram_bytes(key):
    """Nilai VRAM bisa berupa int (REG_QWORD) atau bytes (REG_BINARY, little-endian)."""
    for name in ("HardwareInformation.qwMemorySize", "HardwareInformation.MemorySize"):
        v = _query(key, name)
        if isinstance(v, int) and v > 0:
            return v
        if isinstance(v, (bytes, bytearray)):
            if len(v) == 8:
                return struct.unpack("<Q", v)[0]      # 8 byte -> unsigned long long
            if len(v) == 4:
                return struct.unpack("<I", v)[0]      # 4 byte -> unsigned int
    return 0


def _gpu_from_registry():
    gpus = []
    try:
        with winreg.OpenKey(HKLM, GPU_CLASS) as root:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                if not sub.isdigit():                 # lewati 'Properties', 'Configuration'
                    continue
                with winreg.OpenKey(root, sub) as key:
                    desc = _query(key, "DriverDesc")
                    if not desc:
                        continue
                    gpus.append({
                        "name": str(desc),
                        "vendor": str(_query(key, "ProviderName") or "-"),
                        "driver": str(_query(key, "DriverVersion") or "-"),
                        "vram": _vram_bytes(key),
                    })
    except OSError:
        pass
    return gpus


def _gpu_from_powershell():
    raw = run_powershell("Get-CimInstance Win32_VideoController | Select-Object "
                         "Name,AdapterRAM,DriverVersion,AdapterCompatibility | ConvertTo-Json -Compress")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [{"name": d.get("Name") or "-", "vendor": d.get("AdapterCompatibility") or "-",
             "driver": d.get("DriverVersion") or "-", "vram": int(d.get("AdapterRAM") or 0)}
            for d in data]


def get_gpu_info():
    return _gpu_from_registry() or _gpu_from_powershell()


# --------------------------------------------------------------------------
# Resolusi layar
# --------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32")
gdi32 = ctypes.WinDLL("gdi32")
user32.GetDC.argtypes = [ctypes.c_void_p]
user32.GetDC.restype = ctypes.c_void_p
user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
gdi32.GetDeviceCaps.argtypes = [ctypes.c_void_p, ctypes.c_int]

VREFRESH = 116


def get_display_info():
    try:
        user32.SetProcessDPIAware()          # supaya resolusi yang terbaca = resolusi asli
    except (AttributeError, OSError):
        pass
    width = user32.GetSystemMetrics(0)       # SM_CXSCREEN
    height = user32.GetSystemMetrics(1)      # SM_CYSCREEN
    hdc = user32.GetDC(None)
    refresh = gdi32.GetDeviceCaps(hdc, VREFRESH) if hdc else 0
    if hdc:
        user32.ReleaseDC(None, hdc)
    return {"width": width, "height": height, "refresh": refresh}


if __name__ == "__main__":
    import pprint
    pprint.pprint(get_board_info())
    pprint.pprint(get_gpu_info())
    pprint.pprint(get_display_info())
