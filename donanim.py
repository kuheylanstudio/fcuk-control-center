# -*- coding: utf-8 -*-
# FCUK Control Center
# Bu dosya Anthropic'in Claude Opus 5.5 yapay zeka modeliyle yazilmistir. MIT lisansi, bkz. LICENSE.
"""Donanim katmani: Monster/Clevo gomulu denetleyicisi (InsydeDCHU.dll), Windows sayaclari,
NVIDIA (NVML), ekran yenileme hizi ve ses seviyesi.

InsydeDCHU.dll yoksa (Clevo tabanli olmayan bilgisayar) NullDCHU devreye girer: fan, guc modu ve klavye
isigi kapanir; izleme ve diger tum ozellikler calisir.

DCHU komutlari Control Center v6.093'un kendi kodundan cikarildi:
  SetWMI(121, mod, alt=25)  guc modu   0 sessiz, 1 guc tasarrufu, 2 performans, 3 eglence
  SetWMI(121, mod, alt=1)   fan modu   0 otomatik, 1 maksimum, 6 ozel egri
  SetDCHU_Data(14, 256 bayt)           ozel fan egrisi
  GetDCHU_Data_Buffer(12)              fan devri, fan gorevi, sicakliklar
  GetDCHU_Data_Buffer(13)              fabrika fan egrisi
"""
import ctypes
import glob
import os
import subprocess
import sys
import threading
import time
from collections import deque
from ctypes import wintypes as wt

import ceviri

c_void_p = ctypes.c_void_p
c_int = ctypes.c_int
c_ubyte = ctypes.c_ubyte

HERE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))  # exe: paket klasoru
DLL_CANDIDATES = [
    os.path.join(HERE, "lib", "InsydeDCHU.dll"),
    r"C:\Program Files (x86)\ControlCenter\DCHU\InsydeDCHU.dll",
    r"C:\Program Files (x86)\ControlCenter\AppInstall\InsydeDCHU.dll",
]
# AcpiBridge surucu paketi de ayni DLL'i tasir; Windows'un surucu deposu yalnizca yoneticiye yazilabilir.
# Uretici Control Center'i kaldirilmis olsa bile Clevo/Monster dizustulerde burada bulunur.
DLL_CANDIDATES += sorted(glob.glob(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "DriverStore",
                                                "FileRepository", "acpibridge*", "InsydeDCHU.dll")),
                         key=os.path.getmtime, reverse=True)
NO_WINDOW = 0x08000000

POWER_MODES = {0: "Sessiz", 1: "Güç tasarrufu", 2: "Performans", 3: "Eğlence"}
KB_BRIGHT_EVERY = 5.0  # sn: Clevo klavye donanim parlakligi (103, 0xF4) bu arayla yeniden tam acilir
FAN_AUTO, FAN_MAX, FAN_CUSTOM = 0, 1, 6
FAN_FIXED = 7  # sabit yuzde (Clevo'da yok; Gigabyte arka ucu)


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def system_dir():
    """Windows\\System32 (ortam degiskeninden degil, API'den: degiskenler kullanici tarafindan degistirilebilir)."""
    try:
        buf = ctypes.create_unicode_buffer(520)
        if ctypes.windll.kernel32.GetSystemDirectoryW(buf, 520):
            return buf.value
    except (OSError, AttributeError):
        pass
    return r"C:\Windows\System32"


def program_files():
    """64 bit Program Files klasoru (CSIDL_PROGRAM_FILES)."""
    try:
        buf = ctypes.create_unicode_buffer(520)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x26, None, 0, buf) == 0:
            return buf.value
    except (OSError, AttributeError):
        pass
    return r"C:\Program Files"


# Yonetici surec komutlari ADLA cagirirsa Windows once programin ve calisma klasorunun icine bakar; oraya
# birakilmis sahte bir powercfg.exe yonetici olarak calisir. Bu yuzden yalnizca bilinen tam yollar kullanilir.
TOOLS = {
    "schtasks": ("schtasks.exe",),
    "powercfg": ("powercfg.exe",),
    "powershell": (r"WindowsPowerShell\v1.0\powershell.exe",),
    "nvidia-smi": ("nvidia-smi.exe", r"%PF%\NVIDIA Corporation\NVSMI\nvidia-smi.exe"),
    "pnputil": ("pnputil.exe",),
}


def tool_path(name):
    """Bilinen bir sistem aracinin tam yolu; bulunamazsa None."""
    for rel in TOOLS.get(name, ()):
        p = rel.replace("%PF%", program_files()) if rel.startswith("%PF%") else os.path.join(system_dir(), rel)
        if os.path.isfile(p):
            return p
    return None


def run(args, timeout=8):
    """Konsol penceresi acmadan komut calistirir; (donus kodu, cikti). Arac adlari tam yola cevrilir."""
    args = list(args)
    if not os.path.isabs(args[0]):
        exe = tool_path(args[0])
        if not exe:
            return -1, "%s bulunamadı" % args[0]
        args[0] = exe
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
        out = (p.stdout or b"") + (p.stderr or b"")
        return p.returncode, out.decode("utf-8", "replace").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)


# ============================================================================= yerel baglanti denetimi
class _TcpRow(ctypes.Structure):  # MIB_TCPROW_OWNER_PID
    _fields_ = [("state", wt.DWORD), ("local_addr", wt.DWORD), ("local_port", wt.DWORD),
                ("remote_addr", wt.DWORD), ("remote_port", wt.DWORD), ("pid", wt.DWORD)]


class _WtsProc(ctypes.Structure):  # WTS_PROCESS_INFOW
    _fields_ = [("session", wt.DWORD), ("pid", wt.DWORD), ("name", wt.LPWSTR), ("sid", c_void_p)]


class PeerCheckError(Exception):
    """Denetim yapilamadi (API hatasi); 'baska oturum' anlamina gelmez."""


def _ntohs(v):
    v &= 0xFFFF
    return ((v & 0xFF) << 8) | (v >> 8)


def tcp_peer_pid(client_port, server_port):
    """127.0.0.1 uzerinde bize baglanan istemci soketinin sahibi surec; bulunamazsa None."""
    iphlp = ctypes.WinDLL("iphlpapi")
    iphlp.GetExtendedTcpTable.argtypes = [c_void_p, ctypes.POINTER(wt.DWORD), wt.BOOL, wt.ULONG, c_int, wt.ULONG]
    iphlp.GetExtendedTcpTable.restype = wt.DWORD
    size = wt.DWORD(0)
    iphlp.GetExtendedTcpTable(None, ctypes.byref(size), False, 2, 5, 0)  # AF_INET, TCP_TABLE_OWNER_PID_ALL
    for _ in range(4):
        size.value = size.value * 2 + 65536
        buf = (ctypes.c_ubyte * size.value)()
        r = iphlp.GetExtendedTcpTable(buf, ctypes.byref(size), False, 2, 5, 0)
        if r == 0:
            break
        if r != 122:  # ERROR_INSUFFICIENT_BUFFER disinda
            raise PeerCheckError("GetExtendedTcpTable %d" % r)
    else:
        raise PeerCheckError("TCP tablosu okunamadi")
    n = ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0]
    rows = ctypes.cast(ctypes.addressof(buf) + 4, ctypes.POINTER(_TcpRow))
    for i in range(n):
        row = rows[i]
        if _ntohs(row.local_port) == client_port and _ntohs(row.remote_port) == server_port:
            return row.pid or None  # TIME_WAIT satirinda pid 0: sahip yok sayilir
    return None


def pid_session(pid):
    """Surecin oturum kimligi; surec yoksa None."""
    k32 = ctypes.windll.kernel32
    s = wt.DWORD()
    if k32.ProcessIdToSessionId(wt.DWORD(pid), ctypes.byref(s)):
        return s.value
    # Erisim izni olmayan (ornegin korumali tarayici) surecler: tum surec listesi tutamac acmadan okunur
    wts = ctypes.WinDLL("wtsapi32")
    wts.WTSEnumerateProcessesW.argtypes = [c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(_WtsProc)),
                                           ctypes.POINTER(wt.DWORD)]
    wts.WTSFreeMemory.argtypes = [c_void_p]
    p, n = ctypes.POINTER(_WtsProc)(), wt.DWORD()
    if not wts.WTSEnumerateProcessesW(None, 0, 1, ctypes.byref(p), ctypes.byref(n)):
        raise PeerCheckError("WTSEnumerateProcesses %d" % ctypes.GetLastError())
    try:
        for i in range(n.value):
            if p[i].pid == pid:
                return p[i].session
    finally:
        wts.WTSFreeMemory(p)
    return None


