"""POSIX_FADV_DONTNEED 封装：写完文件后让内核尽快回收 page cache 脏页。

背景：小内存机器上下载 1.25GB 图片，脏页在内存堆积后集中 writeback，
会造成 IO 队列饱和、jbd2 D 状态进程、整机卡死。写完每张图立即 DONTNEED，
让内核分批写回并释放缓存，避免脏页洪水。

注意：
- Python 标准库没有 os.posix_fadvise，必须用 ctypes 调 libc
- 仅 Linux 可用；其他平台静默降级
- 默认关闭——调用时机不对反而会强制同步写回、加重阻塞，
  请先在自己的服务器上实测确认不卡再开启
"""

import ctypes
import ctypes.util
import os
import sys

_POSIX_FADV_DONTNEED = 4
_libc = None
_enabled = False


def _load():
    global _libc
    if _libc is not None:
        return _libc
    if not sys.platform.startswith("linux"):
        _libc = False
        return _libc
    name = ctypes.util.find_library("c") or "libc.so.6"
    try:
        lib = ctypes.CDLL(name, use_errno=True)
        lib.posix_fadvise.argtypes = [ctypes.c_int, ctypes.c_longlong,
                                      ctypes.c_longlong, ctypes.c_int]
        lib.posix_fadvise.restype = ctypes.c_int
        _libc = lib
    except Exception:
        _libc = False
    return _libc


def available():
    """当前平台是否支持 fadvise"""
    lib = _load()
    return bool(lib) and lib is not False


def set_enabled(value):
    global _enabled
    _enabled = bool(value) and available()


def is_enabled():
    return _enabled


def dontneed(path):
    """标记文件为不再需要，让内核回收其 page cache。
    静默失败（不支持/文件已删/出错都不影响主流程）。
    """
    if not _enabled:
        return
    lib = _load()
    if not lib or lib is False:
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            lib.posix_fadvise(fd, 0, 0, _POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass
