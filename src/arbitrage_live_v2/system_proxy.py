"""Read static OS proxy preferences only. Never fetch PAC scripts or probe ports."""

import re
import subprocess
import sys

from .common import Rejected

PAC = '系统使用自动代理脚本或自动发现，无法确定统一线路。请手动填写 HTTP／混合端口。'
SOCKS = '系统仅提供 SOCKS 或其他不支持的代理，请手动填写 HTTP／混合端口。'
INVALID = '无法安全读取系统代理，请重新检测或手动选择连接方式。'


def mac_address(text):
    # Only use the global properties, not overrides inside nested interface dictionaries.
    if not text.strip().startswith('<dictionary> {') or not text.strip().endswith('}'):
        raise Rejected(INVALID)
    props = dict(re.findall(r'^  (\w+) : (.*)$', text, re.M))
    if any(props.get(k) == '1' for k in ('ProxyAutoConfigEnable', 'ProxyAutoDiscoveryEnable')):
        raise Rejected(PAC)
    for key in ('HTTPS', 'HTTP'):
        if props.get(key + 'Enable') == '1':
            host, port = props.get(key+'Proxy', ''), props.get(key+'Port', '')
            if not host or not port.isdecimal() or '://' in host:
                raise Rejected(INVALID)
            if ':' in host and not host.startswith('['):
                host = '[' + host + ']'
            return f'http://{host}:{port}'
    if props.get('SOCKSEnable') == '1':
        raise Rejected(SOCKS)
    return None


def windows_address(props):
    if props.get('AutoConfigURL') or props.get('AutoDetect'):
        raise Rejected(PAC)
    if not props.get('ProxyEnable'):
        return None
    value = props.get('ProxyServer', '').strip()
    if '=' in value:
        routes = {}
        for entry in value.split(';'):
            if not entry.strip():
                continue
            name, sep, target = entry.partition('=')
            if not sep or not target.strip():
                raise Rejected(INVALID)
            routes[name.strip().lower()] = target.strip()
        # https= identifies the destination, not the protocol to the CONNECT proxy.
        value = routes.get('https') or routes.get('http')
        if not value:
            raise Rejected(SOCKS)
    if not value or ';' in value:
        raise Rejected(INVALID)
    return value if '://' in value else 'http://' + value


def system_address():
    try:
        if sys.platform == 'darwin':
            text = subprocess.run(['/usr/sbin/scutil', '--proxy'], timeout=2, check=True,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout
            return mac_address(text)
        if sys.platform == 'win32':
            import winreg
            path = r'Software\Microsoft\Windows\CurrentVersion\Internet Settings'
            props = {}
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                for name in ('ProxyEnable', 'ProxyServer', 'AutoConfigURL', 'AutoDetect'):
                    try:
                        props[name] = winreg.QueryValueEx(key, name)[0]
                    except FileNotFoundError:
                        pass
            return windows_address(props)
        return None
    except Rejected:
        raise
    except Exception:
        raise Rejected(INVALID) from None
