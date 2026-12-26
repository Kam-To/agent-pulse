"""Private, local-only IPC for the observer and cancellable foreground jobs."""
import fcntl
import hashlib
import os
import socket
import stat
from contextlib import contextmanager
from pathlib import Path


def private_dir():
    folder = Path(os.environ.get("AGPULSE_HOME") or "~/.agpulse").expanduser().absolute()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("AGPULSE_HOME 必须是当前用户独占的目录（权限 700）")
    return folder


def endpoint(key=None):
    folder = private_dir()
    name = "observer" if key is None else hashlib.sha256(key.encode()).hexdigest()[:24]
    path = folder / (name + ".sock")
    if len(os.fsencode(path)) > 102:
        raise ValueError("本地套接字路径太长，请设置较短的 AGPULSE_HOME")
    return str(path)


@contextmanager
def listener(key=None):
    path = endpoint(key)
    # A persistent advisory lock prevents races during stale-socket cleanup.
    with open(path + ".lock", "a") as lock, socket.socket(socket.AF_UNIX) as server:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("该会话已有运行任务" if key else "观测服务已启动") from None
        if Path(path).is_socket():
            os.unlink(path)
        server.bind(path)
        try:
            server.listen(16)
            yield server
        finally:
            Path(path).unlink(missing_ok=True)


@contextmanager
def connect(key=None, timeout=5):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(endpoint(key))
        yield sock


@contextmanager
def delivery_lock(key):
    # Shared by send and resume, independent of the cancellable job socket.
    path = private_dir() / (hashlib.sha256(key.encode()).hexdigest() + ".send.lock")
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("该会话已有投递或续聊正在执行") from None
        yield
