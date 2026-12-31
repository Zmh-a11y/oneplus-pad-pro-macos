# SPDX-License-Identifier: BSD-2-Clause-Patent
"""从只读 macOS 系统模板初始化 OPD2404 的首次安装 Data 卷。"""

from __future__ import annotations

from contextlib import ExitStack
import datetime
import hashlib
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import uuid

DEFAULT_USER = "pad"
DEFAULT_PASSWORD = "oneplus"
DEFAULT_LANGUAGE = "zh-Hans"
DEFAULT_LOCALE = "zh_CN"
DEFAULT_TIMEZONE = "Asia/Shanghai"
TEMPLATE = "System/Library/Templates/Data"
USER_TEMPLATE = "Library/User Template"
READONLY = ("Library/Apple", "Library/Application Support/Apple", "Library/Documentation", "Library/WebServer")
KEEP = ("private/", "Users/", "Library/Preferences/", "Library/Keychains/")
DESKTOP_DISABLED = ("com.apple.watchdogd", "com.apple.mobileactivationd", "com.apple.prngseedd",
                    "com.apple.security.xprotectd", "com.apple.endpointsecurity.endpointsecurityd",
                    "com.apple.modelcatalogd")
USER_DISABLED = (
    "com.apple.ModelCatalogAgent",
    "com.apple.SoftwareUpdateNotificationManager",
    "com.apple.SafariBookmarksSyncAgent",
    "com.apple.guidedbrowsingd",
    "com.apple.AuthenticationServicesCore.AuthenticationServicesAgent",
    "com.apple.Safari.PasswordBreachAgent",
)
RESERVED_USERS = frozenset((
    "root daemon nobody shared amavisd appowner appserver atsserver calendar clamav cyrusimap devdocs eppc "
    "ftp jabber lp mailman mcxalr mysql postfix qtss sandbox securityagent spotlight sshd teamsserver "
    "tokend unknown windowserver www"
).split())
SKIP_PANES = (
    "Accessibility AdditionalPrivacySettings Appearance AppleID AppStore Biometric Diagnostics "
    "DisplayTone EnableLockdownMode FileVault iCloudDiagnostics iCloudStorage Intelligence Location "
    "OSShowcase Privacy Restore Safety ScreenTime Siri SoftwareUpdate TermsOfAddress TextSize TOS "
    "TouchIDPrompt UnlockWithWatch Wallpaper Welcome"
).split()
OPD2404_KEYBOARD_TYPES = {"14441-8921-0": 40}

DSLOCAL = "private/var/db/dslocal/nodes/Default"
USERS = DSLOCAL + "/users"
STAFF = DSLOCAL + "/groups/staff.plist"
ADMIN = DSLOCAL + "/groups/admin.plist"
DISABLED_DIR = "private/var/db/com.apple.xpc.launchd"
DISABLED = DISABLED_DIR + "/disabled.plist"
DISABLED_USER = DISABLED_DIR + "/disabled.501.plist"
SETUP = "Library/Managed Preferences/com.apple.SetupAssistant.managed.plist"
UPDATE = "Library/Preferences/com.apple.SoftwareUpdate.plist"
KEYBOARD_TYPE = "Library/Preferences/com.apple.keyboardtype.plist"
LOGIN = "Library/Preferences/com.apple.loginwindow.plist"
GLOBAL = "Library/Preferences/.GlobalPreferences.plist"
HITOOLBOX = "Library/Preferences/com.apple.HIToolbox.plist"
ACCESS = "Library/Preferences/com.apple.universalaccess.plist"
DOCK = "Library/Preferences/com.apple.dock.plist"
WALLPAPER = "file:///System/Library/Desktop%20Pictures/Mac%20Blue.heic"
WALLPAPER_INDEX = "Library/Application Support/com.apple.wallpaper/Store/Index.plist"
WIFI_PROFILE_DIR = "private/var/db/opd2404-wifi"
WIFI_PROFILE = WIFI_PROFILE_DIR + "/profile"
SYSTEM_PREFS = "Library/Preferences/SystemConfiguration/preferences.plist"
MIGRATION_UNBLOCK_PLIST = "Library/LaunchDaemons/org.opd2404.migration-unblock.plist"
POWERLOG_UNLOCK_PLIST = "Library/LaunchDaemons/org.opd2404.powerlog-after-unlock.plist"
IMMUTABLE_PATHS = frozenset({SETUP, "private/var/db/.AppleSetupDone"})
SYMLINK = 0o120755
KCPASSWORD_KEY = bytes.fromhex("7d895223d2bcddeaa3b91f")


