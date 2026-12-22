"""DeskBeam — desktop streaming and remote control (Windows / X11 Linux)."""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import queue
import secrets
import socket
import ssl
import struct as _struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import wave
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import speech
except ImportError:
    speech = None


try:
    from rtp_stream import RTPVideoTransport, apply_packet_mtu
except ImportError:
    RTPVideoTransport = None
    apply_packet_mtu = None

try:
    from gpu_stream import GPUStreamer, FFMPEG_EXISTS as _HAS_FFMPEG, native_screen_size as _native_screen_size
    from gpu_stream import ffmpeg_ready as _ffmpeg_ready, ensure_ffmpeg as _ensure_ffmpeg
except ImportError:
    GPUStreamer = None
    _HAS_FFMPEG = False
    _native_screen_size = None
    _ffmpeg_ready = lambda: False
    _ensure_ffmpeg = lambda url=None, timeout=900: False

try:
    from gpu_stream import _dbg as _gpu_dbg
except ImportError:
    def _gpu_dbg(msg):
        pass

import probes
import session_state as sstate

try:
    import telemetry
except Exception:                       # 遥测是纯观测层:缺失/出错都只禁用
    class _NoTel:
        @staticmethod
        def init(*a, **k):
            return None

        @staticmethod
        def enabled():
            return False

        @staticmethod
        def emit(*a, **k):
            return None

        @staticmethod
        def emit_client(*a, **k):
            return None
    telemetry = _NoTel()

import websockets
from websockets.http11 import Response
from websockets.datastructures import Headers

if sys.platform == "win32":
    from sendinput import (press, combo, type_text, mouse_event,
                           mouse_move_to, key_down, key_up,
                           mouse_click, mouse_right_click, mouse_middle_click,
                           mouse_double_click)
else:
    # X11/XTest implementation, same API (docs/DEV-NOTES.md（Linux 移植）)
    from sendinput_linux import (press, combo, type_text, mouse_event,
                                 mouse_move_to, key_down, key_up)

    # 点击要保持时长(见下面 _MOUSE_CMDS 注释);Linux 侧只有一个 mouse_event,
    # 这里补一层等价实现,保持命令表两个平台一致。
    def _linux_click(down, up, hold_ms=None):
        mouse_event(down)
        time.sleep((50 if hold_ms is None else hold_ms) / 1000.0)
        mouse_event(up)

    def mouse_click(hold_ms=None):        _linux_click(0x0002, 0x0004, hold_ms)
    def mouse_right_click(hold_ms=None):  _linux_click(0x0008, 0x0010, hold_ms)
    def mouse_middle_click(hold_ms=None): _linux_click(0x0020, 0x0040, hold_ms)
    def mouse_double_click(hold_ms=None, gap_ms=None):
        _linux_click(0x0002, 0x0004, hold_ms)
        time.sleep((40 if gap_ms is None else gap_ms) / 1000.0)
        _linux_click(0x0002, 0x0004, hold_ms)

from platform_api import (get_cursor_pos, set_cursor_pos, screen_size,
                          set_process_priority, is_secure_desktop, is_wayland,
                          read_clipboard_text)

# ── Config ──
if getattr(sys, "frozen", False):
    SCRIPT_DIR = Path(sys.executable).parent.resolve()
else:
    SCRIPT_DIR = Path(__file__).parent.resolve()
CONFIG_FILE = SCRIPT_DIR / "config.json"

DEFAULT_CONFIG = {
    "port": 8770,
    "ssl_cert": "cert.pem",
    "ssl_key": "key.pem",
    "web_dir": "web",
    "token": "",
    "lan_access": True,
    "max_fps": 15,
    "max_fps_lan": 60,
    "gop": 10,
    "gop_lan": 1,
    "cq": 26,
    "cq_lan": 18,
    "preset": "p4",
    "preset_lan": "p1",
    "maxrate": "6M",
    "maxrate_lan": "40M",
    "bufsize": "12M",
    "bufsize_lan": "80M",
    "streaming": True,
    "ffmpeg_url": "",
    # 本地 ASR:优先走 HTTP API(与平台无关:WSL / Windows 本机 / 局域网 / Docker 都行)
    "asr_local_enabled": True,     # 本地 ASR 开关(设置卡片里可运行期切换,写回这里)
    "asr_local_url": "",
    "asr_local_format": "json",
    "asr_cooldown": 10,
    "asr_api_url": "",
    "asr_api_key": "",
    "asr_api_model": "mimo-v2.5-asr",
    "asr_api_auth": "",
    "asr_api_response_path": "choices.0.message.content",
}

_cfg = {}
try:
    if CONFIG_FILE.is_file():
        _cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
except Exception as _e:
    print(f"WARNING: {CONFIG_FILE} is invalid ({_e}). Using defaults.")
for k, v in DEFAULT_CONFIG.items():
    _cfg.setdefault(k, v)


