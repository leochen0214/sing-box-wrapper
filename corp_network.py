"""Opt-in split DNS for corporate domains, independent of public proxy DNS."""
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import sys


DNS_TAG = 'sb-corp-dns'
OUTBOUND_TAG = 'sb-corp-direct'


def dhcp_dns(interface):
    if sys.platform != 'darwin' or not re.fullmatch(r'en\d+', interface):
        raise ValueError('公司 DNS 自动发现需要 macOS 物理接口；请在 corp-network.json 指定 dns_server IP')
    result = subprocess.run(['ipconfig', 'getpacket', interface], capture_output=True, text=True, timeout=5)
    match = re.search(r'domain_name_server\s*\([^)]*\)\s*:\s*\{([^}]+)\}', result.stdout)
    if match:
        for value in match[1].split(','):
            try:
                address = ipaddress.ip_address(value.strip())
            except ValueError:
                continue
            if not address.is_loopback and not address.is_unspecified:
                return str(address)
    raise ValueError('未找到 DHCP DNS；请在 corp-network.json 指定 dns_server IP')


def apply_corp_network(config, directory, interface):
    path = Path(directory) / 'corp-network.json'
    if not path.exists():
        return
    settings = json.loads(path.read_text())
    if not isinstance(settings, dict) or set(settings) - {'domain_suffix', 'dns_server'}:
        raise ValueError('corp-network.json 格式或字段无效')
    domains = settings.get('domain_suffix')
    if not isinstance(domains, list) or not domains or any(
            not isinstance(domain, str) or not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?', domain)
            or '.' not in domain or '..' in domain for domain in domains):
        raise ValueError('corp-network.json 必须配置有效的 domain_suffix 域名列表')
    server = settings.get('dns_server', 'dhcp')
    if server == 'dhcp':
        server = dhcp_dns(interface)
    address = ipaddress.ip_address(server)
    if address.is_loopback or address.is_unspecified:
        raise ValueError('公司 DNS 不能指向本机 DNS 监听器')
    dns = config.setdefault('dns', {})
    servers = dns.setdefault('servers', [])
    outbounds = config.setdefault('outbounds', [])
    if any(item.get('tag') == DNS_TAG for item in servers) or any(item.get('tag') == OUTBOUND_TAG for item in outbounds):
        raise ValueError('基础配置占用了 sb-corp-* 保留标签')
    # Native DNS transports dial directly when detour is omitted. sing-box 1.12
    # rejects detour to an otherwise empty direct outbound during service startup.
    corporate_dns = {'tag': DNS_TAG, 'type': 'udp', 'server': str(address)}
    if interface:
        corporate_dns['bind_interface'] = interface
    servers.append(corporate_dns)
    dns.setdefault('rules', []).insert(0, {'domain_suffix': domains, 'server': DNS_TAG})
    # Preserve a company proxy already discovered from the system PAC.
    corporate_proxy = next((item for item in outbounds if item.get('tag') == 'corp-proxy'), None)
    outbound = 'corp-proxy' if corporate_proxy else OUTBOUND_TAG
    if not corporate_proxy:
        outbounds.append({'tag': OUTBOUND_TAG, 'type': 'direct', 'domain_resolver': DNS_TAG})
    rules = config.setdefault('route', {}).setdefault('rules', [])
    # Must match the domain before the general resolve action can send it to a public resolver.
    index = next((i for i, rule in enumerate(rules)
                  if rule.get('action', 'route') not in ('sniff', 'hijack-dns')), len(rules))
    rules.insert(index, {'domain_suffix': domains, 'outbound': outbound})
