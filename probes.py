"""探测契约:每个"事实" = 值 + 置信度 + 来源 + 时间戳,权威顺序显式写死。

## 为什么

过去这些判断都是"一个布尔":

```
sess.secure_paused = is_secure_desktop()      # 谁说的？多久之前的？多可信？
```

于是出现了这个月的绝大多数故障 —— 一个探测给出**过期或片面**的答案，布尔被置上，
**没有任何东西回头复核**，级联到底。典型：High 完整性的服务进程调
`OpenInputDesktop` 被拒（时好时坏），判定"安全桌面"；而同一秒内 `produced`
还在涨（安全桌面下不可能出帧）。两个来源矛盾，但代码里没有"谁更权威"的概念，
于是客户端一直停在"已暂停"。

## 契约

* `Fact` 是不可变的：`value / confidence / source / at / detail`
* `at` 是 `time.monotonic()`，`fresh(max_age)` 判过期
* **过期的事实一律作废**（返回 `None`），不允许悄悄沿用
* 决议函数 `resolve()`：**取置信度最高的新鲜事实**；全都过期时返回
  `UNKNOWN`（`value=False, confidence=0, source='timeout'`）—— 由调用方决定
  保守还是放行，而不是替它猜

## 权威顺序（写死在这里，可单测）

| 事实 | 来源 | 置信度 | 理由 |
|:---|:---|:---|:---|
| 桌面是否安全 | `frames`（produced 在涨）| 0.99 | 安全桌面下 ddagrab 抓不到任何东西，出帧就不可能安全 |
| | `process`（consent.exe/LogonUI.exe）| 0.90 | 权威进程存在性，不受完整性影响 |
| | `desktop_name`（OpenInputDesktop）| 0.60 | High 完整性下会误判，所以权重最低 |
| | `timeout` | 0.00 | 全都过期 |
| 采集是否活着 | `produced_delta` | 0.99 | 计数器在涨就是活的 |
| | `process`（进程存在）| 0.80 | 可能是僵死的（fps=0） |
| | `no_frame`（5s 无帧）| 0.70 | GPUStreamer.alive 的判据 |
"""
import time
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Fact:
    value: bool
    confidence: float
    source: str
    at: float
    detail: str = ""

    def fresh(self, max_age=1.5):
        return (time.monotonic() - self.at) <= max_age

    def as_dict(self):
        return {"v": self.value, "c": round(self.confidence, 2),
                "src": self.source, "age": round(time.monotonic() - self.at, 2),
                "d": self.detail}


UNKNOWN = Fact(value=False, confidence=0.0, source="timeout", at=0.0,
               detail="no fresh fact")


def resolve(*facts, max_age=1.5):
    """取置信度最高的**新鲜**事实。全过期 → UNKNOWN。

    注意：`UNKNOWN.value` 是 False 但 `confidence` 是 0 —— 调用方看到
    `confidence == 0` 就知道"没人知道"，应该保守处理（比如继续当安全桌面、
    或者触发一次重新探测），而不是把 False 当成"确定不安全"。
    """
    best = None
    for f in facts:
        if f is None or not f.fresh(max_age):
            continue
        if best is None or f.confidence > best.confidence:
            best = f
    return best or UNKNOWN


# ── 生产者：都返回 Fact，不返回裸布尔 ──────────────────────────────────────

def frames_flowing(produced_a, produced_b, window_s, *,
                   source="frames", confidence=0.99):
    """两次采样之间 produced 是否增长 → 采集在出帧。

    `window_s` 必须 > 0；两次采样由调用方负责（这里不做 I/O）。
    """
    if produced_a is None or produced_b is None or window_s <= 0:
        return None
    grew = produced_b > produced_a
    rate = (produced_b - produced_a) / window_s
    return Fact(value=grew, confidence=confidence, source=source, at=time.monotonic(),
                detail=f"produced {produced_a}->{produced_b} ({rate:.1f}/s)")


def desktop_from_frames(produced_a, produced_b, window_s):
    """帧在涨 ⇒ 桌面**不**安全（安全桌面下 ddagrab 抓不到任何东西）。

    **没出帧不等于安全桌面**：也可能是息屏、采集正在重启、客户端刚连上还没起流。
    这些情况下这条事实**没有证据**，必须返回 None 让上层继续问别的来源 ——
    这正是过去把"无帧"当成"安全桌面"进而锁死的那条 bug（2026-11-07 实measured）。
    """
    f = frames_flowing(produced_a, produced_b, window_s)
    if f is None or not f.value:
        return None
    return replace(f, value=False, source="frames",
                   detail="frames flowing -> not secure: " + f.detail)


def uac_process():
    """consent.exe / LogonUI.exe 存在 ⇒ 安全桌面。权威，不受完整性影响。"""
    try:
        import platform_api
        running = platform_api._uac_or_lockscreen_running()
    except Exception:
        return None
    return Fact(value=bool(running), confidence=0.90, source="process",
                at=time.monotonic(),
                detail="consent/LogonUI running" if running else "no UAC host")


def desktop_name():
    """OpenInputDesktop 的名字。High 完整性下会误判 → 置信度只有 0.6。"""
    try:
        import platform_api
        name, err = platform_api._input_desktop_state()
    except Exception:
        return None
    if name is None:
        return Fact(value=True, confidence=0.60, source="desktop_name",
                    at=time.monotonic(), detail=f"open failed err={err}")
    return Fact(value=(name != "Default"), confidence=0.60, source="desktop_name",
                at=time.monotonic(), detail=f"name={name}")


def streamer_process(streamer):
    """ffmpeg 进程还在（但不代表在出帧）。"""
    if streamer is None:
        return Fact(value=False, confidence=0.80, source="process",
                    at=time.monotonic(), detail="no streamer")
    try:
        rc = streamer._proc.poll() if getattr(streamer, "_proc", None) else None
    except Exception:
        rc = None
    return Fact(value=(rc is None), confidence=0.80, source="process",
                at=time.monotonic(), detail=f"rc={rc}")


def no_frame_recent(streamer, threshold_s=5.0):
    """最近一次出帧距今多久（GPUStreamer.alive 的判据）。"""
    if streamer is None:
        return None
    ts = getattr(streamer, "_last_frame_at", None)
    if ts is None:
        return None
    age = time.monotonic() - ts
    return Fact(value=(age <= threshold_s), confidence=0.70, source="no_frame",
                at=time.monotonic(), detail=f"last frame {age:.1f}s ago")


# ── 组合决议（调用方直接用这几个）─────────────────────────────────────────

def desktop_secure(produced_a, produced_b, window_s):
    """桌面是否安全。权威链：帧 > 进程 > 桌面名。"""
    return resolve(
        desktop_from_frames(produced_a, produced_b, window_s),
        uac_process(),
        desktop_name(),
    )


def capture_alive(streamer, produced_a, produced_b, window_s):
    """采集是否活着。权威链：produced 增量 > 进程存在 > 无帧判据。"""
    return resolve(
        frames_flowing(produced_a, produced_b, window_s),
        streamer_process(streamer),
        no_frame_recent(streamer),
    )
