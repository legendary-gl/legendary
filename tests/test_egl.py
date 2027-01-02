import json
import os
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import PropertyMock, patch

from legendary.cli import LegendaryCLI
from legendary.lfs.egl import EPCLFS
from legendary.models.egl import EGLManifest
from legendary.models.game import Game, GameAsset, InstalledGame


class EGLManifestTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.manifests = self.root / 'Data' / 'Manifests'
        self.manifests.parent.mkdir()
        self.egl = EPCLFS()
        self.egl.programdata_path = str(self.manifests)
        self.manifest = EGLManifest.from_json({
            'AppName': 'ExampleGame',
            'InstallationGuid': '0123456789ABCDEF0123456789ABCDEF',
        })
        self.item = self.manifests / f'{self.manifest.installation_guid}.item'

    def test_set_manifest_creates_directory(self):
        self.egl.set_manifest(self.manifest)

        self.assertEqual(json.loads(self.item.read_text(encoding='utf-8')), self.manifest.to_json())
        self.assertEqual(self.egl.manifests, {'ExampleGame': self.manifest.to_json()})

    def test_export_preserves_existing_manifest_and_can_delete_export(self):
        self.manifests.mkdir()
        existing = self.manifests / 'existing.item'
        original = '{"AppName":"OtherGame","InstallationGuid":"existing"}'
        existing.write_text(original, encoding='utf-8')

        self.egl.read_manifests()
        self.egl.set_manifest(self.manifest)
        self.egl.delete_manifest('ExampleGame')

        self.assertFalse(self.item.exists())
        self.assertEqual(existing.read_text(encoding='utf-8'), original)
        self.assertEqual([item.app_name for item in self.egl.get_manifests()], ['OtherGame'])

    def test_read_and_delete_with_missing_manifest_directory(self):
        self.assertEqual(self.egl.get_manifests(), [])
        with self.assertRaisesRegex(ValueError, 'AppName is not in manifests'):
            self.egl.delete_manifest('ExampleGame')
        self.assertFalse(self.manifests.exists())

    def test_unconfigured_path_is_rejected(self):
        self.egl.programdata_path = None
        for operation, args in (
            (self.egl.set_manifest, (self.manifest,)),
            (self.egl.read_manifests, ()),
            (self.egl.delete_manifest, ('ExampleGame',)),
        ):
            with (
                self.subTest(operation=operation.__name__),
                self.assertRaisesRegex(ValueError, 'EGS ProgramData path is not set'),
            ):
                operation(*args)

    def test_set_manifest_rejects_invalid_paths(self):
        self.manifests.write_text('existing file', encoding='utf-8')
        for path in (self.manifests, self.manifests / 'Manifests', self.root / 'Missing' / 'Manifests'):
            with self.subTest(path=path):
                self.egl.programdata_path = str(path)
                with self.assertRaisesRegex(ValueError, 'EGS ProgramData path does not exist'):
                    self.egl.set_manifest(self.manifest)

        self.assertEqual(self.manifests.read_text(encoding='utf-8'), 'existing file')
        self.assertFalse((self.root / 'Missing').exists())
        self.assertEqual(self.egl.manifests, {})

    def test_read_rejects_missing_parent(self):
        self.egl.programdata_path = str(self.root / 'Missing' / 'Manifests')
        with self.assertRaisesRegex(ValueError, 'EGS ProgramData path does not exist'):
            self.egl.read_manifests()


class EGLExportCommandTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.manifests = self.root / 'Data' / 'Manifests'
        self.manifests.parent.mkdir()
        self.config_dir = self.root / 'legendary'
        self.config_dir.mkdir()
        self.config_path = self.config_dir / 'config.ini'
        env = patch.dict(os.environ, LEGENDARY_CONFIG_PATH=str(self.config_dir), LANG='en_US.UTF-8')
        env.start()
        self.addCleanup(env.stop)
        self.game = Game('ExampleGame', 'Example Game')
        self.installed = InstalledGame(self.game.app_name, str(self.root / 'game'), self.game.app_title, '1.0',
                                       egl_guid='0123456789ABCDEF0123456789ABCDEF', executable='game.exe')
        Path(self.installed.install_path).mkdir()
        (Path(self.installed.install_path) / self.installed.executable).touch()

    def run_export(self, cli, manifest_path=None):
        with (
            patch.object(type(cli.core.lgd), 'assets', new_callable=PropertyMock, return_value={'Windows': [GameAsset(app_name=self.game.app_name)]}),
            patch.object(cli.core.lgd, 'get_installed_list', return_value=[self.installed]),
            patch.object(cli.core.lgd, 'get_installed_game', return_value=self.installed),
            patch.object(cli.core.lgd, 'get_game_meta', return_value=self.game),
            patch.object(cli.core.lgd, 'load_manifest', return_value=b'game manifest'),
            redirect_stdout(StringIO()),
        ):
            cli.egs_sync(Namespace(unlink=False, disable_sync=False, migrate=False, import_only=False,
                                   export_only=True, yes=True, egl_manifest_path=manifest_path,
                                   egl_wine_prefix=None, one_shot=True, enable_sync=False))

    def assert_exported(self):
        item = self.manifests / f'{self.installed.egl_guid}.item'
        self.assertEqual(json.loads(item.read_text(encoding='utf-8')),
                         EGLManifest.from_lgd_game(self.game, self.installed).to_json())

    def test_export_only_creates_manifest_directory(self):
        cli = LegendaryCLI(api_timeout=10)
        cli.core.egl.programdata_path = str(self.manifests)

        self.run_export(cli)
        self.assert_exported()

    def test_export_only_accepts_explicit_missing_manifest_directory(self):
        cli = LegendaryCLI(api_timeout=10)
        cli.core.egl.programdata_path = None

        self.run_export(cli, str(self.manifests))
        self.assert_exported()

    @unittest.skipIf(os.name == 'nt', 'Windows uses the native ProgramData path')
    def test_configured_auto_sync_restores_manifest(self):
        self.config_path.write_text(f'[Legendary]\negl_programdata = {self.manifests}\negl_sync = true\n',
                                    encoding='utf-8')
        cli = LegendaryCLI(api_timeout=10)

        self.assertEqual(cli.core.egl.programdata_path, str(self.manifests))
        self.assertTrue(cli.core.egl_sync_enabled)
        self.run_export(cli)
        self.assert_exported()
