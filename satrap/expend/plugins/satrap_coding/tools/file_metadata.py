"""写入临时文件时保留目标平台的访问控制"""
from __future__ import annotations

import os
from base64 import b64decode, b64encode
from pathlib import Path
from stat import FILE_ATTRIBUTE_ARCHIVE, FILE_ATTRIBUTE_NORMAL, FILE_ATTRIBUTE_READONLY, S_IMODE


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _pointer = ctypes.c_void_p
    _out_pointer = ctypes.POINTER(_pointer)
    _advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, _out_pointer, _out_pointer,
        _out_pointer, _out_pointer, _out_pointer,
    ]
    _advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi.GetSecurityDescriptorControl.argtypes = [
        _pointer, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi.GetSecurityDescriptorControl.restype = wintypes.BOOL
    _advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD, _pointer, _pointer, _pointer, _pointer,
    ]
    _advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    _kernel.LocalFree.argtypes = [_pointer]
    _kernel.LocalFree.restype = _pointer
    _SE_FILE_OBJECT = 1
    _DACL_SECURITY_INFORMATION = 0x00000004
    _SE_DACL_PROTECTED = 0x1000
    _PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
    _kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, _pointer, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel.CreateFileW.restype = wintypes.HANDLE
    _kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, _pointer, wintypes.DWORD]
    _kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.CloseHandle.restype = wintypes.BOOL
    _INVALID_HANDLE_VALUE = _pointer(-1).value
    _DELETE = 0x00010000
    _FILE_WRITE_ATTRIBUTES = 0x0100
    _SHARE_ALL = 0x0007
    _OPEN_EXISTING = 3
    _OPEN_REPARSE_POINT = 0x00200000
    _FILE_DISPOSITION_INFO_EX = 21
    _DELETE_READ_ONLY_LINK = 0x01 | 0x02 | 0x10  # DELETE, POSIX_SEMANTICS, IGNORE_READONLY_ATTRIBUTE

    class _StreamData(ctypes.Structure):
        """Windows 文件数据流的名称和长度"""

        _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * 296)]

    _kernel.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, _pointer, wintypes.DWORD]
    _kernel.FindFirstStreamW.restype = wintypes.HANDLE
    _kernel.FindNextStreamW.argtypes = [wintypes.HANDLE, _pointer]
    _kernel.FindNextStreamW.restype = wintypes.BOOL
    _kernel.FindClose.argtypes = [wintypes.HANDLE]
    _kernel.FindClose.restype = wintypes.BOOL
    _advapi.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, _pointer, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    _advapi.GetFileSecurityW.restype = wintypes.BOOL
    _advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, _pointer]
    _advapi.SetFileSecurityW.restype = wintypes.BOOL


def undo_metadata(path: Path, info: os.stat_result) -> dict[str, int | str]:
    """
    取得可在其他文件身份上复原的访问属性

    参数:
    - path: 已读取原始字节的普通文件
    - info: 用于核验该文件身份的路径信息

    返回:
    - 可持久化的普通访问属性; 存在硬链接, 命名流或未支持的属性时抛出 ValueError
    """
    mode = S_IMODE(info.st_mode)
    if info.st_nlink != 1:
        raise ValueError("无法撤销有硬链接的文件")
    if os.name != "nt":
        if mode & 0o7000 or info.st_uid != os.geteuid() or (hasattr(os, "listxattr") and os.listxattr(path)):
            raise ValueError("无法撤销带特殊访问属性的文件")
        return {"mode": mode, "gid": info.st_gid}
    if info.st_file_attributes & ~(FILE_ATTRIBUTE_ARCHIVE | FILE_ATTRIBUTE_NORMAL | FILE_ATTRIBUTE_READONLY):
        raise ValueError("无法撤销带特殊 Windows 属性的文件")
    data = _StreamData()
    handle = _kernel.FindFirstStreamW(str(path), 0, ctypes.byref(data), 0)
    if handle == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if data.name != "::$DATA" or _kernel.FindNextStreamW(handle, ctypes.byref(data)):
            raise ValueError("无法撤销带 NTFS 命名数据流的文件")
        if ctypes.get_last_error() != 38:   # ERROR_HANDLE_EOF 表示数据流已完整枚举
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _kernel.FindClose(handle)
    needed = wintypes.DWORD()
    _advapi.GetFileSecurityW(str(path), _DACL_SECURITY_INFORMATION, None, 0, ctypes.byref(needed))
    if not needed.value or needed.value > 65536:
        raise OSError("无法取得 Windows 访问控制描述符")
    descriptor = ctypes.create_string_buffer(needed.value)
    if not _advapi.GetFileSecurityW(str(path), _DACL_SECURITY_INFORMATION, descriptor, len(descriptor), ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"mode": mode, "dacl": b64encode(descriptor.raw).decode("ascii")}


