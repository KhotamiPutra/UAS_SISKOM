"""
main.py - Mini CPU-Z (Zero External Dependencies)
Presentation layer: tkinter + ttk. Data dikumpulkan di thread terpisah
lalu dikirim ke GUI lewat queue.Queue (tkinter TIDAK thread-safe, jadi
hanya main thread yang boleh menyentuh widget).

Jalankan:  python main.py   (Windows, Python 3.8+)
"""
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

if sys.platform != "win32":
    sys.exit("Aplikasi ini hanya untuk Windows.")

from hal import hal_board_gpu, hal_cpu, hal_mem

FONT = ("Segoe UI", 9)
FONT_BOLD = ("Segoe UI", 9, "bold")


def fmt_bytes(n):
    gb = n / 1024 ** 3
    return f"{gb:.2f} GB" if gb >= 1 else f"{n / 1024 ** 2:.0f} MB"


def fmt_kb(n):
    kb = n // 1024
    return f"{kb // 1024} MBytes" if kb >= 1024 else f"{kb} KBytes"


def _burn(seconds):
    """Mode pekerja: loop kosong supaya 1 thread CPU sibuk 100% selama `seconds` detik."""
    end = time.time() + seconds
    while time.time() < end:
        pass


class InfoFrame(ttk.LabelFrame):
    """LabelFrame berisi baris 'Label : Nilai' ala CPU-Z, plus progress bar opsional."""

    def __init__(self, parent, title, fields):
        super().__init__(parent, text=title, padding=8)
        self.vars, self.bars = {}, {}
        self.columnconfigure(1, weight=1)
        self._row = 0
        for key, label in fields:
            self._add_label(key, label)

    def _add_label(self, key, label):
        ttk.Label(self, text=label, width=17, anchor="w").grid(row=self._row, column=0, sticky="nw")
        var = tk.StringVar(value="-")
        ttk.Label(self, textvariable=var, anchor="w", font=FONT_BOLD,
                  wraplength=340, justify="left").grid(row=self._row, column=1, sticky="w")
        self.vars[key] = var
        self._row += 1

    def add_bar(self, key, label):
        ttk.Label(self, text=label, width=17, anchor="w").grid(row=self._row, column=0, sticky="w")
        holder = ttk.Frame(self)
        holder.grid(row=self._row, column=1, sticky="we")
        bar = ttk.Progressbar(holder, maximum=100, length=190)
        bar.pack(side="left")
        var = tk.StringVar(value="-")
        ttk.Label(holder, textvariable=var, font=FONT_BOLD).pack(side="left", padx=8)
        self.bars[key] = (bar, var)
        self._row += 1

    def set(self, data):
        for k, v in data.items():
            if k in self.vars:
                self.vars[k].set(v)

    def set_bar(self, key, pct, text):
        bar, var = self.bars[key]
        bar["value"] = pct
        var.set(text)


