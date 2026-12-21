import base64
import copy
import hashlib
import io
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('publisher', Path(__file__).parents[1] / 'scripts/publish_desktop.py')
p = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(p)


ZIPS = ['update-Happ.arm64.zip', 'update-Happ.x64.zip']


def document():
    return {'filenum': 58, 'linux': {}, 'macos': {}, 'windows': {
        channel: {'version': '4.8.3', 'link': 'old', 'link_silent': 'unchanged',
                  'hash_silent': 'old', 'details': 'keep', 'update': {'warnalways': 'keep'}}
        for channel in ('beta', 'stable', 'beta_arm', 'stable_arm')}}


class Cloud:
    def __init__(self, build=100):
        self.build = build
        self.version = '4.9.0'
        self.builds = {}
        self.downloads = []
        self.missing = set()
        self.bad_hash = False

    def listing(self, platform):
        names = list(p.PLATFORMS[platform])
        if platform == 'Windows':
            names += ZIPS + [x + '.sha256' for x in ZIPS]
        return {p.source_name(name, self.version, number) for name in names
                for number in (99, self.builds.get(platform, self.build))} - self.missing

    def download(self, platform, source, target):
        self.downloads.append(source)
        if target.name.endswith('.sha256'):
            payload = target.name.removesuffix('.sha256').encode()
            digest = '0' * 64 if self.bad_hash else hashlib.sha256(payload).hexdigest()
            target.write_text(digest + '  original-versioned-file.zip\n')
        else:
            target.write_bytes(target.name.encode())