_OWN_SESSION = []


def peer_in_my_session(client_port, server_port):
    """Baglanan surec bu oturumda mi? True / False; denetim yapilamazsa PeerCheckError.
    Baska bir Windows kullanicisi (ayri oturum) ve hizmet hesaplari (oturum 0) boylece reddedilir."""
    if not _OWN_SESSION:
        own = pid_session(os.getpid())
        if own is None:
            raise PeerCheckError("kendi oturumumuz okunamadi")
        _OWN_SESSION.append(own)
    pid = tcp_peer_pid(client_port, server_port)
    if pid is None:
        return False
    return pid_session(pid) == _OWN_SESSION[0]


# ============================================================================= gomulu denetleyici
class DCHU:
    """InsydeDCHU.dll sarmalayicisi. Tum cagrilar tek kilitten gecer (motor, sensor ve sunucu ayni anda cagirir)."""
    available = True
    vendor = "clevo"
    kind = "clevo"        # Clevo'ya ozel adimlar (Fn olaylari, IFEO) yalnizca bu turde

    # Clevo tabanli her model ayni ozellikleri tasimaz (fan egrisi, RGB klavye, guc modlari). Acilista her
    # ozellik YALNIZCA OKUYARAK yoklanir (destek.py, BIOS ozellik bayraklari); desteklenmeyen bir ozellige
    # denetleyiciye hicbir yazma komutu gitmez, Unsupported verilir (profil raporunda 'desteklenmiyor').
    def caps(self):
        s = self.support()
        ok = lambda f: s[f]["state"] in ("ok", "partial")  # noqa: E731
        return {"power": ok("power_mode"), "fan_max": ok("fan_control"), "fan_curve": ok("fan_curve"),
                "fan_read": ok("fan_read"), "temp": ok("ec"), "kb": ok("keyboard"), "gpu_mux": False}

    @property
    def fan_curve_ok(self):  # sicakliga bagli fan egrisini denetleyici calistirir (modele gore)
        return self.caps()["fan_curve"]

    @property
    def kb_available(self):
        return self.caps()["kb"]

    @property
    def kb_reason(self):
        return self.support()["keyboard"]["why"]

    def support(self):
        """{ozellik: {"state": ok|partial|no, "why": metin, ...}}: ilk cagride okunarak yoklanir."""
        s = self._support
        if s is None:
            import destek
            s = self._support = destek.clevo(self)
        return s

    def enable_fn_events(self):
        """Fn bildirimlerini acar (0x46). Acilista / uyanirken bir kez yanit vermeyen denetleyici motor kapanana
        dek 'yok' sayilmasin: o durumda once yeniden, yine yalnizca okuyarak yoklanir."""
        if self.support()["ec"]["state"] == "no":
            self._support = None
        self.set_wmi(0x46, 0)

    def _need(self, feature):
        """Ozellik bu modelde yoksa Unsupported (denetleyiciye hicbir sey gonderilmeden)."""
        item = self.support()[feature]
        if item["state"] not in ("ok", "partial"):
            raise Unsupported(ceviri.t("sup.blocked", why=item["why"]) if item["why"] else ceviri.t("sup.blockedPlain"))
        return item

    def __init__(self):
        # Surumler farkli islev kumesi tasir (ornek: surucu deposundaki 1.0.0.1'de SetDCHU_DataEx yok). Yalnizca
        # kullanilan islevler baglanir; bir aday yuklenemez ya da eksikse siradakine gecilir.
        errors = []
        for path in (p for p in DLL_CANDIDATES if os.path.exists(p)):
            try:
                d = self._bind(path)
            except (OSError, AttributeError) as exc:
                errors.append("%s: %s" % (path, exc))
                continue
            self.path = path
            self.dll = d
            break
        else:
            raise RuntimeError(ceviri.t("err.dll") + ("" if not errors else " (" + "; ".join(errors) + ")"))
        self.lock = threading.Lock()
        self._fan_default = None
        self._features = None
        self._flags = None
        self._kb_kind = None
        self._kb_level = None
        self._kb_bright_at = None  # klavyenin donanim parlakligi (103/0xF4) en son ne zaman tam acildi
        self._support = None

    @staticmethod
    def _bind(path):
        os.add_dll_directory(os.path.dirname(path))
        d = ctypes.WinDLL(path)
        d.SetDCHU_Data.argtypes = [c_int, ctypes.POINTER(c_ubyte), c_int]
        d.SetDCHU_Data.restype = c_int
        d.GetDCHU_Data_Buffer.argtypes = [c_int, ctypes.POINTER(c_ubyte)]
        d.GetDCHU_Data_Buffer.restype = c_int
        d.GetDCHU_Data_Integer.argtypes = [c_int, ctypes.POINTER(c_int)]
        d.GetDCHU_Data_Integer.restype = c_int
        d.ReadAppSettings.argtypes = [c_int, c_int, c_int, ctypes.POINTER(c_ubyte)]
        d.WriteAppSettings.argtypes = [c_int, c_int, c_int, ctypes.POINTER(c_ubyte)]
        ex = getattr(d, "SetDCHU_DataEx", None)  # eski surumlerde yok: ozellik listesi o zaman okunmaz
        if ex is not None:
            ex.argtypes = [c_int, ctypes.POINTER(c_ubyte), c_int, ctypes.POINTER(c_ubyte)]
            ex.restype = c_int
        return d

    # ------------------------------------------------------------------ ham erisim
    def get_int(self, cmd):
        v = c_int(0)
        with self.lock:
            self.dll.GetDCHU_Data_Integer(cmd, ctypes.byref(v))
        return v.value

    def get_buf(self, cmd):
        # Kitaplik 256 baytlik tampon bekledigini soyler ama 257 bayt yaziyor (14.11.2026 olculdu: 12 ve 13).
        # 256'lik tampon her cagrida yigini bir bayt tasirir ve rastgele erisim ihlallerine yol acar; payli ayir.
        b = (c_ubyte * 512)()
        with self.lock:
            self.dll.GetDCHU_Data_Buffer(cmd, b)
        return bytes(b[:256])

    def set_data(self, cmd, data):
        # Son guvenlik agi: denetleyici Clevo komut setine anlamli yanit vermiyorsa hicbir yazma gitmez
        self._need("ec")
        b = (c_ubyte * len(data))(*data)
        with self.lock:
            return self.dll.SetDCHU_Data(cmd, b, len(data))

    def set_wmi(self, cmd, data, sub=None):
        raw = bytearray(int(data & 0xFFFFFFFF).to_bytes(4, "little"))
        if sub is not None:
            raw[3] = sub & 0xFF
        return self.set_data(cmd, raw)

    def read_app(self, page, offset, n):
        b = (c_ubyte * n)()
        with self.lock:
            self.dll.ReadAppSettings(page, offset, n, b)
        return bytes(b)

    def write_app(self, page, offset, data):
        self._need("ec")
        b = (c_ubyte * len(data))(*data)
        with self.lock:
            self.dll.WriteAppSettings(page, offset, len(data), b)

    # ------------------------------------------------------------------ BIOS ozellik bayraklari
    # Orijinal Control Center modele gore tablo tutmaz; her ozelligi BIOS'un bildirdigi bayraklardan okur
    # (FnKey Features.cs, FanSpeedSetting FAN.cs, BaseKB.cs; 14.11.2026 kod cozumu). Hepsi yalnizca okumadir.
    def feature_list(self):
        """'BIOS Special Feature List': SetDCHU_DataEx(4, [8, ...]) cikti tamponu ya da None.
        Control Center bunu her acilista sorgu olarak cagirir; denetleyicide hicbir sey degistirmez."""
        if self._features is None:
            fn = getattr(self.dll, "SetDCHU_DataEx", None)
            self._features = b""
            if fn is not None:
                inp = (c_ubyte * 512)()
                out = (c_ubyte * 512)()
                inp[0] = 8
                try:
                    with self.lock:
                        fn(4, inp, 256, out)
                    self._features = bytes(out[:256])
                except OSError:
                    pass
        return self._features or None

    def flags(self):
        """Ozellik bayraklari tek sozlukte (ilk cagride okunur, sonra onbellekten)."""
        if self._flags is None:
            p13 = self.get_buf(13)
            self._flags = {"wmi16": self.get_int(16) & 0xFFFFFFFF, "wmi122": self.get_int(122) & 0xFFFFFFFF,
                           "wmi96": self.get_int(96) & 0xFFFFFFFF, "pkg13": p13, "ex8": self.feature_list()}
        return self._flags

    def keyboard_type(self):
        """'rgb' (3 bolge, komut 103) | 'white' (tek renk, 6 seviye) | 'zones' (cok bolgeli, Ex4(44)) |
        'perkey' (tus basina, ayri kitaplik) | 'none' | 'unknown'."""
        f = self.flags()
        if f["wmi96"] & 1:  # NoSupportHW_KB_Type: BIOS klavye tipini bildirmiyor
            return "unknown"
        kb = f["pkg13"][15]
        if kb in (3, 19, 35, 51, 243):
            return "perkey"
        if kb in (2, 6, 22, 38):
            return "rgb"
        if kb == 1:
            return "white"
        if kb == 23:
            return "zones"
        if kb == 0 or kb & 0x0F == 4:
            return "none"
        return "unknown"

    # ------------------------------------------------------------------ klavye
    def set_color(self, r, g, b):
        # klavye motoru her karede cagirir: destek yoksa sessizce yok say (hata tufani olmasin)
        if not self.caps()["kb"]:
            return 0
        kind = self._kb_kind
        if kind is None:
            try:
                kind = self._kb_kind = self.keyboard_type()
            except Exception:
                kind = self._kb_kind = "unknown"
        if kind in ("zones", "perkey", "none"):  # bu tipler 103 komutunu kullanmaz: hicbir sey gonderme
            return 0
        if kind == "white":
            # Tek renkli klavye: rengin parlakligi 0-5 seviyeye; yalnizca degisince gonderilir
            level = round(max(r, g, b) / 255.0 * 5)
            if level != self._kb_level:
                self._kb_level = level
                return self.set_wmi(39, level)
            return 0
        # Klavyenin kendi (EC) parlakligi ayri bir ayardir: Fn tuslari, uyku ya da baska bir program onu 0'a
        # indirirse yazilan renk hic gorunmez (16.11.2026: klavye tamamen sondu, motor hatasiz renk yaziyordu).
        # Parlakligi uygulama rengin kendisiyle yonetir, bu yuzden donanim parlakligi hep tam tutulur. Bir yazma
        # (~16 ms) KB_BRIGHT_EVERY saniyede bir: dongunun 30 FPS'i icin ihmal edilebilir.
        now = time.monotonic()
        last = getattr(self, "_kb_bright_at", None)
        if last is None or now - last >= KB_BRIGHT_EVERY:
            self._kb_bright_at = now
            self.set_data(103, (0xFF, 0, 0, 0xF4))
        rc = self.set_data(103, (g & 255, r & 255, b & 255, 0xF0))  # sol (tek bolgelide tumu)
        if kind == "rgb":  # 3 bolgeli: orta ve sag bolge ayni renge
            self.set_data(103, (g & 255, r & 255, b & 255, 0xF1))
            self.set_data(103, (g & 255, r & 255, b & 255, 0xF2))
        return rc

    # ------------------------------------------------------------------ olcumler
    @staticmethod
    def _rpm(raw):
        return int(round(2156250.0 / raw)) if raw else 0

    def status(self):
        b = self.get_buf(12)
        return {
            "cpu_temp": b[18], "gpu_temp": b[21],
            "cpu_rpm": self._rpm((b[2] << 8) | b[3]), "gpu_rpm": self._rpm((b[4] << 8) | b[5]),
            "cpu_duty": round(b[16] / 2.55), "gpu_duty": round(b[19] / 2.55),
        }

    def temps(self):
        s = self.status()
        return s["cpu_temp"], s["gpu_temp"]

    # ------------------------------------------------------------------ guc modu
    def power_mode(self):
        m = self.read_app(1, 1, 1)[0]
        return m if m in POWER_MODES else 3

    def set_power_mode(self, mode):
        if mode not in POWER_MODES:
            raise ValueError(ceviri.t("err.unknownPower"))
        item = self._need("power_mode")
        if mode not in item.get("modes", POWER_MODES):
            raise Unsupported(ceviri.t("sup.blocked", why=ceviri.t("sup.why.modeMissing", mode=ceviri.t("power.%d" % mode))))
        self.write_app(1, 1, bytes([mode]))
        self.set_wmi(121, mode, 25)
        # Control Center'in yaptigi gibi enerji tercihi ipucu: performans 0, tasarruf 1, digerleri 2
        self.set_wmi(79, {2: 0, 1: 1}.get(mode, 2))

    # ------------------------------------------------------------------ fan
    def fan_mode(self):
        return self.read_app(4, 5, 1)[0]

    def set_fan_mode(self, mode):
        self._need("fan_control")
        self.set_wmi(121, mode, 1)
        self.write_app(4, 5, bytes([mode]))

    def fan_default(self):
        """Fabrika egrisi: {cpu: [(T,D%),...4 nokta], gpu: [...]} ; T1/D1 ve T4/D4 denetleyicide sabit."""
        if self._fan_default is None:
            b = self.get_buf(13)

            def pts(o):
                return [(b[o], round(b[o + 1] / 2.55)), (b[o + 2], round(b[o + 3] / 2.55)),
                        (b[o + 4], round(b[o + 5] / 2.55)), (100, 100)]
            self._fan_default = {"count": b[12], "cpu": pts(16), "gpu": pts(24)}
        return self._fan_default

    @staticmethod
    def _slope(d_a, d_b, t_a, t_b):
        return int(round((d_b - d_a) / float(t_b - t_a) * 2.55 * 16.0)) if t_b != t_a else 0

    def set_fan_curve(self, cpu, gpu):
        """cpu/gpu: (T2, D2%, T3, D3%). Ilk nokta (T1, D1) ve son nokta (100 C, %100) denetleyicide sabittir."""
        self._need("fan_curve")
        base = self.fan_default()
        out = bytearray(256)
        slopes = []
        for i, (key, pts) in enumerate((("cpu", cpu), ("gpu", gpu))):
            t1, d1 = base[key][0]
            t2, d2, t3, d3 = validate_curve(pts, t1, d1)
            o = 2 + i * 4
            out[o:o + 4] = bytes([t2, round(d2 * 2.55), t3, round(d3 * 2.55)])
            slopes.append((self._slope(d1, d2, t1, t2), self._slope(d2, d3, t2, t3), self._slope(d3, 100, t3, 100)))
        for i, (r12, r23, r34) in enumerate(slopes):
            o = 14 + i * 6
            for j, r in enumerate((r12, r23, r34)):
                out[o + j * 2] = (r >> 8) & 0xFF
                out[o + j * 2 + 1] = r & 0xFF
        self.set_data(14, out)
        self.set_fan_mode(FAN_CUSTOM)


