"""IO 压力感知与自适应背压（PSI: /proc/pressure/io）

用途：小磁盘 IO 的机器上，大画廊持续写盘会把 IO 队列打满，拖垮整机。
本模块在下载提交新任务前检查系统 IO 压力：
  - 压力高于 high 阈值 → 暂停提交（等待 IO 缓解）
  - 降到 low 阈值以下 → 恢复
  - 高低之间有滞回带，避免反复抖动

读不到 PSI（非 Linux / 容器未挂载 /proc/pressure）时自动降级为"不暂停"，
保证功能不会影响正常下载。
"""

import os
import re
import time

PSI_PATH = "/proc/pressure/io"

# 默认阈值（some avg10 百分比）：超过 high 暂停，降到 low 以下恢复
DEFAULT_HIGH = 40.0
DEFAULT_LOW = 15.0
CHECK_INTERVAL = 2.0       # 暂停期间每 2 秒复查一次
MAX_PAUSE_SEC = 30 * 60    # 连续暂停超过 30 分钟自动放弃（防永久挂起）


class IOGuard:
    def __init__(self, high=DEFAULT_HIGH, low=DEFAULT_LOW, enabled=True,
                 check_interval=CHECK_INTERVAL, max_pause=MAX_PAUSE_SEC,
                 on_pause=None, on_event=None):
        self.high = float(high)
        self.low = float(low)
        self.enabled = enabled
        self.check_interval = float(check_interval)
        self.max_pause = float(max_pause)
        self.on_pause = on_pause      # 暂停期间的回调（用于看门狗打卡）
        self.on_event = on_event      # (paused: bool, psi: float|None) 状态变化回调
        self._paused = False
        self._pause_start = 0.0
        self._unavailable = False
        self._last_psi = None

    @staticmethod
    def read_psi():
        """读取 some avg10；返回 None 表示不可用"""
        try:
            with open(PSI_PATH, "r", encoding="utf-8") as f:
                line = f.readline()
            m = re.search(r"some\s+avg10=([\d.]+)", line)
            return float(m.group(1)) if m else None
        except (OSError, ValueError, AttributeError):
            return None

    @property
    def psi(self):
        return self._last_psi

    def wait_if_needed(self, cancel=None):
        """检查 IO 压力，必要时阻塞等待。返回 True=可继续，抛异常=放弃。"""
        if not self.enabled or self._unavailable:
            return True
        psi = self.read_psi()
        if psi is None:
            # PSI 不可读：只提示一次，之后降级为不暂停
            if not self._unavailable:
                self._unavailable = True
                if self.on_event:
                    self.on_event(False, None)
            return True
        self._last_psi = psi

        if psi >= self.high:
            if not self._paused:
                self._paused = True
                self._pause_start = time.time()
                if self.on_event:
                    self.on_event(True, psi)
            # 等待 IO 缓解（带取消 + 超时保护）
            while True:
                if cancel and cancel():
                    raise InterruptedError("用户取消（IO 背压等待中）")
                if self.on_pause:
                    self.on_pause()  # 打卡，避免看门狗误判卡死
                time.sleep(self.check_interval)
                if cancel and cancel():
                    raise InterruptedError("用户取消（IO 背压等待中）")
                now_psi = self.read_psi()
                if now_psi is not None:
                    self._last_psi = now_psi
                if self.on_pause:
                    self.on_pause()
                if now_psi is None or now_psi <= self.low:
                    break  # 缓解或读不到 → 恢复
                if time.time() - self._pause_start > self.max_pause:
                    raise TimeoutError(
                        f"IO 压力持续过高超过 {int(self.max_pause/60)} 分钟（PSI={now_psi:.1f}%），已自动停止"
                    )
            self._paused = False
            if self.on_event:
                self.on_event(False, self._last_psi)
        return True

    def status(self):
        return {"paused": self._paused, "psi": self._last_psi,
                "available": not self._unavailable}
