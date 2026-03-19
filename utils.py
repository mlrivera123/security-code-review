import os
import subprocess
import requests
import yaml
from lxml import etree
from flask import request


def ping_host(hostname):
    result = subprocess.run(
        'ping -c 1 ' + hostname,
        shell=True,
        capture_output=True,
        text=True,
        timeout=5
    )
    return result.stdout


def fetch_url(url):
    try:
        response = requests.get(url, timeout=10)
        return {
            'status': response.status_code,
            'headers': dict(response.headers),
            'body': response.text[:5000]
        }
    except requests.RequestException as e:
        return {'error': str(e)}


def parse_xml_import(xml_string):
    parser = etree.XMLParser(resolve_entities=True)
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
    return '.' in filename
