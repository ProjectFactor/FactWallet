import unittest
from unittest import mock

from electrum import SimpleConfig
from electrum.keystore import hardware_keystore
from electrum.plugin import Plugins
from electrum.util import WalletFileException


class TestHardwareWalletsDisabled(unittest.TestCase):
    def test_plugins_cannot_be_discovered_or_loaded(self):
        descriptions = Plugins.find_all_plugins()
        for name in ('bitbox02', 'coldcard', 'digitalbitbox', 'jade',
                     'keepkey', 'ledger', 'safe_t', 'trezor'):
            self.assertNotIn(name, descriptions)
        self.assertIn('trustedcoin', descriptions)

        manager = Plugins.__new__(Plugins)
        manager.plugins = {}
        manager.gui_name = 'cmdline'
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            manager.load_plugin('trezor')

    def test_existing_hardware_keystore_cannot_be_loaded(self):
        with self.assertRaisesRegex(WalletFileException, 'disabled'):
            hardware_keystore({'type': 'hardware', 'hw_type': 'trezor'})

    def test_saved_enable_setting_does_not_restore_hardware(self):
        with mock.patch.object(Plugins, 'start'):
            manager = Plugins(SimpleConfig({'use_trezor': True}), 'cmdline')
        self.assertEqual([], manager.get_hardware_support())
        self.assertIsNone(manager.get('trezor'))
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            manager.enable('trezor')