def format_wifi_profile(ssid, psk=None, security=None):
    """生成受 root:wheel 0600 保护的首启 Wi-Fi 凭据描述；未提供 SSID 时返回 None。"""
    if ssid is None or ssid == "":
        if psk:
            raise ValueError("设置 Wi-Fi 密码时必须同时提供 Wi-Fi 名称")
        return None
    if not isinstance(ssid, str) or any(ch in ssid for ch in ("\0", "\r", "\n")):
        raise ValueError("Wi-Fi 名称不能包含空字符或换行符")
    ssid_bytes = ssid.encode("utf-8")
    if not 1 <= len(ssid_bytes) <= 32:
        raise ValueError("Wi-Fi 名称长度需为 1 至 32 字节")
    psk_str = "" if psk is None else psk
    if not isinstance(psk_str, str) or any(ch in psk_str for ch in ("\0", "\r", "\n")):
        raise ValueError("Wi-Fi 密码不能包含空字符或换行符")
    psk_bytes = psk_str.encode("utf-8")

    sec = (security or "").strip().lower()
    if not sec:
        sec = "wpa2-psk" if psk_bytes else "open"
    if sec not in ("open", "wpa2-psk", "wpa3-sae"):
        raise ValueError("Wi-Fi 安全类型仅支持 open、wpa2-psk 或 wpa3-sae")
    if sec == "open":
        if psk_bytes:
            raise ValueError("开放网络不能设置 Wi-Fi 密码")
        return f"ssid={ssid}\nsecurity=open\n".encode("utf-8")
    if sec == "wpa3-sae":
        if not 8 <= len(psk_bytes) <= 64 or any(b < 0x20 or b == 0x7F for b in psk_bytes):
            raise ValueError("WPA3-SAE 密码长度需为 8 至 64 字节且不含控制字符")
        if len(psk_bytes) == 64 and re.fullmatch(r"[0-9a-fA-F]{64}", psk_str):
            raise ValueError("WPA3-SAE 需提供原始密码而非 64 位十六进制 PMK")
        return f"ssid={ssid}\nsecurity=wpa3-sae\npsk={psk_str}\n".encode("utf-8")
    # wpa2-psk
    if len(psk_bytes) == 64:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", psk_str):
            raise ValueError("64 字节 WPA2 密钥必须为十六进制字符串")
    elif not (8 <= len(psk_bytes) <= 63 and all(0x20 <= b <= 0x7E for b in psk_bytes)):
        raise ValueError("WPA2-PSK 密码需为 8 至 63 个可打印 ASCII 字符或 64 位十六进制密钥")
    return f"ssid={ssid}\nsecurity=wpa2-psk\npsk={psk_str}\n".encode("utf-8")


def normalize_settings(raw=None):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("账户设置必须为字典")
    language = raw.get("language", DEFAULT_LANGUAGE)
    settings = dict(user=DEFAULT_USER, password=DEFAULT_PASSWORD, auto_login=True,
                    accessibility_keyboard=True, skip_setup=True, language=language,
                    locale="en_US" if language == "en" else DEFAULT_LOCALE, time_zone=DEFAULT_TIMEZONE)
    allowed = set(settings) | {"wifi_ssid", "wifi_psk", "wifi_security", "wifi_install_id", "device_serial"}
    if raw.keys() - allowed:
        raise ValueError("未知的账户设置")
    if raw.get("device_serial"):
        settings["device_serial"] = str(raw["device_serial"]).strip()
    wifi_ssid = raw.get("wifi_ssid") or ""
    wifi_psk = raw.get("wifi_psk") or ""
    wifi_security = raw.get("wifi_security") or ""
    format_wifi_profile(wifi_ssid, wifi_psk, wifi_security)
    for k, v in raw.items():
        if k in settings:
            settings[k] = v
    if wifi_ssid:
        settings["wifi_ssid"] = wifi_ssid
        settings["wifi_psk"] = wifi_psk
        settings["wifi_security"] = wifi_security
        install_id = raw.get("wifi_install_id") or secrets.token_hex(16)
        if not isinstance(install_id, str) or not re.fullmatch(r"[a-f0-9]{32}", install_id):
            raise ValueError("无线安装标识无效")
        settings["wifi_install_id"] = install_id
    patterns = {
        "user": r"[a-z_][a-z0-9_-]{0,30}",
        "language": r"[a-z]{2,3}(?:-[A-Z][a-z]{3})?",
        "locale": r"[a-z]{2,3}(?:[-_][A-Z][a-z]{3})?_[A-Z]{2}",
        "time_zone": r"[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)*",
    }
    for key, pattern in patterns.items():
        if not isinstance(settings[key], str) or not re.fullmatch(pattern, settings[key]):
            raise ValueError(f"账户设置 {key} 格式无效")
    if settings["user"].casefold() in RESERVED_USERS or settings["user"].startswith("_"):
        raise ValueError(f"账户名 {settings['user']!r} 为 macOS 系统保留名称，请更换其他用户名")
    password = settings["password"]
    if not isinstance(password, str) or not password or "\0" in password:
        raise ValueError("账户密码不能为空或含有空字符")
    # 与 loginwindow 及软件 AppleKeyStore 的 kMaxSecretBytes 保持一致。
    if len(password.encode("utf-8")) > 1024:
        raise ValueError("用户密码的 UTF-8 编码不能超过 1024 字节")
    # 触控向导的 JSON 用 0/1 表示开关。
    for key in ("auto_login", "accessibility_keyboard", "skip_setup"):
        value = settings[key]
        if type(value) not in (bool, int) or value not in (0, 1):
            raise ValueError(f"账户设置 {key} 必须为布尔值")
        settings[key] = bool(value)
    return settings


def encode_kcpassword(password):
    data = password.encode("utf-8") + b"\0"
    data += bytes(-len(data) % 12)
    return bytes(b ^ KCPASSWORD_KEY[i % len(KCPASSWORD_KEY)] for i, b in enumerate(data))


def _binary(value):
    return plistlib.dumps(value, fmt=plistlib.FMT_BINARY)


def _wallpaper(now):
    image = {"type": "imageFile", "url": {"relative": WALLPAPER}}
    choice = {"Configuration": _binary(image), "Files": [image["url"]], "Provider": "com.apple.wallpaper.choice.image"}
    desktop = {"Content": {"Choices": [choice], "Shuffle": "$null"}, "LastSet": now, "LastUse": now}
    return _binary({"AllSpacesAndDisplays": {"Desktop": desktop, "Type": "individual"}, "Displays": {}, "Spaces": {}})


def _localized(settings):
    base = settings["language"].split("-")[0]
    names = (settings["locale"], base, "English")
    return [name + ".lproj" for name in names]


def _input_sources(language):
    abc = {"InputSourceKind": "Keyboard Layout", "KeyboardLayout ID": 252, "KeyboardLayout Name": "ABC"}
    enabled = [abc]
    if language == "zh-Hans":
        bundle = "com.apple.inputmethod.SCIM"
        enabled.extend([{"Bundle ID": bundle, "InputSourceKind": "Keyboard Input Method"},
                        {"Bundle ID": bundle, "Input Mode": "com.apple.inputmethod.SCIM.ITABC",
                         "InputSourceKind": "Input Mode"}])
    return {"AppleEnabledInputSources": enabled, "AppleSelectedInputSources": [abc],
            "AppleCurrentKeyboardLayoutInputSourceID": "com.apple.keylayout.ABC"}


