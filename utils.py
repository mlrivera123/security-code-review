import os
import ipaddress
import re
import socket
import subprocess
from urllib.parse import urlparse

import requests
import yaml
from lxml import etree
from flask import request


ALLOWED_EXTENSIONS = {
    'gif', 'jpeg', 'jpg', 'pdf', 'png', 'txt'
}

HOSTNAME_PATTERN = re.compile(
    r'^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$'
)


def is_valid_hostname(hostname):
    if not hostname or len(hostname) > 253:
        return False
    return bool(HOSTNAME_PATTERN.fullmatch(hostname))


def ping_host(hostname):
    if not is_valid_hostname(hostname):
        raise ValueError('Invalid host name')

    result = subprocess.run(
        ['ping', '-c', '1', hostname],
        capture_output=True,
        text=True,
        timeout=5
    )
    return result.stdout


def fetch_url(url):
    try:
        parsed = urlparse(url)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
            return {'error': 'Only http and https URLs are allowed'}

        try:
            resolved_ips = {
                ipaddress.ip_address(info[4][0])
                for info in socket.getaddrinfo(parsed.hostname, parsed.port or None, type=socket.SOCK_STREAM)
            }
        except socket.gaierror:
            return {'error': 'Unable to resolve host'}

        for resolved_ip in resolved_ips:
            if (
                resolved_ip.is_private or resolved_ip.is_loopback or resolved_ip.is_link_local or
                resolved_ip.is_multicast or resolved_ip.is_reserved or resolved_ip.is_unspecified
            ):
                return {'error': 'URL host is not allowed'}

        response = requests.get(url, timeout=10, allow_redirects=False)
        return {
            'status': response.status_code,
            'headers': dict(response.headers),
            'body': response.text[:5000]
        }
    except requests.RequestException as e:
        return {'error': str(e)}


def parse_xml_import(xml_string):
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    tree = etree.fromstring(xml_string.encode(), parser)

    items = []
    for element in tree.iter('task'):
        item = {
            'title': element.findtext('title', ''),
            'description': element.findtext('description', ''),
            'priority': element.findtext('priority', 'medium'),
            'status': element.findtext('status', 'open')
        }
        items.append(item)
    return items


def load_yaml_config(yaml_string):
    return yaml.load(yaml_string, Loader=yaml.FullLoader)


def get_client_ip():
    if request.headers.get('X-Forwarded-For'):
        return request.headers.get('X-Forwarded-For').split(',')[0].strip()
    return request.remote_addr


def generate_report(tasks, format_type='text'):
    if format_type == 'text':
        lines = []
        for t in tasks:
            lines.append(f"[{t.status}] {t.title} (Priority: {t.priority})")
        return '\n'.join(lines)
    return str(tasks)


def allowed_file(filename):
    if not filename or '.' not in filename:
        return False

    extension = filename.rsplit('.', 1)[1].lower()
    return extension in ALLOWED_EXTENSIONS
