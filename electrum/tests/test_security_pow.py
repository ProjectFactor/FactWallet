"""Mainnet PoW vectors from FACTOR Core src/chainparams.cpp at 44a8a4e2d."""

import unittest

from electrum import constants
from electrum.blockchain import Blockchain, InvalidHeader, hash_header


class TestFactorMainnetProofOfWork(unittest.TestCase):
    def setUp(self):
        constants.set_mainnet()
        self.header = {
            'nP1': f'{int("5b541e0fc53ad9c40daa99c31c17b", 16):0256x}',
            'nP1_int': int('5b541e0fc53ad9c40daa99c31c17b', 16),
            'prev_block_hash': '00' * 32,
            'merkle_root': 'fe56b75eb001df55cfe63e768ff54a7a376a3108119c9cedd1c6b5045649b108',
            'nonce': 4081969520,
            'wOffset': 2375,
            'version': 0,
            'timestamp': 1650449340,
            'bits': 230,
            'block_height': 0,
        }

    def verify(self, target=230):
        Blockchain.verify_header(self.header, '00' * 32, target)

    def test_core_mainnet_genesis_vector(self):
        self.assertEqual('79cb40f8075b0e3dc2bc468c5ce2a7acbe0afd36c6c3d3a134ea692edac7de49',
                         hash_header(self.header))
        self.verify()

    def test_rejects_offset_outside_core_bound(self):
        for offset in (16 * 230 + 1, -16 * 230 - 1):
            with self.subTest(offset=offset):
                self.header['wOffset'] = offset
                with self.assertRaisesRegex(InvalidHeader, 'invalid wOffset'):
                    self.verify()

    def test_rejects_zero_factor_before_division(self):
        self.header['nP1'] = '00' * 128
        self.header['nP1_int'] = 0
        with self.assertRaisesRegex(InvalidHeader, 'bits long'):
            self.verify()

    def test_rejects_factor_that_does_not_divide_n(self):
        factor = self.header['nP1_int'] + 2
        self.header['nP1'] = f'{factor:0256x}'
        self.header['nP1_int'] = factor
        with self.assertRaisesRegex(InvalidHeader, 'does not divide'):
            self.verify()

    def test_rejects_nbits_outside_core_range(self):
        self.header['bits'] = 0
        with self.assertRaisesRegex(InvalidHeader, 'invalid nBits'):
            self.verify(target=0)