class FakeGitHub(p.GitHub):
    def __init__(self):
        super().__init__('Happ-proxy/happ-desktop', 'fake')
        self.releases = {'silent_update': {'id': 1, 'tag_name': 'silent_update', 'draft': False}}
        self.documents = {'main': document()}
        self.latest = None
        self.uploads = []
        self.writes = []
        self.calls = []
        self.asset_names = {}
        self.asset_digests = {}
        self.conflicts = 0
        self.fail_upload = None
        self.fail_completed = False

    def api(self, path, method='GET', data=None):
        self.calls.append((path, method, copy.deepcopy(data)))
        if path.startswith('releases/tags/'):
            tag = path.removeprefix('releases/tags/')
            if tag not in self.releases:
                raise p.ApiError(404, 'Not found')
            return copy.deepcopy(self.releases[tag])
        if path == 'releases/latest':
            if self.latest is None:
                raise p.ApiError(404, 'No Latest release')
            return copy.deepcopy(self.releases[self.latest])
        if path.startswith('contents/release?ref='):
            from urllib.parse import unquote
            branch = unquote(path.split('=', 1)[1])
            return {'content': base64.b64encode(json.dumps(self.documents[branch]).encode()).decode(), 'sha': 'current'}
        if path == 'contents/release' and method == 'PUT':
            if self.conflicts:
                self.conflicts -= 1
                self.documents[data['branch']]['filenum'] += 1
                raise p.ApiError(409, 'Concurrent change')
            self.documents[data['branch']] = json.loads(base64.b64decode(data['content']))
            self.writes.append(data['branch'])
            return {}
        if path == 'releases' and method == 'POST':
            result = dict(data, id=2, html_url='https://github.com/release')
            self.releases[data['tag_name']] = result
            return copy.deepcopy(result)
        if path.startswith('releases/') and '/assets' in path:
            release_id = int(path.split('/')[1])
            return [{'name': name, 'state': 'uploaded',
                     'digest': self.asset_digests.get((release_id, name))}
                    for name in self.asset_names.get(release_id, set())]
        if path.startswith('releases/') and method == 'PATCH':
            if self.fail_completed and '"completed": true' in data.get('body', ''):
                self.fail_completed = False
                raise p.ApiError(500, 'Failed final metadata update')
            release = next(r for r in self.releases.values() if r['id'] == int(path.split('/')[1]))
            release.update(data)
            if data.get('make_latest') == 'true':
                self.latest = release['tag_name']
            return copy.deepcopy(release)
        raise AssertionError((path, method, data))

    def upload(self, tag, path, replace=False):
        if tag == 'silent_update':
            assert not replace, 'Silent update files must never be replaced'
        if self.fail_upload == path.name:
            self.fail_upload = None
            raise p.PublishError('Upload interrupted')
        self.uploads.append((tag, path.name))
        self.asset_names.setdefault(self.releases[tag]['id'], set()).add(path.name)
        self.asset_digests[(self.releases[tag]['id'], path.name)] = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.gh = FakeGitHub()
        self.cloud = Cloud()
        log_patch = patch.object(p, 'log')
        log_patch.start()
        self.addCleanup(log_patch.stop)

    def run_publish(self, stable=False, with_silent=True):
        p.publish(self.gh, self.cloud, '4.9.0', stable, with_silent, 'Coming soon', self.directory)

    def test_numeric_selection_and_exact_version(self):
        listings = {x: self.cloud.listing(x) for x in p.PLATFORMS}
        listings['Windows'].add('setup-Happ.x64.v14.9.0(999).exe')
        listings['Linux'].add('Happ.linux.x64.v4.9.0(348).deb')
        self.assertEqual(p.choose_builds(listings, '4.9.0'), {'Windows': 100, 'Linux': 348, 'macOS': 100})

    def test_final_names(self):
        self.run_publish()
        expected = {'setup-Happ.arm64.exe', 'setup-Happ.x64.exe', 'Happ.macOS.universal.dmg',
                    'Happ.linux.arm64.deb', 'Happ.linux.arm64.rpm', 'Happ.linux.arm64.pkg.tar.zst',
                    'Happ.linux.x64.deb', 'Happ.linux.x64.rpm', 'Happ.linux.x64.pkg.tar.zst'}
        self.assertEqual({name for _, name in self.gh.uploads}, expected)

    def test_incomplete_newest_build_does_not_fall_back(self):
        self.cloud.missing.add('Happ.linux.x64.v4.9.0(100).rpm')
        with self.assertRaisesRegex(p.PublishError, 'Incomplete Linux'):
            self.run_publish(True)
        self.assertFalse(self.gh.uploads)
        self.assertNotIn('4.9.0', self.gh.releases)

    def test_bad_hash_prevents_all_mutations(self):
        self.cloud.bad_hash = True
        with self.assertRaisesRegex(p.PublishError, 'SHA256 mismatch'):
            self.run_publish(True)
        self.assertFalse(any(method != 'GET' for _, method, _ in self.gh.calls))

    def test_missing_matching_checksum(self):
        self.cloud.missing.add('update-Happ.x64.v4.9.0(100).zip.sha256')
        self.run_publish(True)
        result = self.gh.documents['main']['windows']
        for channel in ('beta', 'stable'):
            self.assertEqual(result[channel]['link_silent'], 'unchanged')
            self.assertEqual(result[channel]['hash_silent'], 'old')
            self.assertEqual(result[channel]['version'], '4.9.0')
        self.assertIn('arm64.v4.9.0', result['stable_arm']['link_silent'])
        self.assertEqual(sum(tag == 'silent_update' for tag, _ in self.gh.uploads), 1)
        self.assertFalse(any('update-Happ.x64' in name for name in self.cloud.downloads))

    def test_missing_zip_with_remaining_checksum_is_skipped(self):
        self.cloud.missing.add('update-Happ.arm64.v4.9.0(100).zip')
        self.run_publish(True)
        result = self.gh.documents['main']['windows']
        for channel in ('beta_arm', 'stable_arm'):
            self.assertEqual(result[channel]['link_silent'], 'unchanged')
            self.assertEqual(result[channel]['hash_silent'], 'old')
        self.assertEqual(sum(tag == 'silent_update' for tag, _ in self.gh.uploads), 1)

    def test_no_silent_files_still_publishes_all_installers(self):
        del self.gh.releases['silent_update']
        for name in ZIPS:
            for suffix in ('', '.sha256'):
                self.cloud.missing.add(p.source_name(name + suffix, '4.9.0', 100))
        self.run_publish(True)
        result = self.gh.documents['main']
        self.assertEqual(result['filenum'], 59)
        for block in result['windows'].values():
            self.assertEqual(block['link_silent'], 'unchanged')
            self.assertEqual(block['hash_silent'], 'old')
            self.assertEqual(block['version'], '4.9.0')
        self.assertEqual(len(self.gh.uploads), 9)

    def test_optional_updates_do_not_select_installer_build(self):
        listings = {platform: self.cloud.listing(platform) for platform in p.PLATFORMS}
        listings['Windows'].add('update-Happ.x64.v4.9.0(999).zip')
        self.assertEqual(p.choose_builds(listings, '4.9.0')['Windows'], 100)

    def test_prerelease_ignores_silent_flag(self):
        for with_silent in (True, False):
            with self.subTest(with_silent=with_silent):
                self.gh = FakeGitHub()
                self.cloud = Cloud()
                self.run_publish(False, with_silent)
                self.assertTrue(self.gh.releases['4.9.0']['prerelease'])
                self.assertIsNone(self.gh.latest)
                self.assertFalse(self.gh.writes)
                self.assertEqual(len(self.cloud.downloads), 9)
                self.assertTrue(all(tag == '4.9.0' for tag, _ in self.gh.uploads))
                self.assertFalse(any('silent_update' in path for path, _, _ in self.gh.calls))

    def test_stable_commits_only_main_once(self):
        before = copy.deepcopy(self.gh.documents['main'])
        self.run_publish(True)
        self.assertEqual(self.gh.writes, ['main'])
        result = self.gh.documents['main']
        self.assertEqual(result['filenum'], 59)
        for channel, block in result['windows'].items():
            arch = 'arm64' if channel.endswith('_arm') else 'x64'
            self.assertEqual(block['version'], '4.9.0')
            self.assertTrue(block['link'].endswith(f'/4.9.0/setup-Happ.{arch}.exe'))
            self.assertEqual(block['hash_silent'], hashlib.sha256(f'update-Happ.{arch}.zip'.encode()).hexdigest())
            self.assertEqual(block['link_silent'],
                             f'https://github.com/Happ-proxy/happ-desktop/releases/download/'
                             f'silent_update/update-Happ.{arch}.v4.9.0%28100%29.zip')
            for key in ('details', 'update'):
                self.assertEqual(block[key], before['windows'][channel][key])
        self.assertEqual(result['linux'], before['linux'])
        self.assertEqual(result['macos'], before['macos'])
        self.assertEqual(set(self.gh.uploads[-2:]), {('silent_update', p.source_name(name, '4.9.0', 100))
                                                   for name in ZIPS})
        self.run_publish(True)
        self.assertEqual(self.gh.writes, ['main'])

    def test_completed_4811_recovers_manual_rollback_without_replacing_installers(self):
        version = '4.8.11'
        builds = {'Windows': 650, 'macOS': 277, 'Linux': 354}
        self.cloud.version = version
        self.cloud.builds = builds
        original = copy.deepcopy(self.gh.documents['main'])

        def publish():
            p.publish(self.gh, self.cloud, version, True, True, 'Original', self.directory)

        publish()
        published = copy.deepcopy(self.gh.documents['main'])
        release = self.gh.releases[version]
        self.assertTrue(p.metadata(release['body'], version)['completed'])
        release['body'] = release['body'].replace('Original', 'Edited\n\nRelease notes')
        release['prerelease'] = True
        self.gh.latest = None
        self.gh.documents['main'] = original
        self.cloud.downloads.clear()
        self.gh.uploads.clear()
        self.gh.writes.clear()
        publish()
        self.assertFalse(release['prerelease'])
        self.assertEqual(self.gh.latest, version)
        self.assertEqual(self.gh.documents['main'], published)
        self.assertEqual(self.gh.writes, ['main'])
        self.assertEqual(p.metadata(release['body'], version)['builds'], builds)
        self.assertTrue(release['body'].startswith('Edited\n\nRelease notes'))
        self.assertFalse(self.gh.uploads)
        self.assertFalse(self.cloud.downloads)
        self.gh.calls.clear()
        publish()
        self.assertTrue(all(method == 'GET' for _, method, _ in self.gh.calls))
        self.assertEqual(self.gh.writes, ['main'])
        self.assertFalse(self.gh.uploads)

    def test_latest_can_be_restored_independently_of_config(self):
        self.run_publish(True, False)
        self.gh.latest = 'another'
        self.gh.releases['another'] = {'id': 42}
        self.gh.calls.clear()
        with patch.object(self.cloud, 'listing', side_effect=AssertionError):
            self.run_publish(True, False)
        self.assertEqual(self.gh.latest, '4.9.0')
        self.assertEqual(self.gh.writes, ['main'])
        self.assertEqual([method for _, method, _ in self.gh.calls if method != 'GET'], ['PATCH'])

    def test_enable_silent_after_completed_release(self):
        self.run_publish(True, False)
        self.assertEqual(self.gh.latest, '4.9.0')
        self.assertEqual(len(self.gh.uploads), 9)
        self.assertFalse(any('silent_update' in path for path, _, _ in self.gh.calls))
        self.assertFalse(any('update-Happ' in source for source in self.cloud.downloads))
        for block in self.gh.documents['main']['windows'].values():
            self.assertEqual(block['version'], '4.9.0')
            self.assertEqual(block['hash_silent'], 'old')
            self.assertEqual(block['link_silent'], 'unchanged')
        self.gh.uploads.clear()
        self.run_publish(True, True)
        self.assertEqual(self.gh.writes, ['main', 'main'])
        self.assertEqual(self.gh.documents['main']['filenum'], 60)
        self.assertEqual(set(self.gh.uploads), {
            ('silent_update', 'update-Happ.x64.v4.9.0(100).zip'),
            ('silent_update', 'update-Happ.arm64.v4.9.0(100).zip')})
        after = copy.deepcopy(self.gh.documents['main'])
        self.run_publish(True, False)
        self.assertEqual(self.gh.documents['main'], after)
        self.assertEqual(len(self.gh.writes), 2)

    def test_repair_missing_silent_asset_without_commit(self):
        self.run_publish(True)
        name = 'update-Happ.x64.v4.9.0(100).zip'
        self.gh.asset_names[1].remove(name)
        self.gh.uploads.clear()
        self.run_publish(True)
        self.assertEqual(self.gh.uploads, [('silent_update', name)])
        self.assertEqual(self.gh.writes, ['main'])

    def test_completed_release_verifies_published_zip_before_repair(self):
        self.run_publish(True)
        self.gh.documents['main'] = document()
        self.gh.asset_digests[(1, 'update-Happ.x64.v4.9.0(100).zip')] = 'sha256:' + '0' * 64
        self.gh.calls.clear()
        with self.assertRaisesRegex(p.PublishError, 'different contents'):
            self.run_publish(True)
        self.assertTrue(all(method == 'GET' for _, method, _ in self.gh.calls))

    def test_release_notes_and_manual_edits_are_preserved(self):
        notes = r'- Один\n- Два\n\nПуть C:\tmp | текст' + '\r\n\r\nКонец'
        p.publish(self.gh, self.cloud, '4.9.0', False, True, notes, self.directory)
        release = self.gh.releases['4.9.0']
        expected = '- Один\n- Два\n\nПуть C:\\tmp | текст\r\n\r\nКонец'
        self.assertEqual(release['body'].split('\n\n<!--')[0], expected)
        release['body'] = 'Manual edits\n' + release['body'] + '\nFooter'
        before = p.MARKER.sub('', release['body'])
        self.run_publish(True)
        self.assertEqual(p.MARKER.sub('', release['body']), before)
        self.assertEqual(len(p.MARKER.findall(release['body'])), 1)

    def test_promotion_preserves_installers_and_uses_original_build(self):
        self.run_publish()
        self.cloud.build = 200
        # Keep the original build available alongside the newer one.
        listing = self.cloud.listing
        self.cloud.listing = lambda platform: listing(platform) | Cloud(100).listing(platform)
        self.cloud.downloads.clear()
        self.run_publish(True)
        self.assertEqual(len(self.gh.uploads), 11)
        self.assertEqual(len(self.cloud.downloads), 4)
        self.assertTrue(all('(100)' in name for name in self.cloud.downloads))
        self.assertFalse(self.gh.releases['4.9.0']['prerelease'])

    def test_missing_or_duplicate_metadata_fails_without_mutation(self):
        self.run_publish()
        release = self.gh.releases['4.9.0']
        self.gh.calls.clear()
        for body in ('Removed metadata', release['body'] * 2):
            release['body'] = body
            with self.assertRaisesRegex(p.PublishError, 'Restore exactly one'):
                self.run_publish(True)
        self.assertTrue(all(method == 'GET' for _, method, _ in self.gh.calls))
        self.assertEqual(len(self.gh.uploads), 9)

    def test_retry_after_partial_draft_upload(self):
        self.gh.fail_upload = 'setup-Happ.x64.exe'
        with self.assertRaises(p.PublishError):
            self.run_publish(True)
        self.assertTrue(self.gh.releases['4.9.0']['draft'])
        self.assertFalse(self.gh.writes)
        self.run_publish(True)
        self.assertEqual(self.gh.documents['main']['filenum'], 59)

    def test_retry_after_partial_silent_upload(self):
        self.gh.fail_upload = 'update-Happ.x64.v4.9.0(100).zip'
        with self.assertRaises(p.PublishError):
            self.run_publish(True)
        self.assertFalse(self.gh.releases['4.9.0']['draft'])
        self.assertFalse(self.gh.writes)
        self.run_publish(True)
        self.assertEqual(self.gh.writes, ['main'])
        self.assertEqual(sum(tag == '4.9.0' for tag, _ in self.gh.uploads), 9)
        self.assertEqual(sum(tag == 'silent_update' for tag, _ in self.gh.uploads), 2)

    def test_older_silent_assets_are_preserved(self):
        old_names = {'update-Happ.x64.zip', 'update-Happ.x64.v4.8.3(90).zip', 'other.txt'}
        self.gh.asset_names[1] = set(old_names)
        self.run_publish(True)
        self.assertTrue(old_names <= self.gh.asset_names[1])
        self.assertEqual(len(self.gh.asset_names[1]), len(old_names) + 2)
        self.assertFalse(any(name in old_names for tag, name in self.gh.uploads))

    def test_conflicting_existing_silent_asset_is_not_replaced(self):
        name = 'update-Happ.x64.v4.9.0(100).zip'
        self.gh.asset_names[1] = {name}
        self.gh.asset_digests[(1, name)] = 'sha256:' + '0' * 64
        with self.assertRaisesRegex(p.PublishError, 'different contents'):
            self.run_publish(True)
        self.assertFalse(self.gh.uploads)
        self.assertFalse(self.gh.writes)
        self.assertFalse(any(method != 'GET' for _, method, _ in self.gh.calls))

    def test_existing_asset_without_digest_is_downloaded_for_verification(self):
        name = 'update-Happ.x64.v4.9.0(100).zip'
        payload = b'existing ZIP contents'
        def download(command, check):
            self.assertEqual(command[:3], ['gh', 'release', 'download'])
            (Path(command[-1]) / name).write_bytes(payload)
        with patch.object(p.subprocess, 'run', side_effect=download):
            self.gh.verify_existing_asset('silent_update', {'name': name, 'state': 'uploaded'},
                                          hashlib.sha256(payload).hexdigest())

    def test_retry_after_commit_does_not_increment_twice(self):
        self.gh.fail_completed = True
        with self.assertRaises(p.ApiError):
            self.run_publish(True)
        self.run_publish(True)
        self.assertEqual(self.gh.documents['main']['filenum'], 59)
        self.assertEqual(self.gh.writes, ['main'])

    def test_changed_zip_on_resume_is_rejected(self):
        self.gh.fail_upload = 'update-Happ.x64.v4.9.0(100).zip'
        with self.assertRaises(p.PublishError):
            self.run_publish(True)
        original_download = self.cloud.download
        def changed_download(platform, source, target):
            original_download(platform, source, target)
            if target.name == 'update-Happ.x64.zip':
                target.write_bytes(b'changed payload')
            elif target.name == 'update-Happ.x64.zip.sha256':
                target.write_text(hashlib.sha256(b'changed payload').hexdigest())
        self.cloud.download = changed_download
        count = len(self.gh.uploads)
        with self.assertRaisesRegex(p.PublishError, 'ZIP contents changed'):
            self.run_publish(True)
        self.assertEqual(len(self.gh.uploads), count)

    def test_main_conflict_recalculates_from_current_document(self):
        self.gh.conflicts = 1
        self.run_publish(True)
        self.assertEqual(self.gh.documents['main']['filenum'], 60)
        self.assertEqual(self.gh.writes, ['main'])

    def test_protected_main_is_not_bypassed(self):
        original_api = self.gh.api
        def protected(path, method='GET', data=None):
            if method == 'PUT':
                raise p.ApiError(403, 'Protected branch')
            return original_api(path, method, data)
        self.gh.api = protected
        with self.assertRaisesRegex(p.ApiError, 'Protected branch'):
            self.run_publish(True)
        self.assertEqual(self.gh.documents['main']['filenum'], 58)

    def test_sha256_formats(self):
        path = self.directory / 'sample.zip'
        path.write_bytes(b'hello')
        digest = hashlib.sha256(b'hello').hexdigest()
        for text in (digest, digest.upper() + '\n', digest + ' *sample.zip', 'SHA256 (sample.zip) = ' + digest):
            self.assertEqual(p.verify_zip(path, text), digest)
        with self.assertRaises(p.PublishError):
            p.verify_zip(path, 'bad checksum')

    def test_invalid_version(self):
        with self.assertRaisesRegex(p.PublishError, 'Version must'):
            p.publish(self.gh, self.cloud, '4.9.0;command', True, True, '', self.directory)
        self.assertFalse(self.gh.calls)

    def test_listing_failure_prevents_publication(self):
        with patch.object(self.cloud, 'listing', side_effect=p.PublishError('Cannot list SFTPGo')):
            with self.assertRaisesRegex(p.PublishError, 'Cannot list SFTPGo'):
                self.run_publish(True)
        self.assertFalse(any(method != 'GET' for _, method, _ in self.gh.calls))


