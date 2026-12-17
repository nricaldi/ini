import ipaddress

from django.conf import settings
from django.core.cache import cache


def _trusted_proxy_networks():
    networks = []
    for entry in getattr(settings, 'CONTACT_TRUSTED_PROXIES', ()):
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return networks


def _is_trusted_proxy(ip_obj, trusted_networks):
    return any(ip_obj in network for network in trusted_networks)


def get_client_ip(request):
    remote_addr = (request.META.get('REMOTE_ADDR') or '').strip()
    if not remote_addr:
        return 'unknown'

    try:
        remote_ip = ipaddress.ip_address(remote_addr)
    except ValueError:
        return remote_addr

    trusted_networks = _trusted_proxy_networks()
    if not _is_trusted_proxy(remote_ip, trusted_networks):
        return str(remote_ip)

    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if not forwarded_for:
        return str(remote_ip)

    for raw_hop in reversed(forwarded_for.split(',')):
        hop = raw_hop.strip()
        if not hop:
            continue
        try:
            hop_ip = ipaddress.ip_address(hop)
        except ValueError:
            break
        if not _is_trusted_proxy(hop_ip, trusted_networks):
            return str(hop_ip)

    return str(remote_ip)


def is_contact_rate_limited(request):
    client_ip = get_client_ip(request)
    cache_key = f'contact:rate_limit:{client_ip}'
    limit = getattr(settings, 'CONTACT_RATE_LIMIT_MAX', 5)
    window = getattr(settings, 'CONTACT_RATE_LIMIT_WINDOW', 600)

    if cache.add(cache_key, 1, timeout=window):
        return False

    try:
        count = cache.incr(cache_key)
    except ValueError:
        if cache.add(cache_key, 1, timeout=window):
            return False
        count = cache.incr(cache_key)

    return count > limit
