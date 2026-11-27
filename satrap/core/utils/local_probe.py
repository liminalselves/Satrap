"""本地回环端口监听探测, 避免 Windows 下连接未监听回环端口硬等 2 秒 SYN 超时"""
from __future__ import annotations

import ctypes
import socket
import struct
import sys

_MIB_TCP_STATE_LISTEN = 2
_IPV4_ANY_LE = 0
_IPV4_LOOPBACK_OCTET = 127
_IPV6_ANY = b"\x00" * 16
_IPV6_LOOPBACK = socket.inet_pton(socket.AF_INET6, "::1")


def _normalize_host(host: str) -> str:
    """规范化主机名与括号包裹的 IPv6 字面量"""
    normalized = host.strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    return normalized


def _win_ipv4_listening(target_addr: bytes, port: int) -> bool | None:
    """查询 Windows IPv4 TCP 监听表判断指定端口是否在 LISTEN 状态"""
    try:
        iphlpapi = ctypes.windll.iphlpapi
        size = ctypes.c_ulong(0)
        ret = iphlpapi.GetTcpTable(None, ctypes.byref(size), False)
        if ret not in (0, 122) or size.value < 4:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetTcpTable(buf, ctypes.byref(size), False) != 0:
            return None
        raw = buf.raw
        count = struct.unpack_from("<I", raw, 0)[0]
        target_le = struct.unpack("<I", target_addr)[0]
        row_size = 20
        if len(raw) < 4 + count * row_size:
            return None
        offset = 4
        for _ in range(count):
            state, local_addr, local_port_raw, _, _ = struct.unpack_from("<IIIII", raw, offset)
            offset += row_size
            if state == _MIB_TCP_STATE_LISTEN:
                if socket.ntohs(local_port_raw & 0xFFFF) == port and local_addr in (_IPV4_ANY_LE, target_le):
                    return True
        return False
    except (AttributeError, OSError, struct.error):
        return None


def _win_ipv6_listening(target_addr: bytes, port: int) -> bool | None:
    """查询 Windows IPv6 TCP 监听表判断指定端口是否在 LISTEN 状态"""
    try:
        iphlpapi = ctypes.windll.iphlpapi
        size = ctypes.c_ulong(0)
        ret = iphlpapi.GetTcp6Table(None, ctypes.byref(size), False)
        if ret not in (0, 122) or size.value < 4:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if iphlpapi.GetTcp6Table(buf, ctypes.byref(size), False) != 0:
            return None
        raw = buf.raw
        count = struct.unpack_from("<I", raw, 0)[0]
        row_size = 52
        if len(raw) < 4 + count * row_size:
            return None
        offset = 4
        # MIB_TCP6ROW: State(I), LocalAddr(16s), dwLocalScopeId(I), dwLocalPort(I), RemoteAddr(16s), dwRemoteScopeId(I), dwRemotePort(I)
        for _ in range(count):
            state, local_addr, _, local_port_raw, _, _, _ = struct.unpack_from("<I16sII16sII", raw, offset)
            offset += row_size
            if state == _MIB_TCP_STATE_LISTEN:
                if socket.ntohs(local_port_raw & 0xFFFF) == port and local_addr in (_IPV6_ANY, target_addr):
                    return True
        return False
    except (AttributeError, OSError, struct.error):
        return None


def is_local_tcp_port_listening(host: str, port: int) -> bool | None:
    """
    快速判断本机回环 TCP 端口当前是否处于 LISTEN 状态

    参数:
    - host: 目标主机名或回环 IP
    - port: 目标端口 (1-65535)

    返回:
    - True: 本机确认有进程正在监听
    - False: 本机确认无进程监听, 调用方可直接按连接拒绝处理
    - None: 非 Windows、非回环地址或系统表查询不可用 (回退常规连接)
    """
    if sys.platform != "win32" or not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return None
    normalized = _normalize_host(host)
    if not normalized or "%" in normalized:
        return None
    if normalized == "localhost":
        v4 = _win_ipv4_listening(socket.inet_aton("127.0.0.1"), port)
        v6 = _win_ipv6_listening(_IPV6_LOOPBACK, port)
        if v4 is True or v6 is True:
            return True
        if v4 is False and v6 is False:
            return False
        return None
    if normalized == "::1":
        return _win_ipv6_listening(_IPV6_LOOPBACK, port)
    try:
        addr = socket.inet_aton(normalized)
    except OSError:
        return None
    if addr[0] != _IPV4_LOOPBACK_OCTET:
        return None
    return _win_ipv4_listening(addr, port)
