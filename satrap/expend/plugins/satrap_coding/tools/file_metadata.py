"""写入临时文件时保留目标平台的访问控制"""
from __future__ import annotations

import os
from pathlib import Path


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
