"""Publish SFTPGo builds. Requires Python 3.12 and GitHub CLI; no pip packages."""

import base64
import copy
import hashlib
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, build_opener, HTTPRedirectHandler


PLATFORMS = {
    'Windows': ['setup-Happ.arm64.exe', 'setup-Happ.x64.exe'],
    'Linux': [f'Happ.linux.{arch}.{ext}' for arch in ('arm64', 'x64')
              for ext in ('deb', 'pkg.tar.zst', 'rpm')],
    'macOS': ['Happ.macOS.universal.dmg'],
}
MARKER = re.compile(r'<!-- happ-desktop-publisher: (.*?) -->', re.DOTALL)


class PublishError(RuntimeError):
    pass


class ApiError(PublishError):
    def __init__(self, status, message):
        super().__init__(f'GitHub HTTP {status}: {message}')
        self.status = status


def log(message):
    print(message, flush=True)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as output:
            output.write(message + '\n\n')


def source_name(name, version, build):
    # Insert version before the entire extension, including pkg.tar.zst.
    stem = name.split('.exe')[0] if name.startswith('setup-') else (
        name.split('.zip')[0] if name.startswith('update-') else
        '.'.join(name.split('.')[:3]))
    return f'{stem}.v{version}({build}){name[len(stem):]}'


def choose_builds(listings, version):
    builds = {}
    for platform, names in PLATFORMS.items():
        numbers = []
        for name in names:
            pattern = re.escape(source_name(name, version, 'BUILD')).replace('BUILD', r'(\d+)')
            for filename in listings[platform]:
                match = re.fullmatch(pattern, filename)
                if match:
                    numbers.append(int(match[1]))
        if not numbers:
            raise PublishError(f'No {platform} builds for {version}')
        builds[platform] = max(numbers)
    return builds


def installer_files(listings, version, builds):
    files = []
    for platform, names in PLATFORMS.items():
        for name in names:
            source = source_name(name, version, builds[platform])
            if source not in listings[platform]:
                raise PublishError(f'Incomplete {platform} build {builds[platform]}: missing {source}')
            files.append((platform, source, name))
    return files


def verify_zip(path, checksum):
    # Accept a bare digest, sha256sum output, or BSD shasum output.
    value = checksum.strip()
    match = re.fullmatch(r'([0-9a-fA-F]{64})(?:\s+\*?[^\r\n]+)?', value)
    if not match:
        match = re.fullmatch(r'SHA256\s*\([^\r\n]+\)\s*=\s*([0-9a-fA-F]{64})', value)
    if not match:
        raise PublishError(f'Invalid SHA256 file for {path.name}')
    expected = match[1].lower()
    with path.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != expected:
        raise PublishError(f'SHA256 mismatch for {path.name}')
    return actual


def updated_document(original, repo, version, hashes, silent_links):
    document = copy.deepcopy(original)
    changed = False
    for channel in ('beta', 'stable', 'beta_arm', 'stable_arm'):
        arch = 'arm64' if channel.endswith('_arm') else 'x64'
        block = document['windows'][channel]
        values = {
            'version': version,
            'link': f'https://github.com/{repo}/releases/download/{version}/setup-Happ.{arch}.exe',
            **({'hash_silent': hashes[arch], 'link_silent': silent_links[arch]}
               if arch in hashes else {}),
        }
        changed |= any(block.get(key) != value for key, value in values.items())
        block.update(values)
    if changed:
        document['filenum'] += 1
    return document, changed


def metadata(body, version):
    matches = MARKER.findall(body or '')
    if len(matches) != 1:
        raise PublishError(
            f'Found {len(matches)} publisher metadata markers for {version}. Restore exactly one '
            'happ-desktop-publisher HTML comment in the release description with schema 1, '
            'the version and original Windows, Linux and macOS build numbers from the Actions log.')
    try:
        data = json.loads(matches[0])
        if (data['version'] != version or data['schema'] != 1
                or not isinstance(data['builds'], dict) or set(data['builds']) != set(PLATFORMS)
                or any(type(n) is not int or n < 0 for n in data['builds'].values())):
            raise ValueError('Invalid metadata')
        hashes = data.get('hashes', {})
        if not isinstance(hashes, dict) or any(
                arch not in ('arm64', 'x64') or not re.fullmatch(r'[0-9a-f]{64}', digest)
                for arch, digest in hashes.items()):
            raise ValueError('Invalid hashes')
        return data
    except (ValueError, KeyError, TypeError) as error:
        raise PublishError('Invalid publisher metadata in release description') from error


