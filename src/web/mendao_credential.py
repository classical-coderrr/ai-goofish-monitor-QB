"""读取当前 Windows 用户保存的得物查询凭证，不写入仓库或日志。"""

import ctypes
import json
import os
import sys
from ctypes import wintypes
from pathlib import Path


_ENTROPY = b"mendao-commerce-eco-session-v1"
_ALLOWED_HEADERS = {
    "authorization": "Authorization",
    "version": "version",
    "sk": "SK",
    "ltk": "ltk",
    "x-auth-token": "x-auth-token",
}


class CredentialReadError(Exception):
    def __init__(self, reason: str, message: str, checked_paths: tuple[str, ...] = (), probes: tuple[str, ...] = ()):
        super().__init__(message)
        self.reason = reason
        self.checked_paths = checked_paths
        self.probes = probes


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _profile_root_from_token() -> Path | None:
    """通过进程账号 SID 定位真实用户资料目录，不依赖启动环境变量。"""
    if sys.platform != "win32":
        return None
    import winreg

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        return None
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)):
            return None
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        sid_string = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(sid_string)):
            return None
        try:
            sid = ctypes.wstring_at(sid_string.value)
        finally:
            kernel32.LocalFree(sid_string)
        key_path = rf"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\{sid}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
            profile, _ = winreg.QueryValueEx(key, "ProfileImagePath")
        return Path(os.path.expandvars(profile)) if profile else None
    except (OSError, ValueError):
        return None
    finally:
        kernel32.CloseHandle(token)


def _credential_paths() -> list[Path]:
    configured = os.getenv("MENDAO_CREDENTIAL_PATH", "").strip()
    if configured:
        path = Path(configured)
        if not path.is_absolute() or path.suffix.lower() != ".dpapi":
            raise CredentialReadError("invalid_path_config", "MENDAO_CREDENTIAL_PATH 必须是 .dpapi 文件的绝对路径。")
        return [path]
    roots = []
    try:
        profile = _profile_root_from_token()
    except (OSError, AttributeError):
        profile = None
    if profile:
        roots.append(profile / "AppData" / "Local")
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SHGetFolderPathW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.HANDLE, wintypes.DWORD, ctypes.c_wchar_p]
        shell32.SHGetFolderPathW.restype = ctypes.c_long
        buffer = ctypes.create_unicode_buffer(32768)
        if shell32.SHGetFolderPathW(None, 0x001C, None, 0, buffer) == 0 and buffer.value:
            roots.append(Path(buffer.value))
    except (OSError, AttributeError):
        pass
    if os.getenv("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]))
    try:
        roots.append(Path.home() / "AppData" / "Local")
    except RuntimeError:
        pass
    seen = set()
    paths = []
    for root in roots:
        path = root / "MenDaoQuery" / "session.dpapi"
        if str(path).casefold() not in seen:
            seen.add(str(path).casefold())
            paths.append(path)
    return paths


def _unprotect(ciphertext: bytes) -> bytes:
    cipher_buffer = (ctypes.c_ubyte * len(ciphertext)).from_buffer_copy(ciphertext)
    entropy_buffer = (ctypes.c_ubyte * len(_ENTROPY)).from_buffer_copy(_ENTROPY)
    cipher = _DataBlob(len(ciphertext), cipher_buffer)
    entropy = _DataBlob(len(_ENTROPY), entropy_buffer)
    plain = _DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    if not crypt32.CryptUnprotectData(ctypes.byref(cipher), None, ctypes.byref(entropy), None, None, 0, ctypes.byref(plain)):
        raise OSError(ctypes.get_last_error(), "Windows DPAPI 解密失败")
    try:
        return ctypes.string_at(plain.pbData, plain.cbData)
    finally:
        if plain.pbData:
            ctypes.memset(plain.pbData, 0, plain.cbData)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            kernel32.LocalFree(ctypes.cast(plain.pbData, ctypes.c_void_p))


def _probe_missing_path(path: Path, error: FileNotFoundError) -> str:
    """只记录文件可见性，不打开或记录凭证内容。"""
    try:
        stat_result = path.stat()
        stat_status = f"存在，大小={stat_result.st_size}"
    except OSError as exc:
        stat_status = f"错误码={exc.winerror}"
    try:
        parent_status = path.parent.is_dir()
    except OSError:
        parent_status = False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetFileAttributesW.restype = wintypes.DWORD
        attributes = kernel32.GetFileAttributesW(str(path))
        attribute_status = f"错误码={ctypes.get_last_error()}" if attributes == 0xFFFFFFFF else f"属性={attributes}"
    except OSError:
        attribute_status = "探测失败"
    return f"打开错误码={error.winerror}；stat={stat_status}；父目录存在={parent_status}；Win32={attribute_status}"


def load_mendao_headers() -> dict[str, str]:
    if sys.platform != "win32":
        raise CredentialReadError("unsupported_platform", "本机凭证读取仅支持 Windows。")
    found = False
    failed_reason = None
    probes = []
    paths = _credential_paths()
    for path in paths:
        try:
            ciphertext = path.read_bytes()
        except FileNotFoundError as exc:
            probes.append(_probe_missing_path(path, exc))
            continue
        except OSError as exc:
            probes.append(f"读取错误码={exc.winerror}")
            failed_reason = "file_unreadable"
            continue
        found = True
        try:
            saved = json.loads(_unprotect(ciphertext).decode("utf-8-sig"))
        except OSError:
            failed_reason = "decrypt_failed"
            continue
        except (ValueError, UnicodeError):
            failed_reason = "invalid_format"
            continue
        if not isinstance(saved, dict):
            failed_reason = "invalid_format"
            continue
        headers = {"Content-Type": "application/json"}
        for key, value in saved.items():
            name = _ALLOWED_HEADERS.get(key.lower()) if isinstance(key, str) else None
            if name and isinstance(value, str) and "\r" not in value and "\n" not in value:
                headers[name] = value
        if headers.get("Authorization", "").strip():
            return headers
        failed_reason = "authorization_missing"
    if not found and failed_reason is None:
        raise CredentialReadError("file_missing", "当前 Web 进程未找到本机保存的得物查询凭证。", tuple(str(path) for path in paths), tuple(probes))
    if failed_reason == "decrypt_failed":
        raise CredentialReadError(failed_reason, "已找到凭证文件，但当前 Web 进程无法解密；请检查运行账号与 Windows 用户配置。", tuple(str(path) for path in paths), tuple(probes))
    if failed_reason == "file_unreadable":
        raise CredentialReadError(failed_reason, "已找到凭证目录，但当前 Web 进程无法读取凭证文件。", tuple(str(path) for path in paths), tuple(probes))
    raise CredentialReadError(failed_reason or "invalid_format", "本机保存的得物查询凭证缺少有效授权信息或格式不正确。", tuple(str(path) for path in paths), tuple(probes))
