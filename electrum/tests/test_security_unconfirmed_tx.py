import tempfile
import unittest
from unittest import mock

from electrum import SimpleConfig, Transaction, constants, keystore
from electrum.address_synchronizer import TX_HEIGHT_UNCONFIRMED
from electrum.util import InvalidTxSignature
from electrum.wallet import CannotBumpFee, restore_wallet_from_text

from . import test_wallet_vertical as wallet_test_fixtures


class TestUnconfirmedTxSignatures(unittest.TestCase):
    def setUp(self):
        constants.set_testnet()
        self.addCleanup(constants.set_mainnet)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.electrum_path = self.temp_dir.name
        self.addCleanup(self.temp_dir.cleanup)
        self.callback_patch = mock.patch('electrum.util.trigger_callback')
        self.callback_patch.start()
        self.addCleanup(self.callback_patch.stop)

    def make_wallet(self):
        return restore_wallet_from_text(
            'small rapid pattern language comic denial donate extend tide fever burden barrel',
            path=self.electrum_path + '/wallet',
            gap_limit=5,
            config=SimpleConfig({'electrum_path': self.electrum_path}),
        )['wallet']

    def fixture_tx(self, txid):
        return Transaction(wallet_test_fixtures.TestWalletHistory_DoubleSpend.transactions[txid])

    @mock.patch('electrum.wallet.Abstract_Wallet.save_db')
    def test_rejects_changed_outputs_before_replacing_history(self, _save_db):
        wallet = self.make_wallet()
        funding = self.fixture_tx('a3849040f82705151ba12a4389310b58a17b78025d81116a3338595bdefa1625')
        valid = self.fixture_tx('0e2182ead6660790290371516cb0b80afa8baebd30dad42b5e58a24ceea17f1c')
        wallet.adb.receive_tx_callback(funding, TX_HEIGHT_UNCONFIRMED)
        wallet.adb.receive_tx_callback(valid, TX_HEIGHT_UNCONFIRMED)
        malicious = self.fixture_tx(valid.txid())
        malicious.deserialize()
        malicious._outputs[0].value += 1  # output changed; original signature is now invalid
        malicious.invalidate_ser_cache()
        with self.assertRaises(CannotBumpFee):
            wallet.bump_fee(tx=malicious, new_fee_rate=5)
        with self.assertRaises(InvalidTxSignature):
            wallet.adb.receive_tx_callback(malicious, TX_HEIGHT_UNCONFIRMED)
        self.assertIsNotNone(wallet.adb.db.get_transaction(valid.txid()))
        self.assertIsNone(wallet.adb.db.get_transaction(malicious.txid()))

    @mock.patch('electrum.wallet.Abstract_Wallet.save_db')
    def test_rechecks_spender_when_parent_arrives_later(self, _save_db):
        wallet = self.make_wallet()
        funding = self.fixture_tx('a3849040f82705151ba12a4389310b58a17b78025d81116a3338595bdefa1625')
        malicious = self.fixture_tx('0e2182ead6660790290371516cb0b80afa8baebd30dad42b5e58a24ceea17f1c')
        malicious.deserialize()
        malicious._outputs[0].value += 1
        malicious.invalidate_ser_cache()
        wallet.adb.receive_tx_callback(malicious, TX_HEIGHT_UNCONFIRMED)
        wallet.adb.receive_tx_callback(funding, TX_HEIGHT_UNCONFIRMED)
        self.assertIsNone(wallet.adb.db.get_transaction(malicious.txid()))

    @mock.patch('electrum.wallet.Abstract_Wallet.save_db')
    def test_server_claimed_confirmation_does_not_enter_history_before_spv(self, _save_db):
        wallet = self.make_wallet()
        funding = self.fixture_tx('a3849040f82705151ba12a4389310b58a17b78025d81116a3338595bdefa1625')
        malicious = self.fixture_tx('0e2182ead6660790290371516cb0b80afa8baebd30dad42b5e58a24ceea17f1c')
        malicious.deserialize()
        malicious._outputs[0].value += 1
        malicious.invalidate_ser_cache()
        wallet.adb.receive_tx_callback(funding, TX_HEIGHT_UNCONFIRMED)
        wallet.adb.receive_tx_callback(malicious, 100)
        self.assertTrue(wallet.adb.is_held_tx(malicious.txid()))
        self.assertIsNone(wallet.adb.db.get_transaction(malicious.txid()))
        with self.assertRaises(InvalidTxSignature):
            wallet.adb.remove_unverified_tx(malicious.txid(), 100)
        self.assertIsNone(wallet.adb.db.get_transaction(malicious.txid()))

    @mock.patch('electrum.wallet.Abstract_Wallet.save_db')
    def test_legacy_signature_is_checked(self, _save_db):
        ks = keystore.from_old_mpk(
            'e9d4b7866dd1e91c862aebf62a49548c7dbf7bcc6e4b7b8c9da820c7737968df9c09d5a3e271dc814a29981f81b3faaf2737b551ef5dcc6189cf0f8252c442b3')
        wallet = wallet_test_fixtures.WalletIntegrityHelper.create_standard_wallet(
            ks, gap_limit=20, config=SimpleConfig({'electrum_path': self.electrum_path}))
        wallet.create_new_address(for_change=True)
        txs = {txid: Transaction(raw) for txid, raw in
               wallet_test_fixtures.TestWalletHistory_SimpleRandomOrder.transactions.items()}
        spend = txs['0f4972c84974b908a58dda2614b68cf037e6c03e8291898c719766f213217b67']
        parent = txs[spend.inputs()[0].prevout.txid.hex()]
        self.assertTrue(wallet._verify_txin_signatures(spend, {0: parent}))
        spend.deserialize()
        spend._outputs[0].value += 1
        spend.invalidate_ser_cache()
        self.assertFalse(wallet._verify_txin_signatures(spend, {0: parent}))
