#!/usr/bin/env python3
"""Boot Velocity with all five real JustVoxel Network plugins and verify startup."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request

MAX_JAR_SIZE = 128 * 1024 * 1024
USER_AGENT = 'Home-Server-Packages/1.0 (https://github.com/home-server-project/home-server-packages)'
TRUSTED_HOSTS = {'api.modrinth.com', 'cdn.modrinth.com', 'download.geysermc.org'}
PINNED_WHITELIST_URL = 'https://api.modrinth.com/v2/project/aKrMZ5cC/version/1.2.1'
PINNED_WHITELIST_SHA256 = '35c059c0913f2fa3cb75265edda4d84df84465c1ebebaefef3918e02be8bfbf5'

FATAL_PATTERNS = (
    re.compile(r'ClassCastException'),
    re.compile(r'ExceptionInInitializerError'),
    re.compile(r'NoClassDefFoundError'),
    re.compile(r'NoSuchMethodError'),
    re.compile(r'NoSuchFieldError'),
    re.compile(r'NoSuchElementException'),
    re.compile(r'ERROR_INJECTING_CONSTRUCTOR'),
    re.compile(r"Couldn't pass ProxyInitializeEvent"),
    re.compile(r"Can't create plugin"),
    re.compile(r'Unable to load plugin'),
    re.compile(r'Failed to load plugin'),
    re.compile(r'Auth-type set to Floodgate but Floodgate is not installed'),
    re.compile(r'Minecraft Network is temporarily unavailable\.'),
)

REQUIRED_MARKERS = (
    ('limboapi', re.compile(r'Loaded plugin limboapi\b', re.I)),
    ('justvoxel-lobby', re.compile(r'Loaded plugin justvoxel-lobby\b', re.I)),
    ('geyser', re.compile(r'(?:Loaded plugin geyser\b|Loading Geyser version\b)', re.I)),
    ('floodgate', re.compile(r'Loaded plugin floodgate\b', re.I)),
    ('global-whitelist', re.compile(r'Loaded plugin global[-_]?whitelist\b', re.I)),
    ('justvoxel-lobby initialized', re.compile(r'JustVoxel Lobby initialized \(')),
    ('Velocity Done', re.compile(r'Done \(')),
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def open_trusted(url, binary=False):
    parsed = urllib.parse.urlsplit(url)
    require(parsed.scheme == 'https' and parsed.netloc in TRUSTED_HOSTS, f'Untrusted host: {parsed.netloc}')
    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/octet-stream' if binary else 'application/json'}
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)


def fetch_bytes(url, max_size=MAX_JAR_SIZE, *, binary=True):
    with open_trusted(url, binary=binary) as response:
        parsed = urllib.parse.urlsplit(response.geturl())
        require(parsed.scheme == 'https' and parsed.netloc in TRUSTED_HOSTS, f'Untrusted redirect host: {parsed.netloc}')
        data = response.read(max_size + 1)
    require(0 < len(data) <= max_size, f'Unexpected response size from {url}')
    return data


def fetch_json(url, max_size=1024 * 1024):
    return json.loads(fetch_bytes(url, max_size=max_size, binary=False))


def fetch_runtime_plugins(cache_dir):
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    result = {}

    whitelist_path = cache / 'global-whitelist.jar'
    if not whitelist_path.is_file() or hashlib.sha256(whitelist_path.read_bytes()).hexdigest() != PINNED_WHITELIST_SHA256:
        version = fetch_json(PINNED_WHITELIST_URL)
        require(version.get('project_id') == 'aKrMZ5cC' and version.get('version_number') == '1.2.1'
                and 'velocity' in version.get('loaders', []), 'Unexpected global-whitelist metadata')
        files = [f for f in version.get('files', []) if f.get('primary') and f.get('filename', '').endswith('.jar')]
        require(len(files) == 1, 'Ambiguous global-whitelist artifact')
        item = files[0]
        require(re.fullmatch(r'https://cdn\.modrinth\.com/data/aKrMZ5cC/versions/[A-Za-z0-9]+/[A-Za-z0-9._-]+\.jar',
                             item.get('url', '')) is not None, 'Untrusted global-whitelist download URL')
        data = fetch_bytes(item['url'])
        require(len(data) == item.get('size')
                and hashlib.sha512(data).hexdigest() == item.get('hashes', {}).get('sha512')
                and hashlib.sha256(data).hexdigest() == PINNED_WHITELIST_SHA256,
                'global-whitelist checksum mismatch')
        whitelist_path.write_bytes(data)
    result['global-whitelist.jar'] = whitelist_path

    for project, filename in (('geyser', 'Geyser-Velocity.jar'), ('floodgate', 'floodgate-velocity.jar')):
        dest = cache / filename
        meta_url = f'https://download.geysermc.org/v2/projects/{project}/versions/latest/builds/latest'
        meta = fetch_json(meta_url)
        require(meta.get('project_id') == project and meta.get('channel') == 'default'
                and isinstance(meta.get('version'), str)
                and re.fullmatch(r'[0-9.]+(?:-SNAPSHOT)?', meta['version']) is not None
                and type(meta.get('build')) is int and meta['build'] > 0,
                f'Untrusted {project} metadata')
        expected = meta.get('downloads', {}).get('velocity', {}).get('sha256', '')
        require(re.fullmatch(r'[a-f0-9]{64}', expected) is not None, f'Missing {project} velocity checksum')
        if not dest.is_file() or hashlib.sha256(dest.read_bytes()).hexdigest() != expected:
            dl_url = (f"https://download.geysermc.org/v2/projects/{project}/versions/"
                      f"{meta['version']}/builds/{meta['build']}/downloads/velocity")
            data = fetch_bytes(dl_url)
            require(hashlib.sha256(data).hexdigest() == expected, f'{project} velocity checksum mismatch')
            dest.write_bytes(data)
        result[filename] = dest

    return result


def verify_boot_log(log_text):
    for pattern in FATAL_PATTERNS:
        match = pattern.search(log_text)
        if match:
            raise ValueError(f'Velocity smoke test detected fatal error: {match.group(0)}')
    missing = [name for name, pattern in REQUIRED_MARKERS if not pattern.search(log_text)]
    if missing:
        raise ValueError(f'Velocity smoke test missing required startup markers: {", ".join(missing)}')


def free_tcp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def free_udp_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def stage_server(work_dir, velocity_jar, limboapi_jar, lobby_jar, geyser_jar, floodgate_jar, whitelist_jar):
    server = Path(work_dir)
    plugins = server / 'plugins'
    plugins.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(velocity_jar, server / 'velocity.jar')
    shutil.copyfile(limboapi_jar, plugins / 'limboapi.jar')
    shutil.copyfile(lobby_jar, plugins / 'justvoxel-lobby.jar')
    shutil.copyfile(geyser_jar, plugins / 'Geyser-Velocity.jar')
    shutil.copyfile(floodgate_jar, plugins / 'floodgate-velocity.jar')
    shutil.copyfile(whitelist_jar, plugins / 'global-whitelist.jar')

    tcp_port = free_tcp_port()
    udp_port = free_udp_port()
    (server / 'forwarding.secret').write_text(secrets.token_hex(16) + '\n')
    (server / 'velocity.toml').write_text(
        'config-version = "2.9"\n'
        f'bind = "127.0.0.1:{tcp_port}"\n'
        'motd = "JustVoxel Smoke Test"\n'
        'online-mode = true\n'
        'force-key-authentication = false\n'
        'player-info-forwarding-mode = "modern"\n'
        'forwarding-secret-file = "forwarding.secret"\n'
        'forced-hosts = {}\n'
        '\n[servers]\n'
        'try = []\n'
        '\n[advanced]\n'
        'bungee-plugin-message-channel = true\n'
    )
    lobby_dir = plugins / 'justvoxel-lobby'
    lobby_dir.mkdir(parents=True, exist_ok=True)
    welcome = base64.b64encode(b'Welcome to JustVoxel!').decode('ascii')
    (lobby_dir / 'lobby.conf').write_text(f'schema=1\nwelcome={welcome}\n')

    whitelist_dir = plugins / 'global-whitelist'
    whitelist_dir.mkdir(parents=True, exist_ok=True)
    (whitelist_dir / 'config.properties').write_text('white-list=false\nenforce-whitelist=false\n')
    (whitelist_dir / 'whitelist.json').write_text('[]\n')

    floodgate_dir = plugins / 'floodgate'
    floodgate_dir.mkdir(parents=True, exist_ok=True)
    (floodgate_dir / 'key.pem').write_bytes(os.urandom(16))
    (floodgate_dir / 'config.yml').write_text(
        'key-file-name: key.pem\n'
        'username-prefix: "."\n'
        'replace-spaces: true\n'
        '\ndisconnect:\n'
        '  invalid-key: "Please connect through the official Geyser"\n'
        '  invalid-arguments-length: "Expected {} arguments, got {}. Is Geyser up-to-date?"\n'
        '\nplayer-link:\n'
        '  enabled: false\n'
        '  require-link: false\n'
        '  enable-own-linking: false\n'
        '  allowed: false\n'
        '  link-code-timeout: 300\n'
        '  type: sqlite\n'
        '  enable-global-linking: false\n'
        '\nmetrics:\n'
        '  enabled: false\n'
        '  uuid: "00000000-0000-0000-0000-000000000000"\n'
        '\nsend-floodgate-data: true\n'
        'config-version: 3\n'
    )

    geyser_dir = plugins / 'Geyser-Velocity'
    geyser_dir.mkdir(parents=True, exist_ok=True)
    (geyser_dir / 'config.yml').write_text(
        'bedrock:\n'
        '  address: 127.0.0.1\n'
        f'  port: {udp_port}\n'
        '  clone-remote-port: false\n'
        '  transport: nethernet\n'
        'remote:\n'
        '  address: auto\n'
        '  auth-type: floodgate\n'
    )
    return server


def run_smoke_test(velocity_jar, limboapi_jar, lobby_jar, *,
                   geyser_jar=None, floodgate_jar=None, whitelist_jar=None,
                   runtime_cache=None, timeout=75):
    with tempfile.TemporaryDirectory(prefix='jv-velocity-smoke-') as tmp:
        tmp_path = Path(tmp)
        if not (geyser_jar and floodgate_jar and whitelist_jar):
            cache_dir = Path(runtime_cache) if runtime_cache else (tmp_path / 'runtime-cache')
            fetched = fetch_runtime_plugins(cache_dir)
            geyser_jar = geyser_jar or fetched['Geyser-Velocity.jar']
            floodgate_jar = floodgate_jar or fetched['floodgate-velocity.jar']
            whitelist_jar = whitelist_jar or fetched['global-whitelist.jar']

        server = stage_server(
            tmp_path / 'server',
            velocity_jar, limboapi_jar, lobby_jar,
            geyser_jar, floodgate_jar, whitelist_jar,
        )
        proc = subprocess.Popen(
            ['java', '-Xms128M', '-Xmx512M', '-jar', 'velocity.jar'],
            cwd=server,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        lines = []
        seen_done = threading.Event()
        seen_lobby = threading.Event()
        seen_geyser_done = threading.Event()

        def reader():
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.append(line)
                if 'Done (' in line:
                    if '[geyser]' in line.lower():
                        seen_geyser_done.set()
                    else:
                        seen_done.set()
                if 'JustVoxel Lobby initialized (' in line:
                    seen_lobby.set()

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        deadline = time.monotonic() + timeout
        done_at = None
        ready_at = None
        try:
            while time.monotonic() < deadline and proc.poll() is None:
                now = time.monotonic()
                if seen_done.is_set() and done_at is None:
                    done_at = now
                if seen_done.is_set() and seen_lobby.is_set() and seen_geyser_done.is_set() and ready_at is None:
                    ready_at = now
                if (ready_at is not None and now - ready_at >= 1) or (done_at is not None and now - done_at >= 25):
                    break
                time.sleep(0.25)
            if proc.poll() is None:
                try:
                    assert proc.stdin is not None
                    proc.stdin.write('end\n')
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
        finally:
            thread.join(timeout=5)
        log_text = ''.join(lines)
        try:
            verify_boot_log(log_text)
        except ValueError as err:
            tail = '\n'.join(log_text.splitlines()[-80:])
            raise ValueError(f'{err}\n--- Velocity log tail ---\n{tail}') from err


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--velocity-jar', type=Path, required=True)
    parser.add_argument('--limboapi-jar', type=Path, required=True)
    parser.add_argument('--lobby-jar', type=Path, required=True)
    parser.add_argument('--geyser-jar', type=Path)
    parser.add_argument('--floodgate-jar', type=Path)
    parser.add_argument('--whitelist-jar', type=Path)
    parser.add_argument('--runtime-cache', type=Path)
    parser.add_argument('--timeout', type=int, default=75)
    args = parser.parse_args()
    run_smoke_test(
        args.velocity_jar,
        args.limboapi_jar,
        args.lobby_jar,
        geyser_jar=args.geyser_jar,
        floodgate_jar=args.floodgate_jar,
        whitelist_jar=args.whitelist_jar,
        runtime_cache=args.runtime_cache,
        timeout=args.timeout,
    )
    print('Velocity 5-plugin compatibility smoke test passed.')


if __name__ == '__main__':
    main()
