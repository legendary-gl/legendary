import json
import logging
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from legendary import cli
from legendary.core import LegendaryCore
from legendary.lfs.egl import EPCLFS
from legendary.lfs.lgndry import LGDLFS
from legendary.models.egl import EGLManifest
from legendary.models.game import Game, GameAsset, InstalledGame


class EGLSyncTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config_dir = self.root / 'legendary'
        self.enterContext(patch.dict(os.environ, {'LEGENDARY_CONFIG_PATH': str(self.config_dir)}))
        self.core = LegendaryCore.__new__(LegendaryCore)
        self.core.lgd = LGDLFS()
        self.core.log = logging.getLogger('Core')
        self.core.update_available = self.core.overlay_update_available = False
        self.core.egl = EPCLFS()
        egl_dir = self.root / 'Manifests'
        egl_dir.mkdir()
        self.core.egl.programdata_path = str(egl_dir)
        self.addCleanup(self.core.lgd._installed_lock.release)

        self.game = self.add_installed_game('shared')
        self.egl_item = egl_dir / f'{self.game.egl_guid}.item'
        self.store_egl_game('old')
        self.core.egl.manifests.clear()
        self.import_game = self.enterContext(patch.object(self.core, 'egl_import', wraps=self.core.egl_import))
        self.export_game = self.enterContext(patch.object(self.core, 'egl_export', wraps=self.core.egl_export))
        self.enterContext(patch.object(self.core, 'load_manifest', side_effect=self.manifest))

    @staticmethod
    def manifest(data):
        return SimpleNamespace(meta=SimpleNamespace(build_version=data.decode()), write=lambda stream: stream.write(data))

    def add_installed_game(self, name, egl_guid=None):
        asset = GameAsset(app_name=name)
        assets = self.core.lgd.assets or {'Windows': []}
        self.core.lgd.assets = {'Windows': [*assets['Windows'], asset]}
        self.core.lgd.set_game_meta(name, Game(app_name=name, app_title=name))
        game = InstalledGame(app_name=name, title=name, version='new', egl_guid=egl_guid or name.upper(),
                             install_path=str(self.root / name), executable='game.exe', install_tags=['lgd'])
        install_path = Path(game.install_path)
        (install_path / '.egstore').mkdir(parents=True)
        (install_path / game.executable).touch()
        self.core.lgd.set_installed_game(name, game)
        self.core.lgd.save_manifest(name, self.manifest(b'new'), version='new')
        return game

    def store_egl_game(self, version, tags=None):
        manifest = EGLManifest.from_lgd_game(self.core.get_game(self.game.app_name), self.game)
        manifest.app_version_string = version
        manifest.install_tags = tags or ['egl']
        self.core.egl.set_manifest(manifest)
        (Path(self.game.install_path) / '.egstore' / f'{self.game.egl_guid}.manifest').write_bytes(version.encode())

    def run_sync(self, *flags):
        def answer(prompt):
            return prompt == 'Do you want to export the games to EGL?'

        with (
            patch.object(cli, 'LegendaryCore', return_value=self.core),
            patch.object(cli.LegendaryCLI, 'setup_threaded_logging', return_value=Mock()),
            patch.object(cli, 'stdout', Mock()),
            patch.object(cli, 'print', create=True),
            patch.object(cli, 'get_boolean_choice', side_effect=answer),
            patch.object(sys, 'argv', ['legendary', 'egl-sync', *flags]),
            patch('requests.sessions.Session.request', side_effect=AssertionError('Network request in offline test')),
            self.assertRaises(SystemExit) as result,
        ):
            cli.main()
        self.assertEqual(result.exception.code, 0)

    def installed_version(self):
        return json.loads((self.config_dir / 'installed.json').read_text())[self.game.app_name]['version']

    def egl_metadata(self):
        return json.loads(self.egl_item.read_text())

    def assert_exported(self):
        self.assertEqual(self.installed_version(), 'new')
        self.import_game.assert_not_called()
        self.assertEqual(self.egl_metadata()['AppVersionString'], 'new')
        self.assertEqual(self.egl_metadata()['InstallTags'], ['lgd'])
        self.export_game.assert_called_once()

    def test_export_only_when_automatic_sync_is_declined(self):
        self.run_sync('--export-only')
        self.assert_exported()

    def test_export_only_with_automatic_sync_enabled(self):
        self.core.lgd.config.set('Legendary', 'egl_sync', 'True')
        self.run_sync('--export-only', '--yes')
        self.assert_exported()

    def test_export_only_updates_install_tags_when_versions_match(self):
        self.store_egl_game('new')
        self.run_sync('--export-only', '--one-shot', '--yes')
        self.assert_exported()

    def test_export_only_preserves_egl_entry_when_legendary_has_no_guid(self):
        self.game.egl_guid = ''
        self.core.lgd.set_installed_game(self.game.app_name, self.game)
        self.run_sync('--export-only', '--one-shot', '--yes')
        self.assert_exported()
        self.assertEqual(list(self.egl_item.parent.glob('*.item')), [self.egl_item])

    def test_import_only_updates_existing_game_without_restoring_missing_egl_entry(self):
        self.add_installed_game('missing')
        self.run_sync('--import-only', '--one-shot', '--yes')
        self.assertEqual(self.installed_version(), 'old')
        self.import_game.assert_called_once_with('shared')
        self.export_game.assert_not_called()

    def test_import_only_updates_existing_game_when_enabling_automatic_sync(self):
        self.run_sync('--import-only', '--enable-sync', '--yes')
        self.assertTrue(self.core.egl_sync_enabled)
        self.assertEqual(self.installed_version(), 'old')
        self.import_game.assert_called_once_with('shared')
        self.export_game.assert_not_called()

    def test_default_sync_imports_changes_and_restores_missing_egl_entry(self):
        self.add_installed_game('missing')
        self.core.lgd.config.set('Legendary', 'egl_sync', 'True')
        self.core.egl_sync()
        self.assertEqual(self.installed_version(), 'old')
        self.import_game.assert_called_once_with('shared')
        self.export_game.assert_called_once_with('missing')
