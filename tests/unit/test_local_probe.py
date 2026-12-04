"""本机回环 TCP 监听探测单元测试"""
from __future__ import annotations

import socket
import sys

import pytest

from satrap.core.utils.local_probe import is_local_tcp_port_listening


def test_local_probe_returns_none_for_non_loopback_or_invalid_ports():
    """非回环主机与越界端口返回 None 以回退标准网络路径"""
    assert is_local_tcp_port_listening("192.0.2.1", 8080) is None
    assert is_local_tcp_port_listening("example.com", 8080) is None
    assert is_local_tcp_port_listening("127.0.0.1", 0) is None
    assert is_local_tcp_port_listening("127.0.0.1", 70000) is None


@pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 使用 GetTcpTable/GetTcp6Table 快速探测")
def test_local_probe_detects_ipv4_ipv6_and_localhost_listeners():
    """在 Windows 下准确识别未监听端口与 IPv4/IPv6/通配监听"""
    closed_v4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed_v4.bind(("127.0.0.1", 0))
    closed_v4_port = closed_v4.getsockname()[1]
    closed_v4.close()
    assert is_local_tcp_port_listening("127.0.0.1", closed_v4_port) is False

    for bind_host in ("127.0.0.1", "0.0.0.0"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((bind_host, 0))
            sock.listen(1)
            port = sock.getsockname()[1]
            assert is_local_tcp_port_listening("127.0.0.1", port) is True
            assert is_local_tcp_port_listening("localhost", port) is True
        finally:
            sock.close()

    closed_v6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    closed_v6.bind(("::1", 0))
    closed_v6_port = closed_v6.getsockname()[1]
    closed_v6.close()
    assert is_local_tcp_port_listening("::1", closed_v6_port) is False

    sock_v6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        sock_v6.bind(("::1", 0))
        sock_v6.listen(1)
        port_v6 = sock_v6.getsockname()[1]
        assert is_local_tcp_port_listening("::1", port_v6) is True
        assert is_local_tcp_port_listening("[::1]", port_v6) is True
        assert is_local_tcp_port_listening("localhost", port_v6) is True
    finally:
        sock_v6.close()