class Unsupported(RuntimeError):
    """Bu bilgisayarda olmayan bir ozellik: hata degil, 'desteklenmiyor'. Profil raporu bunu atlandi gosterir."""


class NullDCHU:
    """Clevo/Monster gomulu denetleyicisi olmayan (ya da kitapligi yuklenemeyen) bilgisayarlar icin: okumalar
    bos, yazmalar Unsupported verir ve donanima HICBIR komut gitmez. Profil adimlari bunu raporda
    'desteklenmiyor' olarak gosterir; geri kalan her sey calisir."""
    available = False
    vendor = ""
    kind = ""
    fan_curve_ok = False
    path = ""
    kb_available = False

    @staticmethod
    def caps():
        return {"power": False, "fan": False, "fan_curve": False, "kb": False, "temps": False}

    def __init__(self, reason="", clevo=False, message=None):
        self.reason = reason
        self.clevo = clevo  # aygit var ama kitaplik yok (Clevo) / aygit hic yok (baska uretici)
        self.message = message  # Unsupported metni (Alienware arayuzu acilamadiysa onun nedeni)

    def _no(self, *args, **kwargs):
        raise Unsupported(self.message or ceviri.t("err.noEc" if self.clevo else "err.notClevo"))

    set_wmi = set_data = write_app = set_power_mode = set_fan_mode = set_fan_curve = _no

    def set_color(self, r, g, b):  # klavye motoru her karede cagirir: sessizce yok say
        return 0

    def status(self):
        return {}

    def power_mode(self):
        return None

    def fan_mode(self):
        return None

    def fan_default(self):
        return None


def clevo_present():
    """Clevo/Monster gomulu denetleyici koprusu (ACPI\\CLV0001, AcpiBridge) bu bilgisayarda TAKILI mi?

    DLL'in diskte bulunmasi yetmez: baska bir ureticinin Control Center'i ayni klasor adini ya da ayni
    kitapligi tasiyabilir; Clevo olmayan bir bilgisayarin denetleyicisine Clevo komutu gondermek fanlari ve
    guc sinirini bilinmeyen bir duruma sokabilir. Bu yuzden denetleyiciye yalnizca aygit varsa dokunulur.
    Denetim yapilamazsa (beklenmeyen API hatasi) False: suphede donanima dokunulmaz."""
    return acpi_device_present("ACPI\\CLV")