def _save_config():
    """把内存里的配置原子写回 config.json（临时文件 + os.replace）。格式与手写
    版一致：2 空格缩进、无 BOM、无尾随换行。调用方自带异常处理。"""
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    tmp.write_text(json.dumps(_cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CONFIG_FILE)


def _get_int(key, default=0):
    try:
        return int(_cfg[key])
    except (KeyError, ValueError, TypeError):
        return default


def _pick_int(lan, key, key_lan, default, default_lan=None):
    if lan:
        return max(_get_int(key_lan, default_lan if default_lan is not None else default), 1)
    return max(_get_int(key, default), 1)


def _pick(lan, key, key_lan, default, default_lan=None):
    if lan:
        return _cfg.get(key_lan, default_lan if default_lan is not None else default)
    return _cfg.get(key, default)


HOST = "0.0.0.0"
PORT = _get_int("port", 8770)
if getattr(sys, "frozen", False):
    _bundled = Path(sys._MEIPASS) / "deskbeam_web"
    WEB_DIR = _bundled if _bundled.is_dir() else (SCRIPT_DIR / _cfg["web_dir"]).resolve()
else:
    WEB_DIR = (SCRIPT_DIR / _cfg["web_dir"]).resolve()
SSL_CERT = SCRIPT_DIR / _cfg["ssl_cert"]
SSL_KEY = SCRIPT_DIR / _cfg["ssl_key"]
PID_FILE = SCRIPT_DIR / "server.pid"
LOG_FILE = SCRIPT_DIR / "server.log"
TEMP_DIR = Path(tempfile.gettempdir()) / "deskbeam"
try:
    TEMP_DIR.mkdir(exist_ok=True)
except Exception:
    TEMP_DIR = SCRIPT_DIR / "temp"
    TEMP_DIR.mkdir(exist_ok=True)
AUTH_TOKEN = _cfg.get("token", "").strip()
COOKIE_NAME = "deskbeam_session"
TOTP_SECRET = _cfg.get("totp_secret", "").strip()
# 拒绝来自局域网的直连（默认关闭该限制）。只认显式的 false/0/no/off/空。
LAN_ACCESS = str(_cfg.get("lan_access", True)).strip().lower() not in ("false", "0", "no", "off", "")
# 设置卡片里"分辨率"下拉允许的取值：(宽, 高)；(0, 0) = 原始分辨率（不缩放）。
_RES_ALLOWED = {(0, 0), (1280, 720), (1920, 1080), (2560, 1440)}
MAX_FPS = max(_get_int("max_fps", 15), 1)
GOP_SIZE = max(_get_int("gop", 10), 1)
AUDIT_LOG = SCRIPT_DIR / "audit.log"

executor = ThreadPoolExecutor(max_workers=4)
# Hold strong references to fire-and-forget asyncio tasks so the GC cannot
# cancel them mid-flight (e.g. ASR transcription after voice_end).
_BACKGROUND_TASKS = set()
# 活着的 WS 连接，元素为 (websocket, 对端 IP)。用于关闭 LAN 访问时立刻踢掉
# 已经建立的局域网会话（守卫只拦新握手，拦不住已连上的）。
_CONNS = set()


def _is_lan(ip):
    # Tailscale（CGNAT 100.64.0.0/10）刻意不在此列：它跨公网，按 WAN 配置
    # 走低码率/大 GOP 参数，避免上行被拉满。
    return ip.startswith(("192.168.", "10.", "172.16.", "172.17.", "172.18.", "172.19.",
                          "172.20.", "172.21.", "172.22.", "172.23.", "172.24.",
                          "172.25.", "172.26.", "172.27.", "172.28.", "172.29.",
                          "172.30.", "172.31."))


def _lan_peer_blocked(connection):
    """True when this connection itself comes from the LAN and LAN access is off.
    判据是 socket peer 而非 _real_ip()：隧道进来的 WAN 客户端 peer 是
    127.0.0.1、Tailscale 是 100.64/10（_is_lan 已排除），两者都要放行；
    直连的局域网客户端也无法靠伪造 X-Real-IP 绕过。"""
    if LAN_ACCESS:
        return False
    peer = connection.remote_address[0] if connection.remote_address else ""
    return bool(peer) and _is_lan(peer)


def _real_ip(headers, fallback):
    """Client IP for rate-limiting/audit/LAN detection.

    WAN clients arrive via a reverse proxy (SSH tunnel with nginx, or Tailscale
    Serve), so the socket peer is always 127.0.0.1. Only then is a forwarding
    header trusted: nginx sets X-Real-IP, Tailscale Serve sets
    X-Forwarded-For. Direct connections keep their socket peer address, so a
    spoofed header cannot bypass the login rate limit or fake LAN status
    (the LAN-access gate uses the socket peer, not this). Without this, every
    Tailscale client would be logged as 127.0.0.1 and share one rate-limit
    bucket."""
    if fallback.startswith(("127.0.0.1", "::1", "::ffff:127.0.0.1")):
        ip = (headers.get("X-Real-IP", "") or "").strip()
        if not ip:
            xff = headers.get("X-Forwarded-For", "") or ""
            ip = xff.split(",")[0].strip()
        if ip:
            return ip
    return fallback


# ── Auth helpers ──
_LOGIN_FAILS = {}
MAX_LOGIN_FAILS = 5
LOGIN_BLOCK_SEC = 86400
_SESSION_MAX_AGE = 86400
# sid -> expiry timestamp. The session id is a random value independent of the
# login token, so leaking the token does not forge a cookie (token is only a
# login credential; TOTP still protects the login flow).
_SESSIONS = {}
_LOGIN_HTML = ""
try:
    p = WEB_DIR / "login.html"
    if p.is_file():
        _LOGIN_HTML = p.read_text(encoding="utf-8")
except Exception:
    pass
if not _LOGIN_HTML:
    _LOGIN_HTML = '<!DOCTYPE html><meta charset=utf-8><title>Login</title><form id=f><input type=password id=t placeholder=Token><button>Login</button><p id=e></p></form><script>f.onsubmit=async e=>{e.preventDefault();let r=await fetch("/login",{headers:{"X-Auth-Token":t.value}});r.redirected&&r.url.endsWith("/")?location.href="/":e.textContent=r.status==429?"Blocked 24h":"Invalid token"}</script>'


def _audit_write(line):
    try:
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as _e:
        _swallow('L290', _e)


_SWALLOW_LAST = {}
_SWALLOW_N = {}


def _swallow(code, exc=None, every=60.0):
    """吞掉异常，但**留下痕迹**（同一 code 每 `every` 秒最多一条）。

    这个项目里有大量 `except Exception: pass` —— 很多确实应该吞（清理/关闭/可选
    功能），但"静默"让真故障消失过：`_secure_watch` 发送失败被吞 → 客户端永远
    收不到 screen_resumed，排查时毫无线索。

    于是约定：**允许吞，但必须给一个 code**。日志 + 遥测各留一条（限流，不会刷爆）。
    """
    now = time.monotonic()
    _SWALLOW_N[code] = _SWALLOW_N.get(code, 0) + 1
    if now - _SWALLOW_LAST.get(code, 0.0) < every:
        return
    _SWALLOW_LAST[code] = now
    detail = f" [{code}] x{_SWALLOW_N[code]} {exc!r}" if exc is not None else f" [{code}] x{_SWALLOW_N[code]}"
    try:
        print("  swallowed" + detail)
    except Exception as _e:
        _swallow('L315', _e)
    try:
        _gpu_dbg("swallowed" + detail)
    except Exception as _e:
        _swallow('L319', _e)
    try:
        telemetry.emit(None, "swallow", code=code, n=_SWALLOW_N[code],
                       err=(str(exc)[:200] if exc is not None else ""))
    except Exception as _e:
        _swallow('L324', _e)


_SESS_N = [0]


def _next_sid(ip, port):
    _SESS_N[0] += 1
    return "%s:%s#%d" % (ip, port, _SESS_N[0])


def _audit(event, ip=""):
    """Append to the audit log. File I/O runs on the executor so the event
    loop never blocks on disk (or antivirus scanning the log file)."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {event} {ip}\n"
    try:
        executor.submit(_audit_write, line)
    except Exception as _e:
        _swallow('L342', _e)


_LAN_BLOCK_LOGGED = {}


def _audit_lan_block(ip):
    """同一个 IP 每 60s 最多记一条：被挡的客户端（前端的自动重连、被冻住的
    旧标签页）会以秒级频率重试，逐条写会把 audit.log 撑爆。"""
    now = time.time()
    if now - _LAN_BLOCK_LOGGED.get(ip, 0) >= 60:
        _LAN_BLOCK_LOGGED[ip] = now
        _audit("LAN BLOCKED", ip)


def _get_lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


LAN_IP = _get_lan_ip()


def _parse_cookies(headers):
    cookies = {}
    cookie_header = headers.get("Cookie", "")
    if not cookie_header:
        return cookies
    for part in cookie_header.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


def _check_auth(request):
    if not AUTH_TOKEN:
        return True
    cookies = _parse_cookies(request.headers)
    sid = cookies.get(COOKIE_NAME)
    if not sid:
        return False
    exp = _SESSIONS.get(sid)
    if exp is None:
        return False
    if time.time() > exp:
        _SESSIONS.pop(sid, None)
        return False
    return True


def _login_allowed(ip):
    now = time.time()
    if ip in _LOGIN_FAILS:
        count, first, blocked = _LOGIN_FAILS[ip]
        if blocked and now < blocked:
            return False
        if now - first > LOGIN_BLOCK_SEC:
            del _LOGIN_FAILS[ip]
    if len(_LOGIN_FAILS) > 1000:
        _LOGIN_FAILS.clear()
    return True


def _login_fail(ip):
    now = time.time()
    if ip in _LOGIN_FAILS:
        count, first, blocked = _LOGIN_FAILS[ip]
        if blocked and now < blocked:
            return
        count += 1
    else:
        count, first = 1, now
    blocked = now + LOGIN_BLOCK_SEC if count >= MAX_LOGIN_FAILS else 0
    _LOGIN_FAILS[ip] = (count, first, blocked)


def _login_ok(ip):
    _LOGIN_FAILS.pop(ip, None)


def _pem_fingerprint(pem_path):
    """从 PEM 证书文件计算 SHA-256 指纹（hex）。用于前端 MITM 校验。"""
    try:
        with open(pem_path, "r", encoding="utf-8") as f:
            text = f.read()
        b64 = ""
        in_cert = False
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("-----BEGIN CERTIFICATE-----"):
                in_cert = True
                continue
            if line.startswith("-----END CERTIFICATE-----"):
                break
            if in_cert:
                b64 += line
        der = base64.b64decode(b64)
        return hashlib.sha256(der).hexdigest()
    except Exception:
        return ""


_CERT_FINGERPRINT = ""


# ── TOTP (RFC 6238) two-factor auth ─────────────────────────────────────────
# Pure Python, no external deps. Enabled only when config "totp_secret" is set
# (base32 secret, e.g. the kind you scan into Google/Microsoft Authenticator).


def _totp_verify(secret_b32, code, window=1):
    """Verify a 6-digit TOTP code against a base32 secret (RFC 6238, HMAC-SHA1).
    Allows ±`window` time-steps of clock drift."""
    try:
        key = base64.b32decode(secret_b32.replace(" ", "").upper())
    except Exception:
        return False
    if not code or not code.isdigit() or len(code) != 6:
        return False
    n = int(code)
    t0 = int(time.time()) // 30
    for offset in range(-window, window + 1):
        counter = t0 + offset
        msg = _struct.pack(">Q", counter)
        digest = hmac.new(key, msg, hashlib.sha1).digest()
        pos = digest[-1] & 0x0F
        value = (_struct.unpack(">I", digest[pos:pos + 4])[0] & 0x7FFFFFFF) % 1000000
        if value == n:
            return True
    return False


# ── Key / mouse mapping ──
_KEY_MAP = {
    "enter": (press, "enter"),
    "esc": (press, "esc"),
    "ctrl_c": (combo, "ctrl_c"),
    "ctrl_v": (combo, "ctrl_v"),
    "backspace": (press, "backspace"),
    "ctrl_j": (combo, "ctrl_j"),
    "shift_enter": (combo, "shift_enter"),
    "tab": (press, "tab"),
    "alt_tab": (combo, "alt_tab"),
    "win": (press, "win"),
    "f5": (press, "f5"),
    "f12": (press, "f12"),
    "ctrl_s": (combo, "ctrl_s"),
    "ctrl_z": (combo, "ctrl_z"),
    "ctrl_x": (combo, "ctrl_x"),
    "ctrl_a": (combo, "ctrl_a"),
    "ctrl_f5": (combo, "ctrl_f5"),
}


def do_combo(name):
    entry = _KEY_MAP.get(name)
    if entry:
        fn, arg = entry
        try:
            fn(arg)
        except Exception:
            traceback.print_exc()


def _mouse_flags(*flags):
    """Send a sequence of MOUSEEVENTF_* flags (down+up pairs for clicks)."""
    for flag in flags:
        mouse_event(flag)


def do_mouse(cmd, dx=0, dy=0):
    global _GVX, _GVY
    if cmd == "move":
        _GVX += dx
        _GVY += dy
        if _GYRO_ON:
            # 走 mouse_move_to 而不是 set_cursor_pos:后者只搬光标、不产生鼠标
            # 输入事件,陀螺仪移动光标后在模态菜单/拖拽里点击会卡死(同 sendinput
            # 里 mouse_move_to 的注释)。_GVX/_GVY 仍是位置真值。
            mouse_move_to(int(_GVX), int(_GVY))
        else:
            mouse_event(0x0001, dx, dy)
        return
    if cmd == "move_to":
        if _GYRO_ON:
            _GVX, _GVY = float(dx), float(dy)
        mouse_move_to(dx, dy)
        return
    if cmd == "scroll":
        mouse_event(0x0800, data=120 if dy > 0 else -120)


def _mouse_accumulate(dx, dy):
    """Accumulate a move delta; flushed on the mouse tick. Never blocks."""
    if dx == 0 and dy == 0:
        return
    with _MOVE_LOCK:
        _MOVE_ACC[0] += dx
        _MOVE_ACC[1] += dy


def _mouse_flush():
    """Pop accumulated deltas and apply them. Call on the mouse tick only."""
    with _MOVE_LOCK:
        dx, dy = _MOVE_ACC[0], _MOVE_ACC[1]
        _MOVE_ACC[0] = _MOVE_ACC[1] = 0.0
    if dx or dy:
        do_mouse("move", int(dx), int(dy))


async def _mouse_flush_task():
    while True:
        await asyncio.sleep(0.008)
        try:
            _mouse_flush()
        except Exception:
            traceback.print_exc()


# ── Startup helpers ──
def _write_pid():
    try:
        PID_FILE.write_text(str(os.getpid()))
    except Exception as _e:
        _swallow('L575', _e)


def _unlink_pid():
    try:
        PID_FILE.unlink(missing_ok=True)
    except Exception as _e:
        _swallow('L582', _e)


def _kill_old_instances():
    try:
        _my_pid = os.getpid()
        _script_dir = str(SCRIPT_DIR).replace("\\", "\\\\")
        # 只杀本目录的 DeskBeam 实例（按 exe 路径匹配），避免与别处同名
        # DeskBeam.exe 误杀（例如 DeskBeam 目录）。exe 场景下命令行里含
        # exe 完整路径，pythonw 场景下含 server.py 路径，两者都覆盖。
        # 端口兜底仅杀 DeskBeam/python 进程，不误伤碰巧占用端口的其它服务。
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Get-CimInstance Win32_Process | "
             f"Where-Object {{ $_.CommandLine -like '*{_script_dir}*' -and "
             f"($_.Name -like 'DeskBeam*' -or $_.Name -in @('python.exe','pythonw.exe')) -and "
             f"$_.ProcessId -ne {_my_pid} }} | "
             f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}; "
             f"$c=Get-NetTCPConnection -LocalPort {PORT} -ErrorAction SilentlyContinue; "
             f"if($c){{$c|Where-Object{{$_.OwningProcess -ne {_my_pid}}}|ForEach-Object{{"
             f"$pp=Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue;"
             f"if($pp -and ($pp.ProcessName -like 'DeskBeam*' -or $pp.ProcessName -in @('python','pythonw')))"
             f"{{Stop-Process -Id $_.OwningProcess -Force}}}}}}"],
            capture_output=True, creationflags=0x08000000, timeout=15,
        )
    except Exception as _e:
        _swallow('L608', _e)


def _truncate_log(max_bytes=256 * 1024):
    try:
        if LOG_FILE.is_file() and LOG_FILE.stat().st_size > max_bytes:
            lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
            LOG_FILE.write_text("\n".join(lines[-len(lines) // 2:]) + "\n", encoding="utf-8")
    except Exception as _e:
        _swallow('L617', _e)


def _redirect_log():
    try:
        log_fh = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log_fh
        return log_fh
    except Exception:
        return None


# ── Gyro virtual cursor ──
# In gyro mode the virtual position accumulates every delta even past screen
# edges; the real cursor is SetCursorPos-clamped to the edge. Returning the
# phone to its origin brings the accumulated offset to zero, so the cursor
# returns to its start instead of losing the off-screen movement.
_GYRO_ON = False
_gyro_owner = None  # the cmd connection that last enabled gyro mode
_GVX = 0.0
_GVY = 0.0

# Mouse-move accumulator: gyro/touchpad send up to 60-120 Hz moves; rather than
# awaiting each on the command loop (which stalls all other keys), deltas are
# accumulated here and flushed on a fixed tick by _mouse_flush_task.
_MOVE_ACC = [0.0, 0.0]
_MOVE_LOCK = threading.Lock()

# H.264 levels as (level_idc, MaxFS MBs/frame, MaxMBPS MBs/s), ascending.
# Verified against the levels ffmpeg itself picks at 360p/720p/1080p/1440p/4K.
_AVC_LEVELS = (
    (0x1E, 1620, 40500),       # 3.0
    (0x1F, 3600, 108000),      # 3.1
    (0x20, 5120, 216000),      # 3.2
    (0x28, 8192, 245760),      # 4.0
    (0x2A, 8704, 522240),      # 4.2
    (0x32, 22080, 589824),     # 5.0
    (0x33, 36864, 983040),     # 5.1
    (0x34, 36864, 2073600),    # 5.2
    (0x3C, 139264, 4177920),   # 6.0
    (0x3D, 139264, 8355840),   # 6.1
    (0x3E, 139264, 16711680),  # 6.2
)


def _avc1_codec(width, height, fps, enc=""):
    """WebCodecs codec string matching the bitstream we actually send.

    This used to be hardcoded "avc1.42001F" = Baseline 3.1: wrong profile
    (the ffmpeg pipelines sign Main) and a level far below what the frame
    needs (Level 3.1 caps at 3600 macroblocks/frame, 2560x1440 is 14400).
    Lenient decoders ignore the field; strict ones may reject the config
    outright, and the viewer has no fallback - it just goes black. Derive
    profile+level instead, with the constraint byte the encoders actually
    write (0x40 for Main, 0xC0 for Baseline)."""
    try:
        w, h, f = int(width), int(height), max(1, int(fps or 30))
    except (TypeError, ValueError):
        return "avc1.4D4032"
    if w <= 0 or h <= 0:
        return "avc1.4D4032"
    mbs = ((w + 15) // 16) * ((h + 15) // 16)
    mbps = mbs * f
    level = next((lvl for lvl, fs, ps in _AVC_LEVELS if mbs <= fs and mbps <= ps),
                 _AVC_LEVELS[-1][0])
    profile, constraint = (0x42, 0xC0) if enc == "libx264" else (0x4D, 0x40)
    return "avc1.%02X%02X%02X" % (profile, constraint, level)


_GPU_READY = _HAS_FFMPEG and GPUStreamer is not None
_STREAMING = _cfg.get("streaming", True) and _GPU_READY
_GPU_START_RETRIES = 2
_GPU_START_RETRY_DELAY = 1.5
# In-place respawns after a running streamer dies (DXGI access loss). Well
# under this count covers lock screen / UAC / driver state churn; hitting it
# hands the connection back to the client's frame-stall watchdog.
_GPU_DEATH_RETRIES = 10

if _native_screen_size:
    _NATIVE_W, _NATIVE_H = _native_screen_size()
else:
    _NATIVE_W, _NATIVE_H = 1920, 1080

_SOFT_WIDTH = max(_get_int("soft_width", 1920), 320)
_SOFT_HEIGHT = max(_get_int("soft_height", 1080), 240)
_SOFT_FPS = max(_get_int("soft_fps", 15), 5)
_WAN_W = _get_int("wan_width", 0)
_WAN_H = _get_int("wan_height", 0)


# ── HTTP handler ──
async def http_handler(connection, request):
    path = request.path

    # lan_access=false：在服务任何内容之前先挡住局域网直连（含 /login、/cert
    # 与 WS 升级）。静态文件、登录页、串流对 LAN 客户端一律不可达。
    if _lan_peer_blocked(connection):
        _audit_lan_block(connection.remote_address[0])
        return Response(403, "Forbidden", Headers({}), b"LAN access disabled")

    if path.split("?", 1)[0] == "/asr_local":
        # 设置卡片里的"本地 ASR"开关:GET 读状态,GET ?on=1|0 改状态。
        # 状态写回 config.json(重启后保持);关掉后 speech 完全不碰本地,
        # 但 **asr_local_url 不会被抹掉** —— 重新打开即恢复,不用改配置。
        if not _check_auth(request):
            return Response(403, "Forbidden", Headers({}), b"Forbidden")
        args = {}
        if "?" in path:
            for part in path.split("?", 1)[1].split("&"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    args[k] = v
        words = []
        if "on" in args:
            want = args["on"].strip().lower() in ("1", "true", "on", "yes")
            ip = _real_ip(request.headers, connection.remote_address[0] if connection.remote_address else "")
            speech.set_local_enabled(want)
            _cfg["asr_local_enabled"] = want
            saved = True
            try:
                await asyncio.get_running_loop().run_in_executor(executor, _save_config)
            except Exception:
                traceback.print_exc()
                saved = False
            _audit("ASR LOCAL " + ("on" if want else "off"), ip)
            words = ["on" if want else "off"] + ([] if saved else ["unsaved"])
        else:
            words = ["on" if speech.is_local_enabled() else "off"]
        return Response(200, "OK", Headers({
            "Content-Type": "text/plain; charset=utf-8",
            "Cache-Control": "no-store",
        }), ":".join(words).encode("utf-8"))

    if path.split("?", 1)[0] == "/lan_access":
        # 设置卡片里的运行期开关：GET 读状态，GET ?on=1|0 改状态。改状态会原子
        # 写回 config.json（重启后保持），并立刻断开已连着的局域网会话。
        if not _check_auth(request):
            return Response(403, "Forbidden", Headers({}), b"Forbidden")
        global LAN_ACCESS
        args = {}
        if "?" in path:
            for part in path.split("?", 1)[1].split("&"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    args[k] = v
        words = []
        if "on" in args:
            want = args["on"].strip().lower() in ("1", "true", "on", "yes")
            ip = _real_ip(request.headers, connection.remote_address[0] if connection.remote_address else "")
            LAN_ACCESS = want
            _cfg["lan_access"] = want
            saved = True
            try:
                await asyncio.get_running_loop().run_in_executor(executor, _save_config)
            except Exception:
                traceback.print_exc()
                saved = False
            _audit("LAN ACCESS " + ("on" if want else "off"), ip)
            if not want:
                await _close_lan_conns()
            words = ["on" if want else "off"] + ([] if saved else ["unsaved"])
        else:
            words = ["on" if LAN_ACCESS else "off"]
        return Response(200, "OK", Headers({
            "Content-Type": "text/plain; charset=utf-8",
            "Cache-Control": "no-store",
        }), ":".join(words).encode("utf-8"))

    if path.split("?", 1)[0] == "/resolution":
        # 设置卡片里的分辨率选择：GET 读当前值，GET ?w=&h= 改值。
        #
        # 三个要点：
        #   1. 写哪一对键（wan_width/height 还是 lan_width/height）由**服务端**
        #      按请求来源判定，不用客户端的 _isLan —— Tailscale 的 100.64/10 在
        #      _is_lan() 里被**有意排除**（跨公网，按 WAN 走），客户端可能以为自己
        #      是局域网，两边不一致就会把键写错、改了没效果。
        #   2. (0,0) = 原始分辨率（不缩放），其余只接受 720P/1080P/2K 三档。
        #   3. 改完与 /shutdown **完全同一条路径**：落盘 → _server.close() →
        #      守护进程拉起。所以这里不需要二次确认（和 Shutdown 按钮一致）。
        if not _check_auth(request):
            return Response(403, "Forbidden", Headers({}), b"Forbidden")
        args = {}
        if "?" in path:
            for part in path.split("?", 1)[1].split("&"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    args[k] = v
        ip = _real_ip(request.headers, connection.remote_address[0] if connection.remote_address else "")
        lan = _is_lan(ip)
        kw, kh = ("lan_width", "lan_height") if lan else ("wan_width", "wan_height")
        words = []
        if "w" in args and "h" in args:
            try:
                w, h = int(args["w"]), int(args["h"])
            except ValueError:
                return Response(400, "Bad Request", Headers({}), b"bad w/h")
            if (w, h) not in _RES_ALLOWED:
                return Response(400, "Bad Request", Headers({}), b"unsupported size")
            _cfg[kw], _cfg[kh] = w, h
            if w and h:                     # soft_* 不接受 0，只在选了具体档位时跟随
                _cfg["soft_width"], _cfg["soft_height"] = w, h
            # 可选帧率：留空/不传就不动。WAN 写 max_fps，LAN 写 max_fps_lan。
            fv = (args.get("fps") or "").strip()
            if fv:
                try:
                    fps = int(float(fv))
                except ValueError:
                    return Response(400, "Bad Request", Headers({}), b"bad fps")
                if not 1 <= fps <= 120:
                    return Response(400, "Bad Request", Headers({}), b"fps out of range")
                _cfg["max_fps_lan" if lan else "max_fps"] = fps
            saved = True
            try:
                await asyncio.get_running_loop().run_in_executor(executor, _save_config)
            except Exception:
                traceback.print_exc()
                saved = False
            _audit("RESOLUTION %dx%d (%s)" % (w, h, "lan" if lan else "wan"), ip)
            words = ["ok", "lan" if lan else "wan", "%dx%d" % (w, h)] + ([] if saved else ["unsaved"])
            _server.close()                 # 与 /shutdown 一致：关监听，守护进程会拉起
        else:
            words = ["cur", "lan" if lan else "wan",
                     "%dx%d" % (_get_int(kw, 0), _get_int(kh, 0)),
                     str(_get_int("max_fps_lan" if lan else "max_fps", 0))]
        return Response(200, "OK", Headers({
            "Content-Type": "text/plain; charset=utf-8",
            "Cache-Control": "no-store",
        }), ":".join(words).encode("utf-8"))

    if path == "/fingerprint":
        # 返回自身证书指纹（SHA-256 hex）。前端登录后记录，每次访问校验；
        # MITM 伪服务器返回它自己的指纹，与记录的指纹比对即可识别劫持。
        return Response(200, "OK", Headers({"Content-Type": "text/plain; charset=utf-8"}), _CERT_FINGERPRINT.encode("utf-8"))

    if path == "/cert":
        # 下载自身证书供手机等设备安装为受信 CA（application/x-x509-ca-cert
        # 让 Android 直接弹出证书安装），免去每次访问的证书警告。
        if not SSL_CERT.is_file():
            return Response(404, "Not Found", Headers({}), b"Not Found")
        return Response(200, "OK", Headers({
            "Content-Type": "application/x-x509-ca-cert",
            "Content-Disposition": 'attachment; filename="cert.crt"',
            "Cache-Control": "no-store",
        }), SSL_CERT.read_bytes())

    if path == "/ws":
        if not _check_auth(request):
            return Response(403, "Forbidden", Headers({}), b"Forbidden")
        return None

    if path == "/ws_cmd":
        if not _check_auth(request):
            return Response(403, "Forbidden", Headers({}), b"Forbidden")
        connection.is_cmd = True
        return None

    if path.startswith("/login"):
        ip = _real_ip(request.headers, connection.remote_address[0] if connection.remote_address else "0.0.0.0")
        token_param = request.headers.get("X-Auth-Token", "")
        totp_code = request.headers.get("X-Totp-Code", "").strip()
        if token_param:
            if not _login_allowed(ip):
                return Response(429, "Too Many Requests", Headers({"Content-Type": "text/html; charset=utf-8"}), b"<h1>Blocked for 24h</h1>")
            if not hmac.compare_digest(token_param, AUTH_TOKEN):
                _login_fail(ip)
                error = _LOGIN_HTML.replace("</body>", '<p style="color:#E61919;text-align:center">Invalid token</p></body>')
                return Response(200, "OK", Headers({"Content-Type": "text/html; charset=utf-8"}), error.encode("utf-8"))
            # Token OK. If TOTP is enabled, require the 6-digit code too.
            if TOTP_SECRET:
                if not totp_code:
                    _audit("LOGIN TOTP NEEDED", ip)
                    return Response(426, "Upgrade Required", Headers({"Content-Type": "text/html; charset=utf-8"}), b"totp_required")
                if not _totp_verify(TOTP_SECRET, totp_code):
                    _login_fail(ip)
                    _audit("LOGIN TOTP FAIL", ip)
                    error = _LOGIN_HTML.replace("</body>", '<p style="color:#E61919;text-align:center">Invalid code</p></body>')
                    return Response(200, "OK", Headers({"Content-Type": "text/html; charset=utf-8"}), error.encode("utf-8"))
            _login_ok(ip)
            sid = secrets.token_urlsafe(32)
            now = time.time()
            _SESSIONS[sid] = now + _SESSION_MAX_AGE
            for s, e in list(_SESSIONS.items()):
                if e <= now:
                    del _SESSIONS[s]
            _audit("LOGIN OK", ip)
            cookie = f"{COOKIE_NAME}={sid}; Path=/; Max-Age={_SESSION_MAX_AGE}; HttpOnly; SameSite=Strict"
            return Response(302, "Found", Headers({"Location": "/", "Set-Cookie": cookie}), b"")
        return Response(200, "OK", Headers({"Content-Type": "text/html; charset=utf-8"}), _LOGIN_HTML.replace("__TOTP__", "1" if TOTP_SECRET else "0").encode("utf-8"))

    if path == "/logout":
        ip = _real_ip(request.headers, connection.remote_address[0] if connection.remote_address else "0.0.0.0")
        _audit("LOGOUT", ip)
        _SESSIONS.pop(_parse_cookies(request.headers).get(COOKIE_NAME, ""), None)
        cookie = f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
        return Response(302, "Found", Headers({"Location": "/login", "Set-Cookie": cookie}), b"")

    if path == "/shutdown":
        if not _check_auth(request):
            return Response(403, "Forbidden", Headers({}), b"Forbidden")
        _audit("SHUTDOWN", _real_ip(request.headers, connection.remote_address[0] if connection.remote_address else ""))
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception as _e:
            _swallow('L920', _e)
        _server.close()
        return Response(200, "OK", Headers({"Content-Type": "text/plain"}), b"Server shutting down...")

    if AUTH_TOKEN and not _check_auth(request):
        return Response(302, "Found", Headers({"Location": "/login"}), b"")

    if path == "/" or path == "":
        path = "/index.html"
    # Path traversal guard: relative_to() rejects any real "../" escape.
    # URL-encoded forms (..%2f, %2e%2e) are NOT a bypass because websockets
    # does not URL-decode request.path (verified in its docs), so "%2f" is
    # treated as a literal filename character, not a path separator.
    file_path = (WEB_DIR / path.lstrip("/")).resolve()
    if file_path.is_file():
        try:
            file_path.relative_to(WEB_DIR.resolve())
        except ValueError:
            return Response(404, "Not Found", Headers({}), b"Not Found")
        suffix_map = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript",
            ".css": "text/css",
            ".jpg": "image/jpeg",
            ".png": "image/png",
        }
        content_type = suffix_map.get(file_path.suffix, "application/octet-stream")
        body = file_path.read_bytes()
        headers = Headers({
            "Content-Type": content_type,
            "Cache-Control": "no-cache",
        })
        return Response(200, "OK", headers, body)
    return Response(404, "Not Found", Headers({}), b"Not Found")


# ── WebSocket handlers ──
def _frame_packet(is_idr, seq, data):
    """Wrap one encoded frame as: 1 byte IDR flag + 4 byte monotonic frame
    sequence (big-endian) + H.264 data. The client uses the sequence number
    with its own local clock to measure end-to-end latency accumulation
    (comparing two machines' clocks directly would drift over time)."""
    return (b"\x01" if is_idr else b"\x00") + (seq & 0xFFFFFFFF).to_bytes(4, "big") + data


# Simple mouse commands from the frontend -> action. Most map to a fixed
# MOUSEEVENTF_* flag sequence; scroll entries carry the direction in dy.
_MOUSE_CMDS = {
    # 点击类走带**保持时长**的版本:down+up 同一毫秒发出时,按帧轮询输入的
    # 游戏会整帧漏掉"按下"这个状态(实测:游戏点画面不认,左键按钮认)。
    "mouse_click": mouse_click,
    "mouse_double_click": mouse_double_click,
    "mouse_down": lambda: _mouse_flags(0x0002),
    "mouse_up": lambda: _mouse_flags(0x0004),
    "mouse_right": mouse_right_click,
    "mouse_right_down": lambda: _mouse_flags(0x0008),
    "mouse_right_up": lambda: _mouse_flags(0x0010),
    "mouse_middle": mouse_middle_click,
    "mouse_middle_down": lambda: _mouse_flags(0x0020),
    "mouse_middle_up": lambda: _mouse_flags(0x0040),
    "scroll_up": lambda: do_mouse("scroll", 0, 1),
    "scroll_down": lambda: do_mouse("scroll", 0, -1),
}

# 按下类鼠标命令 -> 对应"抬起"命令。断开时要把按下过的补一个抬起,
# 否则刷新浏览器/断网会让电脑卡在"左键一直按住"。
_MOUSE_BTN_UP = {
    "mouse_down": "mouse_up",
    "mouse_right_down": "mouse_right_up",
    "mouse_middle_down": "mouse_middle_up",
}
_HELD_KEYS = set()      # 当前处于按下状态的键(key_down 过、还没 key_up)
_HELD_BTNS = set()      # 同上,鼠标键


def _release_held():
    """WS 断开时把按住的键鼠放掉。

    SendInput 注入的 mouse_down / key_down 不会因为客户端走了而自动配对抬起 ——
    系统根本不知道"客户端"这个概念。所以刷新页面、断网、锁屏之后,电脑可能一直
    停在"左键按住"或"Ctrl 按住"的状态,只能手动补一次。
    这里在断线时统一补全;修饰键额外无条件放一次(幂等,代价极低),防止漏记。"""
    try:
        for k in list(_HELD_KEYS):
            try:
                key_up(k)
            except Exception as _e:
                _swallow('L1007', _e)
        _HELD_KEYS.clear()
        for c in list(_HELD_BTNS):
            try:
                _MOUSE_CMDS[_MOUSE_BTN_UP[c]]()
            except Exception as _e:
                _swallow('L1013', _e)
        _HELD_BTNS.clear()
        for k in ("ctrl", "shift", "alt", "win"):
            try:
                key_up(k)
            except Exception as _e:
                _swallow('L1019', _e)
        print("  released held inputs on disconnect")
    except Exception as e:
        print(f"  release held failed: {e}")


def _exec_cmd(msg, owner=None):
    """执行一条客户端命令。**这是同步函数:调用方必须用 asyncio.to_thread 调用。**

    原因:函数体里全是阻塞式 Win32 调用(SendInput / SetCursorPos / keybd_event),
    而 **SendInput 会同步调用目标进程安装的低层输入钩子(WH_MOUSE_LL / WH_KEYBOARD_LL)
    并等它返回**。目标进程如果正待在**模态菜单循环**里(例如 Sunshine / NVIDIA 的
    托盘右键菜单 —— 这两家都会装低层输入钩子:Sunshine 本身要做输入转发,NVIDIA
    有覆盖层),钩子回调就没人服务,SendInput 会长时间不返回。

    以前这些调用是**直接在 asyncio 事件循环上同步执行**的(只有 type_text 被丢到了
    线程 —— 说明写这段的人知道阻塞问题,但漏了鼠标和键盘),于是一旦 SendInput 卡住,
    **整个事件循环停摆:鼠标、键盘、视频发送、心跳一起冻结**,只能靠真实鼠标/键盘/
    ESP(硬件输入路径,不经过我们的循环)去关掉那个菜单才解冻。

    实测症状与此完全吻合:Sunshine 和 NVIDIA 的托盘图标右键后"鼠标和键盘一起卡死",
    其它托盘图标正常。
    """
    cmd = msg.get("type", "")
    t0 = time.monotonic()
    try:
        if cmd == "type_text":
            text = msg.get("text", "")[:2000]
            if text:
                print(f"  type: {text}")
                type_text(text)          # 已经在线程里了,不必再 run_in_executor
        elif cmd in _KEY_MAP:
            do_combo(cmd)
        elif cmd == "key_press":
            k = msg.get("key", "")
            if k:
                press(k)
        elif cmd == "key_down":
            k = msg.get("key", "")
            if k:
                key_down(k)
                _HELD_KEYS.add(k)          # 记下来,断开时统一释放
        elif cmd == "key_up":
            k = msg.get("key", "")
            if k:
                key_up(k)
                _HELD_KEYS.discard(k)
        elif cmd == "set_gyro":
            global _GYRO_ON, _GVX, _GVY, _gyro_owner
            on = bool(msg.get("on", False))
            if on:
                gx, gy = get_cursor_pos()
                _GVX, _GVY = float(gx), float(gy)
            _GYRO_ON = on
            _gyro_owner = owner if on else None
        elif cmd == "gyro_calib":
            w, h = screen_size()
            cx, cy = w // 2, h // 2
            if _GYRO_ON:
                _GVX, _GVY = float(cx), float(cy)
            set_cursor_pos(cx, cy)
        elif cmd == "mouse_move":
            dx, dy = msg.get("dx", 0), msg.get("dy", 0)
            _mouse_accumulate(dx, dy)
        elif cmd == "mouse_click_at":
            x, y = msg.get("x", 0), msg.get("y", 0)
            do_mouse("move_to", x, y)
            _mouse_flags(0x0002, 0x0004)
        elif cmd == "mouse_move_to":
            x, y = msg.get("x", 0), msg.get("y", 0)
            do_mouse("move_to", x, y)
        elif cmd in _MOUSE_BTN_UP:          # 记录按下的鼠标键,断开时补一次 up
            _HELD_BTNS.add(cmd)
            _MOUSE_CMDS[cmd]()
        elif cmd in _MOUSE_CMDS:
            _MOUSE_CMDS[cmd]()
    except Exception:
        traceback.print_exc()
    finally:
        # 卡顿留证:现在它只会拖慢这一个工作线程,不再冻结整个会话。看到这行就说明
        # "目标进程的低层钩子把 SendInput 卡住了"这个判断是对的。
        dt = time.monotonic() - t0
        if dt > 0.5:
            print(f"  [input] {cmd or '?'} blocked {dt * 1000:.0f}ms "
                  f"(目标进程的低层输入钩子没在服务?)")



async def _close_lan_conns():
    """踢掉已建立的局域网连接。守卫只拦新握手，已连上的视频/命令通道不受
    影响——关闭 LAN 访问时若不断开，手机上的旧页面会继续串流到它自己重连。"""
    victims = [ws for ws, ip in list(_CONNS) if ip and _is_lan(ip)]
    for ws in victims:
        try:
            await ws.close(1008, "LAN access disabled")
        except Exception as _e:
            _swallow('L1115', _e)
    if victims:
        print(f"  lan_access off: closed {len(victims)} LAN connection(s)")


async def ws_dispatch(websocket):
    peer = websocket.remote_address[0] if websocket.remote_address else ""
    entry = (websocket, peer)
    _CONNS.add(entry)
    try:
        if getattr(websocket, "is_cmd", False):
            await ws_cmd_handler(websocket)
        else:
            await ws_handler(websocket)
    finally:
        _CONNS.discard(entry)


def _set_nodelay(websocket):
    """Disable Nagle on a connection. websockets' asyncio implementation leaves
    TCP_NODELAY at the OS default (Nagle on) - only its sync implementation
    sets it (verified default=0 against websockets 16.1.1). Large video writes
    are unaffected either way, but small command frames (mouse/key/ping) can
    otherwise sit until an ACK arrives, which is felt as laggy input on
    high-RTT links."""
    try:
        sock = websocket.transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception as _e:
        _swallow('L1145', _e)


async def ws_cmd_handler(websocket):
    """Command channel: control commands + voice. Separated from video so
    control messages are never queued behind video frames."""
    _set_nodelay(websocket)
    ip = _real_ip(websocket.request.headers, websocket.remote_address[0] if websocket.remote_address else "")
    _audit("WS CMD CONNECT", ip)
    esp_cfg = {
        "relayUrl": _cfg.get("esp_relay_url", ""),
        "token": _cfg.get("esp_token", ""),
        "device": _cfg.get("esp_device", ""),
        "lockPassword": _cfg.get("esp_lock_password", ""),
        "lockEnter": bool(_cfg.get("esp_lock_enter", False)),
    }
    lan = _is_lan(ip)
    # 经 SSH 反向隧道访问时 socket peer 是 127.0.0.1 且带 nginx 的 X-Real-IP,
    # 此时只有 TCP 能穿过隧道,客户端应走 TCP 而非默认的 UDP(RTP)。
    tunneled = bool(websocket.request.headers.get("X-Real-IP", "").strip()) and \
        (websocket.remote_address[0] if websocket.remote_address else "").startswith(("127.0.0.1", "::1"))
    await websocket.send(json.dumps({
        "type": "hello",
        "streaming": _STREAMING,
        "iceServers": _cfg.get("ice_servers", []),
        "espConfig": esp_cfg,
        "lan": lan,
        "tunnel": tunneled,
    }))
    loop = asyncio.get_running_loop()
    voice_pcm = None

    try:
        async for message in websocket:
            if isinstance(message, bytes):
                if len(message) > 44:
                    if voice_pcm is None:
                        voice_pcm = io.BytesIO()
                    voice_pcm.write(message[44:])
                continue

            if isinstance(message, str):
                try:
                    msg = json.loads(message)
                except json.JSONDecodeError:
                    continue

                if msg.get("type") == "voice_end":
                    if voice_pcm:
                        pcm = voice_pcm.getvalue()
                        voice_pcm = None
                        if pcm:
                            # Unique file per recording (concurrent sessions no
                            # longer clobber each other; exe dir stays read-only
                            # safe). Removed after successful transcription.
                            wav_path = None
                            try:
                                fd, name = tempfile.mkstemp(suffix=".wav", dir=TEMP_DIR)
                                wav_path = Path(name)
                                with os.fdopen(fd, "wb") as fh:
                                    with wave.open(fh, "wb") as w:
                                        w.setnchannels(1)
                                        w.setsampwidth(2)
                                        w.setframerate(16000)
                                        w.writeframes(pcm)
                            except Exception:
                                wav_path = None
                            if wav_path is None:
                                continue
                            async def _transcribe_full(path):
                                done = False
                                try:
                                    t = await loop.run_in_executor(speech.EXECUTOR, speech.transcribe, path)
                                    if t:
                                        await loop.run_in_executor(executor, type_text, t[:2000])
                                        done = True
                                    else:
                                        print(f"  ASR failed, audio saved: {path}")
                                finally:
                                    if done:
                                        try:
                                            path.unlink(missing_ok=True)
                                        except Exception as _e:
                                            _swallow('L1228', _e)
                            _task = asyncio.create_task(_transcribe_full(wav_path))
                            _BACKGROUND_TASKS.add(_task)
                            _task.add_done_callback(_BACKGROUND_TASKS.discard)
                    continue
                if msg.get("type") == "get_clipboard":
                    # 手动按按钮才会走到这里:只读一次,不轮询。只回纯文本,
                    # 复制的是文件/图片等一律回空(客户端什么都不做)。
                    try:
                        text, why = await asyncio.to_thread(read_clipboard_text)
                    except Exception as e:
                        text, why = "", f"读取失败: {e}"
                    await websocket.send(json.dumps({
                        "type": "clipboard", "text": text, "why": why}))
                    continue
                if msg.get("type") == "ping":
                    await websocket.send(json.dumps({"type": "pong", "t": msg.get("t")}))
                    continue
                await asyncio.to_thread(_exec_cmd, msg, websocket)
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        _audit("WS CMD DISCONNECT", ip)
        print(f"WS cmd disconnected: {websocket.remote_address}")
        # Only the connection that owns gyro mode resets it; a second
        # client disconnecting must not kill the active gyro session.
        global _GYRO_ON, _gyro_owner
        if _gyro_owner is websocket:
            _GYRO_ON = False
            _gyro_owner = None


class _FrameDropper:
    """Reduces send bandwidth by dropping frames - never restarts the encoder.

    A frame is only dropped when nothing sent later depends on it:
      * gop == 1 -> every frame is an IDR (independent) -> drop by ratio.
      * gop  > 1 -> send the first N frames of each GOP and drop the tail;
                    the next GOP opens with a fresh IDR, so the decode chain
                    never breaks and no artifacts appear.

    Staleness guard: dropping the tail means the picture freezes on the last
    sent frame until the next IDR.  A long GOP would make that freeze far
    worse than the bandwidth it saves, so the dropper keeps enough frames to
    bound the freeze to _STALE_BUDGET seconds.
    """

    _KEEP = (1.0, 0.65, 0.35)
    _STALE_BUDGET = 0.5

    def __init__(self, gop, fps):
        self.gop = max(1, int(gop))
        self.fps = max(1, int(fps))
        self.pos = 0          # frames since the last IDR (0 = that IDR)
        self.cnt = 0
        self.seen_idr = False

    def keep(self, is_idr, tier):
        self.cnt += 1
        if is_idr:
            self.pos = 0
            self.seen_idr = True
        else:
            self.pos += 1
        if tier <= 0 or not self.seen_idr:
            return True
        if self.gop <= 1:
            # Every frame stands alone: drop a fixed fraction of them.
            if tier == 1:
                return self.cnt % 3 != 2
            return self.cnt % 3 == 0
        if is_idr:
            return True
        k = int(self.gop * self._KEEP[tier] + 0.5)
        k = max(k, self.gop - int(self._STALE_BUDGET * self.fps))
        return self.pos <= max(1, min(self.gop, k))


def _scale_rate(s, factor):
    """Scale a rate string like '40M' / '2.2M' by a numeric factor.

    旧实现用 int(s[:-1]) —— 遇到本机 WAN 配置的 '2.2M' 会 ValueError，
    在 _rtp_restart_streamer -> rtp_params 处把 RTP 档位切换弄崩。
    统一走 float 解析（_rate_to_bps 已支持 M/K 与小数）。
    """
    bps = _rate_to_bps(s) * float(factor)
    if bps <= 0:
        return "1"
    if bps >= 1_000_000:
        return ("%.3f" % (bps / 1_000_000)).rstrip('0').rstrip('.') + 'M'
    if bps >= 1_000:
        return str(max(1, int(round(bps / 1_000)))) + 'K'
    return str(max(1, int(round(bps))))


def _rate_to_bps(s):
    """'20M' / '512K' / '3000000' -> bps。解析失败返回 0。"""
    try:
        t = str(s).strip().upper()
        if t.endswith('M'):
            return int(float(t[:-1]) * 1_000_000)
        if t.endswith('K'):
            return int(float(t[:-1]) * 1_000)
        return int(float(t))
    except (TypeError, ValueError):
        return 0


def _audio_cfg():
    """音频配置(RTP 专属)。audio_enabled 关时返回 None,即完全不建音轨。

    音频只在 RTP/UDP 路径可用:TCP 路径的视频是应用层 H.264 over WebSocket,
    没有音频通道。WAN/Tailscale/移动端会自动选 UDP,所以常见远程场景有声音;
    TCP 路径 时没有。"""
    if not _cfg.get("audio_enabled", False):
        return None
    try:
        br = int(_cfg.get("audio_bitrate", 128000) or 128000)
    except (TypeError, ValueError):
        br = 128000
    try:
        gain = float(_cfg.get("audio_gain_db", 0) or 0)
    except (TypeError, ValueError):
        gain = 0.0
    return {"bitrate": max(16000, min(510000, br)), "gain_db": gain,
            "agc": bool(_cfg.get("audio_agc", False)),
            "target_rms": _cfg.get("audio_agc_target")}


def _rtp_audio_device(sess, dev):
    """采集设备变化时通知客户端(由采集线程调用)。

    必须回到事件循环线程再发 —— websockets 的 send 不是线程安全的。客户端据此
    更新设置卡片里的"声音来源"那一行。设备切换不再触发服务重启之后,这一步变得
    必要:否则采集已经换到新设备,界面还写着旧设备名,反而更难排查。
    """
    try:
        loop = getattr(sess, "loop", None)
        ws = getattr(sess, "ws", None)
        if loop is None or ws is None or not getattr(sess, "running", False):
            return
        asyncio.run_coroutine_threadsafe(
            ws.send(json.dumps({"type": "audio_device", "device": dev or ""})), loop)
    except Exception as _e:
        _swallow('L1365', _e)


def _rtp_sync_pacer(sess):
    """把发送 pacer 的目标码率对齐到当前档位。

    pacer 目标**必须高于编码器实际产出**,否则大 I 帧会被拖慢成恒定叠加延迟
    (见 rtp_stream._Pacer 的注释)。但用一个固定值会在低档位完全失效:代码率
    已降到 6M,pacer 还放行 40M,等于没限速。

    所以把 config `rtp_pacer_mbps` 当作「基准档(未缩放 maxrate)的目标」,算出
    用户想要的倍数再套到当前档上。本机 rtp_pacer_mbps=40、maxrate_lan=20M →
    倍数 2x → tier0=40M / tier1=24M / tier2=12M。rtp_pacer_mbps<=0 表示不启用
    pacer(不装也不改)。"""
    if sess.rtp is None:
        return
    try:
        base_mbps = float(_cfg.get("rtp_pacer_mbps", 0) or 0)
    except (TypeError, ValueError):
        base_mbps = 0.0
    if base_mbps <= 0:
        return
    base_bps = _rate_to_bps(getattr(sess, "maxrate", 0))
    if base_bps <= 0:
        return
    try:
        cur_bps = _rate_to_bps(sess.rtp_params()[1])
    except Exception:
        return
    if cur_bps <= 0:
        return
    ratio = (base_mbps * 1_000_000) / base_bps
    sess.rtp.set_pacer_bps(int(cur_bps * ratio))


class _MediaPipeline:
    """一个会话**当前**媒体管线的唯一 owner。

    收敛了原来散在 `_VideoSession` 上的四个字段：

        rtp             RTPVideoTransport（音视频轨）
        rtp_ref         [GPUStreamer]（可热替换）
        rtp_pending     正在冷启动 RTP（gating 非 RTP sender 让位）
        tcp_streamer    TCP 路径的 GPUStreamer

    为什么值得单独成类：桌面复制（ddagrab）是**独占**资源，只要有一个 streamer
    没关，后续采集就会 "Device or resource busy"，然后整链路瘫痪。历史上就是
    "谁都能建、没人负责关" —— `stop()` 成为**唯一**清理入口后，这个问题从结构上
    消失（配合 GPUStreamer.alive() 的 5 秒无帧判死）。
    """

    __slots__ = ("rtp", "rtp_ref", "rtp_pending", "tcp_streamer", "last_restart_at")

    def __init__(self):
        self.rtp = None
        self.rtp_ref = None
        self.rtp_pending = False
        self.tcp_streamer = None
        self.last_restart_at = 0.0

    # ── 查询 ──
    def streamer(self):
        """当前**持有 ffmpeg** 的 streamer（RTP 优先，其次 TCP）。"""
        if self.rtp_ref and self.rtp_ref[0] is not None:
            return self.rtp_ref[0]
        return self.tcp_streamer

    def kind(self):
        if self.rtp_ref and self.rtp_ref[0] is not None:
            return "rtp"
        if self.tcp_streamer is not None:
            return "tcp"
        return ""

    def busy(self):
        """有任意一条管线在建或已在跑。"""
        return bool(self.rtp or self.rtp_pending or self.streamer() is not None)

    # ── 唯一清理入口 ──
    async def stop(self):
        """关掉 RTP 传输**和它的 GPUStreamer**，并清空所有引用。

        只关 transport 是不够的：真正持有 ffmpeg（ddagrab/NVENC）的是
        `rtp_ref[0]`。漏关会留下 25 Mbps 空转、队列 16 满的孤儿，几个之后
        ddagrab 被占满、新采集全失败（实测）。
        """
        ref = self.rtp_ref
        if ref and ref[0] is not None:
            st = ref[0]
            ref[0] = None
            try:
                # 同步 close() 里有 wait(3s)，会阻塞事件循环 → 线程池
                await asyncio.get_running_loop().run_in_executor(executor, st.close)
            except Exception:
                traceback.print_exc()
        if self.rtp:
            try:
                await self.rtp.close()
            except Exception:
                traceback.print_exc()
        self.rtp = None
        self.rtp_ref = None


def _push_state(sess, state, why=""):
    """把服务端状态下行给客户端（不等待、失败只记一笔）。

    客户端以前只能从 screen_paused/resumed 这类**事件流**推断当前状态 ——
    丢一条就永久不一致，于是又要"刷新才好"。下发状态后客户端可以**镜像**：
    收到就和自己的比对，不一致就以服务端为准重绘。
    """
    try:
        ws = getattr(sess, "ws", None)
        if ws is None:
            return
        payload = json.dumps({"type": "state", "state": state, "why": why})
        asyncio.ensure_future(ws.send(payload))
    except Exception as _e:
        _swallow("push_state", _e)


def _goto(sess, new, why=""):
    """唯一的会话状态转移入口。

    非法转移默认**记警告 + 遥测但仍然执行**（生产环境不能因为状态机判断错就停推流）；
    设 `DESKBEAM_STATE_STRICT=1` 时拒绝，供单测/开发期暴露"某条路径的假设和实际不符"。
    """
    old = getattr(sess, "state", None)
    if old is None or old == new:
        sess.state = new
        return True
    ok, detail = sstate.legality(old, new)
    if not ok:
        try:
            _gpu_dbg(f"state illegal: {detail} (why={why})")
        except Exception as _e:
            _swallow('L1484', _e)
        try:
            telemetry.emit(getattr(sess, "sid", None), "state_illegal",
                           old=old, new=new, why=why, detail=detail)
        except Exception as _e:
            _swallow('L1489', _e)
        if sstate.strict():
            return False
    sess.state = new
    _push_state(sess, new, why)
    try:
        telemetry.emit(getattr(sess, "sid", None), "state", old=old, new=new, why=why)
    except Exception as _e:
        _swallow('L1496', _e)
    return True


class _VideoSession:
    """Per-connection video-channel state shared by the sender pipelines."""

    def __init__(self, websocket, lan, fps, gop, cq, preset, maxrate, bufsize, ice_servers):
        # 媒体管线的唯一 owner。必须在下面任何 `self.rtp = ...` 之前建好
        # （那些赋值走下面的 property 代理）。
        self.pipeline = _MediaPipeline()
        self.ws = websocket
        self.sid = None
        self.loop = asyncio.get_running_loop()
        self.lan = lan
        self.fps = fps
        self.gop = gop
        self.cq = cq
        self.preset = preset
        self.maxrate = maxrate
        self.bufsize = bufsize
        self.ice_servers = ice_servers
        # 会话状态（唯一真源）。running/streaming/secure_paused/no_signal 都是它的
        # 派生属性（见下面的 property），不再单独存 —— 以前这几个布尔必须人工保持
        # 一致，任何一处过期就会级联出"提示卡死 / 采集不重启"。
        self.state = "IDLE"
        self.rtp = None
        self.rtp_pending = False
        # secure_paused / no_signal 现在都是 self.state 的派生属性（见下）。
        self.rtp_ref = None
        # 非 RTP 路径当前占用的 GPUStreamer,由 _gpu_sender 维护。set_mode 切
        # RTP 时先等它让位(见 ws_handler),避免两套 ffmpeg 并抢 NVENC/DXGI。
        self.tcp_streamer = None
        # RTP: 对端 PLI/FIR 请求关键帧的事件 + 重建编码器的串行锁(码率与关键帧
        # 两条路径都可能重建编码器,必须互斥,否则会并发起两个 ffmpeg)。
        self.rtp_keyframe = None
        self.rtp_lock = asyncio.Lock()
        self.nw = 0
        self.nh = 0
        self.frame_seq = 0
        # Bandwidth adaptation: tier 0 = full speed, 1 = congested, 2 = severe.
        # The sender loops apply the tier as frame dropping (_FrameDropper);
        # the encoder is never restarted for bandwidth.
        self._bitrate_tier = 0
        # Client asks for a fresh keyframe (decode backlog under long GOP).
        self._keyframe_request = asyncio.Event()
        self._base_cq = cq
        self._base_maxrate = maxrate
        self._base_bufsize = bufsize

    # ── 由 state 派生的只读属性（替代原来的布尔字段）──
    @property
    def running(self):
        return self.state != "CLOSED"

    @property
    def streaming(self):
        return self.state in sstate.STREAMING_LIKE

    @property
    def secure_paused(self):
        return self.state == "PAUSED_SECURE"

    @property
    def no_signal(self):
        return self.state == "NO_SIGNAL"

    # ── 媒体管线字段代理：真实状态在 self.pipeline 里，调用点不用改 ──
    @property
    def rtp(self):
        return self.pipeline.rtp

    @rtp.setter
    def rtp(self, v):
        self.pipeline.rtp = v

    @property
    def rtp_ref(self):
        return self.pipeline.rtp_ref

    @rtp_ref.setter
    def rtp_ref(self, v):
        self.pipeline.rtp_ref = v

    @property
    def rtp_pending(self):
        return self.pipeline.rtp_pending

    @rtp_pending.setter
    def rtp_pending(self, v):
        self.pipeline.rtp_pending = v

    @property
    def tcp_streamer(self):
        return self.pipeline.tcp_streamer

    @tcp_streamer.setter
    def tcp_streamer(self, v):
        self.pipeline.tcp_streamer = v

    @property
    def _last_restart_at(self):
        return self.pipeline.last_restart_at

    @_last_restart_at.setter
    def _last_restart_at(self, v):
        self.pipeline.last_restart_at = v

    def effective_params(self):
        """Encoder parameters. Bandwidth adaptation happens at the send side
        by dropping frames (no encoder restart), so the encoder always runs at
        the configured base quality."""
        return self._base_cq, self._base_maxrate, self._base_bufsize

    def rtp_params(self):
        """Encoder parameters for the RTP/UDP path. The RTP track ships every
        access unit intact (no frame dropping — a dropped P-frame breaks the
        decode chain), so congestion is handled by rebuilding the encoder at a
        lower rate/cq instead."""
        t = self._bitrate_tier
        if t <= 0:
            return self._base_cq, self._base_maxrate, self._base_bufsize
        f = 0.6 if t == 1 else 0.3
        return (min(self._base_cq + (3 if t == 1 else 6), 51),
                _scale_rate(self._base_maxrate, f),
                _scale_rate(self._base_bufsize, f))

    async def send_config(self, width, height, raw_w, raw_h, fps, enc=""):
        await self.ws.send(json.dumps({
            "type": "screen_config",
            "codec": _avc1_codec(width, height, fps, enc),
            "width": width,
            "height": height,
            "raw_width": raw_w,
            "raw_height": raw_h,
            "fps": fps,
            "enc": enc,
            "audio": False,          # 音频目前只在 RTP 路径提供
        }))




async def _rtp_start_streamer(sess):
    """Create a GPUStreamer sized for the RTP/UDP path. Returns it, or None
    when capture is unavailable."""
    nw, nh = (_native_screen_size() if _native_screen_size else (1920, 1080))
    sess.nw, sess.nh = nw, nh
    # Same resolution policy as the TCP GPU path: 0 = native desktop.
    if sess.lan:
        ew = _get_int("lan_width", 0) or nw
        eh = _get_int("lan_height", 0) or nh
    else:
        ew = _get_int("wan_width", 0) or nw
        eh = _get_int("wan_height", 0) or nh
    ew, eh = min(ew, nw), min(eh, nh)
    cap = (nw, nh) if (ew != nw or eh != nh) else None
    cq, maxrate, bufsize = sess.rtp_params()

    def _mk():
        s = GPUStreamer(ew, eh, fps=sess.fps, gop=sess.gop, cq=cq,
                        preset=sess.preset, maxrate=maxrate, bufsize=bufsize,
                        capture_w=cap[0] if cap else ew,
                        capture_h=cap[1] if cap else eh,
                        slices=_get_int("slices", 4))
        if not s.first_frame(timeout=2.0):
            s.close()
            return None
        return s

    return await sess.loop.run_in_executor(executor, _mk)


async def _start_rtp(sess):
    """Build the GPUStreamer + RTPVideoTransport for the UDP path and push the
    screen_config + offer to the client. Stores the transport on sess.rtp and
    the (swappable) streamer ref on sess.rtp_ref; returns None if capture
    could not be started."""
    # 与 _rtp_restart_streamer 串行(它的 docstring 就写着由 rtp_lock 串行化),
    # 否则 set_mode 的冷启动会和 bitrate/keyframe 循环触发的重建并发抢 NVENC/DXGI。
    async with sess.rtp_lock:
        streamer = await _rtp_start_streamer(sess)
        if streamer is not None:
            # 从这里到 transport 建好之间任何异常都会让 streamer 变成孤儿，
            # 而孤儿握着 ddagrab 会让**之后所有**采集都失败。先把引用挂到
            # sess.rtp_ref 上，外层清理路径才有机会关掉它。
            sess.rtp_ref = [streamer]
    if streamer is None:
        # 采集建立不起来(**没有活动的显示输出**,或者 DXGI 打开失败):
        # 告诉客户端,别让它对着一个空白页无限重试还以为是网络问题。
        try:
            await sess.ws.send(json.dumps({"type": "screen_no_signal"}))
            _goto(sess, "NO_SIGNAL", "capture unavailable")
        except Exception as _e:
            _swallow('L1690', _e)
        return None

    ref = [streamer]

    async def _rtp_send(data):
        try:
            await sess.ws.send(data)
        except Exception as e:
            _swallow("rtp_send", e)

    if sess.rtp_keyframe is None:
        sess.rtp_keyframe = asyncio.Event()

    # 发送端 pacer(可选,config rtp_pacer_mbps):平滑一帧 ~90+ 包的突发。
    # 必须高于编码器实际产出速率,否则会饿死发送端并增加延迟;故默认 0=关闭,
    # 待真机测量后再决定是否开启与取值。
    try:
        _pm = float(_cfg.get("rtp_pacer_mbps", 0) or 0)
    except (TypeError, ValueError):
        _pm = 0.0
    pacer_bps = int(_pm * 1_000_000) if _pm > 0 else 0

    try:
        transport = RTPVideoTransport(_rtp_send, ref, streamer.fps, sess.ice_servers,
                                      on_keyframe=sess.rtp_keyframe.set,
                                      pacer_bps=pacer_bps,
                                      audio=_audio_cfg(),
                                      on_audio_device=lambda dev: _rtp_audio_device(sess, dev))
        offer = await transport.create_offer()
    except Exception:
        # 协商都起不来就没必要留着占 DXGI/NVENC 的采集进程。
        try:
            streamer.close()
        except Exception as e:
            _swallow("streamer_close", e)
        raise
    # 只有 offer 真正建好后再挂到 sess:期间 sess.rtp_pending 让 TCP sender 保持空闲,
    # 失败时 sess.rtp 仍为 None,不会把 _gpu_sender 永久挡在门外。
    sess.rtp_ref = ref
    sess.rtp = transport
    _gpu_dbg(f"RTP offer sent ({len(offer.sdp)} bytes)")
    await sess.ws.send(json.dumps({
        "type": "screen_config",
        "codec": _avc1_codec(streamer.width, streamer.height, streamer.fps, streamer._encoder),
        "width": streamer.width,
        "height": streamer.height,
        "raw_width": sess.nw,
        "raw_height": sess.nh,
        "enc": streamer._encoder,
        "fps": streamer.fps,
        "audio": transport.audio_track is not None,
        "audio_device": (getattr(transport.audio_track, "device", "")
                         if transport.audio_track is not None else ""),
    }))
    await sess.ws.send(json.dumps({
        "type": "rtp_offer",
        "sdp": offer.sdp,
        "sdp_type": offer.type,
    }))
    return transport


async def _rtp_restart_streamer(sess, force=False):
    """Rebuild the RTP streamer at the current bitrate tier and swap it into
    the live transport (the track reads sess.rtp_ref[0] each recv). Serialised
    by sess.rtp_lock: the bitrate loop and the keyframe loop both call this."""
    ref = getattr(sess, "rtp_ref", None)
    if not sess.rtp or not ref:
        return
    # 档位已经变了(sess._bitrate_tier 由调用方先更新),把 pacer 目标对齐过去。
    _rtp_sync_pacer(sess)
    loop = asyncio.get_running_loop()
    if not force and (time.monotonic() - getattr(sess, "_last_restart_at", 0.0)) < _RTP_RESTART_COALESCE:
        _gpu_dbg("RTP restart skipped (coalesced within %.1fs)" % _RTP_RESTART_COALESCE)
        return
    async with sess.rtp_lock:
        # **先关旧的、再建新的**：ddagrab(桌面复制)同一时间只允许一个占用者。
        # 原来先建新的、失败就直接 return，旧的永远不关 —— 于是新 streamer 必然
        # "Device or resource busy"，每次重试再留一个孤儿，最后全员失败、只能重启
        # 服务(实测 4 个孤儿把自己锁死)。
        old = ref[0]
        if old is not None:
            try:
                # close() 里 wait(timeout=3) 会阻塞事件循环,最坏让**所有会话**卡 3 秒
                await loop.run_in_executor(executor, old.close)
            except Exception:
                traceback.print_exc()
        ref[0] = None
        sess._last_restart_at = time.monotonic()
        new_s = await _rtp_start_streamer(sess)
        if new_s is None:
            _gpu_dbg("RTP restart: new streamer failed (ddagrab busy?) -> old already closed")
            return
        ref[0] = new_s
        _gpu_dbg(f"RTP restart streamer (tier {sess._bitrate_tier})")


# 三条循环(采集看门狗 / 码率分档 / PLI)都会请求重建 streamer。rtp_lock 只保证
# 不并发，不保证不重复 —— 它们可能在几秒内各触发一次，白付 3 次"重启 + IDR 突发"。
# 这个窗口内的重复请求直接跳过；采集**真死**时用 force=True 绕过。
_RTP_RESTART_COALESCE = 2.0
_RTP_KEY_COOLDOWN = 1.5  # 两次按需关键帧之间的最小间隔(秒)
# 只有"距下一个自然 IDR 还很久"时,重建编码器才划算:重建要 ~0.5-2s 且有帧空窗,
# 而 gop/fps 就是自然 IDR 间隔(当前 gop=15 @32fps ≈ 0.47s,等自然 IDR 更快)。
# 所以 GOP 短时直接忽略 PLI,只对长 GOP(如弱网大 GOP)启用。
_RTP_KEY_MIN_GOP_S = 1.0


async def _rtp_keyframe_loop(sess, transport):
    """PLI/FIR 驱动的按需关键帧。RTP 模式没有业务通道,客户端无法发
    request_keyframe(RTCP PLI 是唯一途径)。重建编码器强制出 IDR 需要
    ~0.5-2s 且有帧空窗,必须限流并按 GOP 长度判断是否值得做:不限流会变成
    "PLI→重启→IDR 突发→更多丢包"的风暴;GOP 短时等自然 IDR 反而更快。"""
    ev = sess.rtp_keyframe
    if ev is None:
        return
    gop_s = (sess.gop / max(1, sess.fps)) if sess.fps else 99.0
    force = gop_s >= _RTP_KEY_MIN_GOP_S
    last = 0.0
    if not force:
        # 有意忽略,但必须留痕:否则"按需关键帧"看起来就像坏了 —— 改成静默跳过
        # 之后没人会注意到 gop 被调长、PLI 再也起不了作用。这里打一次启动说明 +
        # 之后每 10s 汇总一次累计忽略数。
        print(f"  RTP PLI: on-demand keyframes DISABLED (natural IDR every "
              f"{gop_s:.2f}s < {_RTP_KEY_MIN_GOP_S:.1f}s; gop={sess.gop} fps={sess.fps})")
    skipped = 0
    last_skip_log = 0.0
    while sess.running and sess.rtp is transport:
        try:
            await asyncio.wait_for(ev.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            continue
        ev.clear()
        if not force:
            skipped += 1
            now = time.monotonic()
            if now - last_skip_log >= 10.0:
                last_skip_log = now
                print(f"  RTP PLI ignored x{skipped}: natural IDR in {gop_s:.2f}s "
                      f"is faster than rebuilding the encoder (~0.5-2s + frame gap)")
            continue
        now = time.monotonic()
        if now - last < _RTP_KEY_COOLDOWN:
            await asyncio.sleep(_RTP_KEY_COOLDOWN - (now - last))
            ev.clear()  # 合并等待期间到达的新请求
        last = time.monotonic()
        if sess.rtp is None:
            break
        if getattr(sess, "secure_paused", False):
            # 安全桌面期间重建必然失败（ddagrab 被拒），而失败会把 rtp_ref
            # 清空、退避翻倍，反而拖慢 UAC 结束后的恢复。直接跳过，
            # 交给 _rtp_capture_loop 在桌面恢复后重建。
            _gpu_dbg("RTP keyframe request ignored (secure desktop)")
            continue
        _gpu_dbg("RTP keyframe request -> restarting encoder")
        await _rtp_restart_streamer(sess)


# RTP 路径的**采集看门狗**。
#
# 为什么需要(2026-10-21 实测,两台机器都复现):切到安全桌面(UAC 同意框/锁屏)时
# ddagrab 被拒、ffmpeg 直接退出。`_gpu_sender()` 里有 secure_last + alive() 的完整
# 处理,但 **RTP 走的是另一条 sender**,原来只由 `_rtp_bitrate_loop`(丢包)和
# `_rtp_keyframe_loop`(PLI)触发重建 —— 安全桌面这两者都不会触发。于是 UAC 关掉、
# 客户端收到 screen_resumed 之后,**没有任何人重启采集**,画面停在最后一帧,只能等
# 客户端自己 5s 的停滞看门狗(`_frameStall`)重连。实测恢复要 5~10s,表现为
# "UAC 提示正常出现,但关掉后画面半天不刷新"。
#
# 现在每秒检查一次 streamer 是否还活着:死了就原地重建(约 0.5~2s 出首帧 IDR)。
# 安全桌面期间不尝试(必然失败,只会刷日志);连续失败按 1→2→4→8s 退避。
_RTP_CAP_INTERVAL = 1.0
_RTP_CAP_BACKOFF_MAX = 8.0


def session_health(sess):
    """当前媒体管线的存活快照 —— **判断采集死活的唯一入口**。

    返回 {"kind": "rtp"|"tcp"|None, "alive": bool, "reason": str}。

    原来两处各写一遍：RTP 看门狗看 `rtp_ref[0].alive()`（还额外判 secure_paused），
    TCP sender 看本地 `streamer.alive()`（还自己数 deaths）。语义相同却要改两处，
    今天那种"进程活着但不产帧"的判定也是分散在各自手里的。统一到这里。

    `alive()` 自身已包含"5 秒内无帧即判死"（见 GPUStreamer.ALIVE_NOFRAME_S），
    所以进程卡住不出帧、或 ddagrab 失效，这里都会返回 alive=False。
    查询抛异常时按"活着"处理（沿用原约定：一次读失败不该触发重建）。
    """
    h = {"kind": None, "alive": False, "reason": ""}
    if getattr(sess, "secure_paused", False):
        h["reason"] = "secure-desktop"
        return h
    pipe = sess.pipeline
    s = pipe.streamer()
    h["kind"] = pipe.kind()
    if s is None:
        h["reason"] = "no-streamer"
        return h
    try:
        # 用探测契约（权威链：produced 增量 > 进程存在 > 5s 无帧）。
        # 这里没有两次 produced 采样，所以用后两者；语义与原来的 alive() 一致。
        _fact = probes.resolve(probes.streamer_process(s), probes.no_frame_recent(s))
        if _fact.source == "timeout":
            # 探测全都拿不到 —— 沿用原约定：一次读失败不该触发重建
            h["alive"] = True
            h["reason"] = "probe-failed"
            return h
        h["alive"] = bool(_fact.value)
        h["detail"] = _fact.as_dict()
    except Exception as _e:
        _swallow("session_health", _e)
        h["alive"] = True
        h["reason"] = "probe-failed"
        return h
    if not h["alive"]:
        h["reason"] = "exited-or-no-frames via " + str(_fact.source)
    return h


async def _rtp_capture_loop(sess):
    backoff = _RTP_CAP_INTERVAL
    while sess.running and sess.rtp:
        await asyncio.sleep(backoff)
        if not sess.rtp:
            return
        if getattr(sess, "secure_paused", False):
            # 安全桌面:重启用不了,别连着试
            backoff = _RTP_CAP_INTERVAL
            continue
        ref = getattr(sess, "rtp_ref", None)
        if ref is None or ref[0] is None:
            # **重启失败会把 rtp_ref 清空** —— 这里原来直接 continue，于是循环
            # 永远空转，再也建不起传输，只能等客户端重连（实测 UAC：重启撞在
            # 安全桌面还没关的 1 秒窗口里失败 → 之后 15 秒无画面 → 客户端兜底）。
            # 所以这里必须**重新拉起**传输，而不是跳过。
            try:
                _gpu_dbg("rtp capture: rtp_ref is None -> start_rtp again")
                _t = await _start_rtp(sess)
                if _t is not None:
                    backoff = _RTP_CAP_INTERVAL
                    _gpu_dbg("rtp capture: start_rtp recovered")
                    try:
                        await sess.ws.send(json.dumps({"type": "screen_resumed"}))
                    except Exception as e:
                        _swallow("screen_resumed_send_restart", e)
                else:
                    _goto(sess, "NO_SIGNAL" if sess.streaming else sess.state,
                          "capture unavailable (restart)")
                    backoff = min(_RTP_CAP_BACKOFF_MAX, backoff * 2)
            except Exception as e:
                _swallow("cap_start_rtp_again", e)
                backoff = min(_RTP_CAP_BACKOFF_MAX, backoff * 2)
            continue
        alive = session_health(sess)["alive"]     # 判死规则只在 session_health 里
        if alive:
            backoff = _RTP_CAP_INTERVAL
            if getattr(sess, "no_signal", False):
                # 采集回来了（显示器唤醒 / 线插回去 / 虚拟显示器就绪）。客户端那个半死的
                # <video> 元素只能靠重建救回来，所以补一句让它动手。
                _goto(sess, "STREAMING" if sess.streaming else "IDLE",
                  "capture resumed")
                _gpu_dbg("rtp capture recovered -> screen_resumed")
                try:
                    await sess.ws.send(json.dumps({"type": "screen_resumed"}))
                except Exception as e:
                    _swallow("screen_resumed_send", e)
            continue
        _gpu_dbg("rtp capture died (secure desktop left?) -> restarting streamer")
        try:
            await _rtp_restart_streamer(sess, force=True)   # 采集真死,别被合并窗口挡掉
        except Exception as e:
            _gpu_dbg(f"rtp capture restart failed: {e!r}")
        backoff = min(_RTP_CAP_BACKOFF_MAX, backoff * 2)


async def _rtp_wait_capture(sess, websocket):
    """采集建不起来时(最常见:息屏状态下就连上来)在后台持续重试,直到成功。

    原来失败只回一句 rtp_failed 就结束 —— **没有任何人重试**。用户滑动触摸板唤醒
    屏幕后采集依然不会启动,必须刷新页面(重连 + 重建会话)才出画面。

    成功时补发 screen_resumed:客户端据此 `_rebuildVideoEl()` + `_recoverMedia()`,
    自己重发 `set_mode{format:'rtp'}`,码率/关键帧/采集看门狗三条循环由那条路径创建。
    """
    backoff = 2.0
    while sess.running:
        await asyncio.sleep(backoff)
        backoff = min(8.0, backoff * 2)
        if sess.rtp:                        # 客户端自己已经恢复成功,别重复起
            return
        if not sess.streaming:
            # 已经切走(REMOTE 模式)或用户关了画面:别再试。
            # 原来只看 sess.running —— 一次 RTP 启动失败后切到 REMOTE,这里会
            # 每 8 秒永远重启采集(空转)。下次 set_mode{screen:true} 会重新创建
            # 这个任务,所以直接 return 是安全的。
            return
        if getattr(sess, "secure_paused", False):
            # 安全桌面期间重启必然失败 —— 但不能**永远**不试:一旦这个标志卡住
            # (实测 2026-11-07:High 完整性的进程 OpenInputDesktop 时好时坏,导致
            # secure_paused 一直 True),采集就再也不会被拉起来,客户端也没有帧
            # 可以拿来清"已暂停"提示,只能刷新页面。所以每 10 秒仍强试一次。
            _now_s = time.monotonic()
            if _now_s - globals().setdefault("_last_secure_try", 0.0) < 10.0:
                continue
            globals()["_last_secure_try"] = _now_s
            _gpu_dbg("secure_paused stuck? forcing one restart attempt")
        transport = None
        try:
            sess.rtp_pending = True
            transport = await _start_rtp(sess)
        except Exception as e:
            _gpu_dbg(f"rtp wait-capture: start failed {e!r}")
        finally:
            sess.rtp_pending = False
        if transport is not None:
            _gpu_dbg("rtp wait-capture: capture available -> screen_resumed")
            _goto(sess, "STREAMING" if sess.streaming else "IDLE",
                  "capture resumed")
            try:
                await websocket.send(json.dumps({"type": "screen_resumed"}))
            except Exception as e:
                _swallow("screen_resumed_send_wait", e)
            return


def _wake_display():
    """串流开始时把显示器戳醒（一次 1px 相对移动 = 输入事件）。

    远程用时本机显示器常常已经休眠，而 **DXGI 桌面复制在休眠状态下拿不到帧** ——
    ddagrab 打开成功、first_frame 也 OK，但 fps 恒为 0、客户端 13s 后判协商失败。

    **不做持续抑制**（曾经用 ES_DISPLAY_REQUIRED 按住，已撤）：
      * 串流时你本来就在操作键鼠，每次输入都会把息屏推迟一个超时周期
      * 播放器等需要常亮的程序自己会 hold 电源请求
      * 而持续抑制的副作用是：手机一放、浏览器留在前台，本机屏幕就**无限亮着**
    所以这里只做"戳一下"，之后交给系统正常息屏策略。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        _u = ctypes.windll.user32
        _u.mouse_event(0x0001, 1, 0, 0, 0)    # MOUSEEVENTF_MOVE, +1px
        _u.mouse_event(0x0001, -1, 0, 0, 0)   # 移回来
    except Exception as e:
        print(f"  wake-display failed: {e!r}")


async def _close_rtp(sess):
    """关掉 RTP 传输**和它的 GPUStreamer**。

    只 `sess.rtp.close()` 是不够的：transport 只是音视频轨，真正持有 ffmpeg
    （ddagrab / NVENC）的是 `sess.rtp_ref[0]`。漏关就会在每次"关视频 / 切 GYRO /
    切回 SCREEN"后留下一个空转的 streamer（实测 3 个、各 25 Mbps、dropped≈produced、
    队列 16 满），几个之后 ddagrab 被占满，新的采集全部失败 —— 现象就是切来切去
    最后没画面。
    """
    await sess.pipeline.stop()


async def _rtp_bitrate_loop(sess, transport):
    """RTP 拥塞判断:RTCP RR 的丢包率 + RTT(相对**滑动窗口最小值**基线的排队量)。
    丢包驱动"真丢包"型拥塞;RTT 驱动"只加延迟不丢包"型瓶颈(如 Tailscale DERP
    中继/整形队列——包没丢、只在排队,丢包判据对此永远失明)。TCP 档由客户端
    _bitrateAdapt 按 RTT 分档,RTP 档此前只看丢包、遇到后者永不退让,这里补上
    同一能力,阈值与 TCP 档对齐:>80ms 持续 ~5s 升一档、>200ms 直达 tier2;
    回档需 RTT 回到基线 <50ms(滑动窗口基线) 且丢包未达拥塞线(<4%)持续 ~20s。档位变化经
    _rtp_restart_streamer 换流。"""
    prev_lost = prev_sent = 0
    bad = 0                 # 连续"丢包>4%" tick 数(升档判据一)
    rtt_bad = 0             # 连续"超基线>80ms" tick 数(升档判据二)
    clean = 0               # "RTT<基线+50ms 且丢包<4%" 累计 tick(回档判据)
    # RTT 基线取**滑动窗口最小值**(30 个采样 = 60s),不用历史最小值。历史最小值
    # 只减不增,于是 over=rtt-base 只增不减 → 回档条件(<50ms)随在线时长单向变难,
    # 档位降下去就回不来(实测 8 次降档仅 2 次回档)。窗口最小值在链路基线真的抬高
    # 时跟着抬,回档不会被永久锁死;窗口取的仍是"最低",所以基线不会被当前的排队
    # 抬高 —— 升档判据的严格程度不变。
    rtt_win = deque(maxlen=30)
    while sess.running and sess.rtp is transport and sess.streaming:
        try:
            report = await sess.rtp._pc.getStats()
            lost = sent = None
            rtt = None
            loss_val = None
            for s in report.values():
                if s.type == "remote-inbound-rtp":
                    lost = getattr(s, "packetsLost", None)
                    # aiortc 由 RTCP RR 的 LSR/DLSR 算出 RTT 再 EMA 平滑,首个 RR 前为 None。
                    r = getattr(s, "roundTripTime", None)
                    if r is not None and r > 0:
                        rtt = float(r) * 1000.0   # 秒 → ms
                elif s.type == "outbound-rtp":
                    sent = getattr(s, "packetsSent", None)

            escalated = False

            # ── 升档信号一:RTT 超滑动窗口最低基线(=排队量),阈值对齐 TCP 档 _bitrateAdapt ──
            if rtt is not None:
                rtt_win.append(rtt)
                rtt_base = min(rtt_win)
                over = rtt - rtt_base
                if over > 80:
                    rtt_bad += 1
                    clean = 0
                else:
                    rtt_bad = 0
                if rtt_bad >= 3 and sess._bitrate_tier < 2:
                    step = 2 if over > 200 else 1   # >200ms 的深排队直达 tier2
                    sess._bitrate_tier = min(2, sess._bitrate_tier + step)
                    rtt_bad = 0
                    clean = 0
                    escalated = True
                    print(f"  RTP bitrate escalate: tier {sess._bitrate_tier} "
                          f"(rtt {rtt:.0f}ms, base {rtt_base:.0f}ms, over {over:.0f}ms)")
                    await _rtp_restart_streamer(sess)

            # ── 升档信号二:丢包(原有判据,阈值不变) ──
            if lost is not None and sent is not None and sent > prev_sent:
                if prev_sent == 0:
                    # 首次采样:只初始化基线,避免把连接建立前的历史累计丢包
                    # 误判为当前周期丢包。
                    prev_lost, prev_sent = lost, sent
                elif lost < prev_lost:
                    # RTCP RR 的 packetsLost 回退(对端重置统计 / 重传 / 乱序)。
                    # 旧代码用 max(0.0, delta) 把它夹成 0,于是坏数据被读成
                    # "零丢包":既把连续丢包计数 bad 清零,又给回档判据 clean += 1
                    # —— 用错误信号推动降档。这里直接丢弃该采样:只更新基线,
                    # loss_val 保持 None(未知),不动 bad/clean。
                    print(f"  RTP stats: packetsLost went backwards "
                          f"({prev_lost} -> {lost}); sample discarded")
                    prev_lost, prev_sent = lost, sent
                else:
                    loss_val = (lost - prev_lost) / (sent - prev_sent)
                    prev_lost, prev_sent = lost, sent
                    # 移动网络基线丢包约 3%(射频导致,降码率无用),升档阈值
                    # 给足余量(>4% 才算真恶化)。
                    if loss_val > 0.04:
                        bad += 1
                        clean = 0
                        if bad >= 3 and sess._bitrate_tier < 2:
                            sess._bitrate_tier += 1
                            bad = 0
                            escalated = True
                            print(f"  RTP bitrate escalate: tier {sess._bitrate_tier} (loss {loss_val:.1%})")
                            await _rtp_restart_streamer(sess)
                    elif loss_val < 0.01:
                        bad = 0

            # ── 回档:两信号都干净才降。RTT 回到基线 <30ms 且丢包 <4% 才累计;
            #    中间地带(丢 1~4% 或 RTT 超基线 30~80ms)不累计不清零,任一明确恶化即清零。 ──
            if not escalated:
                congested = ((loss_val is not None and loss_val >= 0.04) or
                             (rtt is not None and rtt_base is not None and rtt - rtt_base > 80))
                if congested:
                    clean = 0
                elif rtt is None or (rtt_base is not None and rtt - rtt_base < 50):
                    clean += 1
                if sess._bitrate_tier > 0 and clean >= 10:
                    sess._bitrate_tier -= 1
                    clean = 0
                    print(f"  RTP bitrate recover: tier {sess._bitrate_tier}")
                    await _rtp_restart_streamer(sess)
        except Exception as e:
            print(f"  RTP stats error: {e!r}")
        await asyncio.sleep(2.0)




async def _gpu_sender(sess):
    """Pure-GPU pipeline: ffmpeg ddagrab (DXGI) -> NVENC. The CPU only
    reads the encoded H.264 access units from ffmpeg's stdout."""
    streamer = None
    config_sent = False
    closing = threading.Event()
    deaths = 0
    death_ts = 0.0

    def start_streamer():
        nonlocal streamer, config_sent
        if streamer is not None:
            return True
        # Re-read the native desktop size on every (re)start: a resolution
        # change applies on the next reconnect without a server restart.
        # (The startup-cached _NATIVE_W/H would stay stale after the user
        # changes the desktop resolution — see the canvas mismatch bug.)
        nw, nh = (_native_screen_size() if _native_screen_size else (1920, 1080))
        sess.nw, sess.nh = nw, nh
        # Resolution: blank/0 in config = native desktop. Set lan_width/lan_height
        # (LAN) or wan_width/wan_height (WAN) to downscale the output; the desktop
        # is still captured at native and scaled by the encoder filter, so the
        # whole picture is shown, just at a lower resolution.
        if sess.lan:
            ew = _get_int("lan_width", 0) or nw
            eh = _get_int("lan_height", 0) or nh
        else:
            ew = _get_int("wan_width", 0) or nw
            eh = _get_int("wan_height", 0) or nh
        ew, eh = min(ew, nw), min(eh, nh)
        cap = (nw, nh) if (ew != nw or eh != nh) else None
        cq, maxrate, bufsize = sess.effective_params()
        s = GPUStreamer(ew, eh, fps=sess.fps, gop=sess.gop, cq=cq,
                        preset=sess.preset, maxrate=maxrate, bufsize=bufsize,
                        capture_w=cap[0] if cap else ew,
                        capture_h=cap[1] if cap else eh)
        # Register before first_frame: this runs on the executor thread,
        # and a disconnect while it is starting would cancel the coroutine
        # with streamer still None — leaking the ffmpeg process (which
        # keeps holding DXGI). Registering early lets the finally close it.
        streamer = s
        sess.tcp_streamer = s
        ok = False
        try:
            ok = s.first_frame(timeout=2.0)
        finally:
            if closing.is_set():
                s.close()
        if ok:
            config_sent = False
            return True
        s.close()
        streamer = None
        sess.tcp_streamer = None
        return False

    dropper = _FrameDropper(sess.gop, sess.fps)
    # Secure-desktop (UAC consent / lock screen) notice: DXGI duplication loses
    # access while the input desktop is Winlogon, so ffmpeg dies and the viewer
    # is left staring at a frozen last frame with nothing to explain it. The
    # probe runs as its own task because a poll inside the loop below gets
    # starved exactly when it matters — one iteration can spend seconds in the
    # start-retry block (each attempt sleeps 1.5s) and then end the connection.
    # Measured 22:37:53-58: the desktop flipped in that window, the loop never
    # polled again, and the client's watchdog had to reconnect instead.
    secure_last = False


    # 看门狗已提升为会话级任务（ws_handler 里创建）
    try:
        while sess.running:
            if sess.streaming and _STREAMING and not sess.rtp and not sess.rtp_pending:
                if sess._keyframe_request.is_set():
                    sess._keyframe_request.clear()
                    if streamer:
                        _gpu_dbg("keyframe request: restarting encoder")
                        streamer.close()
                        streamer = None
                    continue
                if streamer is None:
                    # DXGI access can be transiently lost (lock screen, UAC,
                    # session switch); retry a few times before giving up
                    # and falling back to the legacy (green-crosshair) path.
                    if secure_last:
                        # Spawning ffmpeg is pointless while the secure desktop
                        # owns the screen: ddagrab is denied every time and each
                        # attempt only spams the log. The watcher above clears
                        # secure_last as soon as the desktop is back.
                        await asyncio.sleep(0.5)
                        continue
                    ok = False
                    for attempt in range(_GPU_START_RETRIES):
                        try:
                            ok = await sess.loop.run_in_executor(executor, start_streamer)
                        except Exception as e:
                            # While the secure desktop owns the screen, ddagrab
                            # reports "access denied" and every encoder probe
                            # fails, which raises instead of returning False.
                            # Treat it as a failed attempt: letting it escape
                            # killed the sender loop outright, so the viewer
                            # neither got the pause notice nor an in-place retry.
                            _gpu_dbg(f"start_streamer raised: {e!r}")
                            ok = False
                        _gpu_dbg(f"start_streamer attempt {attempt + 1} -> {ok}")
                        if ok:
                            break
                        await asyncio.sleep(_GPU_START_RETRY_DELAY)
                    if not ok:
                        if secure_last:
                            # Capture is impossible until the secure desktop
                            # goes away; stay on this connection and retry
                            # instead of ending the stream and making the
                            # client's watchdog reconnect in a loop.
                            continue
                        await _pause_stream(sess, "failed to start")
                        return
                    continue
                _h = session_health(sess)
                if not _h["alive"]:
                    _gpu_dbg(f"streamer dead (reason={_h['reason']}, rc={streamer._proc.returncode})")
                    streamer.close()
                    streamer = None
                    sess.tcp_streamer = None
                    # Access loss is usually momentary (UAC, lock screen,
                    # display state churn): respawn in-place via the
                    # streamer-is-None retry path below instead of dropping
                    # the connection and waiting seconds for the client's
                    # frame-stall watchdog to reconnect.
                    deaths += 1
                    death_ts = time.monotonic()
                    if deaths >= _GPU_DEATH_RETRIES:
                        await _pause_stream(sess, "died")
                        return
                    continue
                # block until the next encoded frame arrives (the ffmpeg
                # cadence paces delivery; no artificial timing that could
                # burst or stall on the event loop)
                item = await sess.loop.run_in_executor(
                    executor, lambda: streamer.read(0.5))
                if item is None:
                    await asyncio.sleep(0.005)
                    continue
                is_idr, data = item
                if not config_sent:
                    config_sent = True
                    await sess.send_config(streamer.width, streamer.height,
                                           sess.nw, sess.nh, streamer.fps,
                                           streamer._encoder)
                if dropper.keep(is_idr, sess._bitrate_tier):
                    await sess.ws.send(_frame_packet(is_idr, sess.frame_seq, data))
                    sess.frame_seq += 1
                # frames flowing again: forgive past deaths once the stream
                # has stayed up a minute after the last one
                if deaths and time.monotonic() - death_ts > 60:
                    deaths = 0
            else:
                if streamer:
                    streamer.close()
                    streamer = None
                    sess.tcp_streamer = None
                secure_last = False
                await asyncio.sleep(0.5)
    except websockets.exceptions.ConnectionClosed:
        return
    except Exception as e:
        traceback.print_exc()
        _gpu_dbg(f"gpu sender exception: {e!r}")
    finally:
        closing.set()
        if streamer:
            streamer.close()
            streamer = None
            sess.tcp_streamer = None


# ── 会话级安全桌面探针 ────────────────────────────────────────────────
# **必须挂在 ws_handler 上，不能嵌在 _gpu_sender 里**：UAC 会把采集弄死 →
# _pause_stream → sender 退出 → finally 取消这个任务 → UAC 结束后没人发
# screen_resumed，客户端只能等 8 秒过期（实测恢复延迟 8~13 秒，且遥测显示
# 那次恢复是用户手动 set_mode 触发的，不是看门狗）。
async def _secure_watch(sess):
    secure_last = False
    # 交叉验证用的帧计数:安全桌面下 ddagrab 抓不到任何东西,所以
    # **只要还在出帧,就绝不可能是安全桌面**。
    _last_prod = -1
    _last_prod_ts = 0.0
    _last_paused_send = 0.0
    while sess.running:
        # 探针必须在**所有传输路径**下都跑。安全桌面(UAC 同意框 / 锁屏 /
        # Ctrl+Alt+Del)会让每一条路径都拿不到画面:RTP 走的是同一个 DXGI
        # 桌面复制,切桌面时同样 ACCESS_LOST。客户端也都需要那句说明。
        # 原条件里带了 `not sess.rtp and not sess.rtp_pending`,
        # 于是 UDP 模式下切到安全桌面时客户端收不到 screen_paused,
        # 画面只是莫名冻住 —— 而手机远程恰恰常用 UDP。
        # **无条件**采样:原来这行是 `if sess.streaming:`，一旦流停(REMOTE 切换、
        # set_mode{screen:false}、甚至 UAC 期间客户端看门狗重连)就不再更新
        # secure_last / secure_paused —— UAC 结束后状态卡在 True，客户端一直停在
        # "已暂停"提示页，只能刷新恢复(实测连续 4 条 entered、一条 left 都没有)。
        # 采样只是 OpenInputDesktop + GetUserObjectInformation，0.5s 一次可忽略；
        # 发送仍只在状态变化时发生。
        # 用探测契约:帧 > 进程 > 桌面名,权威顺序写死在 probes.py(可单测)。
        # 每条事实带来源+置信度,日志/遥测里能看出"这次是谁说的、多可信"。
        _st = sess.pipeline.streamer()
        _prod_now = getattr(_st, "produced", None) if _st is not None else None
        _dt = (time.monotonic() - _last_prod_ts) if _last_prod_ts else 0.0
        try:
            _fact = probes.desktop_secure(_last_prod, _prod_now, _dt)
            secure = _fact.value
            if _fact.source != globals().get("_last_sec_src"):
                globals()["_last_sec_src"] = _fact.source
                _gpu_dbg(f"secure fact: src={_fact.source} conf={_fact.confidence} "
                         f"value={_fact.value} ({_fact.detail})")
                try:
                    telemetry.emit(getattr(sess, "sid", None), "probe",
                                   fact="desktop_secure", **(_fact.as_dict()))
                except Exception as _e:
                    _swallow('L2225', _e)
        except Exception:
            secure = False
        if _prod_now is not None:
            _last_prod = _prod_now
        _last_prod_ts = time.monotonic()
        # 状态变化时发一次;之后**安全桌面期间每 3s 重发一次**(续期)。
        # 客户端把它做成"8s 不续期就自动清" —— 否则服务端一旦在"采集重启
        # 空窗"里误判一次(此时没有帧可以推翻判定),提示就永久卡住,
        # 只能刷新页面(实测 2026-11-07)。
        _chg = secure != secure_last
        _now3 = time.monotonic()
        if _chg:
            secure_last = secure
            if secure:
                _goto(sess, "PAUSED_SECURE", "secure desktop")
            else:
                _goto(sess, "STREAMING" if sess.streaming else "IDLE",
                      "secure desktop left")
            _gpu_dbg("secure desktop: " + ("entered" if secure else "left"))
        if _chg or (secure and _now3 - _last_paused_send >= 3.0):
            _last_paused_send = _now3
            try:
                await sess.ws.send(json.dumps({
                    "type": "screen_paused" if secure else "screen_resumed"}))
            except Exception as e:
                _swallow("secure_notify_send", e)
        await asyncio.sleep(0.5)

async def _pause_stream(sess, reason):
    """GPU 采集拿不到画面时**只是暂停推流**，等客户端看门狗重连重试。

    这里从来不会切到别的采集路径（dxcam 软编在某些 GPU 配置上是 native 崩溃源，
    而且同样抓不到安全桌面）。原来的名字 `_fallback_to_legacy` 有误导性，已改。
    """
    _gpu_dbg(f"pause stream ({reason})")
    print(f"  GPU streamer {reason} — pausing stream; client will reconnect")
    await asyncio.sleep(1)



async def ws_handler(websocket):
    """Video channel: H.264 frames (RTP/UDP or TCP)."""
    _set_nodelay(websocket)
    ip = _real_ip(websocket.request.headers, websocket.remote_address[0] if websocket.remote_address else "")
    _audit("WS CONNECT", ip)
    lan = _is_lan(ip)
    sid = _next_sid(ip, websocket.remote_address[1] if websocket.remote_address else 0)
    sess = _VideoSession(
        websocket, lan,
        _pick_int(lan, "max_fps", "max_fps_lan", MAX_FPS),
        _pick_int(lan, "gop", "gop_lan", GOP_SIZE),
        _pick_int(lan, "cq", "cq_lan", 26, 18),
        _pick(lan, "preset", "preset_lan", "p4", "p1"),
        _pick(lan, "maxrate", "maxrate_lan", "6M", "40M"),
        _pick(lan, "bufsize", "bufsize_lan", "6M", "40M"),
        _cfg.get("ice_servers", []),
    )
    sess.sid = sid
    telemetry.emit(sid, "ws_connect", ip=ip, lan=bool(lan))
    _push_state(sess, sess.state, "connect")
    # 安全桌面探针与会话同生命周期（不随 _gpu_sender 退出而消失）
    watch_task = asyncio.create_task(_secure_watch(sess))

    # _ffmpeg_ready() re-checks the file so a just-downloaded ffmpeg is
    # picked up. Every connection re-evaluates the GPU path: when ffmpeg is
    # present we always try it (a transient UAC/lock loss falls back to
    # pausing, never to the crash-prone dxcam pipeline); when ffmpeg is
    # absent the pure-soft legacy pipeline runs from the start.
    async def screen_sender():
        # 只有 GPU 一条路。ffmpeg 缺失时**明确失败**，不再静默降级到
        # dxcam 软编（那条路自己都标着 native-crash-prone，且需要额外依赖）。
        if not (_ffmpeg_ready() and GPUStreamer is not None):
            print("  ERROR: ffmpeg/GPU pipeline unavailable — "
                  "期望 ffmpeg/ffmpeg.exe 存在且 GPUStreamer 可导入；不推流")
            _gpu_dbg("sender: GPU path UNAVAILABLE (no fallback)")
            return
        _gpu_dbg("sender: GPU path selected")
        await _gpu_sender(sess)

    sender_task = asyncio.create_task(screen_sender())

    try:
        async for message in websocket:
            if not isinstance(message, str):
                continue
            try:
                msg = json.loads(message)
            except json.JSONDecodeError:
                continue

            cmd = msg.get("type", "")

            if cmd == "set_mode":
                if not msg.get("screen", False):
                    await _close_rtp(sess)
                    sess.rtp_pending = False
                else:
                    fmt = msg.get("format")
                    # 传输方式切换时必须释放另一条路径的资源,否则旧的 RTP
                    # GPUStreamer 仍占着 DXGI/NVENC,与 TCP 新采集冲突。
                    if sess.rtp and fmt != "rtp":
                        await _close_rtp(sess)
                _was_streaming = sess.streaming
                _goto(sess, "STREAMING" if msg.get("screen", False) else "IDLE",
                      "set_mode")
                if sess.streaming and not _was_streaming:
                    _wake_display()      # 刚开始推流：把可能已休眠的显示器戳醒
                sess.rtp_pending = sess.streaming and msg.get("format") == "rtp" and RTPVideoTransport is not None
                if sess.streaming and RTPVideoTransport and msg.get("format") == "rtp":
                    await _close_rtp(sess)
                    # 先等非 RTP sender 让出采集再冷启动:rtp_pending 门控是轮询的
                    # (最多 ~0.5s 后 sender 会自己关 ffmpeg),不等的话两套 ffmpeg
                    # 并抢 NVENC/DXGI,拖慢 first_frame、更容易超客户端协商超时。
                    _t0 = time.monotonic()
                    while sess.tcp_streamer is not None and time.monotonic() - _t0 < 2.0:
                        await asyncio.sleep(0.05)
                    try:
                        transport = await _start_rtp(sess)
                    except Exception:
                        traceback.print_exc()
                        transport = None
                    sess.rtp_pending = False
                    if transport is None:
                        await websocket.send(json.dumps({"type": "rtp_failed", "reason": "no streamer"}))
                        # 采集建不起来(常见于**息屏状态**下连上来)。没有任何人重试的话,
                        # 用户唤醒屏幕后必须刷新页面才会出画面 —— 后台重试,成功后补发
                        # screen_resumed,让客户端重建媒体。
                        _wtask = asyncio.create_task(_rtp_wait_capture(sess, websocket))
                        _BACKGROUND_TASKS.add(_wtask)
                        _wtask.add_done_callback(_BACKGROUND_TASKS.discard)
                    else:
                        _task = asyncio.create_task(_rtp_bitrate_loop(sess, transport))
                        _BACKGROUND_TASKS.add(_task)
                        _task.add_done_callback(_BACKGROUND_TASKS.discard)
                        _ktask = asyncio.create_task(_rtp_keyframe_loop(sess, transport))
                        _BACKGROUND_TASKS.add(_ktask)
                        _ktask.add_done_callback(_BACKGROUND_TASKS.discard)
                        # 采集看门狗:安全桌面回来后主动重启采集(见 _rtp_capture_loop)
                        _ctask = asyncio.create_task(_rtp_capture_loop(sess))
                        _BACKGROUND_TASKS.add(_ctask)
                        _ctask.add_done_callback(_BACKGROUND_TASKS.discard)
            elif cmd == "rtp_answer":
                if sess.rtp:
                    await sess.rtp.handle_answer(msg["sdp"], msg.get("sdp_type", "answer"))
                    _gpu_dbg(f"rtp_answer handled, ICE={sess.rtp._pc.iceConnectionState}")
            elif cmd == "rtp_ice":
                if sess.rtp:
                    await sess.rtp.add_ice(msg["candidate"])
            elif cmd == "client_log":
                # 前端上报的低频诊断事件(见 app.js 的 _clog)。写进 gpu_stream_debug
                # 与采集/编码日志同文件同时间戳 —— 偶发故障时这是唯一能分清
                # "服务端没发 offer" / "客户端没答" / "ICE 卡住" 的办法。
                try:
                    _gpu_dbg(f"client[{ip}]: {msg.get('ev', '')} {msg.get('d', '')}")
                except Exception as _e:
                    _swallow('L2486', _e)
            elif cmd == "telemetry":
                # 客户端每 5s 的完整状态快照（带 seq）。结构化落盘后，
                # 偶发故障可以两端时间线直接对齐，不用再靠猜。
                try:
                    telemetry.emit_client(sid, msg)
                except Exception as _e:
                    _swallow('L2493', _e)
            elif cmd == "bitrate_adapt":
                tier = max(0, min(2, int(msg.get("tier", 0))))
                if tier != sess._bitrate_tier:
                    print(f"  bitrate adapt: tier {sess._bitrate_tier} -> {tier}")
                    sess._bitrate_tier = tier
            elif cmd == "request_keyframe":
                if sess.streaming:
                    sess._keyframe_request.set()
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        _audit("WS DISCONNECT", ip)
        # 先把按住的键鼠放掉(刷新/断网时 key_up/mouse_up 永远不会到达)
        try:
            await asyncio.to_thread(_release_held)
        except Exception as _e:
            print(f"  release held error: {_e}")
        _goto(sess, "CLOSED", "disconnect")
        watch_task.cancel()
        sender_task.cancel()
        # 不再持有电源请求，断开时无需释放
        if sess.rtp or getattr(sess, "rtp_ref", None):
            asyncio.ensure_future(_close_rtp(sess))
        try:
            await sender_task
        except asyncio.CancelledError:
            pass
        print(f"WS disconnected: {websocket.remote_address}")


# ── Main ──
def _ensure_firewall():
    """冻结运行时(exe)自建两条入站规则 —— 每次进程只跑一次,失败不影响启动。

    为什么需要:exe 的程序路径不是 venv 的 python.exe,start.bat / daemon 建的
    "按程序放行"规则**覆盖不到它**;而那两条规则只覆盖 venv 的 python。于是把 exe
    拷到干净机器上跑时,Windows 会弹"是否允许",用户点了取消就连不进 8770 ——
    现象是"本机自己能用、手机连不上"。

    为什么必须"按程序放行":RTP/ICE 的入站 UDP 落在协商出的**临时端口**上,
    固定端口规则覆盖不到。

    端口取 config.json(与 start.bat / daemon 同一来源),不硬编码。
    远程地址收紧到 LocalSubnet + Tailscale v4/v6:本机可能有公网 IPv6,`Any` 等于
    对公网开放。需要用别的来源时自行加规则。
    """
    if not getattr(sys, "frozen", False):
        return                      # 源码运行由 start.bat / daemon 负责
    try:
        port = int(_cfg.get("port", 8770))
    except Exception:
        port = 8770
    exe = sys.executable
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$exe='" + exe + "';"
        "$port=" + str(port) + ";"
        "$allow=@('LocalSubnet','100.64.0.0/10','fd7a:115c:a1e0::/48');"
        "foreach($n in @(\"DeskBeamUDP-$port\",'DeskBeamUDP-exe')){"
        "  $e=Get-NetFirewallRule -DisplayName $n -ErrorAction SilentlyContinue;"
        "  if($e){ Set-NetFirewallRule -DisplayName $n -RemoteAddress $allow -ErrorAction SilentlyContinue; continue }"
        "  if($n -like '*-exe'){"
        "    New-NetFirewallRule -DisplayName $n -Direction Inbound -Action Allow -Program $exe -RemoteAddress $allow -Profile Any | Out-Null }"
        "  else {"
        "    New-NetFirewallRule -DisplayName $n -Direction Inbound -Action Allow -Protocol TCP -LocalPort $port -RemoteAddress $allow -Profile Any | Out-Null }"
        "}"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=30)
        print(f"  firewall: ensured inbound rules for TCP {port} and {os.path.basename(exe)}")
    except Exception as e:
        print(f"  firewall: skipped ({e!r})")


def _sweep_stray_ffmpeg():
    """清掉上次运行遗留的、命令行含 ddagrab 的 ffmpeg。

    ddagrab(桌面复制)同一时间只允许一个占用者。一个残留进程就让**所有**新采集
    报 "Device or resource busy"，进而 "no usable H.264 encoder"，画面彻底没有，
    而且每次重试还会再留一个孤儿(实测 4 个把自己锁死，只能手动 taskkill)。
    启动时清一次，把这类事故挡在门口。只杀命令行含 ddagrab 的，不碰别人的 ffmpeg。
    """
    if sys.platform != "win32":
        return
    try:
        import subprocess as _sp
        # 只杀"归属本服务"的：父进程已退出(孤儿)，或父进程也是 python。
        # 别的程序(比如 OBS)同样会用 ddagrab，光看命令行会误杀。
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='ffmpeg.exe'\" | "
              "Where-Object { $_.CommandLine -like '*ddagrab*' } | "
              "ForEach-Object { "
              "  $par = Get-CimInstance Win32_Process -Filter (\"ProcessId=\" + $_.ParentProcessId) -ErrorAction SilentlyContinue; "
              "  ($_.ProcessId.ToString() + ',' + $(if ($par -and $par.Name -notlike 'python*') { 'skip' } else { 'kill' })) "
              "}")
        out = _sp.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                      capture_output=True, text=True, timeout=25).stdout
        killed = 0
        skipped = 0
        for line in out.splitlines():
            line = line.strip()
            if "," not in line:
                continue
            pid_s, action = line.split(",", 1)
            if not pid_s.isdigit():
                continue
            if action.strip() != "kill":
                skipped += 1
                continue
            _sp.run(["taskkill", "/PID", pid_s.strip(), "/F"], capture_output=True, timeout=10)
            killed += 1
        if skipped:
            print(f"  skipped {skipped} ffmpeg process(es) owned by another app")
        if killed:
            print(f"  swept {killed} stray ffmpeg process(es) holding ddagrab")
    except Exception as e:
        print(f"  stray ffmpeg sweep failed: {e!r}")


