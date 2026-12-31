# SPDX-License-Identifier: BSD-2-Clause-Patent
# Copyright (c) 2026, UniXNU contributors. All rights reserved.
"""按需读取本地或远端 IPSW。基于 UniXNU/scripts/unixnu/ipsw.py 改编。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import timezone
import email.utils
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from . import _toml as tomllib
from .state import file_sha256, save_json

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
CHUNK = 8 << 20
PREFETCH_BUDGET = 32 << 20
PREFETCH_BLOCK_LARGE = 2 << 20
MAX_RAM_STAGING_MIB = 512
ROOT_COMPONENTS = {"OS": "OS", "SystemOS": "Cryptex1,SystemOS", "App": "Cryptex1,AppOS"}
_NET_UTC_LOCK = threading.Lock()
_NET_UTC_ANCHOR: tuple[float, float] | None = None


def record_http_date_header(date_value: str | None) -> None:
    """从可信 HTTPS/HTTP 响应头记录最新服务器 UTC 与单调时钟锚点。"""
    global _NET_UTC_ANCHOR
    if not date_value:
        return
    try:
        dt = email.utils.parsedate_to_datetime(date_value)
    except (TypeError, ValueError):
        return
    if dt is None:
        return
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    epoch = dt.timestamp()
    if epoch >= 1735689600:
        with _NET_UTC_LOCK:
            _NET_UTC_ANCHOR = (epoch, time.monotonic())


def latest_network_utc() -> int | None:
    """按最近一次网络响应 Date 头与单调时钟推算当前时刻的精确 UTC 秒数。"""
    with _NET_UTC_LOCK:
        anchor = _NET_UTC_ANCHOR
    if anchor is None:
        return None
    base_epoch, base_mono = anchor
    elapsed = max(0.0, time.monotonic() - base_mono)
    return int(base_epoch + elapsed)


def _guard_target(path):
    # 块设备节点通常位于 devtmpfs，数据实际写到设备。
    path = Path(path)
    resolved = path.resolve()
    if resolved.is_block_device():
        return
    for candidate in (path.absolute(), resolved):
        if len(candidate.parts) > 1 and candidate.parts[1].lower() in ("tmp", "run"):
            raise ValueError(f"禁止将根窗口暂存到 /tmp 或 /run，内存预算 {MAX_RAM_STAGING_MIB} MiB")
    if sys.platform.startswith("linux"):
        mounts = {}
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            before, after = line.split(" - ", 1)
            mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), before.split()[4]))
            if resolved.is_relative_to(mount):
                mounts[mount] = after.split()[0]
        if not mounts or mounts[max(mounts, key=lambda p: len(p.parts))] in ("tmpfs", "ramfs"):
            raise ValueError("禁止将根窗口写到 tmpfs 或 ramfs")


class _NoHttpsDowngradeRedirect(urllib.request.HTTPRedirectHandler):
    """强制拒绝 HTTPS 到 HTTP 的重定向降级以及非 HTTP(S) 协议跳转。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_scheme = urllib.parse.urlsplit(req.full_url).scheme.lower()
        new_scheme = urllib.parse.urlsplit(newurl).scheme.lower()
        if new_scheme not in ("http", "https"):
            raise ValueError(f"拒绝重定向至不支持的协议: {newurl}")
        if old_scheme == "https" and new_scheme != "https":
            raise ValueError(f"拒绝从 HTTPS 重定向降级到 {new_scheme.upper()}: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_url_opener(proxy=None):
    if proxy == "direct" or proxy == "":
        # 强制直连：空字典阻止 urllib 自动回退读取环境变量或系统代理
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoHttpsDowngradeRedirect())
    proxies = {"http": proxy, "https": proxy} if proxy else None
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoHttpsDowngradeRedirect())


class RangeFile(io.RawIOBase):
    """只预取当前成员的压缩数据，目录和局部头精确按需读取；直连场景复用 HTTP/1.1 Keep-Alive。"""

    def __init__(self, url, block=256 << 10, retries=6, *, proxy=None, stats=None, timeout=60):
        super().__init__()
        if not 0 < block <= CHUNK or retries < 1:
            raise ValueError("范围块大小或重试次数无效")
        self.url, self.block, self.retries = url, block, retries
        self.proxy = proxy
        self.position = 0
        self.progress = None
        self.opener = build_url_opener(proxy)
        self.stats = {} if stats is None else stats
        self.stats.setdefault("requests", 0)
        self.stats.setdefault("bytes_fetched", 0)
        self._lock = threading.Lock()
        self.timeout = timeout
        self._window = None
        parsed = urllib.parse.urlsplit(url)
        self._use_keepalive = not proxy and parsed.scheme in ("http", "https") and bool(parsed.hostname)
        self._ssl_ctx = ssl.create_default_context()
        self._local = threading.local()
        self._conns = []
        self.size = self._request()

    def _drop_conn(self):
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        self._local.conn_key = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def _get_conn(self, scheme, host, port):
        key = (scheme, host, port)
        conn = getattr(self._local, "conn", None)
        if conn is not None and getattr(self._local, "conn_key", None) == key:
            return conn, True
        self._drop_conn()
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self._ssl_ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
        self._local.conn = conn
        self._local.conn_key = key
        with self._lock:
            self._conns.append(conn)
        return conn, False

    def _request_keepalive(self, method, headers, start=None, end=None, expected=None):
        current_url = self.url
        for _ in range(6):
            parsed = urllib.parse.urlsplit(current_url)
            scheme = parsed.scheme
            host = parsed.hostname
            port = parsed.port or (443 if scheme == "https" else 80)
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            req_headers = {"Host": parsed.netloc, "Connection": "keep-alive", **headers}
            for _reconnect in range(2):
                conn, reused = self._get_conn(scheme, host, port)
                try:
                    conn.request(method, target, headers=req_headers)
                    response = conn.getresponse()
                    status = response.status
                    resp_headers = response.headers
                    if status in (301, 302, 303, 307, 308):
                        response.read()
                        if response.version < 11 or resp_headers.get("Connection", "").lower() == "close":
                            self._drop_conn()
                        break
                    if status >= 400:
                        response.read()
                        if response.version < 11 or resp_headers.get("Connection", "").lower() == "close":
                            self._drop_conn()
                        raise urllib.error.HTTPError(current_url, status, "", resp_headers, None)
                    # 先校验响应头再读取响应体，避免异常响应体阻塞或误抛 IncompleteRead。
                    length = resp_headers.get("Content-Length", "")
                    if not length.isdecimal() or resp_headers.get("Content-Encoding", "identity") != "identity":
                        self._drop_conn()
                        raise ValueError("IPSW 长度或编码无效")
                    if start is None:
                        if status != 200 or int(length) <= 0:
                            self._drop_conn()
                            raise ValueError("无效的 IPSW HEAD 响应")
                        body = b""
                    else:
                        if (status != 206 or resp_headers.get("Content-Range")
                                != f"bytes {start}-{end}/{self.size}" or int(length) != expected):
                            self._drop_conn()
                            raise ValueError("IPSW 必须返回精确的 HTTP 206、Content-Range 和 Content-Length")
                        body = response.read(expected)
                    if response.version < 11 or resp_headers.get("Connection", "").lower() == "close":
                        self._drop_conn()
                    record_http_date_header(resp_headers.get("Date"))
                    return status, resp_headers, body
                except (http.client.RemoteDisconnected, http.client.CannotSendRequest,
                        http.client.BadStatusLine, ConnectionResetError, BrokenPipeError):
                    self._drop_conn()
                    if reused and _reconnect == 0:
                        continue
                    raise
                except urllib.error.HTTPError:
                    raise
                except BaseException:
                    self._drop_conn()
                    raise
            location = resp_headers.get("Location")
            if not location:
                raise urllib.error.HTTPError(current_url, status, "Redirect without Location", resp_headers, None)
            next_url = urllib.parse.urljoin(current_url, location)
            next_scheme = urllib.parse.urlsplit(next_url).scheme.lower()
            if next_scheme not in ("http", "https"):
                raise ValueError(f"拒绝重定向至不支持的协议: {next_url}")
            if scheme.lower() == "https" and next_scheme != "https":
                raise ValueError(f"拒绝从 HTTPS 重定向降级到 {next_scheme.upper()}: {next_url}")
            current_url = next_url
        raise OSError("IPSW 重定向次数过多")

    def close(self):
        with self._lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass
        super().close()

    def _request(self, start=None, end=None):
        headers = {"Accept-Encoding": "identity"}
        if start is not None:
            headers["Range"] = f"bytes={start}-{end}"
        method = "HEAD" if start is None else "GET"
        expected = None if start is None else end - start + 1
        for attempt in range(self.retries):
            with self._lock:
                self.stats["requests"] += 1
            try:
                if self._use_keepalive:
                    status, resp_headers, data = self._request_keepalive(method, headers, start, end, expected)
                else:
                    req = urllib.request.Request(self.url, headers=headers, method=method)
                    with self.opener.open(req, timeout=self.timeout) as response:
                        status = response.status
                        resp_headers = response.headers
                        length = resp_headers.get("Content-Length", "")
                        if not length.isdecimal() or resp_headers.get("Content-Encoding", "identity") != "identity":
                            raise ValueError("IPSW 长度或编码无效")
                        if start is None:
                            if status != 200 or int(length) <= 0:
                                raise ValueError("无效的 IPSW HEAD 响应")
                            data = b""
                        else:
                            if (status != 206 or resp_headers.get("Content-Range")
                                    != f"bytes {start}-{end}/{self.size}" or int(length) != expected):
                                raise ValueError("IPSW 必须返回精确的 HTTP 206、Content-Range 和 Content-Length")
                            data = response.read(expected)
                        record_http_date_header(resp_headers.get("Date"))
                if start is None:
                    return int(resp_headers.get("Content-Length", "0"))
                with self._lock:
                    self.stats["bytes_fetched"] += len(data)
                if len(data) != expected:
                    raise OSError("IPSW 范围响应截断")
                return data
            except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                    if exc.code not in (408, 425, 429) and not 500 <= exc.code < 600:
                        raise
                if attempt + 1 == self.retries:
                    raise
                time.sleep(min(8.0, 0.5 * (2 ** attempt)))

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        if self.closed or whence not in (0, 1, 2):
            raise ValueError("无效的定位请求")
        pos = (0, self.position, self.size)[whence] + offset
        if pos < 0:
            raise OSError("IPSW 偏移为负数")
        self.position = pos
        return pos

    @contextmanager
    def prefetch(self, start, length, workers=16):
        if (not 1 <= workers <= 64 or start < 0 or length < 0 or start + length > self.size
                or self._window is not None):
            raise ValueError("IPSW 预取范围无效")
        pblock = (min(PREFETCH_BLOCK_LARGE, max(self.block, PREFETCH_BUDGET // max(1, workers)))
                  if length >= (4 << 20) else self.block)
        workers = min(workers, max(1, PREFETCH_BUDGET // pblock))
        stop = start + length
        pending = {}
        with ThreadPoolExecutor(workers) as pool:
            def schedule(at):
                if at < stop:
                    pending[at] = pool.submit(self._request, at, min(at + pblock, stop) - 1)

            for i in range(workers):
                schedule(start + i * pblock)
            self._window = (start, stop, workers, pblock, pending, schedule)
            try:
                yield workers
            finally:
                self._window = None
                for future in pending.values():
                    future.cancel()

    def readinto(self, buffer):
        if self.closed:
            raise ValueError("IPSW 已关闭")
        view = memoryview(buffer).cast("B")
        want = min(len(view), self.size - self.position)
        done = 0
        while done < want:
            pos = self.position
            count = min(self.block, want - done)
            if self._window and self._window[0] <= pos < self._window[1]:
                start, stop, workers, pblock, pending, schedule = self._window
                inside = (pos - start) % pblock
                at = pos - inside
                count = min(pblock - inside, want - done, stop - pos)
                if at in pending:
                    data = pending[at].result()
                    view[done:done + count] = memoryview(data)[inside:inside + count]
                    if inside + count == len(data):
                        del pending[at]
                        schedule(at + workers * pblock)
                else:
                    view[done:done + count] = self._request(pos, pos + count - 1)
            else:
                view[done:done + count] = self._request(pos, pos + count - 1)
            done += count
            self.position += count
            if self.progress and self._window and self._window[0] <= pos < self._window[1]:
                self.progress(self.position - self._window[0])
        return done


@dataclass(frozen=True)
class BoardIpswConfig:
    product: str = "Mac17,11"
    version: str = "27.3"
    build: str = "26C62"
    device_class: str = "k114cap"
    chip_id: int = 24656
    board_id: int = 4
    url: str = ""
    sha256: dict = field(default_factory=dict)
    root: dict = field(default_factory=dict)
    prelink: dict = field(default_factory=dict)

    @classmethod
    def load(cls, board_toml=None):
        with Path(board_toml or ROOT / "board.toml").open("rb") as source:
            board = tomllib.load(source)
        ipsw = board.get("ipsw", {})
        fields = ("product", "version", "build", "device_class", "chip_id", "board_id", "url", "sha256")
        return cls(**{k: ipsw[k] for k in fields if k in ipsw}, root=board.get("root", {}),
                   prelink=board.get("kernel", {}).get("prelink", {}))


def _check_digest(actual, expected):
    if expected is not None and actual != expected.lower():
        raise ValueError(f"SHA-256 不匹配，实际为 {actual}")


@contextmanager
def _publish(path):
    """新文件与目标在同一文件系统上，失败时保留已有版本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".partial", delete=False) as tmp:
        partial = Path(tmp.name)
    try:
        yield partial
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def _copy(source, out, expected, size):
    if size < 0:
        raise ValueError("声明字节上限无效")
    digest = hashlib.sha256()
    remaining = size
    while remaining > 0:
        block = source.read(min(CHUNK, remaining))
        if not block:
            break
        if len(block) > remaining:
            block = block[:remaining]
        digest.update(block)
        out.write(block)
        remaining -= len(block)
        del block
    if remaining != 0:
        raise ValueError("IPSW 成员截断")
    if source.read(1):
        raise ValueError("IPSW 成员超出声明长度")
    _check_digest(digest.hexdigest(), expected)
    return digest.hexdigest()


class IpswFetcher:
    def __init__(self, spec=None, *, board_toml=None, cache_dir, proxy=None, jobs=16):
        self.config = BoardIpswConfig.load(board_toml)
        self.spec = str(spec or self.config.url)
        if not self.spec or not 1 <= jobs <= 64:
            raise ValueError("需要 IPSW 路径或网址，并发数范围为 1..64")
        self.remote = self.spec.startswith(("http://", "https://"))
        self.cache_dir = Path(cache_dir)
        self.jobs, self.proxy = jobs, proxy
        self.stats = {"requests": 0, "bytes_fetched": 0}
        self.stream = (RangeFile(self.spec, proxy=proxy, stats=self.stats) if self.remote
                       else Path(self.spec).expanduser().open("rb"))
        try:
            self.zip = zipfile.ZipFile(self.stream)
            if self.zip.getinfo("BuildManifest.plist").file_size > 128 << 20:
                raise ValueError("BuildManifest 过大")
            self.manifest = plistlib.loads(self.zip.read("BuildManifest.plist"))
            self.identity = self._identity()
        except BaseException:
            self.close()
            raise

    def close(self):
        if hasattr(self, "zip"):
            self.zip.close()
        self.stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _identity(self):
        c, manifest = self.config, self.manifest
        if (manifest.get("ProductVersion") != c.version or manifest.get("ProductBuildVersion") != c.build
                or c.product not in manifest.get("SupportedProductTypes", [])):
            raise ValueError("IPSW 产品、版本或构建号与板级配置不符")
        for entry in manifest["BuildIdentities"]:
            info = entry["Info"]
            if info.get("DeviceClass") != c.device_class or info.get("RestoreBehavior") != "Erase":
                continue
            chip, board = entry["ApChipID"], entry["ApBoardID"]
            if ((int(chip, 16) if isinstance(chip, str) else chip) == c.chip_id
                    and (int(board, 16) if isinstance(board, str) else board) == c.board_id):
                return entry
        raise ValueError("IPSW 缺少匹配的 Erase 身份")

    def member(self, component):
        try:
            return self.identity["Manifest"][ROOT_COMPONENTS.get(component, component)]["Info"]["Path"]
        except KeyError:
            raise ValueError(f"IPSW 缺少 {component}") from None

    @contextmanager
    def _source(self, info):
        with self.zip.open(info) as stream:
            window = (self.stream.prefetch(self.stream.tell(), info.compress_size, self.jobs)
                      if self.remote else nullcontext())
            with window:
                yield stream

    def extract_member(self, component, *, expected_sha256=None, progress_cb=None):
        name = self.member(component)
        info = self.zip.getinfo(name)
        filename = name.rsplit("/", 1)[-1]
        if not filename or filename.endswith((".", " ")) or "\\" in filename or ":" in filename:
            raise ValueError("IPSW 成员文件名无效")
        dest = self.cache_dir / filename
        if info.file_size > MAX_RAM_STAGING_MIB << 20:
            _guard_target(dest)
        record = dest.with_name(filename + ".json")
        pin = self.config.sha256.get(filename)
        if pin and expected_sha256 is not None:
            _check_digest(pin.lower(), expected_sha256)
        expected = pin or expected_sha256
        provenance = dict(component=component, member=name, size=info.file_size,
                          crc32=info.CRC, build=self.config.build)
        if dest.is_file() and not dest.is_symlink() and dest.stat().st_size == info.file_size:
            try:
                saved = json.loads(record.read_bytes())
                if not isinstance(saved, dict):
                    saved = {}
            except (OSError, ValueError):
                saved = {}
            if all(saved.get(k) == v for k, v in provenance.items()):
                actual = file_sha256(dest)
                if actual == saved.get("sha256"):
                    _check_digest(actual, expected)
                    if progress_cb:
                        progress_cb(info.file_size, info.file_size)
                    return dest
        total = max(info.compress_size, 1)
        prev_progress = getattr(self.stream, "progress", None)
        if progress_cb and self.remote and hasattr(self.stream, "progress"):
            self.stream.progress = lambda done: progress_cb(min(done, total), total)
        try:
            for attempt in range(3):
                try:
                    with _publish(dest) as partial:
                        with self._source(info) as source, partial.open("wb") as out:
                            digest = _copy(source, out, expected, info.file_size)
                    save_json(record, dict(provenance, sha256=digest))
                    if progress_cb:
                        progress_cb(total, total)
                    return dest
                except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError, urllib.error.URLError) as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        exc.close()
                        if exc.code not in (408, 425, 429) and not 500 <= exc.code < 600:
                            raise
                    elif isinstance(exc, OSError) and not isinstance(exc, (TimeoutError, ConnectionError, ssl.SSLError)):
                        import errno as _errno
                        if exc.errno in (_errno.ENOSPC, _errno.EDQUOT, _errno.EROFS, _errno.EACCES, _errno.EPERM, _errno.EISDIR, _errno.EIO, _errno.EFBIG, _errno.ENAMETOOLONG):
                            raise
                    if not self.remote or attempt == 2:
                        raise
                    time.sleep(1.0 * (2 ** attempt))
        finally:
            if progress_cb and self.remote and hasattr(self.stream, "progress"):
                self.stream.progress = prev_progress

    def extract_to_file_or_window(self, component, target_path, *, offset=0, expected_sha256=None,
                                  decrypt_aea=True, key_file=None):
        """独立文件原子替换，非零偏移或块设备按窗口就地写入。"""
        info = self.zip.getinfo(self.member(component))
        target = Path(target_path)
        if offset < 0 or (target.is_symlink() and not target.is_block_device()):
            raise ValueError("目标偏移或路径无效")
        encrypted = decrypt_aea and info.filename.lower().endswith(".aea")
        if info.file_size > MAX_RAM_STAGING_MIB << 20 or encrypted:
            _guard_target(target)
        pin = self.config.sha256.get(info.filename.rsplit("/", 1)[-1])
        if not encrypted and pin and expected_sha256:
            _check_digest(pin.lower(), expected_sha256)
        window = offset != 0 or target.is_block_device()
        target.parent.mkdir(parents=True, exist_ok=True)
        with nullcontext(target) if window else _publish(target) as path:
            with path.open("r+b" if path.exists() else "w+b") as out:
                out.seek(offset)
                with self._source(info) as source:
                    if encrypted:
                        _decrypt_stream(source, out, info.file_size, pin, expected_sha256, self.proxy, key_file)
                    else:
                        _copy(source, out, pin or expected_sha256, info.file_size)
                out.flush()
                os.fsync(out.fileno())
        return target


def _der(data, at, limit):
    if at + 2 > limit:
        raise ValueError("DER 头被截断")
    tag, size = data[at:at + 2]
    at += 2
    if size & 128:
        count = size & 127
        if not 1 <= count <= 8 or at + count > limit:
            raise ValueError("DER 长度无效")
        size = int.from_bytes(data[at:at + count], "big")
        at += count
    if at + size > limit:
        raise ValueError("DER 内容越界")
    return tag, at, at + size


def unwrap_im4p(data):
    tag, at, end = _der(data, 0, len(data))
    if tag != 0x30 or end != len(data):
        raise ValueError("IM4P 外层无效")
    for index in range(4):
        tag, start, at = _der(data, at, end)
        if (index == 0 and data[start:at] != b"IM4P") or (index == 3 and tag != 4):
            raise ValueError("IM4P 载荷无效")
    return data[start:at]


def _lzvn_sequences(data):
    """逐条返回 (原文字节, 匹配长度, 回溯距离)。末尾的 8 字节是 LZVN 结束指令。"""
    end = len(data) - 8
    if end < 0 or data[end] != 0x06:
        raise ValueError("LZVN 缺少结束指令")
    at = distance = 0
    while at < end:
        op = data[at]
        at += 1
        if op in (0x0E, 0x16):
            continue
        if op >= 0xE0:  # 只有原文，或沿用上一次距离的匹配
            length = op & 15
            if not length:
                length = 16 + data[at]
                at += 1
            literal, match = (length, 0) if op < 0xF0 else (0, length)
        elif 0xA0 <= op < 0xC0:  # 14 位距离，5 位匹配长度
            word = struct.unpack_from("<H", data, at)[0]
            at += 2
            literal = (op >> 3) & 3
            match = 3 + ((op & 7) << 2) + (word & 3)
            distance = word >> 2
        else:
            literal, match, kind = op >> 6, 3 + ((op >> 3) & 7), op & 7
            if 0x70 <= op < 0x80 or op >= 0xD0 or (kind == 6 and not literal):
                raise ValueError("LZVN 指令无效")
            if kind < 6:
                distance = (kind << 8) | data[at]
                at += 1
            elif kind == 7:
                distance = struct.unpack_from("<H", data, at)[0]
                at += 2
            # kind == 6 沿用上一次距离。
        if at + literal > end:
            raise ValueError("LZVN 指令截断")
        yield data[at:at + literal], match, distance
        at += literal


def _lzfse_frequencies(data):
    """bvx2 表按低位优先编码，依次覆盖 L、M、D 和 256 个原文字节。"""
    bits = int.from_bytes(data, "little")
    remaining = len(data) * 8
    frequencies = []
    for _ in range(360):
        if not bits & 1:
            width, value = 2, (bits >> 1) & 1
        elif not bits & 2:
            width, value = 3, 2 + ((bits >> 2) & 1)
        elif not bits & 4:
            width, value = 5, 4 + ((bits >> 3) & 3)
        elif not bits & 8:
            width, value = 8, 8 + ((bits >> 4) & 15)
        else:
            width, value = 14, 24 + ((bits >> 4) & 1023)
        frequencies.append(value)
        bits >>= width
        remaining -= width
    if not 0 <= remaining < 8:
        raise ValueError("LZFSE 压缩频率表长度无效")
    return frequencies


def _fse_table(frequencies, states, extra_bits):
    if sum(frequencies) != states:
        raise ValueError("LZFSE 频率表未归一化")
    table = []
    base = 0
    for frequency, extra in zip(frequencies, extra_bits):
        # 频率 f 对应 f 个连续状态。将序号归一化到 [states, 2*states)，
        # 低位补入下一状态；额外的原始位只参与 L/M/D 数值解码。
        for rank in range(frequency, 2 * frequency):
            shift = states.bit_length() - rank.bit_length()
            table.append((shift + extra, (rank << shift) - states, extra, base))
        base += 1 << extra
    return table


class _FseBits:
    """反向读取小端位流。每个符号至多 23 位，未对齐时也只需读取 4 字节。"""

    def __init__(self, data, tail):
        if not -7 <= tail <= 0 or (tail and not data):
            raise ValueError("LZFSE 位流尾部无效")
        self.position = len(data) * 8 + tail
        self.data = bytes(data) + bytes(4)

    def decode(self, table, state):
        width, delta, extra, base = table[state]
        pos = self.position - width
        if pos < 0:
            raise ValueError("LZFSE 位流截断")
        self.position = pos
        word = struct.unpack_from("<I", self.data, pos >> 3)[0]
        value = (word >> (pos & 7)) & ((1 << width) - 1)
        return delta + (value >> extra), base + (value & ((1 << extra) - 1))


class _LzfseBlock:
    """bvx1 与 bvx2 仅头部和频率表编码不同，共用四路原文和 L/M/D 解码。"""

    def __init__(self, data, at, tables):
        # 块布局见 https://github.com/lzfse/lzfse/blob/master/src/lzfse_internal.h
        if data[at:at + 4] == b"bvx1":
            # 50 字节固定头、360 个 uint16 频率、2 字节对齐填充。
            if at + 772 > len(data):
                raise ValueError("LZFSE v1 头截断")
            size, n_literals, n_matches, literal_bytes, lmd_bytes, literal_tail = struct.unpack_from(
                "<5Ii", data, at + 8)
            self.literal_states = list(struct.unpack_from("<4H", data, at + 32))
            lmd_tail, ls, ms, ds = struct.unpack_from("<i3H", data, at + 40)
            if size != literal_bytes + lmd_bytes:
                raise ValueError("LZFSE v1 载荷长度无效")
            freq = struct.unpack_from("<360H", data, at + 50)
            at += 772
        else:
            if at + 32 > len(data):
                raise ValueError("LZFSE v2 头截断")
            a, b, c = struct.unpack_from("<3Q", data, at + 8)
            size = c & 0xFFFFFFFF
            if not 32 <= size <= 32 + 360 * 14 // 8 or at + size > len(data):
                raise ValueError("LZFSE v2 头长度无效")
            n_literals, literal_bytes, n_matches = (a >> shift & 0xFFFFF for shift in (0, 20, 40))
            lmd_bytes = (b >> 40) & 0xFFFFF
            literal_tail, lmd_tail = ((word >> 60 & 7) - 7 for word in (a, b))
            self.literal_states = [b >> shift & 1023 for shift in (0, 10, 20, 30)]
            ls, ms, ds = (c >> shift & 1023 for shift in (32, 42, 52))
            freq = _lzfse_frequencies(data[at + 32:at + size]) if size > 32 else None
            at += size

        lmd_start = at + literal_bytes
        self.end = lmd_start + lmd_bytes
        # 每个原文字节最多 10 位，每组 L/M/D 最多 14 + 17 + 23 位。
        if (n_literals > 40000 or n_literals % 4 or n_matches > 10000 or self.end > len(data)
                or literal_bytes > (n_literals * 10 + 7) // 8
                or not 8 <= lmd_bytes <= 8 + (n_matches * 54 + 7) // 8):
            raise ValueError("LZFSE 块长度无效")
        if max(self.literal_states) >= 1024 or ls >= 64 or ms >= 64 or ds >= 256:
            raise ValueError("LZFSE 初始状态无效")
        if freq is not None:
            tables = (
                _fse_table(freq[:20], 64, (0,) * 16 + (2, 3, 5, 8)),
                _fse_table(freq[20:40], 64, (0,) * 16 + (3, 5, 8, 11)),
                _fse_table(freq[40:104], 256, (i // 4 for i in range(64))),
                _fse_table(freq[104:], 1024, (0,) * 256),
            )
        if tables is None:
            raise ValueError("LZFSE 首块缺少频率表")
        self.tables = tables
        self.literal_count, self.match_count = n_literals, n_matches
        self.match_states = ls, ms, ds
        self.literals = _FseBits(data[at:lmd_start], literal_tail)
        # L/M/D 流开头的 8 字节是预读填充，不属于有效位。
        self.matches = _FseBits(data[lmd_start + 8:self.end], lmd_tail)

    def __iter__(self):
        lengths, matches, distances, symbols = self.tables
        states = self.literal_states
        literals = bytearray(self.literal_count)
        for i in range(self.literal_count):
            lane = i & 3
            states[lane], literals[i] = self.literals.decode(symbols, states[lane])
        ls, ms, ds = self.match_states
        at = distance = 0
        for _ in range(self.match_count):
            ls, length = self.matches.decode(lengths, ls)
            ms, match = self.matches.decode(matches, ms)
            ds, new_distance = self.matches.decode(distances, ds)
            distance = new_distance or distance
            if at + length > len(literals):
                raise ValueError("LZFSE 原文截断")
            yield literals[at:at + length], match, distance
            at += length
        if len(literals) - at > 3 or self.literals.position or self.matches.position:
            raise ValueError("LZFSE 块存在多余数据")


_DEFAULT_MAX_LZFSE_OUTPUT_BYTES = 512 << 20


def _decode_lzfse(payload, out, *, max_output_bytes=_DEFAULT_MAX_LZFSE_OUTPUT_BYTES):
    """将 Apple LZFSE 流分块写出，只保留跨块回溯所需的历史。"""
    if max_output_bytes is not None and (type(max_output_bytes) is not int or max_output_bytes <= 0):
        raise ValueError("LZFSE 最大输出字节上限无效")
    data = memoryview(payload)
    window = bytearray()
    history = 262139  # D 的最大可编码距离
    tables = None
    total_output = 0
    at = 0
    while True:
        magic = data[at:at + 4]
        if magic == b"bvx$":
            out.write(window)
            return
        if at + 8 > len(data):
            raise ValueError("LZFSE 块头或结束标记截断")
        remaining = struct.unpack_from("<I", data, at + 4)[0]
        if max_output_bytes is not None and total_output + remaining > max_output_bytes:
            raise ValueError("LZFSE 解压输出超过最大字节上限")
        if magic == b"bvx-":
            start = at + 8
            at = start + remaining
            if at > len(data):
                raise ValueError("LZFSE 原文块截断")
            sequences = ((data[i:min(i + CHUNK, at)], 0, 0) for i in range(start, at, CHUNK))
        elif magic == b"bvxn":
            if at + 12 > len(data):
                raise ValueError("LZVN 块头截断")
            start = at + 12
            at = start + struct.unpack_from("<I", data, at + 8)[0]
            if at > len(data):
                raise ValueError("LZVN 块截断")
            sequences = _lzvn_sequences(data[start:at])
        elif magic in (b"bvx1", b"bvx2"):
            sequences = _LzfseBlock(data, at, tables)
            at, tables = sequences.end, sequences.tables
        else:
            raise ValueError("未知 LZFSE 块类型")

        for literals, length, distance in sequences:
            step_bytes = len(literals) + length
            remaining -= step_bytes
            if remaining < 0:
                raise ValueError("LZFSE 超出声明的块长度")
            total_output += step_bytes
            if max_output_bytes is not None and total_output > max_output_bytes:
                raise ValueError("LZFSE 解压输出超过最大字节上限")
            window.extend(literals)
            if length:
                if not 0 < distance <= len(window):
                    raise ValueError("LZFSE 回溯距离无效")
                start = len(window) - distance
                if length <= distance:
                    window.extend(window[start:start + length])
                else:  # 重叠匹配直接流式扩展单一 bytearray，避免产生大临时副本。
                    unit = bytes(window[start:])
                    if len(unit) < 4096 and length > len(unit):
                        unit = unit * min((length + len(unit) - 1) // len(unit), max(1, 4096 // len(unit)))
                    left = length
                    while left > 0:
                        take = min(left, len(unit))
                        window.extend(unit[:take])
                        left -= take
            if len(window) >= CHUNK + history:
                out.write(memoryview(window)[:-history])
                del window[:-history]
        if remaining:
            raise ValueError("LZFSE 解码长度不符")


def decode_kernelcache(im4p_bytes, output_path, *, expected_sha256=None, lzfse_bin=None):
    payload = unwrap_im4p(im4p_bytes)
    dest = Path(output_path)
    macho, fat = b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"
    with _publish(dest) as partial, tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        packed, raw = Path(tmp) / "kernel.lzfse", Path(tmp) / "kernel.fat"
        if payload.startswith((macho, fat)):
            raw.write_bytes(payload)
        elif not lzfse_bin and sys.platform != "darwin" and not shutil.which("lzfse"):
            with raw.open("wb") as out:
                _decode_lzfse(payload, out)
        else:
            packed.write_bytes(payload)
            cmd = [lzfse_bin or "lzfse", "-decode"]
            if not lzfse_bin and sys.platform == "darwin":
                cmd = ["/usr/bin/compression_tool", "-decode", "-a", "lzfse"]
            subprocess.run([*cmd, "-i", packed, "-o", raw], check=True)
        del payload
        with raw.open("rb") as src, partial.open("wb") as out:
            size = raw.stat().st_size
            offset = 0
            if src.read(4) == fat:
                count = int.from_bytes(src.read(4), "big")
                if not 0 < count <= 128 or 8 + 20 * count > size:
                    raise ValueError("内核 FAT 头无效")
                slices = [struct.unpack(">5I", src.read(20)) for _ in range(count)]
                arm = [item for item in slices if item[0] == 0x0100000C]
                if len(arm) != 1 or arm[0][2] + arm[0][3] > size:
                    raise ValueError("内核 FAT 缺少唯一有效的 arm64 切片")
                _, _, offset, size, _ = arm[0]
            src.seek(offset)
            if size < 4 or src.read(4) != macho:
                raise ValueError("内核不是 64 位 Mach-O")
            src.seek(offset)
            while size:
                block = src.read(min(size, CHUNK))
                if not block:
                    raise ValueError("内核切片截断")
                out.write(block)
                size -= len(block)
        _check_digest(file_sha256(partial), expected_sha256)
    return dest


def _proxy_env(proxy):
    env = os.environ.copy()
    if proxy:
        for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
            env[name] = proxy
    return env


def _decrypt_stream(source, out, size, pin, expected, proxy, key_file=None):
    # stdin 管道提供背压，明文从子进程直接写入已定位的磁盘描述符。
    args = ["decrypt", "-", "-o", "-", "--input-size", str(size)]
    if key_file is not None:
        args.extend(["--key-file", str(key_file)])
    if expected is not None:
        args.extend(["--expected-sha256", expected])
    with ThreadPoolExecutor(1) as pool:
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as pipe, os.fdopen(write_fd, "wb") as writer:
            def consume():
                with pipe:
                    subprocess.run([sys.executable, str(TOOLS / "apple_aea.py"), *args],
                                   stdin=pipe, stdout=out, env=_proxy_env(proxy), check=True)
            job = pool.submit(consume)
            try:
                with writer:
                    _copy(source, writer, pin, size)
            finally:
                job.result()


def decrypt_aea_archive(aea_path, output_path, *, proxy=None):
    source, dest = Path(aea_path), Path(output_path)
    if source.stat().st_size > MAX_RAM_STAGING_MIB << 20:
        _guard_target(dest)
    env = _proxy_env(proxy)
    with _publish(dest) as partial:
        if sys.platform == "darwin" and Path("/usr/bin/aea").exists() and shutil.which("ipsw"):
            result = subprocess.run(["ipsw", "fw", "aea", "--key", str(source)], env=env,
                                    capture_output=True, text=True, check=True)
            keys = [s.strip() for s in result.stdout.splitlines() if s.strip().startswith("base64:")]
            if len(keys) != 1:
                raise ValueError("ipsw 没有返回唯一的 AEA 密钥")
            partial.unlink()
            result = subprocess.run(["/usr/bin/aea", "decrypt", "-i", str(source), "-o", str(partial),
                                     "-key-value", keys[0]], env=env, capture_output=True)
            if result.returncode:
                raise ValueError("系统 aea 解密失败")
        else:
            subprocess.run([sys.executable, str(TOOLS / "apple_aea.py"), "decrypt", str(source),
                            "-o", str(partial)], env=env, check=True)
    return dest
