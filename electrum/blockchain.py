# Electrum - lightweight Bitcoin client
# Copyright (C) 2012 thomasv@ecdsa.org
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation files
# (the "Software"), to deal in the Software without restriction,
# including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS
# BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN
# ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
# CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
import os
import threading
import time
from typing import Optional, Dict, Mapping, Sequence, TYPE_CHECKING

from . import util
from .bitcoin import hash_encode, int_to_hex, rev_hex
from .crypto import sha256d
from . import constants
from .util import bfh, with_lock
from .logging import get_logger, Logger
from .gHash import gHash
from .asert.asert_table import LOG2_COMPUTE_TABLE
from sympy import isprime

if TYPE_CHECKING:
    from .simple_config import SimpleConfig

_logger = get_logger(__name__)

HEADER_SIZE = 218  # bytes

# see https://github.com/FACT0RN/FACT0RN/blob/main/src/chainparams.cpp#L85
# FACT0RN is the opposite of bitcoin in this regard, we do not have a maximum
# value for a hash, but rather a minimum value for factorization measured in bits.
MIN_TARGET = 230

"""
$ ./factorn-cli getblockchaininfo
{
  (...)
  "softforks": {
    (...)
    "hard_diff_removal": {
      "type": "buried",
      "active": true,
      "height": 168672
    },
    "interim_daa": {
      "type": "bip9",
      "bip9": {
        "status": "locked_in",
        "start_time": 1767225600,
        "timeout": 1784505600,
        "since": 172116,
        "min_activation_height": 0
      },
      "active": false
    },
    "asert": {
      "type": "bip9",
      "bip9": {
        "status": "active",
        "start_time": 1772323200,
        "timeout": 1803859200,
        "since": 176064,
        "min_activation_height": 0
      },
      "height": 176064,
      "active": true
    }
  },
  (...)
}
"""
MAINNET_HARD_DIFF_REMOVAL_ACTIVATION_HEIGHT = 168672

MAINNET_INTERIM_DAA_ACTIVATION_HEIGHT = 172116 + 42  # 172158
MAINNET_INTERIM_DAA_END_HEIGHT = MAINNET_INTERIM_DAA_ACTIVATION_HEIGHT + 1344  # 173502
INTERIM_DAA_PERIOD = 42
INTERIM_DAA_TARGET_TIMESPAN = (INTERIM_DAA_PERIOD - 1) * 30 * 60  # 73800 seconds

# ASERT params mirror chainparams.cpp mainnet (`nPowTargetSpacing`,
# `nASERTHalfLife`, `nBitsMin`, `nBitsMax`). The anchor is the last LOCKED_IN
# block; ASERT is computed from the anchor's nBits and the time/height drift
# since it (see src/pow.cpp::GetNextFACTORASERTWorkRequired).
MAINNET_ASERT_ACTIVATION_HEIGHT = 176064  # first ASERT-computed block ("since")
MAINNET_ASERT_ANCHOR_HEIGHT = MAINNET_ASERT_ACTIVATION_HEIGHT - 1  # 176063
ASERT_TARGET_SPACING = 30 * 60          # seconds per block
ASERT_HALF_LIFE = 2 * 24 * 60 * 60      # seconds
ASERT_NBITS_MIN = 32
ASERT_NBITS_MAX = 1022
# Sentinel matching the C++ "clampedHigh" chain-halt: nBits=1024 is rejected
# by every other code path (>1023 is outside the valid range).
ASERT_CLAMPED_HIGH_SENTINEL = 1024


def is_interim_daa_active(height: int) -> bool:
    return MAINNET_INTERIM_DAA_ACTIVATION_HEIGHT <= height < MAINNET_INTERIM_DAA_END_HEIGHT


def is_asert_active(height: int) -> bool:
    """Whether ASERT consensus rules apply at the given height.

    Mainnet-only: real FACTOR testnet/signet/regtest enable ASERT from genesis
    (ALWAYS_ACTIVE in chainparams.cpp), but this wallet only supports mainnet
    ASERT, so testnet stays on the old DAA path."""
    if constants.net.TESTNET:
        return False
    return height >= MAINNET_ASERT_ACTIVATION_HEIGHT


def calculate_interim_daa_delta(nBits: int, proportion: float) -> int:
    # See CalculateInterimDifficultyDelta in src/pow.cpp
    delta = 0
    if nBits % 2 != 0:
        delta -= 1

    if proportion < 0.5:
        delta += 6
    elif proportion < 0.6667:
        delta += 4
    elif proportion < 0.9:
        delta += 2
    elif proportion > 2.0:
        delta -= 6
    elif proportion > 1.5:
        delta -= 4
    elif proportion > 1.0333:
        delta -= 2

    return delta