async def main():
    try:
        telemetry.init(_cfg.get("telemetry", True))
    except Exception as _e:
        _swallow('L2616', _e)
    _ensure_firewall()
    _sweep_stray_ffmpeg()
    global _CERT_FINGERPRINT
    set_process_priority()

    if speech is not None:
        speech.init(_cfg)

    if is_wayland():
        print("WARNING: Wayland session detected — DeskBeam's Linux capture is X11-only")
        print("  (x11grab / xrandr / XTest). XWayland only exposes X11 clients, so a")
        print("  stream would be black or partial instead of failing loudly.")
        print("  Fix: log in to an 'Ubuntu on Xorg' session, or set WaylandEnable=false")
        print("  in /etc/gdm3/custom.conf and reboot. Remote-only mode still works.")

    # RTP 单包上限(config rtp_mtu,默认 1100;0=保持 aiortc 的 1300)。
    # 目的:避免在 Tailscale/WireGuard(内层 MTU 1220)上每个视频包被 IP 分片。
    # 进程级生效,启动时打一次即可(覆盖 RTP 主路径)。
    if apply_packet_mtu is not None:
        try:
            apply_packet_mtu(_cfg.get("rtp_mtu", 1100))
        except Exception as e:
            print(f"  RTP MTU setup failed: {e!r}")

    if not _STREAMING:
        print("Streaming unavailable — running remote-only mode.")
        print("  Install for streaming: pip install av numpy")

    if SSL_CERT.is_file() and SSL_KEY.is_file():
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_context.load_cert_chain(SSL_CERT, SSL_KEY)
        # 自身证书指纹：前端登录后记录，每次访问校验。若连接到的服务器证书
        # 指纹与记录的指纹不同，说明可能被中间人（ARP 欺骗 + 伪证书）劫持。
        # 直接从 PEM 文件解析（不依赖 get_certificate 的版本差异）。
        _CERT_FINGERPRINT = _pem_fingerprint(SSL_CERT)
        proto = "https"
    else:
        ssl_context = None
        _CERT_FINGERPRINT = ""
        proto = "http"

    if not WEB_DIR.is_dir():
        print(f"ERROR: web directory not found: {WEB_DIR}")
        print("  The web/ directory contains the browser UI files and must be present.")
        sys.exit(1)

    asyncio.create_task(_mouse_flush_task())

    # Auto-download ffmpeg in the background if it is missing and a URL is
    # configured (config "ffmpeg_url").  The server starts immediately; the
    # GPU pipeline is selected dynamically once ffmpeg is available.
    _ffmpeg_url = str(_cfg.get("ffmpeg_url", "") or "").strip()
    if _STREAMING and _ffmpeg_url and not _ffmpeg_ready():
        threading.Thread(target=lambda: _ensure_ffmpeg(_ffmpeg_url), daemon=True).start()

    global _server
    # compression=None: permessage-deflate 对已编码的 H.264 帧毫无收益(不可压缩),
    # 却让每帧都过一遍 deflate/inflate —— 服务端白烧 CPU,手机端解压还站在解码
    # 关键路径上。信令 JSON 很小,不值得为此保留压缩。
    _server = await websockets.serve(
        ws_dispatch,
        HOST,
        PORT,
        ssl=ssl_context,
        process_request=http_handler,
        compression=None,
        ping_interval=30,
        ping_timeout=10,
    )
    print(f"Ready.  {proto}://{LAN_IP}:{PORT}")
    await _server.wait_closed()


if __name__ == "__main__":
    _write_pid()
    _kill_old_instances()
    _truncate_log()
    log_fh = _redirect_log()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        traceback.print_exc()
    finally:
        _unlink_pid()
        if log_fh:
            log_fh.close()