def generate_seed_entries(settings, originals=None, *, now=None):
    """生成相对路径、内容、权限、属主和属组，合并模板中原有的偏好设置。"""
    settings = normalize_settings(settings)
    originals = originals or {}
    name = settings["user"]
    home = "Users/" + name
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    if now.tzinfo:
        now = now.astimezone(datetime.timezone.utc).replace(tzinfo=None)

    def original(path):
        return plistlib.loads(originals[path]) if path in originals else {}

    def updated(path, values, mode=0o644, uid=0, gid=0):
        return path, _binary(original(path) | values), mode, uid, gid

    for path in originals:
        if path.startswith(USERS + "/") and path.endswith(".plist"):
            account = original(path)
            if (path == f"{USERS}/{name}.plist" or name in account.get("name", [])
                    or any(str(uid) == "501" for uid in account.get("uid", []))):
                raise ValueError("模板中已存在同名账户或 UID 501")

    salt, rounds = os.urandom(32), 100000
    entropy = hashlib.pbkdf2_hmac("sha512", settings["password"].encode(), salt, rounds, 128)
    shadow = _binary({"SALTED-SHA512-PBKDF2": dict(entropy=entropy, iterations=rounds, salt=salt)})
    guid = str(uuid.uuid4()).upper()
    record = dict(name=[name], realname=[name], uid=["501"], gid=["20"], home=["/" + home],
                  shell=["/bin/zsh"], generateduid=[guid], passwd=["********"],
                  authentication_authority=[";ShadowHash;HASHLIST:<SALTED-SHA512-PBKDF2>",
                                            ";DisabledTags;SecureToken"],
                  ShadowHashData=[shadow], _writers_passwd=[name], _writers_realname=[name], _writers_hint=[name])
    yield f"{USERS}/{name}.plist", _binary(record), 0o600, 0, 0
    # 仅格式化新 Data 时随账户写入。旧卷即使已有身份文件也不自动切换钥匙包来源。
    yield "private/var/.unixnu-aks-identity-v1", os.urandom(32), 0o600, 0, 0
    yield "private/var/.unixnu-aks-source-v1", b"opd2404-aks-data-identity-v1".ljust(32, b"\0"), 0o600, 0, 0
    for path, group, gid in ((STAFF, "staff", 20), (ADMIN, "admin", 80)):
        members = original(path) or dict(name=[group], gid=[str(gid)])
        for key, member in (("users", name), ("groupmembers", guid)):
            if member not in members.setdefault(key, []):
                members[key].append(member)
        yield path, _binary(members), 0o600, 0, 0

    yield updated(DISABLED, dict.fromkeys(DESKTOP_DISABLED, True))
    yield updated(DISABLED_USER, dict.fromkeys(USER_DISABLED, True))
    # macOS 27 会重置 AutomaticCheckEnabled=False 并触发更新红点；由 SoftwareUpdateNotificationManager
    # 禁用接管通知徽标抑制，保留 softwareupdated 后台拉取 XProtect 安全数据。
    yield updated(UPDATE, {"AutomaticDownload": False,
                           "AutomaticallyInstallMacOSUpdates": False, "ConfigDataInstall": True,
                           "CriticalUpdateInstall": True})
    types = original(KEYBOARD_TYPE).get("keyboardtype", {}) | OPD2404_KEYBOARD_TYPES
    yield updated(KEYBOARD_TYPE, {"keyboardtype": types})
    wallpaper = _wallpaper(now)
    yield f"{USER_TEMPLATE}/Non_localized/{WALLPAPER_INDEX}", wallpaper, 0o644, 0, 0
    yield f"{home}/{WALLPAPER_INDEX}", wallpaper, 0o600, 501, 20

    if settings["skip_setup"]:
        yield "private/var/db/.AppleSetupDone", b"", 0o444, 0, 0
        yield updated(SETUP, {
            "SkipSetupItems": SKIP_PANES,
            "DidSeeCloudSetup": True,
            "DidSeeSiriSetup": True,
            "DidSeePrivacy": True,
            "DidSeeTouchIDSetup": True,
            "DidSeeAppearanceSetup": True,
            "DidSeeTrueTonePrivacy": True,
            "DidSeeScreenTime": True,
            "DidSeeActivationLock": True,
            "DidSeeApplePaySetup": True,
        }, mode=0o444)
        yield home + "/.skipbuddy", b"", 0o600, 501, 20
        # 升级后账户迁移守护进程挂起超时自救放行：按系统版本隔离标记，仅在确认迁移进程实际启动且连续 45 秒停滞后才恢复。
        migration_script = (
            "ver=$(sw_vers -buildVersion 2>/dev/null || echo unknown); "
            "marker=/private/var/db/.opd2404-migration-unblocked-$ver; "
            "[ -f \"$marker\" ] && exit 0; "
            "seen=0; w=0; while [ \"$w\" -lt 15 ]; do "
            "if pgrep -x 'Setup Assistant' >/dev/null 2>&1 || pgrep -x mbusersetupd >/dev/null 2>&1; then seen=1; break; fi; "
            "sleep 1; w=$((w+1)); done; "
            "if [ \"$seen\" -eq 1 ]; then "
            "i=0; while [ \"$i\" -lt 45 ]; do "
            "pgrep -x 'Setup Assistant' >/dev/null 2>&1 || pgrep -x mbusersetupd >/dev/null 2>&1 || break; "
            "sleep 1; i=$((i+1)); done; "
            "if [ \"$i\" -ge 45 ]; then "
            "touch /private/var/db/.AppleSetupDone 2>/dev/null || true; "
            "pkill -x mbusersetupd 2>/dev/null || true; "
            "pkill -x 'Setup Assistant' 2>/dev/null || true; "
            "fi; touch \"$marker\" 2>/dev/null || true; "
            "fi; "
            "chflags uchg /private/var/db/.AppleSetupDone "
            "'/Library/Managed Preferences/com.apple.SetupAssistant.managed.plist' 2>/dev/null || true"
        )
        migration_daemon = {
            "Label": "org.opd2404.migration-unblock",
            "ProgramArguments": ["/bin/sh", "-c", migration_script],
            "RunAtLoad": True,
            "LaunchOnlyOnce": True,
            "StandardErrorPath": "/private/var/log/opd2404-migration-unblock.log",
        }
        yield MIGRATION_UNBLOCK_PLIST, plistlib.dumps(migration_daemon, fmt=plistlib.FMT_XML), 0o644, 0, 0
        language, locale = settings["language"], settings["locale"]
        region = locale.rsplit("_", 1)[1]
        languages = [f"{language}-{region}"]
        if language.split("-")[0] != "en":
            languages.append("en-" + region)
        preferences = {"AppleLanguages": languages, "AppleLocale": locale}
        yield updated(GLOBAL, preferences)
        user_global = f"{home}/{GLOBAL}"
        base = original(user_global)
        if user_global not in originals:
            for folder in _localized(settings):
                key = f"{USER_TEMPLATE}/{folder}/{GLOBAL}"
                if key in originals:
                    base = original(key)
                    break
        user_prefs = dict(preferences)
        if language == "zh-Hans":
            # 简体中文默认关闭 Caps Lock 切换中英文输入法，保持标准大小写锁定体验
            user_prefs["TISRomanSwitchState"] = 0
            yield updated(f"{home}/Library/Preferences/com.apple.inputmethod.SCIM.plist",
                          {"UseCapsLockSwitchToRomanMode": False}, 0o600, 501, 20)
        yield user_global, _binary(base | user_prefs), 0o600, 501, 20
        yield updated(f"{home}/{HITOOLBOX}", _input_sources(language), 0o600, 501, 20)
        zone = "/var/db/timezone/zoneinfo/" + settings["time_zone"]
        yield "private/etc/localtime", zone.encode(), SYMLINK, 0, 0

    login = original(LOGIN)
    if settings["auto_login"]:
        login["autoLoginUser"] = name
        yield "private/etc/kcpassword", encode_kcpassword(settings["password"]), 0o600, 0, 0
        # 自动登录时 PerfPowerServices 常在 keybag 解锁前启动并停留在 lite 模式，
        # 等待控制台会话出现后重启一次以确保正常打开 CurrentPowerlog.PLSQL。
        powerlog_command = (
            'while :; do\n'
            '    /usr/bin/who 2>/dev/null | /usr/bin/grep -q " console" && break\n'
            '    /bin/sleep 2\n'
            'done\n'
            'for attempt in 1 2 3; do\n'
            '    /bin/sleep 3\n'
            '    pid=$(/usr/bin/pgrep -x PerfPowerServices)\n'
            '    if [ -n "$pid" ] && /usr/sbin/lsof -p "$pid" 2>/dev/null | '
            '/usr/bin/grep -q "CurrentPowerlog.PLSQL"; then\n'
            '        exit 0\n'
            '    fi\n'
            '    [ -n "$pid" ] && /bin/kill "$pid"\n'
            '    /bin/sleep 5\n'
            'done\n'
            'exit 0'
        )
        powerlog_daemon = {
            "Label": "org.opd2404.powerlog-after-unlock",
            "RunAtLoad": True,
            "ProgramArguments": ["/bin/sh", "-c", powerlog_command],
        }
        yield POWERLOG_UNLOCK_PLIST, plistlib.dumps(powerlog_daemon, fmt=plistlib.FMT_XML), 0o644, 0, 0
    else:
        login.pop("autoLoginUser", None)
    if settings["accessibility_keyboard"]:
        keyboard = {"virtualKeyboardOnOff": True, "AssistiveControlType": 2}
        login["accessibilitySettings"] = login.get("accessibilitySettings", {}) | keyboard
        yield updated(f"{home}/{ACCESS}", dict(keyboard, virtualKeyboardEnabledByAccessibility=True), 0o600, 501, 20)
    # 官方磁吸键盘在蓝牙模式下也提供三指 Mission Control / App Exposé / 桌面 / 启动台手势；
    # Dock 默认未开启这些开关，导致三指下滑与左右滑动无响应（上滑仍由系统处理）。
    # 为新装 macOS 的默认账户预置开关，避免出现“上滑可用、其他方向无效”。
    yield updated(f"{home}/{DOCK}", {
        "showMissionControlGestureEnabled": True,
        "showAppExposeGestureEnabled": True,
        "showDesktopGestureEnabled": True,
        "showLaunchpadGestureEnabled": True,
    }, 0o600, 501, 20)
    if login or LOGIN in originals:
        yield LOGIN, _binary(login), 0o644, 0, 0

    # 局域网电脑名去重：基于设备序列号或账户 GUID 派生 4 位后缀，防止多台平板在 mDNS/Bonjour 下冲突。
    suffix_seed = settings.get("device_serial") or guid
    host_suffix = hashlib.sha256(suffix_seed.encode("utf-8")).hexdigest()[:4].upper()
    local_host = f"OnePlus-Pad-Pro-{host_suffix}"
    computer_name = f"OnePlus Pad Pro ({host_suffix})"
    sys_prefs = original(SYSTEM_PREFS)
    sys_sec = dict(sys_prefs.get("System") or {})
    sys_inner = dict(sys_sec.get("System") or {})
    sys_inner["ComputerName"] = computer_name
    sys_inner["ComputerNameEncoding"] = 0
    sys_inner["HostName"] = local_host
    net_inner = dict(sys_sec.get("Network") or {})
    hostnames = dict(net_inner.get("HostNames") or {})
    hostnames["LocalHostName"] = local_host
    net_inner["HostNames"] = hostnames
    sys_sec["System"] = sys_inner
    sys_sec["Network"] = net_inner
    sys_prefs["System"] = sys_sec
    yield SYSTEM_PREFS, plistlib.dumps(sys_prefs, fmt=plistlib.FMT_XML), 0o644, 0, 0

    wifi_blob = format_wifi_profile(
        settings.get("wifi_ssid", ""),
        settings.get("wifi_psk", ""),
        settings.get("wifi_security", ""),
    )
    if wifi_blob is not None:
        yield WIFI_PROFILE_DIR + "/install-id", (settings["wifi_install_id"] + "\n").encode("ascii"), 0o600, 0, 0
        yield WIFI_PROFILE, wifi_blob, 0o600, 0, 0