def body_with_metadata(body, data):
    marker = '<!-- happ-desktop-publisher: ' + json.dumps(data, sort_keys=True) + ' -->'
    if MARKER.search(body):
        return MARKER.sub(lambda _: marker, body)
    return body + '\n\n' + marker


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward credentials to redirected destinations.
        return None


class SFTPGo:
    BASE = 'https://files.2kk.uk/api/v2/user/'
    DIRECTORIES = {
        'Windows': '/Desktop/HAPP/Windows',
        'Linux': '/Desktop/HAPP/Linux',
        'macOS': '/Desktop/HAPP/MacOS',
    }

    def __init__(self, username, password):
        if not username or not password:
            raise PublishError('Set UPLOAD_USERNAME and UPLOAD_PASSWORD secrets')
        self.basic = 'Basic ' + base64.b64encode(f'{username}:{password}'.encode()).decode()
        self.token = None
        self.opener = build_opener(NoRedirect())

    def authenticate(self):
        request = Request(self.BASE + 'token', headers={'Authorization': self.basic})
        try:
            with self.opener.open(request, timeout=120) as response:
                data = json.load(response)
        except HTTPError as error:
            raise PublishError(f'SFTPGo authentication failed: HTTP {error.code}') from error
        except (OSError, ValueError) as error:
            raise PublishError(f'SFTPGo authentication failed: {type(error).__name__}') from error
        token = data.get('access_token') if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip() or any(c.isspace() for c in token):
            raise PublishError('SFTPGo returned an invalid access token')
        self.token = token

    def request(self, resource, path):
        url = self.BASE + resource + '?path=' + quote(path, safe='')
        if not self.token:
            self.authenticate()
        for attempt in range(2):
            request = Request(url, headers={'Authorization': 'Bearer ' + self.token})
            try:
                return self.opener.open(request, timeout=120)
            except HTTPError as error:
                if error.code == 401 and attempt == 0:
                    error.close()
                    self.authenticate()
                elif error.code < 500 and error.code != 429:
                    raise PublishError(f'SFTPGo HTTP {error.code} reading {path}') from error
                else:
                    raise

    def listing(self, platform):
        path = self.DIRECTORIES[platform]
        try:
            with self.request('dirs', path) as response:
                entries = json.load(response)
        except (OSError, ValueError) as error:
            raise PublishError(f'Cannot list SFTPGo {path}: {type(error).__name__}') from error
        if not isinstance(entries, list):
            raise PublishError(f'Invalid SFTPGo directory listing for {path}')
        files = set()
        for entry in entries:
            if (not isinstance(entry, dict) or not isinstance(entry.get('name'), str)
                    or not isinstance(entry.get('mode', 0), int)):
                raise PublishError(f'Invalid SFTPGo directory entry in {path}')
            name = entry['name']
            # Go FileMode uses bit 31 for directories and bit 27 for symlinks.
            if entry.get('mode', 0) & ((1 << 31) | (1 << 27)):
                continue
            if name not in ('', '.', '..') and '/' not in name and '\\' not in name:
                files.add(name)
        return files

    def download(self, platform, source, target):
        path = self.DIRECTORIES[platform] + '/' + source
        for attempt in range(3):
            try:
                with self.request('files', path) as response, target.open('wb') as output:
                    expected_size = response.headers.get('Content-Length')
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
                    if expected_size is not None and output.tell() != int(expected_size):
                        raise OSError('Incomplete SFTPGo download')
                if not target.stat().st_size:
                    raise PublishError(f'Empty SFTPGo file: {source}')
                return
            except (OSError, IncompleteRead) as error:
                if attempt == 2:
                    raise PublishError(f'Cannot download {source}: {type(error).__name__}') from error
                time.sleep(2 ** attempt)


