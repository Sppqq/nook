"""Compatibility-planner tests; never activate a copy or contact a provider."""
import ctypes
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import legacy_migration as migration
import nook_update


class LegacyMigrationPlannerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / 'home'
        self.old = self.root / 'old-source'
        self.new = self.root / 'new-source'
        self.old.mkdir()
        self.new.mkdir()
        self.old_files = {
            'bot.py': 'VERSION_LABEL = "old"\n',
            'requirements.txt': 'aiogram==3.20.0\n',
            'mods/agent.py': 'VALUE = 1\n',
        }
        self.target_files = {
            'bot.py': 'VERSION_LABEL = "new"\n',
            'requirements.txt': 'aiogram==3.31.0\n',
            'mods/agent.py': 'VALUE = 1\n',
            'mods/self_update.py': 'def setup(mod):\n    pass\n',
            'VERSION': '0.1.2-alpha.1\n',
        }
        self._source(self.old, self.old_files, '0.1.0', legacy=True)
        self._source(self.new, self.target_files, '0.1.2-alpha.1', legacy=False)
        self.home.mkdir()
        self._copy_files(self.old_files, self.home)
        (self.home / 'MANIFEST.json').write_bytes((self.old / 'MANIFEST.json').read_bytes())
        self._copy_files({
            'config.json': '{"owner_id": 77, "bot_token": "local-test-only"}',
            'state.json': '{"identity":"local"}',
            'memory/notes.md': 'private memory',
            '.codex/auth.json': '{"session":"local"}',
            'mods/custom.py': 'LOCAL = True\n',
        }, self.home)

    @staticmethod
    def _copy_files(files, root):
        for name, value in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding='utf-8')

    def _source(self, root, files, version, *, legacy):
        self._copy_files(files, root)
        manifest = {
            'format': 1,
            'version': version,
            'sha256': {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                       for name in files},
        }
        if not legacy:
            manifest['update_api'] = 1
        (root / 'MANIFEST.json').write_text(json.dumps(manifest), encoding='utf-8')

    def test_upgrade_selects_bot_service_even_if_worker_shares_working_directory(self):
        def systemctl(args, **kwargs):
            if 'list-units' in args:
                return subprocess.CompletedProcess(args, 0, 'nook.service active\nnook-upgrade.service active\n')
            unit = args[3]
            python = self.home / '.venv/bin/python'
            command = (f'path={python} ; argv[]={python} {self.home / "bot.py"} ;'
                       if unit == 'nook.service' else 'path=/bin/bash ; argv[]=/bin/bash bootstrap.sh ;')
            return subprocess.CompletedProcess(
                args, 0, f'WorkingDirectory={self.home}\nActiveState=active\nExecStart={{ {command} }}\n')

        with patch.object(migration.subprocess, 'run', side_effect=systemctl):
            self.assertEqual(migration._user_service(self.home, verify_entrypoint=True), 'nook.service')
            with self.assertRaises(migration.MigrationError):
                migration._user_service(self.home)

    def test_identifies_both_historical_update_paths(self):
        self.assertEqual(migration.identify_install(self.home).updater, 'one-shot')
        old = self.home / 'MANIFEST.json'
        manifest = json.loads(old.read_text())
        manifest['version'] = '0.1.1'
        (self.home / 'mods/self_update.py').write_text('def setup(mod): pass\n')
        old.write_text(json.dumps(manifest))
        profile = migration.identify_install(self.home)
        self.assertEqual(profile.version, '0.1.1')
        self.assertEqual(profile.updater, 'telegram')

    def test_real_v011_installer_baseline_accepted_without_rebasing_edits(self):
        files = dict(self.old_files, **{'mods/self_update.py': 'def setup(mod): pass\n'})
        self._source(self.old, files, '0.1.1', legacy=True)
        self._copy_files(files, self.home)
        manifest = self.old / 'MANIFEST.json'
        (self.home / manifest.name).write_bytes(manifest.read_bytes())
        baseline = {name: nook_update.digest((self.home / name).read_bytes())
                    for name in set(files) | {manifest.name}}
        state = self.home / nook_update.STATE
        state.write_text(json.dumps({'schema': 1, 'revision': 'installed', 'files': baseline}))
        plan = migration.plan_source_migration(
            self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.1'])
        self.assertTrue(plan['dependency_change_required'])
        baseline['bot.py'] = 'b' * 64
        state.write_text(json.dumps({'schema': 1, 'revision': 'installed', 'files': baseline}))
        with self.assertRaisesRegex(migration.MigrationError, 'Эталон'):
            migration.plan_source_migration(
                self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.1'])

    def test_snapshot_comparison_detects_changes_to_existing_directory_permissions(self):
        stage = self.root / 'prepared'
        shutil.copytree(self.home, stage)
        (stage / 'mods/new').mkdir()
        (stage / 'mods/new/upstream.py').write_text('VALUE = 1')
        changed = {'mods/new/upstream.py'}
        self.assertTrue(migration._matches_snapshot_excluding_stage_changes(self.home, stage, changed))
        original = (self.home / 'mods').stat().st_mode & 0o777
        (stage / 'mods').chmod(original ^ 0o020)
        self.assertFalse(migration._matches_snapshot_excluding_stage_changes(self.home, stage, changed))

    def test_pending_update_blocks_migration_even_without_transaction(self):
        workspace = nook_update.workspace(self.home)
        pending = workspace / 'request.json'
        transaction = workspace / 'transaction.json'
        pending.write_text('{"id":"0011223344556677"}')
        with self.assertRaisesRegex(migration.MigrationError, 'прежнее обновление'):
            migration._check_legacy_queue(self.home)
        transaction.write_text('{"status":"success"}')
        with self.assertRaisesRegex(migration.MigrationError, 'прежнее обновление'):
            migration._check_legacy_queue(self.home)
        pending.unlink()
        migration._check_legacy_queue(self.home)
        transaction.write_text('{"status":"applying"}')
        with self.assertRaisesRegex(migration.MigrationError, 'прежнее обновление'):
            migration._check_legacy_queue(self.home)
        transaction.write_text('[]')
        with self.assertRaises(migration.MigrationError):
            migration._check_legacy_queue(self.home)

    def test_provisional_startup_requires_a_commit_for_the_same_tree(self):
        self.assertFalse(migration.startup_held(self.home))
        marker = self.home / migration.CUTOVER_MARKER
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps({'hold_startup': True, 'id': 'candidate'}))
        journal = migration._journal_path(self.home)
        self.assertTrue(migration.startup_held(self.home))
        for status, tree in (('health_check', 'candidate'), ('complete', 'different')):
            journal.write_text(json.dumps({'status': status, 'target_tree_id': tree}))
            self.assertTrue(migration.startup_held(self.home))
        journal.write_text(json.dumps({'status': 'complete', 'target_tree_id': 'candidate'}))
        self.assertFalse(migration.startup_held(self.home))
        migration._clear_startup_hold(self.home, 'candidate')
        journal.unlink()
        self.assertFalse(migration.startup_held(self.home))

    def test_plan_updates_code_and_dependencies_without_touching_runtime(self):
        plan = migration.plan_source_migration(
            self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.0'])
        self.assertEqual(plan['source_version'], '0.1.0')
        self.assertTrue(plan['dependency_change_required'])
        self.assertEqual(plan['updater'], 'one-shot')
        self.assertIn('bot.py', plan['changes'])
        self.assertIn('requirements.txt', plan['changes'])
        self.assertEqual(plan['preserve_local'], [])
        self.assertTrue(plan['runtime_paths_untouched'])
        self.assertEqual((self.home / 'memory/notes.md').read_text(), 'private memory')
        self.assertEqual((self.home / '.codex/auth.json').read_text(), '{"session":"local"}')

    def test_unchanged_upstream_preserves_local_source_edit(self):
        (self.home / 'mods/agent.py').write_text('OWNER_VALUE = 2\n')
        plan = migration.plan_source_migration(
            self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.0'])
        self.assertIn('mods/agent.py', plan['preserve_local'])
        self.assertNotIn('mods/agent.py', plan['changes'])

    def test_conflicting_core_edit_stops_without_live_writes(self):
        original = 'OWNER_CORE = True\n'
        (self.home / 'bot.py').write_text(original)
        with self.assertRaisesRegex(migration.MigrationError, 'конфликт'):
            migration.plan_source_migration(
                self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.0'])
        self.assertEqual((self.home / 'bot.py').read_text(), original)

    def test_user_file_collision_with_new_module_stops(self):
        (self.home / 'mods/new_feature.py').write_text('PRIVATE = True\n')
        self.target_files['mods/new_feature.py'] = 'UPSTREAM = True\n'
        self._source(self.new, self.target_files, '0.1.2-alpha.1', legacy=False)
        with self.assertRaisesRegex(migration.MigrationError, 'mods/new_feature.py'):
            migration.plan_source_migration(
                self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.0'])
        self.assertEqual((self.home / 'mods/new_feature.py').read_text(), 'PRIVATE = True\n')

    def test_wrong_historical_revision_and_corrupt_source_fail_closed(self):
        with self.assertRaisesRegex(migration.MigrationError, 'commit'):
            migration.plan_source_migration(self.home, self.old, self.new, old_revision='0' * 40)
        (self.old / 'bot.py').write_text('changed after manifest\n')
        with self.assertRaisesRegex(migration.MigrationError, 'хеш'):
            migration.plan_source_migration(
                self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.0'])

    def _managed_source(self, version='0.1.2-nightly.20261126'):
        self.old = self.root / 'installed-release' / 'source'
        self.old.mkdir(parents=True)
        self.old_files['bot.py'] = 'TITLE = "old"\n\n\nFEATURE = "base"\n'
        self._source(self.old, self.old_files, version, legacy=False)
        self._copy_files(self.old_files, self.home)
        manifest = self.old / 'MANIFEST.json'
        (self.home / manifest.name).write_bytes(manifest.read_bytes())
        baseline = {name: nook_update.digest((self.home / name).read_bytes())
                    for name in set(self.old_files) | {manifest.name}}
        (self.home / nook_update.STATE).write_text(json.dumps({
            'schema': 1, 'revision': 'a' * 40, 'files': baseline}))
        (self.old.parent / 'MIGRATION_SOURCE.json').write_text(json.dumps({
            'schema': 1, 'version': version, 'revision': 'a' * 40,
            'verified_by': 'nook_update.fetch_release_source'}))
        self.target_files['bot.py'] = 'TITLE = "new"\n\n\nFEATURE = "base"\n'
        self.target_files['VERSION'] = '0.1.2-nightly.20261205\n'
        self._source(self.new, self.target_files, '0.1.2-nightly.20261205', legacy=False)
        (self.new.parent / 'MIGRATION_SOURCE.json').write_text(json.dumps({
            'schema': 1, 'version': '0.1.2-nightly.20261205', 'revision': 'b' * 40,
            'verified_by': 'nook_update.fetch_release_source'}))

    def test_upgrade_combines_nonoverlapping_edits_using_verified_baseline(self):
        self._managed_source()
        local = self.home / 'bot.py'
        local.write_text('TITLE = "old"\n\n\nFEATURE = "custom"\n')
        local.chmod(0o600)
        backup = self.root / 'backup'
        with patch.object(migration, 'build_staged_environment',
                          side_effect=lambda home, build, *args, **kwargs: (build / '.venv/bin').mkdir(parents=True)):
            result = migration.migrate_transaction(
                self.home, self.old, self.new, old_revision='a' * 40, target_revision='b' * 40,
                backup=backup, stage=self.root / 'stage', journal=migration._journal_path(self.home),
                stop_service=lambda: None, start_service=lambda: None,
                health_check=lambda home, version: True, upgrade=True)
        self.assertEqual(result['merged_local'], ['bot.py'])
        self.assertEqual(local.stat().st_mode & 0o777, 0o600)
        self.assertEqual(local.read_text(), 'TITLE = "new"\n\n\nFEATURE = "custom"\n')
        self.assertEqual((backup / 'bot.py').read_text(), 'TITLE = "old"\n\n\nFEATURE = "custom"\n')
        self.assertEqual((self.home / 'mods/custom.py').read_text(), 'LOCAL = True\n')
        self.assertEqual(nook_update.update_settings(self.home)['channel'], 'nightly')
        self.assertEqual(nook_update.update_settings(self.home)['auto_mode'], 'off')
        self.assertEqual(nook_update.baseline(self.home)['files']['bot.py'],
                         nook_update.digest((self.new / 'bot.py').read_bytes()))
        self.assertFalse(migration.startup_held(self.home))

    def test_upgrade_conflicting_edit_stops_before_service_stop_or_backup(self):
        self._managed_source()
        local = self.home / 'bot.py'
        local.write_text('TITLE = "custom"\n\n\nFEATURE = "base"\n')
        backup = self.root / 'backup'
        journal = migration._journal_path(self.home)
        with self.assertRaisesRegex(migration.MigrationError, 'конфликтов: bot.py'):
            migration.migrate_transaction(
                self.home, self.old, self.new, old_revision='a' * 40, target_revision='b' * 40,
                backup=backup, stage=self.root / 'stage', journal=journal,
                stop_service=lambda: self.fail('live service was stopped'), start_service=lambda: None,
                health_check=lambda home, version: True, upgrade=True)
        self.assertEqual(local.read_text(), 'TITLE = "custom"\n\n\nFEATURE = "base"\n')
        self.assertFalse(journal.exists())
        self.assertFalse(backup.exists())

    def test_upgrade_rejects_unverified_installed_release(self):
        self._managed_source()
        (self.old.parent / 'MIGRATION_SOURCE.json').unlink()
        with self.assertRaises(migration.MigrationError):
            migration.plan_source_migration(self.home, self.old, self.new, old_revision='a' * 40, upgrade=True)

    def test_complete_snapshot_and_side_by_side_stage_preserve_runtime(self):
        plan = migration.plan_source_migration(
            self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.0'])
        backup = self.root / 'complete-backup'
        result = migration.create_snapshot(self.home, backup)
        self.assertEqual(result['entries'], len(migration._inventory(self.home)))
        self.assertEqual(migration._inventory(self.home), migration._inventory(backup))

        stage = self.root / 'home.stage'
        marker = migration.stage_source_tree(self.home, self.new, plan, stage)
        self.assertEqual(marker['state'], 'staged')
        self.assertEqual((self.home / 'bot.py').read_text(), self.old_files['bot.py'])
        self.assertEqual((stage / 'bot.py').read_text(), self.target_files['bot.py'])
        self.assertEqual((stage / 'config.json').read_text(), '{"owner_id": 77, "bot_token": "local-test-only"}')
        self.assertEqual((stage / 'state.json').read_text(), '{"identity":"local"}')
        self.assertEqual((stage / 'memory/notes.md').read_text(), 'private memory')
        self.assertEqual((stage / '.codex/auth.json').read_text(), '{"session":"local"}')
        self.assertTrue((stage / 'mods/custom.py').is_file())

    @unittest.skipUnless(hasattr(ctypes.CDLL(None), 'renameat2'), 'Linux directory exchange required')
    def test_atomic_directory_exchange_and_rollback(self):
        live = self.root / 'live'
        stage = self.root / 'live.stage'
        live.mkdir(); stage.mkdir()
        (live / 'identity').write_text('old')
        (stage / 'identity').write_text('new')
        migration.exchange_directories(live, stage)
        self.assertEqual((live / 'identity').read_text(), 'new')
        self.assertEqual((stage / 'identity').read_text(), 'old')
        migration.exchange_directories(live, stage)
        self.assertEqual((live / 'identity').read_text(), 'old')

    def test_snapshot_space_failure_does_not_create_backup(self):
        backup = self.root / 'too-large-backup'
        with self.assertRaisesRegex(migration.MigrationError, 'свободного места'):
            migration.create_snapshot(self.home, backup, min_free_bytes=10**18)
        self.assertFalse(backup.exists())

    def test_new_virtual_environment_is_prepared_only_in_the_staged_copy(self):
        self.target_files['requirements.txt'] = '# no third-party packages in this fixture\n'
        self._source(self.new, self.target_files, '0.1.2-alpha.1', legacy=False)
        plan = migration.plan_source_migration(
            self.home, self.old, self.new, old_revision=migration.LEGACY_COMMITS['0.1.0'])
        stage = self.root / 'home.stage'
        migration.stage_source_tree(self.home, self.new, plan, stage)
        result = migration.build_staged_environment(self.home, stage, self.new, python=sys.executable)
        self.assertEqual(result['extra_packages_preserved'], 0)
        self.assertTrue((stage / '.venv/bin/python').is_file())
        self.assertFalse((self.home / '.venv').exists())

    @unittest.skipUnless(sys.platform == 'linux', 'Linux migration required')
    def test_failed_health_check_restores_the_complete_old_tree(self):
        self.target_files['requirements.txt'] = '# empty fixture\n'
        self._source(self.new, self.target_files, '0.1.2-alpha.1', legacy=False)
        (self.root / 'MIGRATION_SOURCE.json').write_text(json.dumps({
            'schema': 1, 'version': '0.1.2-alpha.1', 'revision': 'b' * 40,
            'verified_by': 'nook_update.fetch_release_source'}))
        stage = self.root / 'home.stage'
        backup = self.root / 'home.backup'
        journal = self.root / 'migration.json'
        service = []
        with self.assertRaisesRegex(migration.MigrationError, 'откат'):
            migration.migrate_transaction(
                self.home, self.old, self.new,
                old_revision=migration.LEGACY_COMMITS['0.1.0'], target_revision='b' * 40,
                stage=stage, backup=backup, journal=journal,
                stop_service=lambda: service.append('stop'),
                start_service=lambda: service.append('start'),
                health_check=lambda *_: False, python=sys.executable)
        self.assertEqual(json.loads(journal.read_text())['status'], 'rolled_back')
        self.assertEqual((self.home / 'bot.py').read_text(), self.old_files['bot.py'])
        self.assertEqual((self.home / 'config.json').read_text(),
                         '{"owner_id": 77, "bot_token": "local-test-only"}')
        self.assertEqual((self.home / '.codex/auth.json').read_text(), '{"session":"local"}')
        self.assertTrue(backup.is_dir())
        self.assertEqual(service, ['stop', 'start', 'stop', 'start'])

    @unittest.skipUnless(sys.platform == 'linux', 'Linux migration required')
    def test_recovery_handles_power_loss_after_atomic_switch_before_journal_write(self):
        self.target_files['requirements.txt'] = '# empty fixture\n'
        self._source(self.new, self.target_files, '0.1.2-alpha.1', legacy=False)
        (self.root / 'MIGRATION_SOURCE.json').write_text(json.dumps({
            'schema': 1, 'version': '0.1.2-alpha.1', 'revision': 'b' * 40,
            'verified_by': 'nook_update.fetch_release_source'}))
        real_exchange = migration.exchange_directories
        calls = []

        def exchange_then_interrupt(left, right):
            real_exchange(left, right)
            calls.append('exchange')
            if len(calls) == 1:
                raise OSError('simulated process loss after renameat2')

        journal = self.root / 'migration.json'
        service = []
        with (patch.object(migration, 'exchange_directories', side_effect=exchange_then_interrupt),
              patch.object(migration, 'recover_transaction', side_effect=OSError('worker gone'))):
            with self.assertRaisesRegex(OSError, 'simulated process loss'):
                migration.migrate_transaction(
                    self.home, self.old, self.new,
                    old_revision=migration.LEGACY_COMMITS['0.1.0'], target_revision='b' * 40,
                    stage=self.root / 'home.stage', backup=self.root / 'home.backup',
                    journal=journal, stop_service=lambda: service.append('stop'),
                    start_service=lambda: service.append('start'),
                    health_check=lambda *_: True, python=sys.executable)
        self.assertEqual(json.loads(journal.read_text())['status'], 'ready')
        self.assertEqual((self.home / 'bot.py').read_text(), self.target_files['bot.py'])
        state = migration.recover_transaction(
            journal, stop_service=lambda: service.append('recover-stop'),
            start_service=lambda: service.append('recover-start'))
        self.assertEqual(state, 'rolled_back')
        self.assertEqual((self.home / 'bot.py').read_text(), self.old_files['bot.py'])
        self.assertEqual((self.home / '.codex/auth.json').read_text(), '{"session":"local"}')

    @unittest.skipUnless(sys.platform == 'linux', 'Linux migration required')
    def test_final_runtime_write_on_service_stop_is_preserved(self):
        self.target_files['requirements.txt'] = '# empty fixture\n'
        self._source(self.new, self.target_files, '0.1.2-alpha.1', legacy=False)
        (self.root / 'MIGRATION_SOURCE.json').write_text(json.dumps({
            'schema': 1, 'version': '0.1.2-alpha.1', 'revision': 'b' * 40,
            'verified_by': 'nook_update.fetch_release_source'}))
        service = []

        def stop_and_mutate():
            service.append('stop')
            (self.home / 'state.json').write_text('{"identity":"latest"}')

        journal = self.root / 'migration.json'
        with patch.object(migration, 'build_staged_environment') as build:
            def build_fixture(_home, build_root, _target, **kwargs):
                scripts = build_root / '.venv/bin'
                scripts.mkdir(parents=True)
                (scripts / 'test-command').write_text(f'#!{scripts}/python\n')
            build.side_effect = build_fixture
            migration.migrate_transaction(
                self.home, self.old, self.new,
                old_revision=migration.LEGACY_COMMITS['0.1.0'], target_revision='b' * 40,
                stage=self.root / 'home.stage', backup=self.root / 'home.backup',
                journal=journal, stop_service=stop_and_mutate,
                start_service=lambda: service.append('start'),
                health_check=lambda *_: True, python=sys.executable)
        self.assertEqual((self.home / 'bot.py').read_text(), self.target_files['bot.py'])
        expected = '{"identity":"latest"}'
        self.assertEqual((self.home / 'state.json').read_text(), expected)
        self.assertEqual((self.root / 'home.backup/state.json').read_text(), expected)
        self.assertEqual((self.home / '.venv/bin/test-command').read_text(),
                         f'#!{self.home}/.venv/bin/python\n')
        self.assertEqual(json.loads(journal.read_text())['status'], 'complete')
        self.assertEqual(service, ['stop', 'start'])


if __name__ == '__main__':
    unittest.main()