def _ownership(requested):
    return os.name == "posix" and os.geteuid() == 0 and requested is not False


def _symlink(target, path, *, directory=False):
    try:
        path.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        # 未启用开发者模式的 Windows 主机只能预览链接内容，保留原有目录和文件。
        if getattr(exc, "winerror", None) != 1314:
            raise
        return False
    return True


def _metadata(source, target, info, ownership, owner):
    if ownership:
        uid, gid = owner or (info.st_uid, info.st_gid)
        os.chown(target, uid, gid, follow_symlinks=False)
    if not stat.S_ISLNK(info.st_mode):
        target.chmod(stat.S_IMODE(info.st_mode))
    if ownership and hasattr(os, "listxattr"):
        attrs = os.listxattr(source, follow_symlinks=False)
        # APFS 已返回解压后的逻辑字节，不能再复制相应的压缩数据流。
        compressed = "osx.com.apple.decmpfs" in attrs
        for key in attrs:
            if key == "osx.com.apple.decmpfs" or (compressed and key == "osx.com.apple.ResourceFork"):
                continue
            data = os.getxattr(source, key, follow_symlinks=False)
            os.setxattr(target, key, data, follow_symlinks=False)
    if os.name == "posix":
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns), follow_symlinks=False)


def copy_tree(source, target, seen=None, *, replace_files=False, apply_ownership=None, owner=None):
    """复制 Data 或家目录模板，保留模板中的硬链接、符号链接和元数据。"""
    source, target = Path(source), Path(target)
    if source.is_symlink() or target.is_symlink():
        raise ValueError("模板目录或目标目录为符号链接")
    seen = {} if seen is None else seen
    ownership = _ownership(apply_ownership)
    target.mkdir(parents=True, exist_ok=True)
    for child in source.iterdir():
        output = target / child.name
        info = child.lstat()
        if stat.S_ISDIR(info.st_mode):
            copy_tree(child, output, seen, replace_files=replace_files, apply_ownership=ownership, owner=owner)
            continue
        if replace_files:
            output.unlink(missing_ok=True)
        if stat.S_ISLNK(info.st_mode):
            link = os.readlink(child)
            if not _symlink(link, output):
                output.write_bytes(os.fsencode(link))
        elif stat.S_ISREG(info.st_mode):
            identity = info.st_dev, info.st_ino
            if info.st_nlink > 1 and identity in seen:
                os.link(seen[identity], output)
            else:
                with child.open("rb") as src, output.open("xb") as dest:
                    shutil.copyfileobj(src, dest, 1 << 20)
                if info.st_nlink > 1:
                    seen[identity] = output
        elif stat.S_ISFIFO(info.st_mode) and hasattr(os, "mkfifo"):
            os.mkfifo(output, stat.S_IMODE(info.st_mode))
        else:
            raise ValueError(f"模板文件类型无效 {child}")
        _metadata(child, output, info, ownership, owner)
    _metadata(source, target, source.lstat(), ownership, owner)