def restore_undo_metadata(path: Path, metadata: dict[str, int | str], *, mtime_ns: int) -> None:
    """
    为尚未发布的撤销暂存文件恢复其普通访问属性

    参数:
    - path: 当前批次独占的暂存文件
    - metadata: 快照保存的权限和平台访问属性
    - mtime_ns: 原文件的纳秒级修改时间
    """
    os.utime(path, ns=(path.stat().st_atime_ns, mtime_ns))
    if os.name == "nt":
        descriptor = ctypes.create_string_buffer(b64decode(str(metadata["dacl"]), validate=True))
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if not _advapi.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        flags = _DACL_SECURITY_INFORMATION | (_PROTECTED_DACL_SECURITY_INFORMATION if control.value & _SE_DACL_PROTECTED
                                              else 0x20000000)
        if not _advapi.SetFileSecurityW(str(path), flags, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    elif path.stat().st_gid != metadata["gid"]:
        os.chown(path, -1, int(metadata["gid"]))
    path.chmod(int(metadata["mode"]))


def copy_windows_dacl(source: Path, staged: Path) -> None:
    """
    在写入内容前将现有文件的 Windows 访问控制复制到空临时文件

    参数:
    - source: 即将替换的目标路径
    - staged: 已独占创建的同目录临时路径
    """
    if os.name != "nt":
        return
    dacl, descriptor = _pointer(), _pointer()
    error = _advapi.GetNamedSecurityInfoW(str(source), _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
                                         None, None, ctypes.byref(dacl), None, ctypes.byref(descriptor))
    if error:
        raise ctypes.WinError(error)
    try:
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if not _advapi.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        information = _DACL_SECURITY_INFORMATION
        if control.value & _SE_DACL_PROTECTED:
            information |= _PROTECTED_DACL_SECURITY_INFORMATION
        error = _advapi.SetNamedSecurityInfoW(str(staged), _SE_FILE_OBJECT, information, None, None, dacl, None)
        if error:
            raise ctypes.WinError(error)
    finally:
        _kernel.LocalFree(descriptor)


def unlink_file(path: Path, *, missing_ok: bool = False) -> None:
    """
    删除指定文件名, 不修改同一文件其他硬链接的只读属性

    参数:
    - path: 已核验属于本次操作的源文件或暂存文件路径
    - missing_ok: 路径不存在时是否视为已经完成清理
    """
    try:
        path.unlink(missing_ok=missing_ok)
        return
    except PermissionError:
        if os.name != "nt":
            raise
        try:
            info = path.lstat()
        except FileNotFoundError:
            if missing_ok:
                return
            raise
        if not (info.st_file_attributes & FILE_ATTRIBUTE_READONLY):
            raise
    handle = _kernel.CreateFileW(
        str(path), _DELETE | _FILE_WRITE_ATTRIBUTES, _SHARE_ALL, None, _OPEN_EXISTING, _OPEN_REPARSE_POINT, None,
    )
    if handle == _INVALID_HANDLE_VALUE:
        error = ctypes.get_last_error()
        if missing_ok and error in (2, 3):
            return
        raise ctypes.WinError(error)
    try:
        flags = wintypes.DWORD(_DELETE_READ_ONLY_LINK)
        if not _kernel.SetFileInformationByHandle(handle, _FILE_DISPOSITION_INFO_EX, ctypes.byref(flags), ctypes.sizeof(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _kernel.CloseHandle(handle)