class MinMax:
    """Mencatat nilai terkecil dan terbesar sejak program dibuka."""

    def __init__(self):
        self.min = None
        self.max = None

    def update(self, v):
        if self.min is None or v < self.min:
            self.min = v
        if self.max is None or v > self.max:
            self.max = v

    def reset(self):
        self.min = None
        self.max = None


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Mini CPU-Z - Python Standard Library Only")
        self.resizable(False, False)
        self.option_add("*Font", FONT)

        self.q = queue.Queue()
        self.stop_event = threading.Event()
        self.meter = hal_cpu.CpuLoadMeter()
        self.base_mhz = 0
        self.stats = {"load": MinMax(), "clock": MinMax(), "mem": MinMax()}

        # --- state uji beban
        self.logical = os.cpu_count() or 1
        self.cpu_procs, self.cpu_expected = [], 0
        self.ram_chunks, self.ram_thread, self.ram_base_used = [], None, 0
        self.ram_stop_evt = threading.Event()
        self.stress_end = None
        self.cpu_pct = tk.StringVar(value="50%")
        self.ram_sel = tk.StringVar(value="1024 MB")
        self.dur_sel = tk.StringVar(value="30 detik")
        self.stress_status = tk.StringVar(value="Uji beban belum dijalankan.")

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        threading.Thread(target=self._static_worker, daemon=True).start()
        threading.Thread(target=self._live_worker, daemon=True).start()
        self.after(200, self._poll)
        self.after(1000, self._stress_tick)

    # ------------------------------------------------------------------ UI
    def _tab(self, title):
        frame = ttk.Frame(self.nb, padding=10)
        self.nb.add(frame, text=title)
        return frame

    def _build_ui(self):
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=8)

        # --- CPU
        t = self._tab("CPU")
        self.f_cpu = InfoFrame(t, "Processor", [
            ("name", "Name"), ("vendor", "Vendor"), ("arch", "Architecture"),
            ("fms", "Family/Model/Step"), ("rev", "Revision"), ("cores", "Cores / Threads"),
            ("page", "Page size"), ("feat", "Instructions")])
        self.f_cpu.pack(fill="x", pady=(0, 8))
        self.f_clk = InfoFrame(t, "Clocks", [
            ("cur", "Core speed"), ("avg", "Average (all cores)"),
            ("base", "Base clock (~MHz)"), ("max", "Max speed")])
        self.f_clk.add_bar("load", "CPU Load")
        self.f_clk._add_label("load_mm", "Load  min / max")
        self.f_clk._add_label("cur_mm", "Speed  min / max")
        self.f_clk.pack(fill="x")

        # --- Caches
        t = self._tab("Caches")
        self.cache_box = ttk.Frame(t)
        self.cache_box.pack(fill="both", expand=True)
        ttk.Label(self.cache_box, text="Membaca cache...").pack()

        # --- Mainboard
        t = self._tab("Mainboard")
        self.f_board = InfoFrame(t, "Motherboard", [
            ("board_maker", "Manufacturer"), ("board_model", "Model"), ("board_version", "Version")])
        self.f_bios = InfoFrame(t, "BIOS", [
            ("bios_vendor", "Brand"), ("bios_version", "Version"), ("bios_date", "Date")])
        self.f_sys = InfoFrame(t, "System", [("sys_maker", "Manufacturer"), ("sys_model", "Model")])
        for f in (self.f_board, self.f_bios, self.f_sys):
            f.pack(fill="x", pady=(0, 8))

        # --- Memory
        t = self._tab("Memory")
        self.f_mem = InfoFrame(t, "General (real-time)", [
            ("total", "Total physical"), ("avail", "Available"), ("used", "Used"),
            ("commit", "Commit (RAM+Pagefile)")])
        self.f_mem.add_bar("load", "Memory Load")
        self.f_mem._add_label("mem_mm", "Load  min / max")
        self.f_mem.pack(fill="x", pady=(0, 8))
        box = ttk.LabelFrame(t, text="Slots (SPD / SMBIOS)", padding=6)
        box.pack(fill="both", expand=True)
        cols = ("slot", "size", "type", "speed", "maker", "part")
        heads = ("Slot", "Size", "Type", "Speed", "Maker", "Part Number")
        widths = (80, 60, 50, 70, 80, 130)
        self.tree = ttk.Treeview(box, columns=cols, show="headings", height=5)
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True)
        self.tree.insert("", "end", values=("Membaca...", "", "", "", "", ""))

        # --- Graphics
        t = self._tab("Graphics")
        self.gpu_box = ttk.Frame(t)
        self.gpu_box.pack(fill="x")
        self.f_disp = InfoFrame(t, "Display", [("res", "Resolution"), ("hz", "Refresh rate")])
        self.f_disp.pack(fill="x", pady=(8, 0))

        # --- Stress Test
        self._build_stress_tab(self._tab("Stress Test"))

        ttk.Button(self, text="Reset Min/Max", command=self._reset_stats).pack(anchor="e", padx=8, pady=(0, 4))
        self.status = tk.StringVar(value="Memuat data statis...")
        ttk.Label(self, textvariable=self.status, relief="sunken", anchor="w").pack(fill="x")

    # ------------------------------------------------------------ Worker threads
    def _static_worker(self):
        """Data yang cuma perlu dibaca sekali (sebagian lambat, mis. PowerShell)."""
        jobs = [
            ("cpu", hal_cpu.get_cpu_info),
            ("caches", hal_cpu.get_cache_info),
            ("board", hal_board_gpu.get_board_info),
            ("display", hal_board_gpu.get_display_info),
            ("gpu", hal_board_gpu.get_gpu_info),
            ("dimm", hal_mem.get_dimm_info),
        ]
        for tag, fn in jobs:
            try:
                self.q.put((tag, fn()))
            except Exception as exc:
                self.q.put(("error", f"{tag}: {exc}"))
        self.q.put(("status", "Siap. Data live diperbarui tiap 1 detik."))

    def _live_worker(self):
        """Data dinamis, di-refresh tiap 1 detik tanpa membekukan GUI."""
        while not self.stop_event.wait(1.0):
            try:
                self.q.put(("live", {
                    "load": self.meter.sample(),
                    "clock": hal_cpu.get_clock_info(),
                    "mem": hal_mem.get_memory_status(),
                }))
            except Exception as exc:
                self.q.put(("error", f"live: {exc}"))

    # -------------------------------------------------------- Main-thread side
    def _poll(self):
        handlers = {
            "cpu": self._on_cpu, "caches": self._on_caches, "board": self._on_board,
            "display": self._on_display, "gpu": self._on_gpu, "dimm": self._on_dimm,
            "live": self._on_live, "ram_stress": self._on_ram_stress, "status": self.status.set,
            "error": lambda m: self.status.set(f"Error: {m}"),
        }
        try:
            while True:
                tag, payload = self.q.get_nowait()
                handlers[tag](payload)
        except queue.Empty:
            pass
        self.after(200, self._poll)

    def _on_cpu(self, i):
        self.base_mhz = i["base_mhz"]
        self.logical = i["logical"]
        self.f_cpu.set({
            "name": i["name"], "vendor": i["vendor"], "arch": i["arch"],
            "fms": f"{i['family']} / {i['model']} / {i['stepping']}",
            "rev": f"0x{i['revision']:04X}  (model {i['revision'] >> 8}, stepping {i['revision'] & 0xFF})",
            "cores": f"{i['cores']} cores / {i['logical']} threads",
            "page": f"{i['page_size'] // 1024} KBytes",
            "feat": ", ".join(i["features"]) or "-",
        })
        self.f_clk.set({"base": f"{i['base_mhz']} MHz"})

    def _on_caches(self, caches):
        for w in self.cache_box.winfo_children():
            w.destroy()
        for c in caches:
            tname = hal_cpu.CACHE_TYPE_NAMES.get(c["type"], "?")
            title = f"L{c['level']} {tname}" if c["level"] == 1 else f"L{c['level']} Cache ({tname})"
            f = InfoFrame(self.cache_box, title, [
                ("size", "Size"), ("total", "Total"), ("assoc", "Associativity"), ("line", "Line size")])
            f.pack(fill="x", pady=(0, 6))
            assoc = "Fully associative" if c["assoc"] == 0xFF else f"{c['assoc']}-way set associative"
            f.set({"size": f"{c['count']} x {fmt_kb(c['size'])}",
                   "total": fmt_kb(c["size"] * c["count"]),
                   "assoc": assoc, "line": f"{c['line']} Bytes"})
        if not caches:
            ttk.Label(self.cache_box, text="Info cache tidak tersedia.").pack()

    def _on_board(self, d):
        for f in (self.f_board, self.f_bios, self.f_sys):
            f.set(d)

    def _on_display(self, d):
        self.f_disp.set({"res": f"{d['width']} x {d['height']}",
                         "hz": f"{d['refresh']} Hz" if d["refresh"] else "-"})

    def _on_gpu(self, gpus):
        for w in self.gpu_box.winfo_children():
            w.destroy()
        for n, g in enumerate(gpus, 1):
            f = InfoFrame(self.gpu_box, f"Adapter {n}", [
                ("name", "Name"), ("vendor", "Provider"), ("vram", "Video memory"), ("driver", "Driver")])
            f.pack(fill="x", pady=(0, 6))
            f.set({"name": g["name"], "vendor": g["vendor"], "driver": g["driver"],
                   "vram": fmt_bytes(g["vram"]) if g["vram"] else "-"})
        if not gpus:
            ttk.Label(self.gpu_box, text="GPU tidak terdeteksi.").pack()

    def _on_dimm(self, dimms):
        self.tree.delete(*self.tree.get_children())
        for d in dimms:
            self.tree.insert("", "end", values=(
                d["slot"], fmt_bytes(d["capacity"]), d["type"],
                f"{d['speed']} MT/s" if d["speed"] else "-", d["maker"], d["part"]))
        if not dimms:
            self.tree.insert("", "end", values=("Tidak terbaca", "", "", "", "", ""))

    def _on_live(self, d):
        s = self.stats

        # --- CPU load: Value + Min/Max
        s["load"].update(d["load"])
        self.f_clk.set_bar("load", d["load"], f"{d['load']:.0f} %")
        self.f_clk.set({"load_mm": f"{s['load'].min:.0f} % / {s['load'].max:.0f} %"})

        # --- Clock: Value + Min/Max
        clk = d["clock"]
        if clk:
            s["clock"].update(clk["core0"])
            self.f_clk.set({
                "cur": f"{clk['core0']} MHz",
                "avg": f"{clk['current']:.0f} MHz",
                "max": f"{clk['max']} MHz",
                "cur_mm": f"{s['clock'].min} MHz / {s['clock'].max} MHz",
            })

        # --- RAM: Value + Min/Max
        m = d["mem"]
        s["mem"].update(m["load"])
        self.f_mem.set({
            "total": fmt_bytes(m["total"]), "avail": fmt_bytes(m["avail"]), "used": fmt_bytes(m["used"]),
            "commit": f"{fmt_bytes(m['commit_total'] - m['commit_avail'])} / {fmt_bytes(m['commit_total'])}",
            "mem_mm": f"{s['mem'].min} % / {s['mem'].max} %",
        })
        self.f_mem.set_bar("load", m["load"], f"{m['load']} %")

        # --- tab Stress Test (angka yang sama, supaya terlihat naik saat uji beban)
        self.f_st.set_bar("cpu", d["load"], f"{d['load']:.0f} %")
        self.f_st.set_bar("ram", m["load"], f"{m['load']} %")
        if self.ram_chunks:
            self.f_st.set({"ram_d": fmt_bytes(max(0, m["used"] - self.ram_base_used))})

    # ------------------------------------------------------------ Uji beban
    def _build_stress_tab(self, t):
        ttk.Label(t, wraplength=470, foreground="#a33",
                  text="Uji beban sengaja membuat CPU/RAM sibuk. Laptop bisa panas dan kipas berisik. "
                       "Auto-stop mematikannya otomatis.").pack(fill="x", pady=(0, 8))

        box = ttk.LabelFrame(t, text="Pengaturan", padding=8)
        box.pack(fill="x", pady=(0, 8))
        ttk.Label(box, text="Beban CPU", width=17).grid(row=0, column=0, sticky="w", pady=2)
        ttk.Combobox(box, textvariable=self.cpu_pct, values=["25%", "50%", "75%", "100%"],
                     state="readonly", width=10).grid(row=0, column=1, sticky="w")
        ttk.Button(box, text="Start CPU", command=self._cpu_start).grid(row=0, column=2, padx=6)
        ttk.Button(box, text="Stop CPU", command=self._cpu_stop).grid(row=0, column=3)

        ttk.Label(box, text="Beban RAM", width=17).grid(row=1, column=0, sticky="w", pady=2)
        ttk.Combobox(box, textvariable=self.ram_sel, values=["512 MB", "1024 MB", "2048 MB", "4096 MB"],
                     state="readonly", width=10).grid(row=1, column=1, sticky="w")
        ttk.Button(box, text="Start RAM", command=self._ram_start).grid(row=1, column=2, padx=6)
        ttk.Button(box, text="Stop RAM", command=self._ram_stop).grid(row=1, column=3)

        ttk.Label(box, text="Auto-stop setelah", width=17).grid(row=2, column=0, sticky="w", pady=2)
        ttk.Combobox(box, textvariable=self.dur_sel, values=["15 detik", "30 detik", "60 detik"],
                     state="readonly", width=10).grid(row=2, column=1, sticky="w")
        ttk.Button(box, text="STOP SEMUA", command=self._stop_all).grid(row=2, column=2, columnspan=2, pady=2)

        self.f_st = InfoFrame(t, "Hasil (real-time)", [
            ("cpu_t", "Target CPU"), ("ram_t", "Target RAM"), ("ram_d", "RAM bertambah")])
        self.f_st.add_bar("cpu", "CPU Load")
        self.f_st.add_bar("ram", "Memory Load")
        self.f_st.pack(fill="x")
        ttk.Label(t, textvariable=self.stress_status, anchor="w").pack(fill="x", pady=(6, 0))

    def _duration(self):
        return int(self.dur_sel.get().split()[0])

    def _arm_timer(self, secs):
        self.stress_end = time.time() + secs

    def _cpu_start(self):
        if self.cpu_procs:
            return
        secs = self._duration()
        pct = int(self.cpu_pct.get().rstrip("%"))
        n = max(1, round(self.logical * pct / 100))          # contoh: 8 thread x 50% = 4 pekerja
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        script = os.path.abspath(__file__)
        for _ in range(n):                                    # tiap pekerja = 1 thread CPU sibuk 100%
            self.cpu_procs.append(subprocess.Popen(
                [sys.executable, script, "--burn", str(secs + 5)], creationflags=flags))
        self.cpu_expected = n * 100 / self.logical
        self.f_st.set({"cpu_t": f"{n} dari {self.logical} thread  ->  sekitar {self.cpu_expected:.0f} %"})
        self.stress_status.set(f"CPU: {n} pekerja berjalan.")
        self._arm_timer(secs)

    def _cpu_stop(self):
        for p in self.cpu_procs:
            p.terminate()
        for p in self.cpu_procs:
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        self.cpu_procs = []
        self.f_st.set({"cpu_t": "-"})

    def _ram_start(self):
        if self.ram_chunks or (self.ram_thread and self.ram_thread.is_alive()):
            return
        mem = hal_mem.get_memory_status()
        want_mb = int(self.ram_sel.get().split()[0])
        want = min(want_mb * 1024 ** 2, int(mem["avail"] * 0.7))   # sisakan 30% RAM kosong (aman)
        self.ram_base_used = mem["used"]
        self.ram_stop_evt.clear()
        self.ram_thread = threading.Thread(target=self._ram_worker, args=(want,), daemon=True)
        self.ram_thread.start()
        self.f_st.set({"ram_t": f"+{fmt_bytes(want)}  (maks. 70% dari RAM kosong)"})
        self._arm_timer(self._duration())

    def _ram_worker(self, want):
        """Thread: minta RAM per 128 MB, lalu 'sentuh' tiap halaman 4 KB supaya benar-benar terpakai."""
        chunk, got = 128 * 1024 ** 2, 0
        while got < want and not self.ram_stop_evt.is_set():
            size = min(chunk, want - got)
            buf = bytearray(size)
            buf[::4096] = b"\x01" * len(range(0, size, 4096))
            self.ram_chunks.append(buf)
            got += size
            self.q.put(("ram_stress", got))

    def _on_ram_stress(self, got):
        self.stress_status.set(f"RAM dialokasikan: {fmt_bytes(got)}")

    def _ram_stop(self):
        self.ram_stop_evt.set()
        if self.ram_thread and self.ram_thread.is_alive():
            self.ram_thread.join(timeout=2)
        self.ram_chunks.clear()                               # melepas memori kembali ke Windows
        self.ram_thread = None
        self.f_st.set({"ram_t": "-", "ram_d": "-"})

    def _stop_all(self):
        self._cpu_stop()
        self._ram_stop()
        self.stress_end = None
        self.stress_status.set("Uji beban dihentikan.")

    def _stress_tick(self):
        if self.stress_end is not None:
            left = int(self.stress_end - time.time())
            if left <= 0:
                self._stop_all()
            else:
                self.stress_status.set(f"Auto-stop dalam {left} detik")
        self.after(1000, self._stress_tick)

    def _reset_stats(self):
        for st in self.stats.values():
            st.reset()

    def _on_close(self):
        self._stop_all()
        self.stop_event.set()
        self.destroy()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--burn":      # dipanggil oleh uji beban CPU
        _burn(float(sys.argv[2]))
    else:
        App().mainloop()