def _checked_path(root, relative):
    """禁止通过模板中的父级链接把文件写到卷外。"""
    path = root / relative
    if not path.is_relative_to(root) or ".." in path.parts:
        raise ValueError(f"模板路径越界 {relative}")
    for parent in path.relative_to(root).parents:
        if (root / parent).is_symlink():
            raise ValueError(f"模板路径含父级链接 {relative}")
    return path


def apply_links(mount, *, apply_ownership=None):
    mount = Path(mount)
    ownership = _ownership(apply_ownership)

    def link(path, relative, directory=False):
        info = path.lstat()
        candidate = path.with_name(".seed-" + uuid.uuid4().hex)
        if not _symlink(f"/{TEMPLATE}/{relative}", candidate, directory=directory):
            return False
        if ownership:
            os.chown(candidate, info.st_uid, info.st_gid, follow_symlinks=False)
        if directory:
            shutil.rmtree(path)
        candidate.replace(path)
        return True

    # 签名目录整体链接，避免包内文件链接指向包外导致签名验证失败。
    for relative in READONLY:
        path = _checked_path(mount, relative)
        if not path.is_symlink() and path.is_dir():
            link(path, relative, True)
    kept = linked = 0
    for current, dirs, files in os.walk(mount):
        directory = Path(current)
        dirs[:] = [d for d in dirs if not (directory / d).is_symlink()]
        for name in files:
            path = directory / name
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            relative = path.relative_to(mount).as_posix()
            if relative.startswith(KEEP) or not link(path, relative):
                kept += 1
            else:
                linked += 1
    return kept, linked


