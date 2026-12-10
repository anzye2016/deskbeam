"""结构化遥测:两端写同一份 JSONL,时间线可直接对齐。

## 为什么要有这个

这个项目过去一个月的"偶发"故障（无画面 / 提示卡住 / 误触发）全部是同一形状：
**某个探测给出过期或错误的答案 → 某个布尔被置上 → 没人回头看 → 级联**。
而排查时最痛的环节是**两端日志对不上时间线** —— 服务端只知道"我发了 offer"，
不知道客户端收没收到、ICE 到哪一步、暂停了多久。于是只能反复猜（UAC 那次猜了 8 轮）。

## 设计约束

* **纯观测层**：不改任何行为。读不到、写不进、被禁用 —— 都只是少了数据，绝不
  影响推流。
* **一条记录一行 JSON**：自带 `sid`（会话）/ `src`（srv|cli）/ `seq`（客户端序号，
  用来发现丢包）/ `tm`（单调时钟秒，两端可对齐）/ `wall`（本地时间，人看）。
* **快照优先于描述**：客户端每 5s 发的是**完整状态快照**而不是一句"现在有点卡"，
  这样缺哪一条也能从前后两条推断出来。
* **体积受控**：单文件上限 `MAX_BYTES`，超了就轮转成 `.1` 并重开。
"""
import json
import os
import tempfile
import threading
import time

MAX_BYTES = 8 << 20          # 8 MB
_CFG = {"enabled": True, "file": None}
_lock = threading.Lock()
_fp = None
_written = 0


def _path():
    if _CFG["file"]:
        return _CFG["file"]
    return os.path.join(tempfile.gettempdir(), "deskbeam-telemetry.jsonl")


def init(enabled=True, path=None):
    """在 main() 里调一次。enabled 来自 config 的 `telemetry`（默认 true）。"""
    _CFG["enabled"] = bool(enabled)
    _CFG["file"] = path or None
    if _CFG["enabled"]:
        emit(None, "boot", pid=os.getpid(), ver=os.environ.get("DESKBEAM_VER", ""))


def enabled():
    return _CFG["enabled"]


def _open_locked():
    global _fp, _written
    p = _path()
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    try:
        _written = os.path.getsize(p)
    except OSError:
        _written = 0
    if _written > MAX_BYTES:
        try:
            os.replace(p, p + ".1")
        except OSError:
            pass
        _written = 0
    _fp = open(p, "a", encoding="utf-8", buffering=1)
    return _fp


def emit(sid, kind, **fields):
    """写一条。字段名用短名以省体积，但保留可读含义：
    sid 会话 / src srv|cli / seq 客户端序号 / tm 单调秒 / wall 本地时间
    kind 事件名（snapshot / state / probe / error / cmd …）
    """
    if not _CFG["enabled"]:
        return
    rec = {"wall": time.strftime("%Y-%m-%dT%H:%M:%S"), "tm": round(time.monotonic(), 3),
           "src": "srv", "kind": kind}
    if sid:
        rec["sid"] = sid
    rec.update(fields)
    line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"), default=str)
    with _lock:
        global _fp, _written
        try:
            if _fp is None:
                _open_locked()
            _fp.write(line + "\n")
            _written += len(line) + 1
            if _written > MAX_BYTES:
                try:
                    _fp.close()
                except Exception:
                    pass
                _fp = None
                _open_locked()
        except Exception:
            # 遥测失败绝不能影响服务：关掉自己，别再试。
            _CFG["enabled"] = False


def emit_client(sid, msg):
    """客户端上报的整条消息 → 一行。只挑认识的字段，防止被乱写撑爆。"""
    if not _CFG["enabled"]:
        return
    keep = ("seq", "t", "state", "paused", "noSig", "rtpMode", "frames",
            "frameAge", "pc", "ice", "wsAge", "stall", "fail", "nego", "ver",
            "audio", "src", "jb", "loss", "rtt")
    fields = {k: msg.get(k) for k in keep if k in msg}
    fields["src"] = "cli"
    emit(sid, msg.get("kind") or "snapshot", **fields)