def acpi_device_present(prefix):
    """Ornek kimligi prefix ile baslayan bir ACPI aygiti bu bilgisayarda TAKILI mi (yalnizca kayitli degil)?
    Ornek: 'ACPI\\CLV' (Clevo koprusu), 'ACPI\\UNIW' (Uniwill). Hata olursa False."""
    prefix = prefix.upper()
    try:
        sapi = ctypes.WinDLL("setupapi", use_last_error=True)
        sapi.SetupDiGetClassDevsW.argtypes = [c_void_p, wt.LPCWSTR, wt.HWND, wt.DWORD]
        sapi.SetupDiGetClassDevsW.restype = c_void_p
        sapi.SetupDiEnumDeviceInfo.argtypes = [c_void_p, wt.DWORD, c_void_p]
        sapi.SetupDiGetDeviceInstanceIdW.argtypes = [c_void_p, c_void_p, wt.LPWSTR, wt.DWORD, c_void_p]
        sapi.SetupDiDestroyDeviceInfoList.argtypes = [c_void_p]

        class _DevInfo(ctypes.Structure):  # SP_DEVINFO_DATA
            _fields_ = [("cbSize", wt.DWORD), ("guid", ctypes.c_byte * 16), ("inst", wt.DWORD), ("res", c_void_p)]

        h = sapi.SetupDiGetClassDevsW(None, "ACPI", None, 0x2 | 0x4)  # DIGCF_PRESENT | DIGCF_ALLCLASSES
        if not h or h == c_void_p(-1).value:
            return False
        try:
            i = 0
            buf = ctypes.create_unicode_buffer(400)
            while True:
                d = _DevInfo()
                d.cbSize = ctypes.sizeof(d)
                if not sapi.SetupDiEnumDeviceInfo(h, i, ctypes.byref(d)):
                    return False
                if sapi.SetupDiGetDeviceInstanceIdW(h, ctypes.byref(d), buf, 400, None) \
                        and buf.value.upper().startswith(prefix):
                    return True
                i += 1
        finally:
            sapi.SetupDiDestroyDeviceInfoList(h)
    except Exception:
        return False


# Ozellik bayraklari: arayuz, profiller ve sensorler bunlara bakar. Clevo denetleyicisinde hepsi var (grafik
# anahtari haric); baska arka uclar (HP) kendi 'caps' sozlugunu yoklamayla doldurur.
CAPS_ALL = {"power": True, "fan_max": True, "fan_curve": True, "fan_read": True, "temp": True, "kb": True,
            "gpu_mux": False}


def caps(dev):
    """Arka ucun ozellik bayraklari, tek bicimde. Arka uc 'caps'i sozluk (HP) ya da yontem (MSI, Clevo, NullDCHU)
    olarak verebilir; vermiyorsa (Alienware, Asus, IdeaPad) available'a gore hepsi ya da hicbiri; klavye
    (kb_available), ozel egri ve tam devir (fan_control) ve denetleyici sicakligi (ec_temps) ayrica.
    Anahtarlar: CAPS_ALL + arayuzun eski adlari 'temps' (= temp) ve 'fan' (= fan_max ya da fan_curve)."""
    c = getattr(dev, "caps", None)
    if callable(c):
        try:
            c = c()
        except Exception:
            c = None
    if isinstance(c, (set, frozenset, list, tuple)):  # Gigabyte: desteklenen ozelliklerin adlari
        c = dict.fromkeys(c, True)
    if isinstance(c, dict):
        out = {k: False for k in CAPS_ALL}
        out.update(c)
        if "temp" not in c and "temps" in c:
            out["temp"] = bool(c["temps"])
        if "fan_max" not in c and "fan" in c:
            out["fan_max"] = bool(c["fan"])
        # Lenovo adlari: curve (ozel egri), fullspeed (tam devir), sensor (okuma yolu), klavye ayri nesnede
        if "curve" in c and "fan_curve" not in c:
            out["fan_curve"] = bool(c["curve"])
        if "fullspeed" in c and "fan_max" not in c:
            out["fan_max"] = bool(c["fullspeed"])
        if "sensor" in c and "temp" not in c and "temps" not in c:
            out["temp"] = out["fan_read"] = bool(c["sensor"])
        if "kb" not in c:
            out["kb"] = bool(getattr(dev, "kb_available", False))
        # Acer: sicaklik ozelligi ayrica (temps_ok), egri yok (fan_curve_ok), fan devri fan_speed
        if not any(k in c for k in ("temp", "temps", "sensor")):
            out["temp"] = bool(getattr(dev, "temps_ok", False))
        if "fan_read" not in c:
            out["fan_read"] = bool(c.get("fan_speed", out["temp"]))
        if getattr(dev, "fan_curve_ok", True) is False:
            out["fan_curve"] = False
    else:
        ok = bool(getattr(dev, "available", False))
        out = {k: ok and v for k, v in CAPS_ALL.items()}
        out["kb"] = bool(getattr(dev, "kb_available", ok))
        # Asus / IdeaPad: ozel egri (ve onunla yapilan tam devir) modele gore yok olabilir
        if hasattr(dev, "fan_control"):
            out["fan_curve"] = out["fan_max"] = ok and bool(dev.fan_control)
        if hasattr(dev, "ec_temps"):  # yoksa sensorler ACPI isi bolgesini kullanir
            out["temp"] = ok and bool(dev.ec_temps)
    if "kb_zones" not in out:  # bolgeli klavye (Alienware 16X Aurora: 4); caps vermeyen arka uclarda nitelikten
        z = getattr(dev, "kb_zones", 0)
        out["kb_zones"] = z if isinstance(z, int) and not isinstance(z, bool) and out["kb"] else 0
    out.setdefault("temps", out["temp"])
    out.setdefault("fan", bool(out["fan_max"] or out["fan_curve"]))
    return out


def has(dev, name):
    """Arka uc bu ozelligi destekliyor mu (caps(dev) uzerinden; arka ucun caps bicimi ne olursa olsun)."""
    return bool(caps(dev).get(name))


def power_text(dev, mode):
    """Profil guc modunun arayuz metni: Clevo kipi ya da arka ucun kendi karsiligi (HP termal modu)."""
    key = getattr(dev, "power_key", None)
    key = key(mode) if key else None
    return ceviri.t(key) if key else ceviri.t("power.%d" % mode)


def vendor_kind():
    """Clevo disi uretici ('hp') ya da None. Surec acmaz (kayit defterindeki SMBIOS bilgisi); Clevo
    algilamasindan ONCE bakilir: HP yolunda Clevo kodu (aygit aramasi, DLL, Fn koprusu) hic calismaz."""
    try:
        import hp_omen
        return "hp" if hp_omen.detected() else None
    except Exception:
        return None


def _try_open(fn):
    """Marka tespiti: arka uc ya da None. Tespit hatasi da None: suphede donanima dokunulmaz."""
    try:
        return fn()
    except Exception:
        return None