class GitHub:
    def __init__(self, repo, token):
        self.repo = repo
        self.token = token

    def api(self, path, method='GET', data=None):
        request = Request('https://api.github.com/repos/' + self.repo + '/' + path,
                          data=json.dumps(data).encode() if data is not None else None,
                          headers={'Authorization': f'Bearer {self.token}',
                                   'Accept': 'application/vnd.github+json',
                                   'X-GitHub-Api-Version': '2022-11-28',
                                   'Content-Type': 'application/json'}, method=method)
        try:
            with build_opener(NoRedirect()).open(request, timeout=120) as response:
                content = response.read()
                return json.loads(content) if content else None
        except HTTPError as error:
            try:
                message = json.loads(error.read()).get('message', 'Request failed')
            except ValueError:
                message = 'Request failed'
            raise ApiError(error.code, message) from error

    def optional(self, path):
        try:
            return self.api(path)
        except ApiError as error:
            if error.status == 404:
                return None
            raise

    def pages(self, path):
        result = []
        for page in range(1, 10000):
            batch = self.api(f'{path}{"&" if "?" in path else "?"}per_page=100&page={page}')
            result.extend(batch)
            if len(batch) < 100:
                return result
        raise PublishError('Too many GitHub API pages')

    def release(self, tag):
        return self.optional('releases/tags/' + quote(tag, safe=''))

    def assets(self, release):
        return self.pages(f'releases/{release["id"]}/assets')

    def upload(self, tag, path, replace=False):
        command = ['gh', 'release', 'upload', tag, str(path), '--repo', self.repo]
        if replace:
            command.append('--clobber')
        subprocess.run(command, check=True)

    def verify_existing_asset(self, tag, asset, expected_hash):
        if asset.get('state') != 'uploaded':
            raise PublishError(f'Existing asset is incomplete: {asset["name"]}; remove it manually before retrying')
        digest = asset.get('digest')
        if not digest or not digest.startswith('sha256:'):
            # Older GitHub assets may not expose a digest. Download without changing them.
            with tempfile.TemporaryDirectory(prefix='happ-existing-') as temporary:
                subprocess.run(['gh', 'release', 'download', tag, '--repo', self.repo,
                                '--pattern', asset['name'], '--dir', temporary], check=True)
                with (Path(temporary) / asset['name']).open('rb') as stream:
                    digest = 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest.lower() != 'sha256:' + expected_hash:
            raise PublishError(f'Existing asset has different contents: {asset["name"]}; not replacing it')

    def read_document(self, branch):
        entry = self.api('contents/release?ref=' + quote(branch, safe=''))
        return json.loads(base64.b64decode(entry['content'])), entry['sha']

    def write_document(self, branch, version, hashes, silent_links):
        for attempt in range(3):
            original, sha = self.read_document(branch)
            document, changed = updated_document(original, self.repo, version, hashes, silent_links)
            if not changed:
                return False
            content = (json.dumps(document, indent=2, ensure_ascii=False) + '\n').encode()
            try:
                self.api('contents/release', 'PUT', {
                    'message': f'release: update desktop to {version}', 'branch': branch,
                    'sha': sha, 'content': base64.b64encode(content).decode(),
                })
                return True
            except ApiError as error:
                if error.status != 409 or attempt == 2:
                    raise
        return False


def prepare_silent(github, cloud, listing, data, directory):
    """Check all ZIPs before publishing anything. Return verified hashes, links and new uploads."""
    version = data['version']
    build = data['builds']['Windows']
    previous = data.get('hashes', {})
    hashes, links, uploads = {}, {}, []
    assets = None
    for arch in ('arm64', 'x64'):
        name = f'update-Happ.{arch}.zip'
        source = source_name(name, version, build)
        checksum = source + '.sha256'
        missing = [file for file in (source, checksum) if file not in listing]
        if missing:
            log(f'Skipping silent update {arch}: missing {", ".join(missing)}. '
                'Existing link_silent and hash_silent will be preserved.')
            continue
        if assets is None:
            silent = github.release('silent_update')
            if not silent or silent.get('draft') or silent.get('immutable'):
                raise PublishError('silent_update must exist, be published and allow adding assets')
            assets = {asset['name']: asset for asset in github.assets(silent)}

        if source in assets and arch in previous:
            # The original run pinned the verified ZIP hash before uploading it.
            digest = previous[arch]
        else:
            path = directory / name
            checksum_path = directory / (name + '.sha256')
            log(f'Downloading {source} and its SHA256 checksum')
            cloud.download('Windows', source, path)
            cloud.download('Windows', checksum, checksum_path)
            digest = verify_zip(path, checksum_path.read_text(encoding='utf-8-sig'))
            if arch in previous and previous[arch] != digest:
                raise PublishError('ZIP contents changed since the previous attempt for this build')
        if source in assets:
            github.verify_existing_asset('silent_update', assets[source], digest)
            log(f'Already uploaded and verified: silent_update/{source}')
        else:
            uploads.append(path.replace(directory / source))
        hashes[arch] = digest
        links[arch] = (f'https://github.com/{github.repo}/releases/download/silent_update/'
                       + quote(source, safe=''))
    return hashes, links, uploads


