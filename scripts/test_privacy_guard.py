"""Exercise real staging/push checks in disposable clones, never production."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import privacy_profile
import install_privacy_guards

import privacy_check as guard


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='publication-tests-')
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        subprocess.run(['git', 'clone', '--no-local', '--quiet', str(guard.ROOT), str(self.repo)],
                       capture_output=True, check=True)
        policy = json.loads(guard.POLICY.read_text())
        for path in guard.ROOT.rglob('*'):
            rel = path.relative_to(guard.ROOT).as_posix()
            if not path.is_file() or guard.path_problem(rel, policy):
                continue
            dest = self.repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
        tool = self.repo / '.git/privacy-tools/gitleaks'
        tool.parent.mkdir(parents=True)
        shutil.copy2(guard.scanner_path(), tool)
        self.git('config', 'user.name', 'PDFSearch contributors')
        self.git('config', 'user.email', 'contributors@users.noreply.github.com')
        self.git('config', 'privacy.allowMissingProfile', 'true')
        self.git('add', '--all')
        self.install_reviewed_hooks()

    def install_reviewed_hooks(self):
        with mock.patch.object(guard, 'ROOT', self.repo), \
                mock.patch.object(install_privacy_guards, 'ROOT', self.repo):
            install_privacy_guards.configure_hooks()

    def seed_profile(self, *values):
        result = subprocess.run([sys.executable, str(self.repo / 'scripts/privacy_profile.py')],
                                input=json.dumps(list(values)).encode(), capture_output=True, cwd=self.repo)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def git(self, *args, input=None):
        return subprocess.run(['git', '-C', str(self.repo), *args], input=input,
                              capture_output=True, env=dict(os.environ,
                              GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1'))

    def check(self, *args):
        return subprocess.run([sys.executable, str(self.repo / 'scripts/privacy_check.py'), *args],
                              cwd=self.repo, capture_output=True)

    def write(self, path, content):
        p = self.repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)

    def test_ignored_local_data_stays_local_under_add_all(self):
        paths = ['app/.env', 'app/compose.override.yaml', 'docker-compose.override.yaml',
                 'app/docker-compose.override.yaml', 'app/backend/roles.json.bak',
                 'app/data/local.pdf', 'app/private-backup.zip', 'app/backend/local_settings.py',
                 'app/backend/roles.json.copy', 'app/frontend/settings.js.copy.js']
        for p in paths:
            self.write(p, 'synthetic local data')
        self.git('add', '--all')
        tracked = self.git('ls-files', '-z').stdout.split(b'\0')
        for p in paths:
            self.assertNotIn(p.encode(), tracked)
        result = self.check('--staged')
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_force_added_access_rules_are_blocked_without_printing_filename(self):
        path = 'app/data/synthetic-private-name.json'
        self.write(path, '{}')
        self.git('add', '-f', path)
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(b'synthetic-private-name', result.stderr)
        self.assertIn(b'private', result.stderr)

    def test_secret_in_normal_source_is_blocked_and_redacted(self):
        token = 'gh' + 'p_' + 'AbCd0123456789efGHijkLMNopQRSTuvWXYZab'
        path = 'app/frontend/config.js'
        with (self.repo / path).open('a') as f:
            f.write('\n// ' + token + '\n')
        self.git('add', path)
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(token.encode(), result.stdout + result.stderr)

    def test_new_feature_module_requires_explicit_build_inputs(self):
        path = 'app/backend/new_feature.py'
        self.write(path, 'def feature():\n    return 42\n')
        self.git('add', path)
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'allowlists', result.stderr)
        for config, rule in [('app/backend/.dockerignore', '!new_feature.py'),
                             ('app/.dockerignore', '!backend/new_feature.py')]:
            with (self.repo / config).open('a') as f:
                f.write(rule + '\n')
            self.git('add', config)
        result = self.check('--staged')
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_replacing_a_reviewed_screenshot_requires_new_approval(self):
        path = 'docs/screenshots/document-list.png'
        self.write(path, 'replacement must be reviewed')
        self.git('add', path)
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'changed binary requires privacy review', result.stderr)

    def test_symlink_cannot_smuggle_local_configuration(self):
        p = self.repo / 'app/backend/linked.py'
        p.symlink_to('/path/to/private/configuration')
        self.git('add', str(p))
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'symlink', result.stderr)

    def test_personal_commit_identity_is_blocked_without_echoing_it(self):
        email = 'private-owner' + '@' + 'mailhost' + '.com'
        self.git('config', 'user.email', email)
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(email.encode(), result.stderr)
        self.assertIn(b'noreply', result.stderr)

    def web_merge_commit(self, author_name, author_email):
        committed = self.git('-c', 'core.hooksPath=/dev/null', 'commit', '--allow-empty', '-qm', 'Add reviewed publication controls')
        self.assertEqual(committed.returncode, 0, committed.stderr.decode())
        head = self.git('rev-parse', 'HEAD').stdout.decode().strip()
        tree = self.git('rev-parse', 'HEAD^{tree}').stdout.decode().strip()
        env = dict(os.environ, GIT_AUTHOR_NAME=author_name, GIT_AUTHOR_EMAIL=author_email,
                   GIT_COMMITTER_NAME='GitHub', GIT_COMMITTER_EMAIL='noreply@github.com')
        merge = subprocess.run(['git', '-C', str(self.repo), 'commit-tree', tree, '-p', head, '-p', head],
                               input=b'Merge pull request #1 from synthetic/branch\n', capture_output=True, env=env)
        self.assertEqual(merge.returncode, 0, merge.stderr.decode())
        self.git('update-ref', 'refs/heads/synthetic-web-merge', merge.stdout.decode().strip())

    def test_github_web_merge_committer_is_allowed_for_reviewed_authors(self):
        self.web_merge_commit('PDFSearch contributors', 'contributors@users.noreply.github.com')
        result = self.check('--history')
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_github_web_merge_committer_does_not_approve_personal_authors(self):
        email = 'private-owner' + '@' + 'mailhost' + '.com'
        self.web_merge_commit('Private Owner', email)
        result = self.check('--history')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'author identity', result.stderr)
        self.assertNotIn(email.encode(), result.stderr)

    def test_imported_orphan_history_is_blocked(self):
        committed = self.git('-c', 'core.hooksPath=/dev/null', 'commit', '--allow-empty', '-qm', 'Add reviewed publication controls')
        self.assertEqual(committed.returncode, 0)
        tree = self.git('mktree', input=b'').stdout.strip()
        commit = self.git('commit-tree', tree.decode(), input=b'Synthetic independent root\n').stdout.strip()
        self.git('update-ref', 'refs/heads/synthetic-import', commit.decode())
        result = self.check('--history')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'root history', result.stderr)

    def test_private_annotated_tag_identity_is_blocked(self):
        result = self.git('commit', '--allow-empty', '-qm', 'Add reviewed publication controls')
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        email = 'private-owner' + '@' + 'mailhost' + '.com'
        result = self.git('-c', 'user.email=' + email, 'tag', '-a', 'v0.0.0-test', '-m', 'Synthetic release')
        self.assertEqual(result.returncode, 0)
        result = self.check('--history')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'tag identity', result.stderr)
        self.assertNotIn(email.encode(), result.stdout + result.stderr)

    def test_known_private_value_fingerprints_block_unusual_secrets(self):
        value = 'synthetic-value' + '-with-an-unusual-format'
        result = subprocess.run([sys.executable, str(self.repo / 'scripts/privacy_profile.py')],
                                input=json.dumps([value]).encode(), capture_output=True)
        self.assertEqual(result.returncode, 0)
        profile = self.repo / '.git/privacy/private-fingerprints.json'
        self.assertNotIn(value, profile.read_text())
        self.assertEqual(profile.stat().st_mode & 0o777, 0o600)
        with (self.repo / 'app/frontend/config.js').open('a') as f:
            f.write('\n// "' + value + '"\n')
        self.git('add', 'app/frontend/config.js')
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'known-private-local-value', result.stderr)
        self.assertNotIn(value.encode(), result.stderr)

    def test_real_commit_hook_blocks_force_added_private_file(self):
        path = 'app/data/synthetic-private-name.json'
        self.write(path, '{}')
        self.git('add', '-f', path)
        result = self.git('commit', '--allow-empty', '-qm', 'Synthetic attempted private addition')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(b'synthetic-private-name', result.stdout + result.stderr)

    def test_clean_commit_and_real_push_hook_allow_feature_development(self):
        result = self.git('commit', '--allow-empty', '-qm', 'Add reviewed publication controls')
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        result = subprocess.run(['sh', str(self.repo / '.githooks/pre-push')],
                                cwd=self.repo, capture_output=True, input=b'')
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_real_commit_message_hook_blocks_private_prose(self):
        message = 'Contact ' + 'private-owner' + '@' + 'mailhost' + '.com'
        result = self.git('commit', '--allow-empty', '-qm', message)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(message.encode(), result.stdout + result.stderr)
        self.assertIn(b'Commit message', result.stderr)

    def test_known_document_name_in_unquoted_prose_is_blocked(self):
        value = 'Synthetic sensitive' + ' document' + '.pdf'
        result = subprocess.run([sys.executable, str(self.repo / 'scripts/privacy_profile.py')],
                                input=json.dumps([value]).encode(), capture_output=True)
        self.assertEqual(result.returncode, 0)
        self.write('docs/feature.md', 'An example refers to ' + value + '.\n')
        self.git('add', 'docs/feature.md')
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'known-private-local-value', result.stderr)
        self.assertNotIn(value.encode(), result.stdout + result.stderr)

    def test_installed_hooks_survive_a_branch_without_guard_files(self):
        with mock.patch.object(guard, 'ROOT', self.repo), mock.patch.object(install_privacy_guards, 'ROOT', self.repo):
            install_privacy_guards.configure_hooks()
        installed = Path(self.git('config', '--get', 'core.hooksPath').stdout.decode().strip())
        self.assertTrue(installed.is_absolute())
        result = self.git('checkout', '-f', 'ef3c7b8c911976de4873ca759f24357496e31fcc')
        self.assertEqual(result.returncode, 0)
        self.assertFalse((self.repo / 'scripts/privacy_check.py').exists())
        remote = Path(self.temp.name) / 'destination.git'
        subprocess.run(['git', 'init', '--bare', '--quiet', str(remote)], capture_output=True, check=True)
        result = self.git('push', str(remote), 'HEAD:refs/heads/main')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'Privacy guard is unavailable', result.stderr)
        ref = subprocess.run(['git', '-C', str(remote), 'rev-parse', '--verify', 'refs/heads/main'], capture_output=True)
        self.assertNotEqual(ref.returncode, 0)

    def test_personal_information_in_source_filename_is_blocked_and_redacted(self):
        email = 'private-owner' + '@' + 'mailhost' + '.com'
        path = 'app/frontend/' + email + '.js'
        self.write(path, '// synthetic public code\n')
        self.git('add', path)
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'private source filename', result.stderr)
        self.assertNotIn(email.encode(), result.stdout + result.stderr)

    def test_profile_refresh_does_not_approve_a_newly_committed_private_value(self):
        value = 'synthetic-new-value' + '-with-no-provider-pattern'
        self.write('app/.env', 'MAIL_TOKEN=' + value + '\n')
        with (self.repo / 'app/frontend/config.js').open('a') as f:
            f.write('\n// "' + value + '"\n')
        self.git('add', 'app/frontend/config.js')
        committed = self.git('-c', 'core.hooksPath=/dev/null', 'commit', '--allow-empty', '-qm', 'Synthetic accidental addition')
        self.assertEqual(committed.returncode, 0)
        with mock.patch.object(guard, 'ROOT', self.repo), mock.patch('shutil.which', return_value=None):
            privacy_profile.refresh_local()
        result = self.check('--history')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'known-private-local-value', result.stderr)
        self.assertNotIn(value.encode(), result.stdout + result.stderr)

    def test_commit_message_hook_blocks_private_content(self):
        message = 'contact ' + 'private-owner' + '@' + 'mailhost' + '.com'
        p = self.repo / '.git/SYNTHETIC_MSG'
        p.write_text(message)
        result = self.check('--commit-message', str(p))
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(message.encode(), result.stderr)

    # Regression tests for bypasses found in the independent audit.

    def test_tampered_working_tree_checker_cannot_weaken_the_commit_hook(self):
        (self.repo / 'scripts/privacy_check.py').write_text('import sys\nsys.exit(0)\n')
        path = 'app/data/synthetic-private-name.json'
        self.write(path, '{}')
        self.git('add', '-f', path)
        result = self.git('commit', '-qm', 'Synthetic attempted private addition')
        self.assertNotEqual(result.returncode, 0)

    def test_staged_policy_weakening_requires_local_review(self):
        policy = json.loads((self.repo / '.privacy-policy.json').read_text())
        policy['public_paths'].append('**')
        self.write('.privacy-policy.json', json.dumps(policy, indent=2) + '\n')
        self.write('notes/unreviewed.txt', 'synthetic note\n')
        self.git('add', '--all')
        result = self.git('commit', '-qm', 'Update policy')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'locally reviewed copy', result.stderr)

    def installed_hook(self, name):
        return Path(self.git('config', '--get', 'core.hooksPath').stdout.decode().strip()) / name

    def test_push_of_an_unreferenced_commit_is_inspected(self):
        result = self.git('commit', '--allow-empty', '-qm', 'Add reviewed publication controls')
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        path = 'app/data/synthetic-private-name.json'
        self.write(path, '{}')
        self.git('add', '-f', path)
        committed = self.git('-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'Synthetic private commit')
        self.assertEqual(committed.returncode, 0)
        sha = self.git('rev-parse', 'HEAD').stdout.decode().strip()
        self.git('reset', '-q', '--hard', 'HEAD~1')
        self.assertEqual(self.git('for-each-ref', '--contains', sha).stdout, b'')
        line = f'refs/heads/x {sha} refs/heads/x {guard.ZERO}\n'.encode()
        clean = subprocess.run(['sh', str(self.installed_hook('pre-push')), 'origin', 'url'],
                               cwd=self.repo, capture_output=True, input=b'')
        self.assertEqual(clean.returncode, 0, clean.stderr.decode())
        result = subprocess.run(['sh', str(self.installed_hook('pre-push')), 'origin', 'url'],
                                cwd=self.repo, capture_output=True, input=line)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(b'synthetic-private-name', result.stdout + result.stderr)

    def push_private_edition(self, url, delete_again=False):
        """Run the installed pre-push hook the way Git does, without contacting a server."""
        self.write('LICENSE-PRO.md', 'Synthetic private edition')
        self.git('add', '--all')
        self.assertEqual(self.git('commit', '-m', 'Add private part').returncode, 0)
        if delete_again:
            self.git('rm', '-q', 'LICENSE-PRO.md')
            self.assertEqual(self.git('commit', '-m', 'Remove private part').returncode, 0)
        tip = self.git('rev-parse', 'HEAD').stdout.decode().strip()
        return subprocess.run([str(self.repo / '.git/privacy-hooks/pre-push'), 'origin', url], cwd=self.repo,
                              input=f'refs/heads/x {tip} refs/heads/x {guard.ZERO}\n'.encode(), capture_output=True)

    def test_private_edition_is_blocked_everywhere_without_a_configured_repository(self):
        result = self.push_private_edition('https://github.com/example/private.git')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'private edition', result.stderr)

    def test_private_edition_reaches_only_the_configured_repository(self):
        self.git('config', 'privacy.privateRepository', 'Example/Private')
        result = self.push_private_edition('https://github.com/example/public.git')
        self.assertIn(b'private edition', result.stderr)
        for url, allowed in [('https://github.com/example/private.git', True),
                             ('git@github.com:example/private.git', True),
                             ('https://github.com/example/private-fork.git', False),
                             ('https://evil.example/github.com/example/private.git', False),
                             (str(self.repo), False)]:
            with self.subTest(url=url):
                tip = self.git('rev-parse', 'HEAD').stdout.decode().strip()
                result = subprocess.run([str(self.repo / '.git/privacy-hooks/pre-push'), 'origin', url],
                                        input=f'refs/heads/x {tip} refs/heads/x {guard.ZERO}\n'.encode(),
                                        cwd=self.repo, capture_output=True)
                self.assertEqual(result.returncode == 0, allowed, result.stderr.decode())

    def test_deleting_private_files_does_not_make_their_history_public(self):
        result = self.push_private_edition('https://github.com/example/public.git', delete_again=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'private edition', result.stderr)

    def test_public_ci_rejects_private_edition(self):
        self.push_private_edition('https://github.com/example/public.git')
        with mock.patch.dict(os.environ, GITHUB_ACTIONS='true', GITHUB_REPOSITORY='example/public'):
            result = self.check('--history')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'private edition', result.stderr)

    def test_local_t3_checkpoints_do_not_block_unrelated_pushes(self):
        tree = self.git('write-tree').stdout.decode().strip()
        sha = self.git('-c', 'user.name=Local tool', '-c', 'user.email=local@example.test',
                       'commit-tree', tree, '-m', 'checkpoint').stdout.decode().strip()
        self.git('update-ref', 'refs/t3/checkpoint/1', sha)
        self.git('commit', '-m', 'Synthetic feature')
        self.assertEqual(self.check('--history').returncode, 0)
        # The same commit is still inspected as soon as it is itself pushed.
        result = subprocess.run([str(self.repo / '.git/privacy-hooks/pre-push'), 'origin',
                                 'https://github.com/example/public.git'], cwd=self.repo,
                                input=f'{sha} {sha} refs/heads/x {guard.ZERO}\n'.encode(), capture_output=True)
        self.assertNotEqual(result.returncode, 0)

    def test_missing_profile_blocks_hooks_unless_explicitly_allowed(self):
        self.git('config', '--unset', 'privacy.allowMissingProfile')
        result = self.git('commit', '--allow-empty', '-qm', 'Add reviewed publication controls')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'profile is missing', result.stderr)
        self.seed_profile('synthetic-profile-' + 'placeholder-value')
        result = self.git('commit', '--allow-empty', '-qm', 'Add reviewed publication controls')
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_linked_worktree_shares_reviewed_guards_and_profile(self):
        value = 'synthetic-worktree' + '-private-value'
        self.seed_profile(value)
        result = self.git('commit', '--allow-empty', '-qm', 'Add reviewed publication controls')
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        worktree = Path(self.temp.name) / 'linked'
        result = self.git('worktree', 'add', '-q', str(worktree), '-b', 'linked-feature')
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        run = lambda *a: subprocess.run(['git', '-C', str(worktree), *a], capture_output=True)
        (worktree / 'docs/feature.md').write_text('Harmless synthetic documentation.\n')
        run('add', 'docs/feature.md')
        result = run('commit', '-qm', 'Document synthetic feature')
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        (worktree / 'docs/feature.md').write_text('mentions ' + value + '\n')
        run('add', 'docs/feature.md')
        result = run('commit', '-qm', 'Document synthetic feature')
        self.assertNotEqual(result.returncode, 0)

    def test_known_values_are_found_in_common_variants(self):
        import base64
        import unicodedata
        import urllib.parse
        secret = 'Zq8VtR3m' + 'Lw7pXc2Nh5Ks'
        stem = 'Zorblat Synthetik ' + 'Quenhof 2031'
        host = 'nas-synthetik.example' + '-family.de'
        umlaut = 'Quorbel Bescheyd ' + 'Zw\u00fclbstra\u00dfe 2031.pdf'
        self.seed_profile(secret, stem + '.pdf', 'https://' + host + ':8443/api', umlaut)
        cases = {
            'suffix punctuation': f'# value={secret};',
            'document stem in prose': f'# the {stem} contract was scanned',
            'document name with other separators': '# ' + stem.replace(' ', '_') + '.pdf',
            'bare hostname': f'# backup host {host}',
            'base64': '# ' + base64.b64encode(secret.encode()).decode(),
            'url-encoded': '# ' + urllib.parse.quote(stem + '.pdf'),
            'decomposed unicode': '# ' + unicodedata.normalize('NFD', umlaut),
        }
        for label, line in cases.items():
            with self.subTest(label):
                original = (self.repo / 'app/backend/task_queue.py').read_text()
                self.write('app/backend/task_queue.py', original + '\n' + line + '\n')
                self.git('add', 'app/backend/task_queue.py')
                result = self.check('--staged')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'known-private-local-value', result.stderr)
                self.write('app/backend/task_queue.py', original)
                self.git('add', 'app/backend/task_queue.py')

    def test_reviewed_public_value_is_allowed_but_other_known_values_still_block(self):
        other = 'synthetic-still-' + 'private-value'
        self.seed_profile('KTV02', other)
        self.write('docs/feature.md', 'Maintained by KTV02.\n')
        self.git('add', 'docs/feature.md')
        result = self.check('--staged')
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.write('docs/feature.md', 'Maintained by KTV02, see ' + other + '.\n')
        self.git('add', 'docs/feature.md')
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'known-private-local-value', result.stderr)

    def test_untracked_dockerfile_specific_ignore_blocks_checks(self):
        self.write('app/backend/Dockerfile.dockerignore', '!*\n')
        result = self.check('--staged')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'Dockerfile-specific', result.stderr)


if __name__ == '__main__':
    unittest.main()
