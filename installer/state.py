# SPDX-License-Identifier: BSD-2-Clause-Patent
"""安装事务日志与不可覆盖的备份清单。"""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

MACOS_UPDATE_LOCK_PATH = Path("/private/var/db/opd2404-update/.install.lock")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def stream_sha256(stream):
    """分块计算文件或归档成员的摘要，兼容系统 Python 3.9。"""
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest


def file_sha256(path):
    with Path(path).open("rb") as stream:
        return stream_sha256(stream).hexdigest()


def atomic_write(path, data, *, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if exclusive:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def save_json(path, obj, *, exclusive=False):
    atomic_write(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode(),
                 exclusive=exclusive)


def _lock_stream(stream):
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def work_lock(work):
    """进程退出后由系统释放，避免并发重入同一事务。"""
    work_dir = Path(work)
    work_dir.mkdir(parents=True, exist_ok=True)
    with (work_dir / ".install.lock").open("a+b") as stream:
        _lock_stream(stream)
        yield


def _fallback_update_lock_path() -> Path:
    """非 root 无权写系统更新锁目录时，收敛至固定每用户临时锁路径，不随 --cache-dir 分裂。"""
    base = Path(tempfile.gettempdir())
    uid = os.geteuid() if hasattr(os, "geteuid") else None
    folder = f"opd2404-update-lock-{uid}" if uid is not None else "opd2404-update-lock"
    lock_dir = base / folder
    if lock_dir.is_symlink():
        raise ValueError("回退更新锁目录禁止符号链接")
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if uid is not None:
        st = lock_dir.lstat()
        if st.st_uid != uid:
            raise ValueError("回退更新锁目录属主异常")
        with suppress(OSError):
            os.chmod(lock_dir, 0o700)
    lock_file = lock_dir / ".install.lock"
    if lock_file.is_symlink():
        raise ValueError("回退更新锁文件禁止符号链接")
    return lock_file


def ensure_macos_update_dir(directory: Path) -> None:
    """系统更新锁和运行时共用私有目录，不能依赖调用进程的 umask。"""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = directory.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("系统更新目录禁止符号链接")
    if not hasattr(os, "geteuid"):
        return
    uid = os.geteuid()
    if st.st_uid != uid:
        raise PermissionError(errno.EACCES, "系统更新目录属主异常", str(directory))
    if st.st_mode & stat.S_IWOTH:
        raise ValueError("系统更新目录不能对其他用户开放写权限")
    if stat.S_IMODE(st.st_mode) != 0o700:
        try:
            os.chmod(directory, 0o700, follow_symlinks=False)
        except PermissionError:
            if uid == 0:
                raise


@contextmanager
def macos_update_lock(cache_dir):
    """macOS 启动卷写锁固定收敛至系统锁文件，支持环境变量覆盖与非 root 无权写系统目录时的安全回退。"""
    _ = cache_dir
    override = os.environ.get("OPD2404_INSTALL_LOCK_PATH", "").strip()
    if override:
        target = Path(override)
        if target.is_symlink() or target.parent.is_symlink():
            raise ValueError("锁文件路径禁止符号链接")
        if target.parent.resolve() == MACOS_UPDATE_LOCK_PATH.parent:
            ensure_macos_update_dir(target.parent)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
        stream = target.open("a+b")
    elif sys.platform == "darwin":
        try:
            if MACOS_UPDATE_LOCK_PATH.is_symlink() or MACOS_UPDATE_LOCK_PATH.parent.is_symlink():
                raise ValueError("系统更新锁路径禁止符号链接")
            ensure_macos_update_dir(MACOS_UPDATE_LOCK_PATH.parent)
            stream = MACOS_UPDATE_LOCK_PATH.open("a+b")
        except OSError as exc:
            if (exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS)
                    or (hasattr(os, "geteuid") and os.geteuid() == 0)):
                raise
            fallback = _fallback_update_lock_path()
            stream = fallback.open("a+b")
    else:
        fallback = _fallback_update_lock_path()
        stream = fallback.open("a+b")
    with stream:
        _lock_stream(stream)
        yield Path(stream.name)


@dataclass
class InstallState:
    operation: str
    serial: str
    disk_guid: str
    planned_gpt_sha256: str
    backup_manifest: str | None
    inputs: dict
    completed_steps: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)

    @classmethod
    def load(cls, work):
        path = Path(work) / "install-state.json"
        if not path.exists():
            return None
        state = cls(**json.loads(path.read_text(encoding="utf-8")))
        if state.operation not in {"install", "update", "restore-android"}:
            raise ValueError("安装日志操作无效")
        return state

    def save(self, work):
        save_json(Path(work) / "install-state.json", asdict(self))

    def step(self, work, name, action):
        if name in self.completed_steps:
            return
        action()
        self.completed_steps.append(name)
        self.save(work)