def open_dchu():
    """Clevo denetleyicisi, bir marka arka ucu ya da (hicbiri yoksa / acilamazsa) NullDCHU.

    HP Omen/Victus kayit defterindeki SMBIOS bilgisiyle en once ayrilir (HP'de Clevo aygit aramasi bile yapilmaz).
    Sonra Clevo koprusu (ACPI CLV aygiti): takiliysa her zaman Clevo yolu secilir (Clevo tabanli Gigabyte/Aorus
    modelleri dahil). Degilse markalar sirayla denenir: Alienware/Dell, Asus, Uniwill tabanli Monster, Lenovo
    Legion, Lenovo IdeaPad, MSI, Acer, Gigabyte. Her marka kendi tespitini yapar (uretici + model + WMI sinifi) ve kendisi degilse None doner.
    Kurulumdaki tespit (kurulum.ps1 Get-Cihaz) ayni kurallari kullanir."""
    if vendor_kind() == "hp":
        try:
            import hp_omen
            dev, why = hp_omen.open_backend()
        except Exception as exc:
            dev, why = None, "%s: %s" % (type(exc).__name__, exc)
        if dev is not None:
            return dev
        return NullDCHU(ceviri.t("err.notClevo") + (" (%s)" % why if why else ""), clevo=False)
    if clevo_present():
        try:
            return DCHU()
        except Exception as exc:
            return NullDCHU(str(exc), clevo=True)
    # Alienware/Dell: arayuz var ama acilamadiysa (cogu zaman yonetici yetkisi yok) nedeni en sonda gosterilir
    try:
        import alienware
        ec, err = alienware.open_alienware()
    except Exception as exc:
        ec, err = None, str(exc)
    if ec is not None:
        return ec
    # Asus ROG/TUF: yalnizca uretici ASUSTeK ve AsusAtkWmi_WMNB varsa (asus_rog.py). Ozellikler tek tek
    # DSTS ile sinanir; olmayan ozellige hicbir komut gitmez.
    try:
        import asus_rog
        if asus_rog.asus_present():
            try:
                return asus_rog.open_asus()
            except Exception as exc:
                msg = ceviri.t("err.asusOpen", err=exc)
                return NullDCHU(msg, clevo=False, message=msg)
    except Exception:
        pass

    def _legion():
        import lenovo_legion  # BIOS'ta LENOVO + Legion ve LENOVO_GAMEZONE_DATA
        return lenovo_legion.open_legion()

    def _ideapad():
        import ideapad  # LENOVO + IdeaPad; GameZone ve EnergyDrv yalnizca okuyarak sinanir
        return ideapad.open_ideapad()

    def _msi():
        import msi  # Micro-Star + MSI_ACPI; EC firmware'i tabloda yoksa yalnizca okuma
        return msi.open_msi(unsupported=Unsupported)

    def _acer():
        import acer_predator  # Acer + Predator/Nitro + AcerGamingFunction; yoklama yalnizca okuma
        return acer_predator.detect()

    def _gigabyte():
        import gigabyte_aorus  # GIGABYTE/AORUS VE GB_WMIACPI siniflari
        return gigabyte_aorus.open_backend()

    def _uniwill():
        import uniwill  # MONSTER + ACPI\UNIW aygiti + AcpiTest_MULong; yalnizca dogrulanmis kartta yazar
        return uniwill.open_backend()

    for fn in (_uniwill, _legion, _ideapad, _msi, _acer, _gigabyte):
        dev = _try_open(fn)
        if dev is not None:
            return dev
    if err:  # Alienware/Dell ama arayuz acilamadi
        msg = ceviri.t("err.awOpen", err=err)
        return NullDCHU(msg, clevo=False, message=msg)
    return NullDCHU(ceviri.t("err.notClevo"), clevo=False)


def validate_curve(pts, t1, d1):
    """Fan egrisini guvenli sinirlara ceker: artan sicaklik ve gorev, sicak bolgede yeterli hava."""
    t2, d2, t3, d3 = (int(x) for x in pts)
    t2 = max(t1 + 1, min(t2, 87))
    t3 = max(t2 + 1, min(t3, 88))
    d2 = max(d1 + 1, min(d2, 97))
    d3 = max(d2 + 1, min(d3, 99))
    d3 = max(d3, 45)  # 88 C'den once en az %45: denetleyici 100 C'de zaten %100'e cikar
    if d2 >= d3:
        d2 = d3 - 1
    return t2, d2, t3, d3


# ============================================================================= Windows sayaclari (PDH)
class _PdhItem(ctypes.Structure):
    _fields_ = [("name", wt.LPWSTR), ("status", wt.DWORD), ("pad", wt.DWORD), ("value", ctypes.c_double)]


class Pdh:
    """Ingilizce sayac adlariyla (Turkce Windows'ta da calisir) dizi sayaclar."""
    FMT_DOUBLE_NOCAP = 0x00000200 | 0x00008000

    def __init__(self, paths):
        self.pdh = ctypes.WinDLL("pdh")
        self.q = c_void_p()
        self.pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.q))
        self.counters = {}
        for key, path in paths.items():
            c = c_void_p()
            if self.pdh.PdhAddEnglishCounterW(self.q, path, 0, ctypes.byref(c)) == 0:
                self.counters[key] = c
        self.pdh.PdhCollectQueryData(self.q)

    def collect(self):
        self.pdh.PdhCollectQueryData(self.q)
        out = {}
        for key, c in self.counters.items():
            size, n = wt.DWORD(0), wt.DWORD(0)
            self.pdh.PdhGetFormattedCounterArrayW(c, self.FMT_DOUBLE_NOCAP, ctypes.byref(size), ctypes.byref(n), None)
            if not size.value:
                out[key] = {}
                continue
            # Bol pay: GPU Engine gibi surec basina ornekli sayaclarda ornek sayisi iki cagri arasinda degisir;
            # tam olcu tampon tasarsa Python yigini bozulur ve cokus sonradan cop toplamada patlar.
            size.value = size.value * 2 + 65536
            buf = (ctypes.c_byte * size.value)()
            if self.pdh.PdhGetFormattedCounterArrayW(c, self.FMT_DOUBLE_NOCAP, ctypes.byref(size),
                                                     ctypes.byref(n), buf) != 0:
                out[key] = {}
                continue
            items = ctypes.cast(buf, ctypes.POINTER(_PdhItem))
            vals = {}
            for i in range(n.value):
                if items[i].status in (0, 1):
                    vals[items[i].name] = vals.get(items[i].name, 0.0) + items[i].value
            out[key] = vals
        return out


# ============================================================================= NVIDIA
def _vcall(ptr, index, restype, *argtypes):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])


class GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]


def guid(s):
    g = GUID()
    ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p("{%s}" % s.strip("{}")), ctypes.byref(g))
    return g


class _DXGIDesc1(ctypes.Structure):
    _fields_ = [("desc", ctypes.c_wchar * 128), ("vendor", ctypes.c_uint), ("device", ctypes.c_uint),
                ("subsys", ctypes.c_uint), ("rev", ctypes.c_uint), ("vram", ctypes.c_size_t),
                ("sysmem", ctypes.c_size_t), ("shared", ctypes.c_size_t), ("luid_lo", ctypes.c_ulong),
                ("luid_hi", ctypes.c_long), ("flags", ctypes.c_uint)]


def gpu_adapters():
    """DXGI ile ekran kartlari: [(ad, ureticiKimligi, 'luid_0x..._0x...')]. GPU'yu uyandirmaz."""
    out = []
    try:
        dxgi = ctypes.WinDLL("dxgi")
        f = c_void_p()
        iid = guid("770aae78-f26f-4dba-a829-253c83d1b387")
        if dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(f)) != 0:
            return out
        i = 0
        while True:
            a = c_void_p()
            if _vcall(f, 12, ctypes.c_long, ctypes.c_uint, c_void_p)(f, i, ctypes.byref(a)) != 0:
                break
            d = _DXGIDesc1()
            _vcall(a, 10, ctypes.c_long, c_void_p)(a, ctypes.byref(d))
            _vcall(a, 2, ctypes.c_ulong)(a)
            if not d.flags & 2:  # yazilim bagdastiricisi degil
                out.append((d.desc, d.vendor, "luid_0x%08X_0x%08X" % (d.luid_hi & 0xFFFFFFFF, d.luid_lo)))
            i += 1
        _vcall(f, 2, ctypes.c_ulong)(f)
    except OSError:
        pass
    return out


THROTTLE = [  # nvmlClocksEventReasons bitleri: kart neden en yuksek saatinde degil
    0x1, 0x2, 0x4, 0x8, 0x20, 0x40, 0x80, 0x100,  # metinleri ui/lang: "throttle.<bit, ondalik>"
]


def throttle_text(mask):
    return [ceviri.t("throttle.%d" % bit) for bit in THROTTLE if mask & bit]


class _NvMem(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class NVML:
    """Yalnizca kart zaten uyanikken sorgulanir: bos karti uyandirmak pil ve isi demektir."""

    def __init__(self):
        self.h = None
        self.lib = None
        try:
            lib = ctypes.WinDLL(r"C:\Windows\System32\nvml.dll")
            if lib.nvmlInit_v2() != 0:
                return
            h = c_void_p()
            if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(h)) == 0:
                self.lib, self.h = lib, h
        except OSError:
            pass

    def read(self):
        if not self.h:
            return {}
        L, h, v = self.lib, self.h, ctypes.c_uint()
        out = {}
        if L.nvmlDeviceGetPowerUsage(h, ctypes.byref(v)) == 0:
            out["power"] = round(v.value / 1000.0, 1)
        if L.nvmlDeviceGetClockInfo(h, 0, ctypes.byref(v)) == 0:
            out["clock"] = v.value
        if L.nvmlDeviceGetClockInfo(h, 2, ctypes.byref(v)) == 0:
            out["mem_clock"] = v.value
        if L.nvmlDeviceGetPerformanceState(h, ctypes.byref(v)) == 0:
            out["pstate"] = v.value
        m = _NvMem()
        if L.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m)) == 0:
            out["vram_used"] = round(m.used / 2 ** 20)
            out["vram_total"] = round(m.total / 2 ** 20)
        if L.nvmlDeviceGetTemperature(h, 0, ctypes.byref(v)) == 0:
            out["temp_nv"] = v.value
        if L.nvmlDeviceGetCurrPcieLinkGeneration(h, ctypes.byref(v)) == 0:
            gen = v.value
            if L.nvmlDeviceGetCurrPcieLinkWidth(h, ctypes.byref(v)) == 0:
                out["pcie"] = "Gen%d ×%d" % (gen, v.value)
        reasons = ctypes.c_ulonglong()
        if L.nvmlDeviceGetCurrentClocksEventReasons(h, ctypes.byref(reasons)) == 0:
            out["throttle"] = reasons.value
        return out


