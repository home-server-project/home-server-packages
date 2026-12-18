#!/usr/bin/env python3
"""Discover upstream changes for review. Only this entry point discovers releases."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import urllib.request
import zipfile
from upstream import GITHUB, PROJECT, MAX_JAR_SIZE, download, open_url, read_json, require, matches, validate_pin, load_pin, load_env, velocity_state, MAVEN, read_bytes, parse_floodgate, newer_floodgate, newer_velocity, acquire_floodgate
from upstream import STABLE_LIMBO_TAG
import smoke_test


def tag_commit(tag, read=read_json):
    require(matches(STABLE_LIMBO_TAG, tag), 'Invalid stable LimboAPI tag')
    response = read(f'{GITHUB}/git/ref/tags/{tag}')
    for _ in range(5):
        require(isinstance(response, dict) and isinstance(response.get('object'), dict), 'Invalid Git tag object')
        obj = response['object']
        require(matches(r'[0-9a-f]{40}', obj.get('sha')), 'Invalid full tag SHA')
        if obj.get('type') == 'commit':
            return obj['sha']
        require(obj.get('type') == 'tag', 'Tag must resolve to a commit')
        response = read(f"{GITHUB}/git/tags/{obj['sha']}")
    raise ValueError('Too many annotated tag indirections')


def limbo_state(commit, release, previous, hash_asset=None):
    require(isinstance(release, dict) and release.get('draft') is False and release.get('prerelease') is False,
            'Invalid LimboAPI release')
    tag = release.get('tag_name')
    require(matches(STABLE_LIMBO_TAG, tag), 'Invalid stable LimboAPI tag')
    require(matches(r'[0-9a-f]{40}', commit), 'Full source commit required')
    require(isinstance(release.get('assets'), list) and all(isinstance(a, dict) for a in release['assets']),
            'Invalid release assets')
    assets = [a for a in release['assets'] if matches(r'limboapi-[0-9][A-Za-z0-9.+-]*\.jar', a.get('name'))]
    require(len(assets) == 1, 'Missing or ambiguous LimboAPI plugin asset')
    asset = assets[0]
    require(asset['name'] == f'limboapi-{tag}.jar', 'LimboAPI stable tag/filename mismatch')
    require(asset.get('state') == 'uploaded', 'LimboAPI asset is not uploaded')
    digest = asset.get('digest')
    if digest is not None:
        require(matches(r'sha256:[0-9a-f]{64}', digest), 'Invalid GitHub SHA-256 digest')
        digest = digest[7:]
    state = dict(repository='Elytrium/LimboAPI', release_tag=tag, source_commit=commit,
                 release_id=release.get('id'), release_name=release.get('name'), asset_id=asset.get('id'),
                 filename=asset['name'], version=tag, published_at=release.get('published_at'),
                 size=asset.get('size'), sha256=digest if digest is not None else '0' * 64,
                 url=asset.get('url'), license=previous['license'],
                 compatibility=previous['compatibility'] if commit == previous['source_commit'] else
                 'Requires review: Minecraft 26.3 compatibility has not been confirmed for this commit')
    # Validate identity, URL and size before the verified hashing fallback can download.
    validate_pin(state, 'limboapi')
    if digest is None:
        require(hash_asset is not None, 'Asset without upstream digest must be hashed')
        state['sha256'] = hash_asset(asset)
    return validate_pin(state, 'limboapi')


def hash_limbo_asset(asset):
    require(type(asset.get('id')) is int and asset['id'] > 0, 'Invalid asset ID')
    require(asset.get('url') == f"{GITHUB}/releases/assets/{asset['id']}", 'Untrusted asset URL')
    require(type(asset.get('size')) is int and 0 < asset['size'] <= MAX_JAR_SIZE, 'Invalid asset size')
    digest, size = hashlib.sha256(), 0
    with open_url(asset['url'], binary=True) as response:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            require(size <= asset['size'], 'Asset size mismatch')
            digest.update(chunk)
    require(size == asset['size'], 'Asset size mismatch')
    return digest.hexdigest()


def discover_limbo(previous, read=read_json, hash_asset=hash_limbo_asset):
    release = read(f'{GITHUB}/releases/latest')
    require(isinstance(release, dict), 'Invalid LimboAPI release')
    return limbo_state(tag_commit(release.get('tag_name'), read), release, previous, hash_asset)


def stable_velocity(version, builds):
    require(isinstance(builds, list) and all(isinstance(b, dict) for b in builds), 'Invalid Fill builds')
    stable = [b for b in builds if b.get('channel') == 'STABLE']
    if not stable:
        return None
    require(all(type(b.get('id')) is int and b['id'] > 0 for b in stable), 'Invalid Fill build ID')
    build = max(stable, key=lambda b: b['id'])
    return velocity_state(version, build)


def discover_velocity_candidates(read=read_json, limit=8):
    project = read(PROJECT)
    require(project.get('project', {}).get('id') == 'velocity', 'Unexpected PaperMC project')
    groups = project.get('versions')
    require(isinstance(groups, dict) and groups, 'Missing Fill version groups')
    candidates = []
    for versions in groups.values():
        require(isinstance(versions, list), 'Invalid Fill versions')
        for version in versions:
            require(matches(r'[0-9][A-Za-z0-9.+-]{0,79}', version), 'Invalid Fill version')
            # Snapshot and prerelease versions cannot be stable compile inputs.
            if matches(r'[0-9]+(?:\.[0-9]+){1,3}', version):
                candidates.append(version)
    found = []
    for version in sorted(set(candidates), key=lambda v: tuple(map(int, v.split('.'))), reverse=True):
        state = stable_velocity(version, read(f'{PROJECT}/versions/{version}/builds'))
        if state is not None:
            found.append(state)
            if limit is not None and len(found) >= limit:
                break
    if not found:
        raise ValueError('No STABLE Velocity build found')
    return found


def discover_velocity(read=read_json):
    return discover_velocity_candidates(read=read, limit=None)[0]


def select_compatible_velocity(candidates, current_version, current_build, verifier, allow_downgrade=False):
    skipped = []
    current_key = (tuple(map(int, current_version.split('.'))), int(current_build))
    for candidate in candidates:
        candidate_key = (tuple(map(int, candidate['version'].split('.'))), candidate['build'])
        try:
            verifier(candidate)
        except Exception as error:
            skipped.append((candidate, str(error).splitlines()[0][:240]))
            continue
        if candidate_key > current_key or allow_downgrade:
            return candidate, skipped
        return candidate, skipped
    raise ValueError('No compatible STABLE Velocity build passed live plugin verification')


def prepare_gradle(env, work):
    version = env['GRADLE_VERSION']
    expected = env['GRADLE_SHA256']
    sha_url = f'https://services.gradle.org/distributions/gradle-{version}-bin.zip.sha256'
    zip_url = f'https://services.gradle.org/distributions/gradle-{version}-bin.zip'
    with urllib.request.urlopen(sha_url, timeout=60) as resp:
        published = resp.read(128).decode('ascii').strip()
    require(published == expected, 'Gradle checksum mismatch')
    archive = work / 'gradle.zip'
    with urllib.request.urlopen(zip_url, timeout=120) as resp, archive.open('wb') as out:
        digest = hashlib.sha256()
        while chunk := resp.read(1024 * 1024):
            digest.update(chunk)
            out.write(chunk)
    require(digest.hexdigest() == expected, 'Gradle archive SHA-256 mismatch')
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(work)
    binary = work / f'gradle-{version}/bin/gradle'
    binary.chmod(0o755)
    return binary


def make_velocity_verifier(directory, env, limbo_jar, floodgate_jar, floodgate_version, gradle_bin, work):
    runtime_cache = work / 'runtime-cache'
    runtime_plugins = smoke_test.fetch_runtime_plugins(runtime_cache)
    gradle_home = work / 'gradle-home'
    gradle_cache = work / 'gradle-cache'

    def verify(candidate):
        attempt = work / f"vel-{candidate['version']}-{candidate['build']}"
        attempt.mkdir(parents=True, exist_ok=True)
        velocity_jar = attempt / 'velocity.jar'
        download(candidate, 'velocity', velocity_jar)
        build_out = attempt / 'gradle-build'
        subprocess.run([
            str(gradle_bin), '--no-daemon', '-p', str(directory / 'velocity-lobby'),
            '--gradle-user-home', str(gradle_home), '--project-cache-dir', str(gradle_cache),
            f'-PbuildOutputDir={build_out}', f'-PlimboApiJar={limbo_jar}',
            f"-PvelocityVersion={candidate['version']}", f'-PvelocityServerJar={velocity_jar}',
            f'-PfloodgateApiVersion={floodgate_version}', f'-PfloodgateApiJar={floodgate_jar}',
            'clean', 'test', 'jar',
        ], check=True)
        lobby_jar = build_out / 'libs/justvoxel-lobby.jar'
        require(lobby_jar.is_file(), 'Lobby build missing justvoxel-lobby.jar')
        smoke_test.run_smoke_test(
            velocity_jar, limbo_jar, lobby_jar,
            geyser_jar=runtime_plugins['Geyser-Velocity.jar'],
            floodgate_jar=runtime_plugins['floodgate-velocity.jar'],
            whitelist_jar=runtime_plugins['global-whitelist.jar'],
        )

    return verify


def changed(previous, candidate):
    return previous != candidate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, default=Path(__file__).parent)
    parser.add_argument('--summary', type=Path, required=True)
    parser.add_argument('--verify-compatibility', action='store_true')
    args = parser.parse_args()
    env = load_env(args.directory)
    old_limbo = load_pin(args.directory, 'limboapi')
    new_limbo = discover_limbo(old_limbo)
    floodgate = parse_floodgate(read_bytes(MAVEN + 'maven-metadata.xml'))
    skipped_velocity = []
    if args.verify_compatibility:
        candidates = discover_velocity_candidates(limit=8)
        with tempfile.TemporaryDirectory(prefix='jv-network-update-') as work_str:
            work = Path(work_str)
            limbo_jar = work / 'limboapi.jar'
            floodgate_jar = work / 'floodgate-api.jar'
            download(new_limbo, 'limboapi', limbo_jar)
            acquire_floodgate(floodgate, floodgate_jar)
            gradle_bin = prepare_gradle(env, work)
            verifier = make_velocity_verifier(args.directory, env, limbo_jar, floodgate_jar, floodgate, gradle_bin, work)
            velocity, skipped_velocity = select_compatible_velocity(
                candidates, env['VELOCITY_VERSION'], env['VELOCITY_BUILD'], verifier, allow_downgrade=True)
    else:
        velocity = discover_velocity()
        with tempfile.TemporaryDirectory() as work:
            acquire_floodgate(floodgate, Path(work) / 'floodgate-api.jar')
    require(new_limbo == discover_limbo(old_limbo), 'Release or tag changed during discovery; retry later')
    replacements = {}
    lines = ['Review Minecraft Network dependency updates before merging.', '']
    if changed(old_limbo, new_limbo):
        lines += [f"LimboAPI `{old_limbo['source_commit']}` -> `{new_limbo['source_commit']}`", '']
    velocity_changed = (
        newer_velocity(env['VELOCITY_VERSION'], env['VELOCITY_BUILD'], velocity)
        if not args.verify_compatibility
        else (velocity['version'] != env['VELOCITY_VERSION'] or str(velocity['build']) != env['VELOCITY_BUILD'])
    )
    if velocity_changed:
        replacements.update(VELOCITY_VERSION=velocity['version'], VELOCITY_BUILD=str(velocity['build']))
        lines += [f"Velocity {env['VELOCITY_VERSION']} build {env['VELOCITY_BUILD']} -> Velocity {velocity['version']} build {velocity['build']}", '']
    if skipped_velocity:
        lines += ['Skipped incompatible Velocity releases during live 5-plugin verification:', '']
        for candidate, reason in skipped_velocity:
            lines.append(f"- Velocity {candidate['version']} build {candidate['build']}: {reason}")
        lines.append('')
    if newer_floodgate(env['FLOODGATE_API_VERSION'], floodgate):
        replacements['FLOODGATE_API_VERSION'] = floodgate
        lines += [f"Floodgate API {env['FLOODGATE_API_VERSION']} -> Floodgate API {floodgate}", '']
    # All discovery/validation completes before changing either permitted state file.
    if changed(old_limbo, new_limbo):
        (args.directory / 'limboapi-update.json').write_text(json.dumps(new_limbo, indent=2) + '\n')
    if replacements:
        path = args.directory / 'package.env'
        path.write_text('\n'.join(
            line.split('=', 1)[0] + '=' + replacements[line.split('=', 1)[0]]
            if line.split('=', 1)[0] in replacements else line
            for line in path.read_text().splitlines()) + '\n')
    args.summary.write_text('\n'.join(lines) + '\n')
    print('Upstream state changed' if replacements or changed(old_limbo, new_limbo) else 'Upstream state unchanged')


if __name__ == '__main__':
    main()