def calculate_factor_asert(anchor_nbits: int, time_diff: int, height_diff: int) -> int:
    """Pure-Python port of CalculateFACTORASERT (src/pow.cpp).

    Returns the new nBits, or ASERT_CLAMPED_HIGH_SENTINEL (1024) when the
    exponent pushes past nBitsMax — matching the C++ chain-halt behavior.
    Mirrors the validated reference impl in
    FACTOR/contrib/testgen/validate_nbits_aserti3_2d.py.
    """
    anchor_nbits &= ~1  # round down to even
    if anchor_nbits < ASERT_NBITS_MIN:
        anchor_nbits = ASERT_NBITS_MIN
    elif anchor_nbits > ASERT_NBITS_MAX:
        anchor_nbits = ASERT_NBITS_MAX

    anchor_idx = anchor_nbits // 2 - 1
    anchor_log2_compute = LOG2_COMPUTE_TABLE[anchor_idx]

    expected_elapsed = height_diff * ASERT_TARGET_SPACING
    time_error = expected_elapsed - time_diff

    # C++ truncation-toward-zero, not Python's floor-toward-minus-infinity.
    if time_error >= 0:
        integer_part = time_error // ASERT_HALF_LIFE
        remainder = time_error % ASERT_HALF_LIFE
    else:
        integer_part = -((-time_error) // ASERT_HALF_LIFE)
        remainder = -((-time_error) % ASERT_HALF_LIFE)

    frac_num = remainder << 32
    if frac_num >= 0:
        frac_part = frac_num // ASERT_HALF_LIFE
    else:
        frac_part = -((-frac_num) // ASERT_HALF_LIFE)

    exponent_q32 = (integer_part << 32) + frac_part
    target_log2_compute = anchor_log2_compute + exponent_q32

    idx_min = ASERT_NBITS_MIN // 2 - 1
    idx_max = ASERT_NBITS_MAX // 2 - 1

    clamped_high = target_log2_compute > LOG2_COMPUTE_TABLE[idx_max]

    if target_log2_compute <= LOG2_COMPUTE_TABLE[idx_min]:
        result_idx = idx_min
    elif target_log2_compute >= LOG2_COMPUTE_TABLE[idx_max]:
        result_idx = idx_max
    else:
        lo, hi = idx_min, idx_max
        while lo + 1 < hi:
            mid = lo + (hi - lo) // 2
            if LOG2_COMPUTE_TABLE[mid] <= target_log2_compute:
                lo = mid
            else:
                hi = mid
        dist_lo = target_log2_compute - LOG2_COMPUTE_TABLE[lo]
        dist_hi = LOG2_COMPUTE_TABLE[hi] - target_log2_compute
        result_idx = lo if dist_lo <= dist_hi else hi

    if clamped_high:
        return ASERT_CLAMPED_HIGH_SENTINEL
    return (result_idx + 1) * 2


class MissingHeader(Exception):
    pass

class InvalidHeader(Exception):
    pass

def serialize_header(header_dict: dict) -> str:
    s =   rev_hex(header_dict['nP1'])\
        + rev_hex(header_dict['prev_block_hash']) \
        + rev_hex(header_dict['merkle_root']) \
        + int_to_hex(header_dict['nonce'], 8) \
        + int_to_hex(header_dict['wOffset'], 8) \
        + int_to_hex(header_dict['version'], 4) \
        + int_to_hex(int(header_dict['timestamp']), 4) \
        + int_to_hex(int(header_dict['bits']), 2) 
    return s

def deserialize_header(s: bytes, height: int) -> dict:
    if not s:
        raise InvalidHeader('Invalid header: {}'.format(s))
    if len(s) != HEADER_SIZE:
        raise InvalidHeader('Invalid header length: {}'.format(len(s)))
    hex_to_int = lambda s: int.from_bytes(s, byteorder='little')
    hex_to_sint = lambda s: int.from_bytes(s, byteorder='little', signed=True)
    h = {}
    h['nP1']             = rev_hex(s[0:128].hex())
    h['nP1_int']         = hex_to_int(s[0:128])  ##This is for doing math, same as above
    h['prev_block_hash'] = hash_encode(s[128:160])
    h['merkle_root']     = hash_encode(s[160:192])
    h['nonce']           = hex_to_int(s[192:200])
    h['wOffset']         = hex_to_sint(s[200:208])
    h['version']         = hex_to_int(s[208:212])
    h['timestamp']       = hex_to_int(s[212:216])
    h['bits']            = hex_to_int(s[216:218])
    h['block_height'] = height
    return h

def hash_header(header: dict) -> str:
    if header is None:
        return '0' * 64
    if header.get('prev_block_hash') is None:
        header['prev_block_hash'] = '00'*32
    return hash_raw_header(serialize_header(header))

def hash_raw_header(header: str) -> str:
    return hash_encode(sha256d(bfh(header)))

pow_hash_header = hash_header

# key: blockhash hex at forkpoint
# the chain at some key is the best chain that includes the given hash
blockchains = {}  # type: Dict[str, Blockchain]
blockchains_lock = threading.RLock()  # lock order: take this last; so after Blockchain.lock


def read_blockchains(config: 'SimpleConfig'):
    best_chain = Blockchain(config=config,
                            forkpoint=0,
                            parent=None,
                            forkpoint_hash=constants.net.GENESIS,
                            prev_hash=None)
    blockchains[constants.net.GENESIS] = best_chain
    # consistency checks
    if best_chain.height() > constants.net.max_checkpoint():
        header_after_cp = best_chain.read_header(constants.net.max_checkpoint()+1)
        if not header_after_cp or not best_chain.can_connect(header_after_cp, check_height=False):
            _logger.info("[blockchain] deleting best chain. cannot connect header after last cp to last cp.")
            os.unlink(best_chain.path())
            best_chain.update_size()
    # forks
    fdir = os.path.join(util.get_headers_dir(config), 'forks')
    util.make_dir(fdir)
    # files are named as: fork2_{forkpoint}_{prev_hash}_{first_hash}
    l = filter(lambda x: x.startswith('fork2_') and '.' not in x, os.listdir(fdir))
    l = sorted(l, key=lambda x: int(x.split('_')[1]))  # sort by forkpoint

    def delete_chain(filename, reason):
        _logger.info(f"[blockchain] deleting chain {filename}: {reason}")
        os.unlink(os.path.join(fdir, filename))

    def instantiate_chain(filename):
        __, forkpoint, prev_hash, first_hash = filename.split('_')
        forkpoint = int(forkpoint)
        prev_hash = (64-len(prev_hash)) * "0" + prev_hash  # left-pad with zeroes
        first_hash = (64-len(first_hash)) * "0" + first_hash
        # forks below the max checkpoint are not allowed
        if forkpoint <= constants.net.max_checkpoint():
            delete_chain(filename, "deleting fork below max checkpoint")
            return
        # find parent (sorting by forkpoint guarantees it's already instantiated)
        for parent in blockchains.values():
            if parent.check_hash(forkpoint - 1, prev_hash):
                break
        else:
            delete_chain(filename, "cannot find parent for chain")
            return
        b = Blockchain(config=config,
                       forkpoint=forkpoint,
                       parent=parent,
                       forkpoint_hash=first_hash,
                       prev_hash=prev_hash)
        # consistency checks
        h = b.read_header(b.forkpoint)
        if first_hash != hash_header(h):
            delete_chain(filename, "incorrect first hash for chain")
            return
        if not b.parent.can_connect(h, check_height=False):
            delete_chain(filename, "cannot connect chain to parent")
            return
        chain_id = b.get_id()
        assert first_hash == chain_id, (first_hash, chain_id)
        blockchains[chain_id] = b

    for filename in l:
        instantiate_chain(filename)


def get_best_chain() -> 'Blockchain':
    return blockchains[constants.net.GENESIS]

# block hash -> chain work; up to and including that block
_CHAINWORK_CACHE = {
    "0000000000000000000000000000000000000000000000000000000000000000": 0,  # virtual block at height -1
}  # type: Dict[str, int]


def init_headers_file_for_best_chain():
    b = get_best_chain()
    filename = b.path()
    length = HEADER_SIZE * len(constants.net.CHECKPOINTS) * constants.CHUNK_SIZE
    if not os.path.exists(filename) or os.path.getsize(filename) < length:
        with open(filename, 'wb') as f:
            if length > 0:
                f.seek(length - 1)
                f.write(b'\x00')
        util.ensure_sparse_file(filename)
    with b.lock:
        b.update_size()


class Blockchain(Logger):
    """
    Manages blockchain headers and their verification
    """

    def __init__(self, config: 'SimpleConfig', forkpoint: int, parent: Optional['Blockchain'],
                 forkpoint_hash: str, prev_hash: Optional[str]):
        assert isinstance(forkpoint_hash, str) and len(forkpoint_hash) == 64, forkpoint_hash
        assert (prev_hash is None) or (isinstance(prev_hash, str) and len(prev_hash) == 64), prev_hash
        # assert (parent is None) == (forkpoint == 0)
        if 0 < forkpoint <= constants.net.max_checkpoint():
            raise Exception(f"cannot fork below max checkpoint. forkpoint: {forkpoint}")
        Logger.__init__(self)
        self.config = config
        self.forkpoint = forkpoint  # height of first header
        self.parent = parent
        self._forkpoint_hash = forkpoint_hash  # blockhash at forkpoint. "first hash"
        self._prev_hash = prev_hash  # blockhash immediately before forkpoint
        self.lock = threading.RLock()
        self.update_size()

    @property
    def checkpoints(self):
        return constants.net.CHECKPOINTS

    def get_max_child(self) -> Optional[int]:
        children = self.get_direct_children()
        return max([x.forkpoint for x in children]) if children else None

    def get_max_forkpoint(self) -> int:
        """Returns the max height where there is a fork
        related to this chain.
        """
        mc = self.get_max_child()
        return mc if mc is not None else self.forkpoint

    def get_direct_children(self) -> Sequence['Blockchain']:
        with blockchains_lock:
            return list(filter(lambda y: y.parent==self, blockchains.values()))

    def get_parent_heights(self) -> Mapping['Blockchain', int]:
        """Returns map: (parent chain -> height of last common block)"""
        with self.lock, blockchains_lock:
            result = {self: self.height()}
            chain = self
            while True:
                parent = chain.parent
                if parent is None: break
                result[parent] = chain.forkpoint - 1
                chain = parent
            return result

    def get_height_of_last_common_block_with_chain(self, other_chain: 'Blockchain') -> int:
        last_common_block_height = 0
        our_parents = self.get_parent_heights()
        their_parents = other_chain.get_parent_heights()
        for chain in our_parents:
            if chain in their_parents:
                h = min(our_parents[chain], their_parents[chain])
                last_common_block_height = max(last_common_block_height, h)
        return last_common_block_height

    @with_lock
    def get_branch_size(self) -> int:
        return self.height() - self.get_max_forkpoint() + 1

    def get_name(self) -> str:
        return self.get_hash(self.get_max_forkpoint()).lstrip('0')[0:10]

    def check_header(self, header: dict) -> bool:
        header_hash = hash_header(header)
        height = header.get('block_height')
        return self.check_hash(height, header_hash)

    def check_hash(self, height: int, header_hash: str) -> bool:
        """Returns whether the hash of the block at given height
        is the given hash.
        """
        assert isinstance(header_hash, str) and len(header_hash) == 64, header_hash  # hex
        try:
            return header_hash == self.get_hash(height)
        except Exception:
            return False

    def fork(parent, header: dict) -> 'Blockchain':
        if not parent.can_connect(header, check_height=False):
            raise Exception("forking header does not connect to parent chain")
        forkpoint = header.get('block_height')
        self = Blockchain(config=parent.config,
                          forkpoint=forkpoint,
                          parent=parent,
                          forkpoint_hash=hash_header(header),
                          prev_hash=parent.get_hash(forkpoint-1))
        self.assert_headers_file_available(parent.path())
        open(self.path(), 'w+').close()
        self.save_header(header)
        # put into global dict. note that in some cases
        # save_header might have already put it there but that's OK
        chain_id = self.get_id()
        with blockchains_lock:
            blockchains[chain_id] = self
        return self

    @with_lock
    def height(self) -> int:
        return self.forkpoint + self.size() - 1

    @with_lock
    def size(self) -> int:
        return self._size

    @with_lock
    def update_size(self) -> None:
        p = self.path()
        self._size = os.path.getsize(p)//HEADER_SIZE if os.path.exists(p) else 0

    @classmethod
    def verify_header(cls, header: dict, prev_hash: str, target: int, expected_header_hash: str=None) -> None:
        _hash = hash_header(header)
        if expected_header_hash and expected_header_hash != _hash:
            raise InvalidHeader("hash mismatches with expected: {} vs {}".format(expected_header_hash, _hash))
        if prev_hash != header.get('prev_block_hash'):
            raise InvalidHeader("prev hash mismatch: %s vs %s" % (prev_hash, header.get('prev_block_hash')))
        if constants.net.TESTNET:
            return

        bits = target
        if bits != header.get('bits'):
            raise InvalidHeader("bits mismatch: %s vs %s" % (bits, header.get('bits')))
        # FACTOR Core CheckProofOfWork checks nBits and bounds the signed
        # offset before accepting a factorization.
        if not 1 <= bits <= 1023:
            raise InvalidHeader(f"invalid nBits: {bits}")
        if abs(header['wOffset']) > 16 * bits:
            raise InvalidHeader(f"invalid wOffset: {header['wOffset']}")

        #Validate block chaining to previous block
        W = gHash(header)
        nP1 = header["nP1_int"]
        n = W + header["wOffset"]
        nBits = n.bit_length()
        expected_bitsize = ( nBits >> 1) + (nBits & 1)
        p1Bits = nP1.bit_length()

        if nBits != bits:
            raise InvalidHeader(f"Expected difficulty {bits} but found difficulty { nBits }")

        if p1Bits != expected_bitsize:
            raise InvalidHeader(f"Expected block solution nP1 to be {expected_bitsize} bits long not {p1Bits}.")

        # Check exact divisibility before primality, as Core does. Checking
        # the factor's size first also rejects zero before the division.
        if n % nP1 != 0:
            raise InvalidHeader(f"nP1 = {nP1} does not divide block W + wOffset = {n}")

        nP2 = n // nP1

        if nP1 > nP2:
            raise InvalidHeader(f"The smallest factor must be submitted.")

        if isprime(nP1) == False :
            raise InvalidHeader(f"nP1 = { nP1 } is not prime")
        
        if isprime(nP2) == False :
            raise InvalidHeader(f" (W+wOffset)/nP1 = { nP2 } is not prime")
        
    def verify_chunk(self, index: int, data: bytes) -> None:
        num = len(data) // HEADER_SIZE
        start_height = index * constants.CHUNK_SIZE
        prev_hash = self.get_hash(start_height - 1)
        end_height = start_height + num - 1
        asert_in_chunk = is_asert_active(end_height)
        # legacy chunk target is still meaningful for any pre-ASERT block in this chunk
        legacy_target = self.get_target(index - 1) if not is_asert_active(start_height) else None
        # for ASERT, we need the timestamp of the block just before the first ASERT block in this chunk
        prev_timestamp = None
        if asert_in_chunk and is_asert_active(start_height):
            prev_h = self.read_header(start_height - 1)
            if not prev_h:
                raise MissingHeader(start_height - 1)
            prev_timestamp = prev_h['timestamp']
        for i in range(num):
            height = start_height + i
            try:
                expected_header_hash = self.get_hash(height)
            except MissingHeader:
                expected_header_hash = None
            raw_header = data[i*HEADER_SIZE : (i+1)*HEADER_SIZE]
            header = deserialize_header(raw_header, index * constants.CHUNK_SIZE + i)
            if asert_in_chunk and is_asert_active(height):
                target = self.get_asert_target(height, prev_timestamp)
            else:
                target = legacy_target
            self.verify_header(header, prev_hash, target, expected_header_hash)
            prev_hash = hash_header(header)
            prev_timestamp = header['timestamp']

    @with_lock
    def path(self):
        d = util.get_headers_dir(self.config)
        if self.parent is None:
            filename = 'blockchain_headers'
        else:
            assert self.forkpoint > 0, self.forkpoint
            prev_hash = self._prev_hash.lstrip('0')
            first_hash = self._forkpoint_hash.lstrip('0')
            basename = f'fork2_{self.forkpoint}_{prev_hash}_{first_hash}'
            filename = os.path.join('forks', basename)
        return os.path.join(d, filename)

    @with_lock
    def save_chunk(self, index: int, chunk: bytes):
        assert index >= 0, index
        chunk_within_checkpoint_region = index < len(self.checkpoints)
        # chunks in checkpoint region are the responsibility of the 'main chain'
        if chunk_within_checkpoint_region and self.parent is not None:
            main_chain = get_best_chain()
            main_chain.save_chunk(index, chunk)
            return

        delta_height = (index * constants.CHUNK_SIZE - self.forkpoint)
        delta_bytes = delta_height * HEADER_SIZE
        # if this chunk contains our forkpoint, only save the part after forkpoint
        # (the part before is the responsibility of the parent)
        if delta_bytes < 0:
            chunk = chunk[-delta_bytes:]
            delta_bytes = 0
        truncate = not chunk_within_checkpoint_region
        self.write(chunk, delta_bytes, truncate)
        self.swap_with_parent()

    def swap_with_parent(self) -> None:
        with self.lock, blockchains_lock:
            # do the swap; possibly multiple ones
            cnt = 0
            while True:
                old_parent = self.parent
                if not self._swap_with_parent():
                    break
                # make sure we are making progress
                cnt += 1
                if cnt > len(blockchains):
                    raise Exception(f'swapping fork with parent too many times: {cnt}')
                # we might have become the parent of some of our former siblings
                for old_sibling in old_parent.get_direct_children():
                    if self.check_hash(old_sibling.forkpoint - 1, old_sibling._prev_hash):
                        old_sibling.parent = self

    def _swap_with_parent(self) -> bool:
        """Check if this chain became stronger than its parent, and swap
        the underlying files if so. The Blockchain instances will keep
        'containing' the same headers, but their ids change and so
        they will be stored in different files."""
        if self.parent is None:
            return False
        if self.parent.get_chainwork() >= self.get_chainwork():
            return False
        self.logger.info(f"swapping {self.forkpoint} {self.parent.forkpoint}")
        parent_branch_size = self.parent.height() - self.forkpoint + 1
        forkpoint = self.forkpoint  # type: Optional[int]
        parent = self.parent  # type: Optional[Blockchain]
        child_old_id = self.get_id()
        parent_old_id = parent.get_id()
        # swap files
        # child takes parent's name
        # parent's new name will be something new (not child's old name)
        self.assert_headers_file_available(self.path())
        child_old_name = self.path()
        with open(self.path(), 'rb') as f:
            my_data = f.read()
        self.assert_headers_file_available(parent.path())
        assert forkpoint > parent.forkpoint, (f"forkpoint of parent chain ({parent.forkpoint}) "
                                              f"should be at lower height than children's ({forkpoint})")
        with open(parent.path(), 'rb') as f:
            f.seek((forkpoint - parent.forkpoint)*HEADER_SIZE)
            parent_data = f.read(parent_branch_size*HEADER_SIZE)
        self.write(parent_data, 0)
        parent.write(my_data, (forkpoint - parent.forkpoint)*HEADER_SIZE)
        # swap parameters
        self.parent, parent.parent = parent.parent, self  # type: Optional[Blockchain], Optional[Blockchain]
        self.forkpoint, parent.forkpoint = parent.forkpoint, self.forkpoint
        self._forkpoint_hash, parent._forkpoint_hash = parent._forkpoint_hash, hash_raw_header(parent_data[:HEADER_SIZE].hex())
        self._prev_hash, parent._prev_hash = parent._prev_hash, self._prev_hash
        # parent's new name
        os.replace(child_old_name, parent.path())
        self.update_size()
        parent.update_size()
        # update pointers
        blockchains.pop(child_old_id, None)
        blockchains.pop(parent_old_id, None)
        blockchains[self.get_id()] = self
        blockchains[parent.get_id()] = parent
        return True

    def get_id(self) -> str:
        return self._forkpoint_hash

    def assert_headers_file_available(self, path):
        if os.path.exists(path):
            return
        elif not os.path.exists(util.get_headers_dir(self.config)):
            raise FileNotFoundError('Electrum headers_dir does not exist. Was it deleted while running?')
        else:
            raise FileNotFoundError('Cannot find headers file but headers_dir is there. Should be at {}'.format(path))

    @with_lock
    def write(self, data: bytes, offset: int, truncate: bool=True) -> None:
        filename = self.path()
        self.assert_headers_file_available(filename)
        with open(filename, 'rb+') as f:
            if truncate and offset != self._size * HEADER_SIZE:
                f.seek(offset)
                f.truncate()
            f.seek(offset)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        self.update_size()

    @with_lock
    def save_header(self, header: dict) -> None:
        delta = header.get('block_height') - self.forkpoint
        data = bfh(serialize_header(header))
        # headers are only _appended_ to the end:
        assert delta == self.size(), (delta, self.size())
        assert len(data) == HEADER_SIZE
        self.write(data, delta*HEADER_SIZE)
        self.swap_with_parent()

    @with_lock
    def read_header(self, height: int) -> Optional[dict]:
        if height < 0:
            return
        if height < self.forkpoint:
            return self.parent.read_header(height)
        if height > self.height():
            return
        delta = height - self.forkpoint
        name = self.path()
        self.assert_headers_file_available(name)
        with open(name, 'rb') as f:
            f.seek(delta * HEADER_SIZE)
            h = f.read(HEADER_SIZE)
            if len(h) < HEADER_SIZE:
                raise Exception('Expected to read a full header. This was only {} bytes'.format(len(h)))
        if h == bytes([0])*HEADER_SIZE:
            return None
        return deserialize_header(h, height)

    def header_at_tip(self) -> Optional[dict]:
        """Return latest header."""
        height = self.height()
        return self.read_header(height)

    def is_tip_stale(self) -> bool:
        STALE_DELAY = 8 * 60 * 60  # in seconds
        header = self.header_at_tip()
        if not header:
            return True
        # note: We check the timestamp only in the latest header.
        #       The Bitcoin consensus has a lot of leeway here:
        #       - needs to be greater than the median of the timestamps of the past 11 blocks, and
        #       - up to at most 2 hours into the future compared to local clock
        #       so there is ~2 hours of leeway in either direction
        if header['timestamp'] + STALE_DELAY < time.time():
            return True
        return False

    def get_hash(self, height: int) -> str:
        def is_height_checkpoint():
            within_cp_range = height <= constants.net.max_checkpoint()
            at_chunk_boundary = (height+1) % constants.CHUNK_SIZE == 0
            return within_cp_range and at_chunk_boundary

        if height == -1:
            return '0000000000000000000000000000000000000000000000000000000000000000'
        elif height == 0:
            return constants.net.GENESIS
        elif is_height_checkpoint():
            index = height // constants.CHUNK_SIZE
            h, t = self.checkpoints[index]
            return h
        else:
            header = self.read_header(height)
            if header is None:
                raise MissingHeader(height)
            return hash_header(header)

    def get_epoch_target(self, epoch_index: int) -> int:
        """Compute target from retarget epoch epoch_index, used in epoch epoch_index+1.
        Preserves the existing 672-block retarget logic."""
        # new target
        first = self.read_header(epoch_index * constants.RETARGET_INTERVAL)
        last = self.read_header(epoch_index * constants.RETARGET_INTERVAL + constants.RETARGET_INTERVAL - 1)
        if not first or not last:
            raise MissingHeader()

        nActualTimespan = last.get('timestamp') - first.get('timestamp')
        nTargetTimespan = 14 * 24 * 60 * 60
        nRatio = nActualTimespan/nTargetTimespan
        nBits = int(last.get("bits"))
        new_target = nBits

        # Determine if hard diff removal is active
        firstBlockHeightThisEpoch = (epoch_index + 1) * constants.RETARGET_INTERVAL
        hardDiffRemoved = firstBlockHeightThisEpoch >= MAINNET_HARD_DIFF_REMOVAL_ACTIVATION_HEIGHT

        # Retarget
        if hardDiffRemoved:
            if nRatio > 1.0333:
                if nBits % 2 == 0:
                    new_target -= 2
                else:
                    new_target -= 1

                if nRatio > 2.0:
                    new_target -= 2
            elif nRatio < 0.90:
                if nBits % 2 == 0:
                    new_target += 2
                else:
                    new_target += 1

                if nRatio < 0.5:
                    new_target += 2
            elif nBits % 2 == 1:
                new_target -= 1
        else:
            if nRatio > 1.0333:
                new_target -= 1
            elif nRatio < 0.90:
                new_target += 1

        return new_target

    def get_asert_target(self, height: int, prev_timestamp: int) -> int:
        """ASERT nBits for the block at `height`, given the timestamp of block (height-1).

        Requires the anchor header (MAINNET_ASERT_ANCHOR_HEIGHT) to be on disk."""
        anchor = self.read_header(MAINNET_ASERT_ANCHOR_HEIGHT)
        if not anchor:
            raise MissingHeader(MAINNET_ASERT_ANCHOR_HEIGHT)
        anchor_nbits = int(anchor['bits'])
        time_diff = prev_timestamp - anchor['timestamp']
        height_diff = (height - 1) - MAINNET_ASERT_ANCHOR_HEIGHT
        return calculate_factor_asert(anchor_nbits, time_diff, height_diff)

    def get_interim_daa_target(self, chunk_index: int) -> int:
        """Compute target for chunk chunk_index+1 using the 42-block interim DAA."""
        first_height = chunk_index * constants.CHUNK_SIZE
        last_height = first_height + constants.CHUNK_SIZE - 1
        first = self.read_header(first_height)
        last = self.read_header(last_height)
        if not first or not last:
            raise MissingHeader()

        nActualTimespan = last.get('timestamp') - first.get('timestamp')
        proportion = nActualTimespan / INTERIM_DAA_TARGET_TIMESPAN
        nBits = int(last.get('bits'))
        delta = calculate_interim_daa_delta(nBits, proportion)
        return nBits + delta

    def get_target(self, chunk_index: int) -> int:
        """Returns the target applicable to chunk chunk_index+1."""
        if constants.net.TESTNET:
            return 0
        if chunk_index == -1:
            return MIN_TARGET
        if chunk_index < len(self.checkpoints):
            _, target = self.checkpoints[chunk_index]
            return target
        next_chunk_start = (chunk_index + 1) * constants.CHUNK_SIZE

        if is_interim_daa_active(next_chunk_start):
            return self.get_interim_daa_target(chunk_index)

        epoch_index = next_chunk_start // constants.RETARGET_INTERVAL
        if epoch_index == 0:
            return MIN_TARGET
        return self.get_epoch_target(epoch_index - 1)


    @classmethod
    def target_to_bits(cls, target: int) -> int:
        # arith_uint256::GetCompact in Bitcoin Core
        # see https://github.com/bitcoin/bitcoin/blob/7fcf53f7b4524572d1d0c9a5fdc388e87eb02416/src/arith_uint256.cpp#L223
        c = target.to_bytes(length=32, byteorder='big')
        bitsN = len(c)
        while bitsN > 0 and c[0] == 0:
            c = c[1:]
            bitsN -= 1
            if len(c) < 3:
                c += b'\x00'
        bitsBase = int.from_bytes(c[:3], byteorder='big')
        if bitsBase >= 0x800000:
            bitsN += 1
            bitsBase >>= 8
        return bitsN << 24 | bitsBase

    def chainwork_of_header_at_height(self, height: int) -> int:
        """work done by single header at given height"""
        if is_asert_active(height):
            prev = self.read_header(height - 1)
            if not prev:
                raise MissingHeader(height - 1)
            target = self.get_asert_target(height, prev['timestamp'])
        else:
            chunk_idx = height // constants.CHUNK_SIZE - 1
            target = self.get_target(chunk_idx)
        work = ((2 ** 256 - target - 1) // (target + 1)) + 1
        return work

    @with_lock
    def get_chainwork(self, height=None) -> int:
        if height is None:
            height = max(0, self.height())
        if constants.net.TESTNET:
            # On testnet/regtest, difficulty works somewhat different.
            # It's out of scope to properly implement that.
            return height
        last_retarget = height // constants.CHUNK_SIZE * constants.CHUNK_SIZE - 1
        cached_height = last_retarget
        while _CHAINWORK_CACHE.get(self.get_hash(cached_height)) is None:
            if cached_height <= -1:
                break
            cached_height -= constants.CHUNK_SIZE
        assert cached_height >= -1, cached_height
        running_total = _CHAINWORK_CACHE[self.get_hash(cached_height)]
        # Under ASERT, every header in a chunk has its own nBits, so the
        # per-block-work × CHUNK_SIZE shortcut no longer holds.
        # Fragility: assumes ASERT activation falls on a chunk boundary (true
        # for mainnet: 176064 = 262 × 672). A chunk straddling activation
        # would take the legacy branch and incorrectly multiply the ASERT-
        # derived work of end_h across the chunk's pre-ASERT prefix.
        def work_in_chunk_ending_at(end_h: int) -> int:
            first_h = end_h - constants.CHUNK_SIZE + 1
            if is_asert_active(first_h):
                return sum(self.chainwork_of_header_at_height(h)
                           for h in range(first_h, end_h + 1))
            return constants.CHUNK_SIZE * self.chainwork_of_header_at_height(end_h)
        while cached_height < last_retarget:
            cached_height += constants.CHUNK_SIZE
            running_total += work_in_chunk_ending_at(cached_height)
            _CHAINWORK_CACHE[self.get_hash(cached_height)] = running_total
        # trailing partial chunk: sum per-block if any of its blocks are under ASERT
        cached_height += constants.CHUNK_SIZE
        partial_first = cached_height - constants.CHUNK_SIZE + 1
        partial_last = partial_first + (height % constants.CHUNK_SIZE)
        if is_asert_active(partial_last):
            work_in_last_partial_chunk = sum(
                self.chainwork_of_header_at_height(h)
                for h in range(partial_first, partial_last + 1))
        else:
            work_in_single_header = self.chainwork_of_header_at_height(cached_height)
            work_in_last_partial_chunk = (height % constants.CHUNK_SIZE + 1) * work_in_single_header
        return running_total + work_in_last_partial_chunk

    def can_connect(self, header: dict, check_height: bool=True) -> bool:
        if header is None:
            return False
        height = header['block_height']
        if check_height and self.height() != height - 1:
            return False
        if height == 0:
            return hash_header(header) == constants.net.GENESIS
        try:
            prev_hash = self.get_hash(height - 1)
        except Exception:
            return False
        if prev_hash != header.get('prev_block_hash'):
            return False
        try:
            if is_asert_active(height):
                prev_header = self.read_header(height - 1)
                if not prev_header:
                    return False
                target = self.get_asert_target(height, prev_header['timestamp'])
            else:
                target = self.get_target(height // constants.CHUNK_SIZE - 1)
        except MissingHeader:
            return False
        try:
            self.verify_header(header, prev_hash, target)
        except BaseException as e:
            return False
        return True

    def connect_chunk(self, idx: int, hexdata: str) -> bool:
        assert idx >= 0, idx
        try:
            data = bfh(hexdata)
            self.verify_chunk(idx, data)
            self.save_chunk(idx, data)
            return True
        except BaseException as e:
            self.logger.info(f'verify_chunk idx {idx} failed: {repr(e)}')
            return False

    def get_checkpoints(self):
        # for each chunk, store the hash of the last block and the target after the chunk
        cp = []
        n = self.height() // constants.CHUNK_SIZE
        for index in range(n):
            h = self.get_hash((index+1) * constants.CHUNK_SIZE -1)
            target = self.get_target(index)
            cp.append((h, target))
        return cp


def check_header(header: dict) -> Optional[Blockchain]:
    """Returns any Blockchain that contains header, or None."""
    if type(header) is not dict:
        return None
    with blockchains_lock: chains = list(blockchains.values())
    for b in chains:
        if b.check_header(header):
            return b
    return None


def can_connect(header: dict) -> Optional[Blockchain]:
    """Returns the Blockchain that has a tip that directly links up
    with header, or None.
    """
    with blockchains_lock: chains = list(blockchains.values())
    for b in chains:
        if b.can_connect(header):
            return b
    return None


def get_chains_that_contain_header(height: int, header_hash: str) -> Sequence[Blockchain]:
    """Returns a list of Blockchains that contain header, best chain first."""
    with blockchains_lock: chains = list(blockchains.values())
    chains = [chain for chain in chains
              if chain.check_hash(height=height, header_hash=header_hash)]
    chains = sorted(chains, key=lambda x: x.get_chainwork(), reverse=True)
    return chains
