"""写入临时文件时保留目标平台的访问控制"""
from __future__ import annotations

import os
from pathlib import Path
from stat import FILE_ATTRIBUTE_READONLY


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