def nvidia_lock_clocks(lo, hi):
    """Ekran karti saatini [lo, hi] MHz araligina kilitler; hi None ise kilidi kaldirir. Yonetici ister."""
    if hi is None:
        return run(["nvidia-smi", "-rgc"])
    return run(["nvidia-smi", "-lgc", "%d,%d" % (lo, hi)])


# ============================================================================= ekran kartini kapatma (Tasarruf)
# Eski Control Center'in "guc tasarrufu" modundaki gibi NVIDIA karti tamamen kapatilir: aygit Windows'ta devre
# disi birakilir, surucu iner, kok PCIe portu karti D3cold'a (sifir guc) alir. Yalnizca MSHybrid/Optimus
# dizustulerde guvenlidir: dahili ekran tumlesik grafige bagli olmali ve karta takili bir ekran olmamali.
# DXGI devre disi karti hic gostermez; bu yuzden aygit SetupAPI ile bulunur (yeniden baslatmadan sonra da).
DISPLAY_CLASS = "4d36e968-e325-11ce-bfc1-08002be10318"
NVIDIA_PCI = "PCI\\VEN_10DE&"
CM_PROB_DISABLED = 22
DN_STARTED, DN_HAS_PROBLEM = 0x8, 0x400
PNP_REBOOT = 3010  # pnputil: degisiklik yeniden baslatmada gecerli olacak


def display_devices():
    """Ekran bagdastiricisi sinifindaki takili aygitlar (devre disi olanlar dahil):
    [{"id", "name", "nvidia", "disabled", "running"}]. Okunamazsa bos liste."""
    out = []
    try:
        sapi = ctypes.WinDLL("setupapi", use_last_error=True)
        cfg = ctypes.WinDLL("cfgmgr32")
        sapi.SetupDiGetClassDevsW.argtypes = [c_void_p, wt.LPCWSTR, wt.HWND, wt.DWORD]
        sapi.SetupDiGetClassDevsW.restype = c_void_p
        sapi.SetupDiEnumDeviceInfo.argtypes = [c_void_p, wt.DWORD, c_void_p]
        sapi.SetupDiGetDeviceInstanceIdW.argtypes = [c_void_p, c_void_p, wt.LPWSTR, wt.DWORD, c_void_p]
        sapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [c_void_p, c_void_p, wt.DWORD, c_void_p, c_void_p,
                                                           wt.DWORD, c_void_p]
        sapi.SetupDiDestroyDeviceInfoList.argtypes = [c_void_p]
        cfg.CM_Get_DevNode_Status.argtypes = [c_void_p, c_void_p, wt.DWORD, wt.ULONG]

        class _DevInfo(ctypes.Structure):  # SP_DEVINFO_DATA
            _fields_ = [("cbSize", wt.DWORD), ("guid", ctypes.c_byte * 16), ("inst", wt.DWORD), ("res", c_void_p)]

        g = guid(DISPLAY_CLASS)
        h = sapi.SetupDiGetClassDevsW(ctypes.byref(g), None, None, 0x2)  # DIGCF_PRESENT
        if not h or h == c_void_p(-1).value:
            return out
        try:
            i = 0
            buf = ctypes.create_unicode_buffer(400)
            name = ctypes.create_unicode_buffer(256)
            while True:
                d = _DevInfo()
                d.cbSize = ctypes.sizeof(d)
                if not sapi.SetupDiEnumDeviceInfo(h, i, ctypes.byref(d)):
                    break
                i += 1
                if not sapi.SetupDiGetDeviceInstanceIdW(h, ctypes.byref(d), buf, 400, None):
                    continue
                name.value = ""
                sapi.SetupDiGetDeviceRegistryPropertyW(h, ctypes.byref(d), 0, None, name,  # SPDRP_DEVICEDESC
                                                       ctypes.sizeof(name), None)
                status, problem = wt.ULONG(), wt.ULONG()
                ok = cfg.CM_Get_DevNode_Status(ctypes.byref(status), ctypes.byref(problem), d.inst, 0) == 0
                dev_id = buf.value
                out.append({"id": dev_id, "name": name.value, "nvidia": dev_id.upper().startswith(NVIDIA_PCI),
                            "disabled": ok and bool(status.value & DN_HAS_PROBLEM)
                            and problem.value == CM_PROB_DISABLED,
                            "running": ok and bool(status.value & DN_STARTED)
                            and not status.value & DN_HAS_PROBLEM})
        finally:
            sapi.SetupDiDestroyDeviceInfoList(h)
    except (OSError, AttributeError):
        pass
    return out


def dgpu_device(devices=None):
    """NVIDIA ekran karti aygiti (devre disi olsa da) ya da None."""
    devices = display_devices() if devices is None else devices
    return next((d for d in devices if d["nvidia"]), None)


def nvidia_outputs():
    """NVIDIA bagdastiricisina bagli ekran sayisi (DXGI). Optimus'ta dahili ekran tumlesik grafikte gorunur;
    burada bir ekran varsa (karta bagli HDMI/DP ya da MUX'ta yalniz-NVIDIA kipi) kart kapatilirsa o ekran kararir.
    Okunamazsa None."""
    try:
        dxgi = ctypes.WinDLL("dxgi")
        f = c_void_p()
        if dxgi.CreateDXGIFactory1(ctypes.byref(guid("770aae78-f26f-4dba-a829-253c83d1b387")), ctypes.byref(f)) != 0:
            return None
        count, i = 0, 0
        try:
            while True:
                a = c_void_p()
                if _vcall(f, 12, ctypes.c_long, ctypes.c_uint, c_void_p)(f, i, ctypes.byref(a)) != 0:
                    break
                i += 1
                d = _DXGIDesc1()
                _vcall(a, 10, ctypes.c_long, c_void_p)(a, ctypes.byref(d))
                if d.vendor == 0x10DE:
                    j = 0
                    while True:  # IDXGIAdapter::EnumOutputs
                        o = c_void_p()
                        if _vcall(a, 7, ctypes.c_long, ctypes.c_uint, c_void_p)(a, j, ctypes.byref(o)) != 0:
                            break
                        _vcall(o, 2, ctypes.c_ulong)(o)
                        j += 1
                    count += j
                _vcall(a, 2, ctypes.c_ulong)(a)
        finally:
            _vcall(f, 2, ctypes.c_ulong)(f)
        return count
    except OSError:
        return None


def dgpu_off_blocker(devices=None):
    """Karti kapatmak guvenli degilse nedeni (ceviri anahtari), guvenliyse None.
    - Calisan baska (tumlesik) bir ekran bagdastiricisi yoksa ekran tamamen kararir.
    - Karta bagli bir ekran varsa o ekran kararir."""
    devices = display_devices() if devices is None else devices
    if not any(d["running"] and not d["nvidia"] and d["id"].upper().startswith("PCI\\") for d in devices):
        return "err.gpuOffNoIgpu"
    if nvidia_outputs():
        return "err.gpuOffDisplay"
    return None


def set_dgpu(dev_id, enabled):
    """NVIDIA karti ac / kapat (yonetici). (donus kodu, cikti); PNP_REBOOT: yeniden baslatmada gecerli."""
    return run(["pnputil", "/enable-device" if enabled else "/disable-device", dev_id], timeout=45)


# ============================================================================= ekran
class DEVMODEW(ctypes.Structure):
    _fields_ = [("dmDeviceName", ctypes.c_wchar * 32), ("dmSpecVersion", wt.WORD), ("dmDriverVersion", wt.WORD),
                ("dmSize", wt.WORD), ("dmDriverExtra", wt.WORD), ("dmFields", wt.DWORD),
                ("dmUnion", ctypes.c_byte * 16), ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short),
                ("dmYResolution", ctypes.c_short), ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
                ("dmFormName", ctypes.c_wchar * 32), ("dmLogPixels", wt.WORD), ("dmBitsPerPel", wt.DWORD),
                ("dmPelsWidth", wt.DWORD), ("dmPelsHeight", wt.DWORD), ("dmDisplayFlags", wt.DWORD),
                ("dmDisplayFrequency", wt.DWORD), ("dmICM", wt.DWORD * 8)]