class SFTPGoTests(unittest.TestCase):
    def setUp(self):
        self.cloud = p.SFTPGo('юзер', 'secret')
        self.base = 'https://files.2kk.uk/api/v2/user/'

    @staticmethod
    def file_response(payload, length):
        response = io.BytesIO(payload)
        response.headers = {'Content-Length': str(length)}
        return response

    def test_token_listings_and_binary_download(self):
        name = 'Happ.macOS.universal.v4.8.11(277).dmg'
        entries = [{'name': name, 'size': 3, 'mode': 420}, {'name': 'folder', 'mode': 1 << 31},
                   {'name': 'symlink', 'mode': 1 << 27}, {'name': '../other'}, {'name': 'a/b'}]
        responses = [io.BytesIO(b'{"access_token":"jwt"}'), io.BytesIO(b'[]'), io.BytesIO(b'[]'),
                     io.BytesIO(json.dumps(entries).encode()), self.file_response(b'\x01\x00\xff', 3)]
        with patch.object(self.cloud.opener, 'open', side_effect=responses) as get:
            self.cloud.listing('Windows')
            self.cloud.listing('Linux')
            self.assertEqual(self.cloud.listing('macOS'), {name})
            with tempfile.TemporaryDirectory() as temp:
                target = Path(temp) / 'mac.dmg'
                self.cloud.download('macOS', name, target)
                self.assertEqual(target.read_bytes(), b'\x01\x00\xff')
        requests = [call.args[0] for call in get.call_args_list]
        self.assertTrue(all(request.get_method() == 'GET' for request in requests))
        self.assertEqual([request.full_url for request in requests], [
            self.base + 'token',
            self.base + 'dirs?path=%2FDesktop%2FHAPP%2FWindows',
            self.base + 'dirs?path=%2FDesktop%2FHAPP%2FLinux',
            self.base + 'dirs?path=%2FDesktop%2FHAPP%2FMacOS',
            self.base + 'files?path=%2FDesktop%2FHAPP%2FMacOS%2FHapp.macOS.universal.v4.8.11%28277%29.dmg'])
        self.assertEqual(requests[0].get_header('Authorization'),
                         'Basic ' + base64.b64encode('юзер:secret'.encode()).decode())
        self.assertTrue(all(req.get_header('Authorization') == 'Bearer jwt' for req in requests[1:]))

    def test_short_download_is_retried_and_never_accepted(self):
        self.cloud.token = 'jwt'
        with tempfile.TemporaryDirectory() as temp, patch.object(p.time, 'sleep'):
            target = Path(temp) / 'installer'
            replies = [self.file_response(b'partial', 20), self.file_response(b'good', 4)]
            with patch.object(self.cloud.opener, 'open', side_effect=replies):
                self.cloud.download('Windows', 'installer.exe', target)
            self.assertEqual(target.read_bytes(), b'good')
            replies = [self.file_response(b'partial', 20) for _ in range(3)]
            with patch.object(self.cloud.opener, 'open', side_effect=replies):
                with self.assertRaisesRegex(p.PublishError, 'Cannot download installer.exe'):
                    self.cloud.download('Windows', 'installer.exe', target)

    def test_expired_token_refreshes_only_once(self):
        for status in (200, 401):
            with self.subTest(status=status):
                self.cloud.token = 'old'
                responses = [p.HTTPError(self.base, 401, 'expired', {}, None),
                             io.BytesIO(b'{"access_token":"new"}'),
                             io.BytesIO(b'[]') if status == 200 else p.HTTPError(self.base, 401, 'failed', {}, None)]
                with patch.object(self.cloud.opener, 'open', side_effect=responses) as get:
                    if status == 200:
                        self.assertEqual(self.cloud.listing('Linux'), set())
                    else:
                        with self.assertRaisesRegex(p.PublishError, '401'):
                            self.cloud.listing('Linux')
                self.assertEqual(get.call_count, 3)
                self.assertEqual(get.call_args_list[0].args[0].get_header('Authorization'), 'Bearer old')
                self.assertEqual(get.call_args_list[2].args[0].get_header('Authorization'), 'Bearer new')

    def test_auth_failure_does_not_expose_secrets(self):
        for reply in (io.BytesIO(b'{"access_token":"  "}'), io.BytesIO(b'not JSON'),
                      p.HTTPError(self.base, 401, 'secret', {}, None)):
            with patch.object(self.cloud.opener, 'open', side_effect=[reply]):
                with self.assertRaises(p.PublishError) as raised:
                    self.cloud.listing('Windows')
                self.assertNotIn('secret', str(raised.exception))
                self.assertNotIn(self.cloud.basic, str(raised.exception))

    def test_missing_credentials_and_malformed_listing(self):
        with self.assertRaisesRegex(p.PublishError, 'UPLOAD_USERNAME and UPLOAD_PASSWORD'):
            p.SFTPGo('', '')
        self.cloud.token = 'jwt'
        with patch.object(self.cloud.opener, 'open', return_value=io.BytesIO(b'{"error":"failed"}')):
            with self.assertRaisesRegex(p.PublishError, 'Invalid SFTPGo directory'):
                self.cloud.listing('Linux')


if __name__ == '__main__':
    unittest.main()