def _make_parents(root, path, home, ownership):
    wifi_dir = root / WIFI_PROFILE_DIR
    for parent in reversed(path.relative_to(root).parents):
        folder = root / parent
        if folder.exists():
            continue
        folder.mkdir()
        user = folder.is_relative_to(home)
        private_root = (folder == wifi_dir)
        folder.chmod(0o700 if (user or private_root) else 0o755)
        if ownership:
            os.chown(folder, 501 if user else 0, 20 if user else 0)


def _home_permissions(template, home):
    home.chmod(0o750)
    for name in ("Desktop", "Documents", "Downloads", "Library", "Movies", "Music", "Pictures"):
        folder = home / name
        if not folder.is_symlink() and folder.is_dir():
            folder.chmod(0o700)
    permissions = template / "__permissions.plist"
    if permissions.is_file():
        for entry in plistlib.loads(permissions.read_bytes()):
            if entry.get("Command") == "CHMOD":
                for relative in entry.get("Paths", []):
                    path = _checked_path(home, relative.lstrip("/"))
                    if not path.is_symlink() and path.exists():
                        path.chmod(int(entry["Argument"], 8))


def seed_mounted_data(data_mount, os_mount, settings=None, *, apply_ownership=None):
    settings = normalize_settings(settings)
    data = Path(data_mount)
    template = Path(os_mount) / TEMPLATE
    ownership = _ownership(apply_ownership)
    copy_tree(template, data, apply_ownership=ownership)
    home = _checked_path(data, "Users/" + settings["user"])
    if home.is_symlink() or home.exists():
        raise ValueError("模板已包含目标家目录")
    _make_parents(data, home, home, ownership)
    home.mkdir()
    if ownership:
        os.chown(home, 501, 20)
    user_template = template / USER_TEMPLATE
    localized = next((name for name in _localized(settings) if (user_template / name).is_dir()), None)
    for part in ("Non_localized", localized):
        if part and (user_template / part).is_dir():
            copy_tree(user_template / part, home, replace_files=True, apply_ownership=ownership, owner=(501, 20))

    # 链接替换前只读取需要合并的记录，避免在 Linux 上解析指向 macOS 的绝对链接。
    paths = [STAFF, ADMIN, DISABLED, DISABLED_USER, LOGIN, KEYBOARD_TYPE, SETUP, UPDATE, GLOBAL, SYSTEM_PREFS]
    scim_pref = "Library/Preferences/com.apple.inputmethod.SCIM.plist"
    paths.extend(f"Users/{settings['user']}/{name}" for name in (GLOBAL, HITOOLBOX, ACCESS, DOCK, scim_pref))
    paths.extend(p.relative_to(data).as_posix() for p in _checked_path(data, USERS).glob("*.plist"))
    originals = {}
    for relative in paths:
        path = _checked_path(data, relative)
        if not path.is_symlink() and path.is_file():
            originals[relative] = path.read_bytes()
    apply_links(data, apply_ownership=ownership)
    if not settings["auto_login"]:
        _checked_path(data, "private/etc/kcpassword").unlink(missing_ok=True)
        _checked_path(data, POWERLOG_UNLOCK_PLIST).unlink(missing_ok=True)
    for relative, content, mode, uid, gid in generate_seed_entries(settings, originals):
        path = _checked_path(data, relative)
        _make_parents(data, path, home, ownership)
        path.unlink(missing_ok=True)
        if mode == SYMLINK:
            if not _symlink(content.decode(), path):
                path.write_bytes(content)
        else:
            with path.open("xb") as stream:
                stream.write(content)
            path.chmod(mode)
        if ownership:
            os.chown(path, uid, gid, follow_symlinks=False)
        if relative in IMMUTABLE_PATHS and ownership and hasattr(os, "chflags") and hasattr(stat, "UF_IMMUTABLE"):
            try:
                os.chflags(path, stat.UF_IMMUTABLE)
            except OSError:
                pass
    _home_permissions(user_template, home)


def _run(*args):
    subprocess.run(args, check=True, stdin=subprocess.DEVNULL)


def format_and_seed_data(os_device, target_device, settings=None, *, runner=None, run_dir=None):
    settings = normalize_settings(settings)
    run = runner or _run
    source, target = Path(os_device), Path(target_device)
    if source.resolve() == target.resolve() or (source.exists() and target.exists() and source.samefile(target)):
        raise ValueError("系统卷和 Data 卷必须分离")
    run("mkapfs", "-L", "Data", "-u", str(uuid.uuid4()), target_device)
    # 卸载失败时只尝试删除空挂载点，避免递归清理仍挂载的卷。
    with ExitStack() as stack:
        work = Path(tempfile.mkdtemp(dir=run_dir))
        stack.callback(work.rmdir)
        system, data = work / "os", work / "data"
        for device, mount, options in ((os_device, system, "ro,cknodes"), (target_device, data, "readwrite,cknodes")):
            mount.mkdir()
            stack.callback(mount.rmdir)
            if Path(device).is_file():
                options = "loop," + options
            run("mount", "-t", "apfs", "-o", options, device, mount)
            stack.callback(run, "umount", mount)
        seed_mounted_data(data, system, settings)
    run("apfsck", target_device)