class Display:
    DM_DISPLAYFREQUENCY = 0x00400000

    @staticmethod
    def _mode(i):
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        ok = ctypes.windll.user32.EnumDisplaySettingsW(None, i, ctypes.byref(dm))
        return dm if ok else None

    def current(self):
        dm = self._mode(-1)  # ENUM_CURRENT_SETTINGS
        return (dm.dmPelsWidth, dm.dmPelsHeight, dm.dmDisplayFrequency) if dm else (0, 0, 0)

    def rates(self):
        w, h, _ = self.current()
        out, i = set(), 0
        while True:
            dm = self._mode(i)
            if dm is None:
                break
            if dm.dmPelsWidth == w and dm.dmPelsHeight == h and dm.dmBitsPerPel == 32:
                out.add(int(dm.dmDisplayFrequency))
            i += 1
        return sorted(out)

    def set_rate(self, hz):
        if self.current()[2] == hz:
            return True
        dm = self._mode(-1)
        dm.dmDisplayFrequency = hz
        dm.dmFields = self.DM_DISPLAYFREQUENCY
        return ctypes.windll.user32.ChangeDisplaySettingsExW(None, ctypes.byref(dm), None, 1, None) == 0


# ============================================================================= ses
class Audio:
    """Varsayilan hoparlor ve mikrofon: seviye ve sessiz. Her cagri kendi COM baglamini acar."""
    CLSID_ENUM = "BCDE0395-E52F-467C-8E3D-C4579291692E"
    IID_ENUM = "A95664D2-9614-4F35-A746-DE8DB63617E6"
    IID_VOL = "5CDF2C82-841E-4546-9722-0CF74078229A"

    def _endpoint(self, flow):
        ole = ctypes.windll.ole32
        ole.CoInitializeEx(None, 0)
        ole.CoCreateInstance.argtypes = [c_void_p, c_void_p, ctypes.c_ulong, c_void_p, c_void_p]
        clsid, iid_e, iid_v = guid(self.CLSID_ENUM), guid(self.IID_ENUM), guid(self.IID_VOL)
        enum, dev, vol = c_void_p(), c_void_p(), c_void_p()
        if ole.CoCreateInstance(ctypes.byref(clsid), None, 23, ctypes.byref(iid_e), ctypes.byref(enum)) != 0:
            return None
        try:
            if _vcall(enum, 4, ctypes.c_long, c_int, c_int, c_void_p)(enum, flow, 0, ctypes.byref(dev)) != 0:
                return None
            try:
                if _vcall(dev, 3, ctypes.c_long, c_void_p, ctypes.c_ulong, c_void_p, c_void_p)(
                        dev, ctypes.byref(iid_v), 23, None, ctypes.byref(vol)) != 0:
                    return None
                return vol
            finally:
                _vcall(dev, 2, ctypes.c_ulong)(dev)
        finally:
            _vcall(enum, 2, ctypes.c_ulong)(enum)

    def get(self):
        out = {}
        for key, flow in (("speaker", 0), ("mic", 1)):
            vol = self._endpoint(flow)
            if not vol:
                out[key] = None
                continue
            try:
                lvl, mute = ctypes.c_float(), wt.BOOL()
                _vcall(vol, 9, ctypes.c_long, c_void_p)(vol, ctypes.byref(lvl))
                _vcall(vol, 15, ctypes.c_long, c_void_p)(vol, ctypes.byref(mute))
                out[key] = {"level": round(lvl.value * 100), "mute": bool(mute.value)}
            finally:
                _vcall(vol, 2, ctypes.c_ulong)(vol)
        return out

    def set(self, which, level=None, mute=None):
        vol = self._endpoint(0 if which == "speaker" else 1)
        if not vol:
            return False
        try:
            if level is not None:
                _vcall(vol, 7, ctypes.c_long, ctypes.c_float, c_void_p)(vol, max(0.0, min(1.0, level / 100.0)), None)
            if mute is not None:
                _vcall(vol, 14, ctypes.c_long, wt.BOOL, c_void_p)(vol, bool(mute), None)
            return True
        finally:
            _vcall(vol, 2, ctypes.c_ulong)(vol)


# ============================================================================= sensor toplayici
class _PowerStatus(ctypes.Structure):
    _fields_ = [("ac", c_ubyte), ("flag", c_ubyte), ("percent", c_ubyte), ("ssf", c_ubyte),
                ("life", ctypes.c_uint32), ("full", ctypes.c_uint32)]


def power_status():
    st = _PowerStatus()
    ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st))
    return {"ac": st.ac == 1, "percent": None if st.percent > 100 else st.percent,
            "life": None if st.life == 0xFFFFFFFF else st.life}


def base_mhz():
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
        try:
            return int(winreg.QueryValueEx(k, "~MHz")[0])
        finally:
            winreg.CloseKey(k)
    except OSError:
        return 0


