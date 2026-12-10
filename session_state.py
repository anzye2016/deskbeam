"""会话状态机：把散落的布尔收敛成一个状态 + 显式转移表。

## 为什么

重构前有 5 个布尔描述同一件事：`running / streaming / rtp_pending /
secure_paused / no_signal`，累计约 30 处读写。它们必须**人工保持一致**，
任何一个过期就会级联出"提示卡死 / 采集不重启 / 画面不出来"这一类故障。
这个月每一例无画面都能回溯到"某个布尔和现实不一致，而没有人复核"。

## 状态

```
IDLE           没有在推流（REMOTE 模式 / 刚连上）
NEGOTIATING    正在建传输（rtp_pending / 冷启动）
STREAMING      在推流
PAUSED_SECURE  安全桌面（UAC / 锁屏）—— 此时采集必然失败，主动暂停
NO_SIGNAL      采集建不起来（息屏 / 没显示器 / 编码器全失败）
RECOVERING     采集死了正在原地重启
CLOSED         会话结束
```

## 派生关系（旧布尔变成只读属性）

| 旧布尔 | 现在 |
|:---|:---|
`sess.streaming` | `state in (STREAMING, PAUSED_SECURE, RECOVERING)` |
`sess.secure_paused` | `state == PAUSED_SECURE` |
`sess.no_signal` | `state == NO_SIGNAL` |
`sess.running` | `state != CLOSED` |

## 严格模式

默认**宽进**：非法转移记一条警告 + 遥测，但仍然执行（生产环境不能因为状态机
判断错就停掉推流）。设 `DESKBEAM_STATE_STRICT=1` 时**拒绝**非法转移 ——
给单测和开发期用，能立刻暴露"某条路径的假设和你以为的不一样"。
"""
import os
import time

STATES = ("IDLE", "NEGOTIATING", "STREAMING", "PAUSED_SECURE",
          "NO_SIGNAL", "RECOVERING", "CLOSED")

# 允许的转移。**故意略宽**：目的是挡住"绝对不该发生"的组合，不是穷举业务流。
ALLOWED = {
    "IDLE":          {"NEGOTIATING", "STREAMING", "NO_SIGNAL", "CLOSED"},
    "NEGOTIATING":   {"STREAMING", "NO_SIGNAL", "IDLE", "CLOSED"},
    "STREAMING":     {"PAUSED_SECURE", "NO_SIGNAL", "RECOVERING", "IDLE", "CLOSED"},
    "PAUSED_SECURE": {"STREAMING", "NEGOTIATING", "RECOVERING", "NO_SIGNAL",
                      "IDLE", "CLOSED"},
    "NO_SIGNAL":     {"NEGOTIATING", "STREAMING", "IDLE", "CLOSED"},
    "RECOVERING":    {"STREAMING", "NO_SIGNAL", "PAUSED_SECURE", "NEGOTIATING",
                      "IDLE", "CLOSED"},
    "CLOSED":        set(),
}

STREAMING_LIKE = ("STREAMING", "PAUSED_SECURE", "RECOVERING")

_STRICT = os.environ.get("DESKBEAM_STATE_STRICT", "").strip() in ("1", "true", "yes")


def strict():
    return _STRICT


def allowed(old, new):
    if new == old:
        return True
    return new in ALLOWED.get(old, set())


def legality(old, new):
    """(ok, 说明)。给日志/遥测用，不抛异常。"""
    if new == old:
        return True, "same"
    if old not in STATES:
        return False, "unknown state %r" % (old,)
    if new not in STATES:
        return False, "unknown state %r" % (new,)
    if new in ALLOWED.get(old, set()):
        return True, "ok"
    return False, "illegal %s -> %s" % (old, new)