def publish(github, cloud, version, stable, with_silent, description, directory):
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise PublishError('Version must contain three numbers, e.g. 4.9.0 (no v prefix)')
    if 'happ-desktop-publisher:' in description:
        raise PublishError('Description contains a reserved publisher marker')
    existing = github.release(version)
    data = metadata(existing.get('body'), version) if existing else None
    published = bool(existing and not existing['draft'])
    if published and not stable:
        log(f'Release {version} already exists; its status and files are unchanged.')
        return
    if stable:
        # Validate main before making changes to GitHub.
        original, _ = github.read_document('main')
        updated_document(original, github.repo, version, {}, {})

    expected_assets = {name for names in PLATFORMS.values() for name in names}
    publish_status = not published
    if published:
        actual_assets = {a['name'] for a in github.assets(existing) if a['state'] == 'uploaded'}
        if not expected_assets <= actual_assets:
            raise PublishError('Published release is missing installers; refusing to replace published files')
        latest = github.optional('releases/latest')
        publish_status = existing['prerelease'] or not latest or latest['id'] != existing['id']
        if publish_status and existing.get('immutable'):
            raise PublishError('Cannot promote an immutable release')

    # Published installers are pinned by the marker, even if newer builds are now available.
    listings = {}
    if not published:
        listings = {platform: cloud.listing(platform) for platform in PLATFORMS}
        if data is None:
            data = {'schema': 1, 'version': version, 'builds': choose_builds(listings, version)}
        for platform, source, name in installer_files(listings, version, data['builds']):
            log(f'Downloading {source}')
            cloud.download(platform, source, directory / name)
    log(f'Selected {version} builds: ' + json.dumps(data['builds'], sort_keys=True))

    hashes, silent_links, uploads = {}, {}, []
    if stable and with_silent:
        windows = cloud.listing('Windows') if published else listings['Windows']
        hashes, silent_links, uploads = prepare_silent(github, cloud, windows, data, directory)
    log('All required downloads and checks succeeded.')

    # Persist verified hashes before uploading so retries cannot mix different ZIP contents.
    previous = data.get('hashes', {})
    changed_hashes = any(previous.get(arch) != digest for arch, digest in hashes.items())
    if changed_hashes:
        data['hashes'] = {**previous, **hashes}
        data.pop('completed', None)
    if not existing:
        notes = description.replace(r'\n', '\n') or 'Coming soon'
        existing = github.api('releases', 'POST', {
            'tag_name': version, 'target_commitish': 'main', 'name': version,
            'body': body_with_metadata(notes, data),
            'draft': True, 'prerelease': not stable,
        })
    elif changed_hashes:
        existing = github.api(f'releases/{existing["id"]}', 'PATCH', {
            'body': body_with_metadata(existing.get('body'), data),
        })
    if existing['draft']:
        for name in sorted(expected_assets):
            github.upload(version, directory / name, replace=True)
    if publish_status:
        existing = github.api(f'releases/{existing["id"]}', 'PATCH', {
            'draft': False, 'prerelease': not stable, 'make_latest': 'true' if stable else 'false',
        })
    log(f'{"Latest Release" if stable else "PreRelease"}: {existing["html_url"]}')
    if not stable:
        return

    for path in uploads:
        github.upload('silent_update', path)
        log(f'Added silent_update/{path.name}')
    changed = github.write_document('main', version, hashes, silent_links)
    log('release committed to main.' if changed else 'release is already up to date.')
    if not data.get('completed'):
        data['completed'] = True
        data.pop('mode', None)
        github.api(f'releases/{existing["id"]}', 'PATCH', {
            'body': body_with_metadata(existing.get('body'), data),
        })
    log('All publication stages completed.')


def main():
    try:
        github = GitHub(os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'])
        cloud = SFTPGo(os.environ.get('UPLOAD_USERNAME'), os.environ.get('UPLOAD_PASSWORD'))
        with tempfile.TemporaryDirectory(prefix='happ-release-') as temporary:
            publish(github, cloud, os.environ.get('INPUT_VERSION', '').strip(),
                    os.environ.get('INPUT_RELEASE', 'true') == 'true',
                    os.environ.get('INPUT_WITH_SILENT', 'true') == 'true',
                    os.environ.get('INPUT_DESCRIPTION', ''), Path(temporary))
    except (PublishError, KeyError, ValueError, URLError, OSError, subprocess.CalledProcessError) as error:
        log(f'Publication failed: {error}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