class Sensors(threading.Thread):
    """Saniyede bir tum olcumleri toplar; son 180 saniyelik gecmisi tutar.
    Denetleyici durumu (sicaklik, fan devri) pahalidir: Clevo'da tek okuma ~50 ms islemci (surucude ACPI/EC isi).
    Kimse izlemiyorsa ve sistem serin / bostaysa STATUS_IDLE saniyede bir okunur, aradaki olcumler son degeri tasir.
    Isinma ya da yuk baslarsa (yuk her saniye ucuz sayaclardan olculur) bir sonraki saniyede yeniden her saniye okunur."""
    HISTORY = 180
    STATUS_IDLE = 5.0
    WARM_CPU, WARM_GPU, BUSY_LOAD = 75, 70, 50  # bunlardan biri asilinca durum her saniye okunur

    def __init__(self, dchu):
        super().__init__(daemon=True)
        self.dchu = dchu
        self.running = True
        self.snapshot = {}
        self.seq = 0
        self.history = {k: deque(maxlen=self.HISTORY) for k in
                        ("cpu_temp", "gpu_temp", "cpu_power", "cpu_load", "gpu_load", "cpu_rpm", "gpu_rpm", "cpu_mhz")}
        self.listeners = []  # her olcumden sonra cagrilir (profil bekcisi)
        self.base = base_mhz()
        self.gpu_off = False  # NVIDIA kart Tasarruf profiliyle kapatildi (profiller.Manager bildirir)
        self.detect_gpus()
        self.disk_ids = lambda: []  # envanter hazir olunca control_center baglar
        self.disks = {}
        self.error = ""
        self.need_fast = lambda: False  # control_center baglar: gosterge, CSV kaydi, isi bekcisi alarmi
        self._viewers = 0               # acik arayuz akislari (SSE)
        self._vlock = threading.Lock()

    def detect_gpus(self):
        """Ekran kartlarini (DXGI) yeniden tanir. Kapali kart (Tasarruf) DXGI'da gorunmez: kart yeniden
        acildiktan sonra cagrilir; eski NVML tutamaci gecersiz oldugu icin birakilir."""
        adapters = gpu_adapters()
        nv = [a for a in adapters if a[1] == 0x10DE]
        self.gpu_name = nv[0][0] if nv else ""
        self.nv_luid = nv[0][2].lower() if nv else ""
        other = [a for a in adapters if a[1] != 0x10DE]  # tumlesik grafik (Intel / AMD)
        self.igpu_name = other[0][0] if other else ""
        self.igpu_luid = other[0][2].lower() if other else ""
        self.nvml = None

    def watch(self, on):
        """Arayuz akisi acildi (True) / kapandi (False): pencere aciksa canli degerler her saniye okunur."""
        with self._vlock:
            self._viewers = max(0, self._viewers + (1 if on else -1))

    def status_due(self, prev, since):
        """Bu olcumde denetleyici durumu okunsun mu? prev: bir onceki olcum, since: son okumadan beri gecen sn."""
        if since >= self.STATUS_IDLE or self._viewers > 0:
            return True
        try:
            if self.need_fast():
                return True
        except Exception:
            return True
        num = lambda k: prev.get(k) if isinstance(prev.get(k), (int, float)) else 0
        return (num("cpu_temp") >= self.WARM_CPU or num("gpu_temp") >= self.WARM_GPU
                or num("cpu_load") >= self.BUSY_LOAD or bool(prev.get("gpu_active")))

    def _disk_health(self, now):
        """Disk sicakligi ve NVMe sagligi: 30 sn'de bir (IOCTL ucuz ama SMART gunlugu her saniye gereksiz)."""
        if now < getattr(self, "_disk_next", 0):
            return
        self._disk_next = now + 30
        import envanter
        for n in self.disk_ids():
            try:
                self.disks[str(n)] = envanter.disk_health(n)
            except Exception:
                pass

    def run(self):
        """Olcum dongusu hicbir hatayla olmez: olurse isi bekcisi, fis/pil kurali ve uykudan donus de dururdu.
        Dongu cokerse sicakliklar 'bilinmiyor' olarak bildirilir (bekci fanlari denetleyiciye birakir) ve
        dongu 1 sn sonra bastan kurulur."""
        while self.running:
            try:
                self._loop()
            except Exception as exc:
                self.error = "%s: %s" % (type(exc).__name__, exc)
                s = {"t": time.time(), "sensor_error": self.error}
                self.snapshot = s
                self.seq += 1
                for fn in list(self.listeners):
                    try:
                        fn(s, 1.0)
                    except Exception:
                        pass
                time.sleep(1.0)

    def _loop(self):
        try:
            import psutil
        except ImportError:  # betik modunda paket eksik olabilir: diger olcumler surer
            psutil = None
            self.error = "psutil kurulu değil: bellek, ağ ve disk ölçülmüyor"
        counters = {
            "perf": r"\Processor Information(*)\% Processor Performance",
            "nominal": r"\Processor Information(*)\Processor Frequency",  # P 2000, E 1500 MHz
            "util": r"\Processor Information(*)\% Processor Utility",
            "energy": r"\Energy Meter(*)\Power",
            "gpu": r"\GPU Engine(*)\Utilization Percentage",
        }
        # Denetleyici sicaklik vermiyorsa islemci icin ACPI isi bolgesi (Kelvin). Legion'da okuma yolu modele gore
        # degisir ve okunamayabilir: yedek olarak isi bolgesi her zaman acik.
        if not caps(self.dchu)["temp"] or getattr(self.dchu, "kind", "") == "lenovo":
            counters["tz"] = r"\Thermal Zone Information(*)\Temperature"
        pdh = Pdh(counters)
        last_net = last_disk = None
        last_per = {}
        if psutil:
            try:
                last_net, last_disk = psutil.net_io_counters(), psutil.disk_io_counters()
            except Exception:
                pass
            try:
                last_per = psutil.disk_io_counters(perdisk=True) or {}
            except Exception:
                pass
        last_t = time.monotonic()
        nv_awake_until = 0.0
        hw, hw_at = {}, None  # son denetleyici durumu ve okundugu an
        while self.running:
            t0 = time.monotonic()
            dt = max(t0 - last_t, 0.001)
            last_t = t0
            s = {"t": time.time()}
            if hw_at is None or self.status_due(self.snapshot, t0 - hw_at):
                try:
                    hw, hw_at = self.dchu.status(), t0
                except Exception as exc:  # denetleyici yanit vermezse olcum surer; sonraki saniye yeniden denenir
                    hw = {}
                    s["dchu_error"] = str(exc)
            s.update(hw)
            try:
                c = pdh.collect()
                perf, util, nom = c.get("perf", {}), c.get("util", {}), c.get("nominal", {})
                cores = sorted((k for k in perf if "_Total" not in k), key=lambda k: [int(x) for x in k.split(",")])
                # % Processor Performance, cekirdegin kendi nominal frekansina goredir (melez islemcide P ve E farkli)
                s["cores"] = [{"mhz": round((nom.get(k) or self.base) * perf[k] / 100.0),
                               "load": round(min(util.get(k, 0.0), 100))}
                              for k in cores]
                s["cpu_load"] = round(min(util.get("_Total", 0.0), 100), 1)
                s["cpu_mhz"] = max((x["mhz"] for x in s["cores"]), default=0)
                e = c.get("energy", {})
                if "RAPL_Package0_PKG" in e:
                    s["cpu_power"] = round(e["RAPL_Package0_PKG"] / 1000.0, 1)
                    s["igpu_power"] = round(e.get("RAPL_Package0_PP1", 0.0) / 1000.0, 1)
                busy = {}
                for name, v in c.get("gpu", {}).items():
                    low = name.lower()
                    if "luid_" not in low:
                        continue
                    luid = "luid_" + low.split("luid_", 1)[1].split("_phys", 1)[0]
                    eng = name.rsplit("engtype_", 1)[-1]
                    busy.setdefault(luid, {})
                    busy[luid][eng] = busy[luid].get(eng, 0.0) + v
                nvb = busy.get(self.nv_luid, {})
                peak = max(nvb.values(), default=0.0)
                s["gpu_load"] = round(min(peak, 100), 1)
                s["gpu_active"] = peak > 0.5
                if self.igpu_luid:
                    s["igpu_load"] = round(min(max(busy.get(self.igpu_luid, {}).values(), default=0.0), 100), 1)
                tz = [v for v in c.get("tz", {}).values() if v > 200]
                if tz and "cpu_temp" not in s:
                    s["cpu_temp"] = round(max(tz) - 273.15)
                    s["cpu_temp_src"] = "acpi"
            except Exception as exc:
                s["pdh_error"] = str(exc)
            if s.get("gpu_active"):
                nv_awake_until = t0 + 5.0
            if self.gpu_off:  # kart Tasarruf profiliyle kapali: NVML'ye hic dokunulmaz
                nv_awake_until = 0.0
                s["gpu_state"] = "off"
            elif t0 < nv_awake_until:
                if self.nvml is None:
                    self.nvml = NVML()
                try:
                    s.update({"gpu_" + k: v for k, v in self.nvml.read().items()})
                except Exception:
                    pass
                if "gpu_throttle" in s:
                    s["gpu_throttle_txt"] = throttle_text(s["gpu_throttle"])
                if "gpu_temp" not in s and "gpu_temp_nv" in s:
                    s["gpu_temp"] = s["gpu_temp_nv"]
                s["gpu_state"] = "active"
            else:
                s["gpu_state"] = "sleep"
            if psutil:
                try:
                    vm = psutil.virtual_memory()
                    s["ram_used"], s["ram_total"] = round(vm.used / 2 ** 30, 1), round(vm.total / 2 ** 30, 1)
                except Exception:
                    pass
                try:
                    net = psutil.net_io_counters()
                    if net and last_net:
                        s["net_down"] = round((net.bytes_recv - last_net.bytes_recv) / dt / 1024)
                        s["net_up"] = round((net.bytes_sent - last_net.bytes_sent) / dt / 1024)
                    last_net = net
                except Exception:
                    pass
                try:
                    disk = psutil.disk_io_counters()
                    if disk and last_disk:
                        s["disk_read"] = round((disk.read_bytes - last_disk.read_bytes) / dt / 2 ** 20, 1)
                        s["disk_write"] = round((disk.write_bytes - last_disk.write_bytes) / dt / 2 ** 20, 1)
                    last_disk = disk
                except Exception:
                    pass
                try:
                    du = psutil.disk_usage("C:\\")
                    s["disk_used"], s["disk_total"] = round(du.used / 2 ** 30), round(du.total / 2 ** 30)
                except Exception:
                    pass
            try:
                s["battery"] = power_status()
            except Exception:
                pass
            if psutil:
                try:  # disk basina okuma/yazma hizi ve doluluk (PhysicalDriveN)
                    per = psutil.disk_io_counters(perdisk=True) or {}
                    io = {}
                    for name, cur in per.items():
                        prev = last_per.get(name)
                        if prev and name.startswith("PhysicalDrive"):
                            io[name[13:]] = {"r": round((cur.read_bytes - prev.read_bytes) / dt / 2 ** 20, 1),
                                             "w": round((cur.write_bytes - prev.write_bytes) / dt / 2 ** 20, 1),
                                             "busy": round(min(100.0, (cur.read_time + cur.write_time
                                                                       - prev.read_time - prev.write_time)
                                                               / (dt * 10.0)), 0)}
                    s["disk_io"] = io
                    last_per = per
                except Exception:
                    pass
            try:
                self._disk_health(t0)
            except Exception:
                pass
            if self.disks:
                s["disks"] = self.disks
            for k, h in self.history.items():
                if k in s:
                    h.append(s[k])
            self.snapshot = s
            self.seq += 1
            for fn in list(self.listeners):
                try:
                    fn(s, dt)
                except Exception:
                    pass
            spare = 1.0 - (time.monotonic() - t0)
            if spare > 0:
                time.sleep(spare)

    def payload(self):
        return {"now": self.snapshot, "hist": {k: list(v) for k, v in self.history.items()}}
