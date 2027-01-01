# /**
#  * @file BleFountain.py
#  * @brief Receives and reconstructs BLE Fountain broadcasts in Pythonista 3.
# */

import ctypes
import os
import queue
import random
import threading
import time
import zlib

import dialogs
import ui
from objc_util import ObjCClass, ObjCInstance, create_objc_class, on_main_thread

_OBJC_LOCK = threading.Lock()

# A 16-byte wire frame: a 1-byte stream id (0x00 = manifest), a 2-byte PRNG key/seed, plus a 13-byte payload.
MANIFEST_STREAM_ID = 0
FRAME_SIZE = 16
HEADER_SIZE = 3
FRAME_PAYLOAD_SIZE = 13
BLOCK_SIZE = FRAME_PAYLOAD_SIZE
LDPC_RATE = 1.0
SESSION_TIMEOUT = 600.0
OUTPUT_DIRECTORY = os.path.expanduser("~/Documents")

class DotNetRandom(object):
    """!
    @brief Reproduce the .NET Framework System.Random sequence used by the sender.
    """

    def __init__(self, seed):
        """!
        @brief Initialize the subtractive random number generator.
        @param seed Initial seed value.
        """
        mbig = 2147483647
        seed = seed & 0xFFFFFFFF
        if seed >= 0x80000000:
            seed -= 0x100000000
        subtraction = mbig if seed == -2147483648 else abs(seed)
        mj = 161803398 - subtraction
        if mj < 0:
            mj += mbig
        self._seed = [0] * 56
        self._seed[55] = mj
        mk = 1
        for index in range(1, 55):
            slot = (21 * index) % 55
            self._seed[slot] = mk
            mk = mj - mk
            if mk < 0:
                mk += mbig
            mj = self._seed[slot]
        for _ in range(4):
            for index in range(1, 56):
                self._seed[index] -= self._seed[1 + (index + 30) % 55]
                if self._seed[index] < 0:
                    self._seed[index] += mbig
        self._inext = 0
        self._inextp = 21

    def next(self, maximum):
        """!
        @brief Return a nonnegative value smaller than maximum.
        @param maximum Upper bound (exclusive).
        @return Nonnegative integer less than maximum.
        """
        if maximum <= 0:
            return 0
        self._inext += 1
        if self._inext >= 56:
            self._inext = 1
        self._inextp += 1
        if self._inextp >= 56:
            self._inextp = 1
        value = self._seed[self._inext] - self._seed[self._inextp]
        if value == 2147483647:
            value -= 1
        if value < 0:
            value += 2147483647
        self._seed[self._inext] = value
        return int(value * (1.0 / 2147483647) * maximum)

class Gf256(object):
    """!
    @brief GF(256) arithmetic utilities for fountain coding.
    """
    _EXP = [0] * 512
    _LOG = [0] * 256

    @staticmethod
    def _init():
        """!
        @brief Initialize GF(256) exponent and log tables.
        """
        value = 1
        for i in range(255):
            Gf256._EXP[i] = value
            Gf256._LOG[value] = i
            value <<= 1
            if value & 0x100:
                value ^= 0x11D
        for i in range(255, 512):
            Gf256._EXP[i] = Gf256._EXP[i - 255]

    @staticmethod
    def mul(a, b):
        """!
        @brief Multiply two GF(256) elements.
        @param a First operand.
        @param b Second operand.
        @return Product in GF(256).
        """
        if a == 0 or b == 0:
            return 0
        if Gf256._LOG[1] == 0 and Gf256._EXP[1] == 0:
            Gf256._init()
        return Gf256._EXP[Gf256._LOG[a] + Gf256._LOG[b]]

    @staticmethod
    def inv(a):
        """!
        @brief Compute multiplicative inverse in GF(256).
        @param a Element to invert.
        @return Inverse element.
        """
        if a == 0:
            raise ZeroDivisionError
        if Gf256._LOG[1] == 0 and Gf256._EXP[1] == 0:
            Gf256._init()
        return Gf256._EXP[255 - Gf256._LOG[a]]

    @staticmethod
    def indexes_for_symbol(key, block_count):
        """!
        @brief Return (source index, GF(256) coefficient) pairs using the sender's PRNG.
        @param key PRNG key/seed value.
        @param block_count Number of source blocks.
        @return List of (index, coefficient) pairs.
        """
        if block_count <= 0:
            return []
        if key < block_count:
            return [(key, 1)]
        seed = (key ^ block_count ^ 0x51F15E) & 0xFFFFFFFF
        random = DotNetRandom(seed)
        if random.next(2) == 0:
            degree = 1
        else:
            degree = 2 + random.next(min(7, max(1, block_count - 1)))
        degree = min(degree, block_count)
        selected = set()
        while len(selected) < degree:
            selected.add(random.next(block_count))
        result = []
        for index in sorted(selected):
            coeff = random.next(256)
            if coeff == 0:
                coeff = 1
            result.append((index, coeff))
        return result

class FrameCodec(object):
    """!
    @brief Encode and decode the shared 16-byte BLE frames.
    """

    @staticmethod
    def read_uint(data, offset, size):
        """!
        @brief Read an unsigned little-endian integer from bytes.
        @param data Byte buffer.
        @param offset Start offset.
        @param size Number of bytes to read.
        @return Unsigned integer value.
        """
        return int.from_bytes(data[offset:offset + size], "little")

    @staticmethod
    def coerce_frame_bytes(value):
        """!
        @brief Normalize a queued frame value to bytes; UUID strings are reordered to wire order.
        @param value Queued frame value.
        @return Wire-order bytes or None.
        """
        if value is None:
            return None
        if isinstance(value, str):
            compact = value.replace("-", "")
            if len(compact) == 32:
                try:
                    wire = bytearray(bytes.fromhex(compact))
                except ValueError:
                    return None
                wire[0], wire[3] = wire[3], wire[0]
                wire[1], wire[2] = wire[2], wire[1]
                wire[4], wire[5] = wire[5], wire[4]
                wire[6], wire[7] = wire[7], wire[6]
                return bytes(wire)
            try:
                return value.encode("latin-1")
            except UnicodeEncodeError:
                return None
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value)
        return None

    @staticmethod
    def nsdata_to_bytes(data):
        """!
        @brief Convert an NSData-like object to bytes without relying on objc_util.nsdata_to_bytes.
        @param data NSData-like object.
        @return Bytes or None.
        """
        try:
            length = int(data.length())
        except Exception:
            return None
        if length == 0:
            return b""
        try:
            ArrayType = ctypes.c_char * length
            buffer = ArrayType()
            data.getBytes_length_(ctypes.byref(buffer), length)
            return bytes(buffer)
        except Exception:
            return None

    @staticmethod
    def decode_frame(value):
        """!
        @brief Decode the shared 16-byte UUID/manufacturer frame.
        @param value Frame value.
        @return Tuple of (stream_id, key, payload) or None.
        """
        value = FrameCodec.coerce_frame_bytes(value)
        if value is None or len(value) != FRAME_SIZE:
            return None
        wire = bytearray(value)
        wire[0], wire[3] = wire[3], wire[0]
        wire[1], wire[2] = wire[2], wire[1]
        wire[4], wire[5] = wire[5], wire[4]
        wire[6], wire[7] = wire[7], wire[6]
        stream_id = wire[0]
        if stream_id == MANIFEST_STREAM_ID:
            return (stream_id, 0, bytes(wire))
        key = FrameCodec.read_uint(wire, 1, 2)
        return (stream_id, key, bytes(wire[HEADER_SIZE:FRAME_SIZE]))

    @staticmethod
    def encode_frame(stream_id, key, payload):
        """!
        @brief Encode a protocol frame as its canonical service UUID string.
        @param stream_id Stream identifier.
        @param key PRNG key/seed.
        @param payload 13-byte payload.
        @return UUID string.
        """
        wire = bytearray(FRAME_SIZE)
        wire[0] = stream_id & 0xFF
        wire[1:3] = key.to_bytes(2, "little")
        wire[3:3 + len(payload)] = payload
        text = bytes(wire).hex()
        return "{}-{}-{}-{}-{}".format(text[:8], text[8:12], text[12:16], text[16:20], text[20:])

    @staticmethod
    def decode_manifest(value, stream_id):
        """!
        @brief Validate and parse the 16-byte manifest frame.
        @param value Manifest frame bytes.
        @param stream_id Stream identifier.
        @return Manifest dict.
        """
        if len(value) != FRAME_SIZE:
            raise ValueError("Invalid manifest length")
        if value[0] != MANIFEST_STREAM_ID:
            raise ValueError("Not a manifest frame")
        file_size = int.from_bytes(value[11:15], "little")
        if file_size > 0x7FFFFFFF:
            raise ValueError("Transfer exceeds the maximum byte-array size")
        block_count = (file_size + BLOCK_SIZE - 1) // BLOCK_SIZE if file_size else 0
        transfer_id = int.from_bytes(value[3:7], "little")
        crc32 = int.from_bytes(value[7:11], "little")
        return {
            "stream_id": stream_id,
            "data_length": file_size,
            "block_count": block_count,
            "transfer_id": transfer_id,
            "crc32": crc32,
        }

class TransferEncoder(object):
    """!
    @brief Create the shared manifest and fountain symbol UUID frames.
    """

    def __init__(self, data):
        """!
        @brief Prepare source blocks and a transfer manifest for the given file.
        @param data File bytes.
        """
        self.stream_id = int.from_bytes(os.urandom(1), "little") & 0xFF
        if self.stream_id == 0:
            self.stream_id = 1
        self.random = random.Random()
        self.data = data
        self.block_count = (len(data) + BLOCK_SIZE - 1) // BLOCK_SIZE if data else 0
        if self.block_count > 0:
            self.code_count = max(self.block_count, int(self.block_count / LDPC_RATE) + 1)
        else:
            self.code_count = 0
        self.ldpc_seed = (self.stream_id ^ 0x51F15E) & 0xFFFFFFFF
        self.code_blocks = []
        if self.block_count > 0:
            info_blocks = []
            for i in range(self.block_count):
                info_blocks.append(self._block(i))
            if self.code_count > self.block_count:
                codec = LdpcCodec(self.block_count, self.code_count, self.ldpc_seed)
                self.code_blocks = codec.encode(info_blocks)
            else:
                self.code_blocks = list(info_blocks)
        manifest = bytearray(FRAME_SIZE)
        manifest[0] = MANIFEST_STREAM_ID
        manifest[3:7] = self.stream_id.to_bytes(4, "little")
        crc = zlib.crc32(data) & 0xFFFFFFFF
        manifest[7:11] = crc.to_bytes(4, "little")
        manifest[11:15] = len(data).to_bytes(4, "little")
        manifest[15] = 0x00
        self.manifest = bytes(manifest)
        self.manifest_sent_count = 0
        self.symbols_since_manifest = 128

    def _block(self, index):
        """!
        @brief Return the zero-padded 13-byte source block at index.
        @param index Block index.
        @return 13-byte block.
        """
        offset = index * BLOCK_SIZE
        part = self.data[offset:offset + BLOCK_SIZE]
        block = bytearray(BLOCK_SIZE)
        block[:len(part)] = part
        return bytes(block)

    def next_uuid(self):
        """!
        @brief Return the next manifest or fountain symbol service UUID.
        @return UUID string.
        """
        if self.symbols_since_manifest >= 128 or not self.manifest_sent_count:
            self.symbols_since_manifest = 0
            self.manifest_sent_count += 1
            wire = bytearray(self.manifest)
            text = bytes(wire).hex()
            return "{}-{}-{}-{}-{}".format(text[:8], text[8:12], text[12:16], text[16:20], text[20:])
        if not self.data:
            wire = bytearray(self.manifest)
            text = bytes(wire).hex()
            return "{}-{}-{}-{}-{}".format(text[:8], text[8:12], text[12:16], text[16:20], text[20:])
        key = self.random.randrange(0, 65536)
        payload = bytearray(BLOCK_SIZE)
        for index, coeff in Gf256.indexes_for_symbol(key, self.code_count):
            block = self.code_blocks[index]
            for byte_index in range(BLOCK_SIZE):
                payload[byte_index] ^= Gf256.mul(coeff, block[byte_index])
        self.symbols_since_manifest += 1
        return FrameCodec.encode_frame(self.stream_id, key, bytes(payload))

class TransferDecoder(object):
    """!
    @brief Recover fountain-coded blocks with incremental GF(2) elimination.
    """

    def __init__(self, manifest):
        """!
        @brief Initialize decoder state for one validated manifest.
        @param manifest Validated manifest dict.
        """
        self.manifest = manifest
        self.seen = set()
        self.pivots = {}
        self._rank = 0
        block_count = manifest["block_count"]
        self.code_count = max(block_count, int(block_count / LDPC_RATE) + 1) if block_count > 0 else 0
        stream_id = manifest["stream_id"]
        ldpc_seed = (stream_id ^ 0x51F15E) & 0xFFFFFFFF
        if block_count > 0 and self.code_count > block_count:
            self.codec = LdpcCodec(block_count, self.code_count, ldpc_seed)
        else:
            self.codec = None

    @property
    def rank(self):
        """!
        @brief Return number of solved source blocks.
        @return Number of solved blocks.
        """
        return self._rank

    def add(self, key, payload):
        """!
        @brief Add one fountain symbol and return recovered data when all blocks are known.
        @param key Symbol key.
        @param payload 13-byte payload.
        @return Recovered data bytes or None.
        """
        count = self.code_count
        size = BLOCK_SIZE
        if count == 0:
            return b""
        if len(payload) != size or key in self.seen:
            return None
        self.seen.add(key)
        coeffs = bytearray(count)
        for index, coeff in Gf256.indexes_for_symbol(key, count):
            coeffs[int(index)] = coeff & 0xFF
        row = coeffs
        value = bytearray(payload)
        for col, (prow, pvalue) in self.pivots.items():
            factor = row[col]
            if factor:
                for c in range(count):
                    if prow[c]:
                        row[c] ^= Gf256.mul(factor, prow[c])
                for b in range(size):
                    value[b] ^= Gf256.mul(factor, pvalue[b])
        new_col = -1
        for c in range(count):
            if row[c]:
                new_col = c
                break
        if new_col < 0:
            return None
        inv = Gf256.inv(row[new_col])
        for c in range(count):
            row[c] = Gf256.mul(row[c], inv)
        for b in range(size):
            value[b] = Gf256.mul(value[b], inv)
        for col, (prow, pvalue) in list(self.pivots.items()):
            factor = prow[new_col]
            if factor:
                for c in range(count):
                    if c != new_col:
                        prow[c] ^= Gf256.mul(factor, row[c])
                for b in range(size):
                    pvalue[b] ^= Gf256.mul(factor, value[b])
                prow[new_col] = 0
        self.pivots[new_col] = (row, value)
        self._rank = len(self.pivots)
        block_count = self.manifest["block_count"]
        missing_source = [i for i in range(block_count) if i not in self.pivots]
        recovered = {}
        if missing_source:
            if self._rank < block_count:
                return None
            if self.codec is None:
                return None
            known = {col: bytes(value) for col, (_, value) in self.pivots.items()}
            result = self.codec.recover_source(known, missing_source)
            if result is None:
                missing = [i for i in range(count) if i not in self.pivots]
                result = self.codec.decode(known, missing)
            if result is None:
                return None
            recovered = result
        data_len = block_count * size
        data = bytearray(data_len)
        for col in range(block_count):
            if col in self.pivots:
                _, value = self.pivots[col]
                src = bytes(value)
            elif col in recovered:
                src = recovered[col]
            else:
                return None
            offset = col * size
            length = min(size, data_len - offset)
            if length > 0:
                data[offset:offset + length] = src[:length]
        return bytes(data)

class LdpcCodec(object):
    """!
    @brief Binary LDPC codec over GF(2) for erasure correction of fountain blocks.
    """

    def __init__(self, k, n, seed):
        """!
        @brief Initialize LDPC parameters and generate parity-check matrix from seed.
        @param k Number of information blocks.
        @param n Number of codeword blocks.
        @param seed Seed for matrix generation.
        """
        self.k = k
        self.n = n
        self.seed = seed & 0xFFFFFFFF
        self.r = n - k
        self._a_cols = None
        self._generate_matrix()

    def _generate_matrix(self):
        """!
        @brief Generate column-regular A matrix (r x k) from the seed.
        """
        import random as _random
        rng = _random.Random(self.seed)
        d_v = 3
        self._a_cols = [set() for _ in range(self.k)]
        for col in range(self.k):
            rows = rng.sample(range(self.r), min(d_v, self.r))
            self._a_cols[col] = set(rows)

    def encode(self, info_blocks):
        """!
        @brief Encode k information blocks into n codeword blocks.
        @param info_blocks List of k bytes objects, each BLOCK_SIZE bytes.
        @return List of n bytes objects: first k are info, last r are parity.
        """
        if len(info_blocks) != self.k:
            raise ValueError("Expected {} info blocks, got {}".format(self.k, len(info_blocks)))
        size = len(info_blocks[0]) if info_blocks else 0
        parity_blocks = []
        for row in range(self.r):
            parity = bytearray(size)
            for col in range(self.k):
                if row in self._a_cols[col]:
                    block = info_blocks[col]
                    for i in range(size):
                        parity[i] ^= block[i]
            parity_blocks.append(bytes(parity))
        return list(info_blocks) + parity_blocks

    def decode(self, known, erased):
        """!
        @brief Recover erased blocks via GF(2) Gaussian elimination.
        @param known Dict {index: bytes} of received codeword blocks.
        @param erased List of block indices to recover.
        @return Dict {index: bytes} for recovered blocks, or None if unrecoverable.
        """
        if not erased:
            return {}
        if not known:
            return None
        size = len(next(iter(known.values())))
        erased_set = set(erased)

        eq_rows = []
        for row in range(self.r):
            coeffs = set()
            rhs = bytearray(size)
            parity_idx = self.k + row
            if parity_idx in erased_set:
                coeffs.add(parity_idx)
            elif parity_idx in known:
                for b in range(size):
                    rhs[b] ^= known[parity_idx][b]
            for col in range(self.k):
                if row in self._a_cols[col]:
                    if col in erased_set:
                        coeffs.add(col)
                    elif col in known:
                        for b in range(size):
                            rhs[b] ^= known[col][b]
            if coeffs:
                eq_rows.append((coeffs, bytes(rhs)))

        pivot_rows = {}
        row_idx = 0
        for col in erased:
            pivot = None
            for i in range(row_idx, len(eq_rows)):
                if col in eq_rows[i][0]:
                    pivot = i
                    break
            if pivot is None:
                continue
            eq_rows[row_idx], eq_rows[pivot] = eq_rows[pivot], eq_rows[row_idx]
            coeffs_p, rhs_p = eq_rows[row_idx]
            for i in range(len(eq_rows)):
                if i == row_idx:
                    continue
                coeffs_i, rhs_i = eq_rows[i]
                if col in coeffs_i:
                    new_coeffs = coeffs_i ^ coeffs_p
                    new_rhs = bytearray(size)
                    for b in range(size):
                        new_rhs[b] = rhs_i[b] ^ rhs_p[b]
                    eq_rows[i] = (new_coeffs, bytes(new_rhs))
            pivot_rows[col] = row_idx
            row_idx += 1
            if row_idx >= len(eq_rows):
                break

        resolved = {}
        for col in sorted(pivot_rows, key=lambda c: pivot_rows[c], reverse=True):
            row_idx = pivot_rows[col]
            coeffs, rhs = eq_rows[row_idx]
            unresolved = [c for c in coeffs if c in erased_set and c not in resolved and c != col]
            if unresolved:
                continue
            val = bytearray(rhs)
            for c in coeffs:
                if c == col:
                    continue
                if c in resolved:
                    rblock = resolved[c]
                    for b in range(size):
                        val[b] ^= rblock[b]
            resolved[col] = bytes(val)

        recovered = {}
        for idx in erased:
            if idx not in resolved:
                return None
            recovered[idx] = resolved[idx]
        return recovered

    def recover_source(self, known, missing_source):
        """!
        @brief Recover missing source blocks using only the known parity blocks.
        @param known Dict {index: bytes} of received codeword blocks.
        @param missing_source List of source block indices to recover.
        @return Dict {index: bytes} for recovered source blocks, or None if unrecoverable.
        """
        if not missing_source:
            return {}
        if not known:
            return None
        size = len(next(iter(known.values())))
        missing_set = set(missing_source)

        eq_rows = []
        for row in range(self.r):
            parity_idx = self.k + row
            if parity_idx not in known:
                continue
            coeffs = set()
            rhs = bytearray(known[parity_idx])
            for col in range(self.k):
                if row in self._a_cols[col]:
                    if col in missing_set:
                        coeffs.add(col)
                    elif col in known:
                        for b in range(size):
                            rhs[b] ^= known[col][b]
            if coeffs:
                eq_rows.append((coeffs, bytes(rhs)))

        pivot_rows = {}
        row_idx = 0
        for col in missing_source:
            pivot = None
            for i in range(row_idx, len(eq_rows)):
                if col in eq_rows[i][0]:
                    pivot = i
                    break
            if pivot is None:
                continue
            eq_rows[row_idx], eq_rows[pivot] = eq_rows[pivot], eq_rows[row_idx]
            coeffs_p, rhs_p = eq_rows[row_idx]
            for i in range(len(eq_rows)):
                if i == row_idx:
                    continue
                coeffs_i, rhs_i = eq_rows[i]
                if col in coeffs_i:
                    new_coeffs = coeffs_i ^ coeffs_p
                    new_rhs = bytearray(size)
                    for b in range(size):
                        new_rhs[b] = rhs_i[b] ^ rhs_p[b]
                    eq_rows[i] = (new_coeffs, bytes(new_rhs))
            pivot_rows[col] = row_idx
            row_idx += 1
            if row_idx >= len(eq_rows):
                break

        resolved = {}
        for col in sorted(pivot_rows, key=lambda c: pivot_rows[c], reverse=True):
            row_idx = pivot_rows[col]
            coeffs, rhs = eq_rows[row_idx]
            unresolved = [c for c in coeffs if c in missing_set and c not in resolved and c != col]
            if unresolved:
                continue
            val = bytearray(rhs)
            for c in coeffs:
                if c == col:
                    continue
                if c in resolved:
                    rblock = resolved[c]
                    for b in range(size):
                        val[b] ^= rblock[b]
            resolved[col] = bytes(val)

        if len(resolved) != len(missing_set):
            return None
        return {idx: resolved[idx] for idx in missing_source}

class BleFountainReceiver(object):
    """!
    @brief Scan BLE advertisements, reconstruct transfers, and save verified files.
    """

    def __init__(self, output_directory=OUTPUT_DIRECTORY, app=None):
        """!
        @brief Create a receiver and its thread-safe advertisement queue.
        @param output_directory Directory for saved files.
        @param app Optional app instance.
        """
        self.app = app
        self._delegate_class = None
        self.frames = queue.Queue()
        self.sessions = {}
        self.rejected = {}
        self.completed = {}
        self.progress = {}
        self.saved_count = 0
        self.last_prune = 0.0
        self.central = None
        self.delegate = None
        self.scanning = False
        self.output_directory = output_directory
        self._pending_manifest = None
        self.pending_symbols = {}
        self.max_buffered_symbols = 1024
        self._valid = True
        self._bt_state = None
        self.on_transfer_completed = None

    @staticmethod
    def _extract_advertisement_frames(receiver, ad):
        """!
        @brief Extract frames from an advertisement data object (test helper).
        @param receiver Receiver instance.
        @param ad Advertisement data.
        """
        try:
            service_uuids = ad.objectForKey_("kCBAdvDataServiceUUIDs")
            if service_uuids is not None:
                for uuid in service_uuids:
                    try:
                        uuid_string = uuid.UUIDString()
                        if uuid_string is None:
                            continue
                        text = str(uuid_string)
                        frame = receiver._uuid_bytes(text)
                        if frame is not None:
                            receiver.frames.put(frame)
                    except Exception:
                        pass
            manufacturer = ad.objectForKey_("kCBAdvDataManufacturerData")
            if manufacturer is not None:
                try:
                    if isinstance(manufacturer, (str, bytes, bytearray, memoryview)):
                        raw = FrameCodec.coerce_frame_bytes(manufacturer)
                    else:
                        converted = FrameCodec.nsdata_to_bytes(manufacturer)
                        raw = FrameCodec.coerce_frame_bytes(converted) if converted is not None else None
                    if raw is not None:
                        if len(raw) >= 2 and raw[:2] == b"\xff\xff":
                            raw = raw[2:]
                        if len(raw) == FRAME_SIZE:
                            receiver.frames.put(raw)
                except Exception:
                    pass
        except Exception:
            pass

    def did_discover(self, advertisement_data):
        """!
        @brief Extract frames from an advertisement (delegates to static helper).
        @param advertisement_data Advertisement data.
        """
        if hasattr(advertisement_data, "objectForKey_"):
            ad = advertisement_data
        else:
            with _OBJC_LOCK:
                if isinstance(advertisement_data, ObjCInstance):
                    ad = advertisement_data
                else:
                    ad = ObjCInstance(advertisement_data)
        BleFountainReceiver._extract_advertisement_frames(self, ad)

    @staticmethod
    def _short_path(path):
        """!
        @brief Replace the home directory prefix with ~ for display.
        @param path File path.
        @return Shortened path.
        """
        home = os.path.expanduser("~")
        if path.startswith(home):
            return "~" + path[len(home):]
        return path

    @staticmethod
    def _uuid_bytes(value):
        """!
        @brief Convert a displayed UUID string to .NET Guid byte-array order.
        @param value UUID string.
        @return Wire-order bytes or None.
        """
        try:
            compact = value.replace("-", "")
            wire = bytearray(bytes.fromhex(compact))
            if len(wire) != FRAME_SIZE:
                return None
            wire[0], wire[3] = wire[3], wire[0]
            wire[1], wire[2] = wire[2], wire[1]
            wire[4], wire[5] = wire[5], wire[4]
            wire[6], wire[7] = wire[7], wire[6]
            return bytes(wire)
        except (ValueError, AttributeError, IndexError, TypeError):
            return None

    def start(self):
        """!
        @brief Start scanning and initialize a new reception session.
        """
        if self.scanning:
            return
        self._valid = True
        self._clear_pending_frames()
        self.pending_symbols.clear()
        try:
            os.makedirs(self.output_directory, exist_ok=True)
        except Exception:
            pass
        self.scanning = True
        try:
            self._start_scan()
        except Exception as error:
            self.scanning = False
            self._valid = False
            raise error

    def stop(self):
        """!
        @brief Stop scanning and clear incomplete transfer state.
        """
        self._valid = False
        if not self.scanning:
            return
        self.scanning = False
        self._stop_scan()
        self.sessions.clear()
        self.rejected.clear()
        self.completed.clear()
        self.progress.clear()
        self.pending_symbols.clear()
        self._clear_pending_frames()

    def process_pending(self):
        """!
        @brief Process queued BLE frames without blocking the UI event loop.
        @return Number of frames processed.
        """
        if self._bt_state is not None:
            state = self._bt_state
            self._bt_state = None
            if state == 5:
                if self.app is not None:
                    self.app.set_status("Waiting for first broadcast")
            else:
                if self.app is not None:
                    self.app.set_status("Bluetooth unavailable (state {})".format(state))
        processed = 0
        while self.scanning and processed < 100:
            try:
                value = self.frames.get_nowait()
            except queue.Empty:
                break
            try:
                frame = FrameCodec.decode_frame(value)
            except Exception:
                continue
            if frame is None:
                continue
            stream_id = frame[0]
            if stream_id not in self.rejected and stream_id not in self.completed:
                self._process_frame(frame)
            processed += 1
        self._prune()
        return processed

    def _clear_pending_frames(self):
        """!
        @brief Discard advertisements queued before the current scan session.
        """
        for q in (self.frames,):
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    def _buffer_symbol(self, stream_id, key, payload):
        """!
        @brief Buffer a symbol that arrives before its manifest for later replay.
        @param stream_id Stream identifier.
        @param key Symbol key.
        @param payload Symbol payload.
        """
        buffer = self.pending_symbols.setdefault(stream_id, [])
        buffer.append((key, payload))
        total = sum(len(items) for items in self.pending_symbols.values())
        while total > self.max_buffered_symbols:
            for sid in list(self.pending_symbols.keys()):
                items = self.pending_symbols[sid]
                if not items:
                    self.pending_symbols.pop(sid, None)
                    continue
                items.pop(0)
                total -= 1
                if total <= self.max_buffered_symbols:
                    break
            if not self.pending_symbols:
                break

    def _attach_pending_to_buffered(self):
        """!
        @brief Attach the pending manifest to its matching buffered transfer and replay.
        """
        if self._pending_manifest is None:
            return
        manifest = self._pending_manifest
        transfer_id = manifest["transfer_id"]
        buffered = self.pending_symbols.get(transfer_id)
        if not buffered:
            if transfer_id not in self.sessions:
                session = {
                    "last_seen": time.time(),
                    "manifest": manifest,
                    "decoder": None,
                    "crc32": manifest["crc32"],
                }
                self.sessions[transfer_id] = session
                if manifest["data_length"] == 0:
                    block_count = manifest["block_count"]
                    code_count = max(block_count, int(block_count / LDPC_RATE) + 1) if block_count > 0 else 0
                    self.progress[transfer_id] = {
                        "rank": code_count,
                        "total": code_count,
                        "percentage": 100,
                        "last_seen": time.time(),
                        "complete": True,
                    }
                    self._save(transfer_id, b"")
                    self.sessions.pop(transfer_id, None)
                    self.pending_symbols.pop(transfer_id, None)
                    return
                session["decoder"] = TransferDecoder(manifest)
                if self.app is not None:
                    self.app.set_status("Receiving BLE broadcast")
                    self.app.add_log("BLE reception started. Transfer {:02X}.".format(transfer_id))
                block_count = manifest["block_count"]
                code_count = max(block_count, int(block_count / LDPC_RATE) + 1) if block_count > 0 else 0
                self.progress[transfer_id] = {
                    "rank": 0,
                    "total": code_count,
                    "percentage": 0,
                    "last_seen": time.time(),
                    "complete": False,
                }
            self.pending_symbols.pop(transfer_id, None)
            return
        session = self.sessions.get(transfer_id)
        if session is not None and session.get("manifest") is not None:
            self.pending_symbols.pop(transfer_id, None)
            return
        session = {
            "last_seen": time.time(),
            "manifest": manifest,
            "decoder": None,
            "crc32": manifest["crc32"],
        }
        self.sessions[transfer_id] = session
        if self.app is not None:
            self.app.set_status("Receiving BLE broadcast")
            self.app.add_log("BLE reception started. Transfer {:02X}.".format(transfer_id))
        block_count = manifest["block_count"]
        code_count = max(block_count, int(block_count / LDPC_RATE) + 1) if block_count > 0 else 0
        self.progress[transfer_id] = {
            "rank": 0,
            "total": code_count,
            "percentage": 0,
            "last_seen": time.time(),
            "complete": False,
        }
        if manifest["data_length"] == 0:
            if manifest["crc32"] != 0 and (zlib.crc32(b"") & 0xFFFFFFFF) != manifest["crc32"]:
                self.sessions.pop(transfer_id, None)
                self.rejected[transfer_id] = time.time() + 600.0
                self.pending_symbols.pop(transfer_id, None)
                return
            code_count = max(block_count, int(block_count / LDPC_RATE) + 1) if block_count > 0 else 0
            self.progress[transfer_id] = {
                "rank": code_count,
                "total": code_count,
                "percentage": 100,
                "last_seen": time.time(),
                "complete": True,
            }
            self._save(transfer_id, b"")
            self.sessions.pop(transfer_id, None)
            self.pending_symbols.pop(transfer_id, None)
            return
        session["decoder"] = TransferDecoder(manifest)
        for key, payload in buffered:
            try:
                data = session["decoder"].add(key, payload)
            except Exception:
                data = None
            if data is not None:
                code_count = session["decoder"].code_count
                size = BLOCK_SIZE
                code_blocks = {}
                block_count = manifest["block_count"]
                for i in range(code_count):
                    offset = i * size
                    block = data[offset:offset + size]
                    if len(block) < size:
                        block = block + b"\x00" * (size - len(block))
                    code_blocks[i] = block
                info_blocks = [code_blocks[i] for i in range(block_count)]
                original = b"".join(info_blocks)
                data = original[:manifest["data_length"]]
                if manifest["crc32"] != 0 and (zlib.crc32(data) & 0xFFFFFFFF) != manifest["crc32"]:
                    if session["decoder"].rank < session["decoder"].code_count:
                        break
                    self.sessions.pop(transfer_id, None)
                    self.rejected[transfer_id] = time.time() + 600.0
                    self.pending_symbols.pop(transfer_id, None)
                    break
                self.progress[transfer_id] = {
                    "rank": code_count,
                    "total": code_count,
                    "percentage": 100,
                    "last_seen": time.time(),
                    "complete": True,
                }
                self._save(transfer_id, data)
                self.sessions.pop(transfer_id, None)
                break
        self.pending_symbols.pop(transfer_id, None)

    def _process_frame(self, frame):
        """!
        @brief Update one transfer session and save it once FileSize is reached.
        @param frame Decoded frame tuple.
        """
        stream_id, key, payload = frame
        if stream_id != MANIFEST_STREAM_ID and (stream_id in self.completed or stream_id in self.rejected):
            return
        now = time.time()
        if stream_id == MANIFEST_STREAM_ID:
            try:
                manifest = FrameCodec.decode_manifest(payload, stream_id)
            except (ValueError, OverflowError):
                return
            self._pending_manifest = manifest
            transfer_id = manifest["transfer_id"]
            block_count = manifest["block_count"]
            code_count = max(block_count, int(block_count / LDPC_RATE) + 1) if block_count > 0 else 0
            if transfer_id not in self.progress:
                self.progress[transfer_id] = {
                    "rank": 0,
                    "total": code_count,
                    "percentage": 0,
                    "last_seen": now,
                    "complete": False,
                }
            self._attach_pending_to_buffered()
            try:
                self.update_counts()
            except Exception:
                pass
            return
        transfer_id = stream_id
        session = self.sessions.get(transfer_id)
        pending = getattr(self, "_pending_manifest", None)
        if session is None or session["manifest"] is None:
            if pending is None or pending.get("transfer_id") != transfer_id:
                self._buffer_symbol(transfer_id, key, payload)
                return
            manifest = pending
            if session is None:
                session = {
                    "last_seen": now,
                    "manifest": manifest,
                    "decoder": None,
                    "crc32": manifest["crc32"],
                }
                self.sessions[transfer_id] = session
            else:
                manifest = session["manifest"]
                session["crc32"] = manifest["crc32"]
                session["decoder"] = None
            session["last_seen"] = now
            manifest = session["manifest"]
            if self.app is not None:
                self.app.set_status("Receiving BLE broadcast")
                self.app.add_log("BLE reception started. Transfer {:02X}.".format(transfer_id))
            block_count = manifest["block_count"]
            code_count = max(block_count, int(block_count / LDPC_RATE) + 1) if block_count > 0 else 0
            self.progress[transfer_id] = {
                "rank": 0,
                "total": code_count,
                "percentage": 0,
                "last_seen": now,
                "complete": False,
            }
            if manifest["data_length"] == 0:
                if manifest["crc32"] != 0 and (zlib.crc32(b"") & 0xFFFFFFFF) != manifest["crc32"]:
                    self.sessions.pop(transfer_id, None)
                    self.rejected[transfer_id] = time.time() + 600.0
                    return
                self.progress[transfer_id] = {
                    "rank": code_count,
                    "total": code_count,
                    "percentage": 100,
                    "last_seen": time.time(),
                    "complete": True,
                }
                self._save(transfer_id, b"")
                self.sessions.pop(transfer_id, None)
                return
            session["decoder"] = TransferDecoder(manifest)
        else:
            manifest = session["manifest"]
            session["last_seen"] = now
        try:
            data = session["decoder"].add(key, payload)
        except Exception:
            return
        progress = self.progress.get(transfer_id)
        if progress is not None:
            rank = session["decoder"].rank
            total = session["decoder"].code_count
            percentage = rank * 100 // total if total else 0
            progress["rank"] = rank
            progress["total"] = total
            progress["percentage"] = min(99, percentage)
            progress["last_seen"] = now
        if data is not None:
            code_count = session["decoder"].code_count
            size = BLOCK_SIZE
            code_blocks = {}
            block_count = manifest["block_count"]
            for i in range(code_count):
                offset = i * size
                block = data[offset:offset + size]
                if len(block) < size:
                    block = block + b"\x00" * (size - len(block))
                code_blocks[i] = block
            info_blocks = [code_blocks[i] for i in range(block_count)]
            original = b"".join(info_blocks)
            data = original[:manifest["data_length"]]
            if manifest["crc32"] != 0 and (zlib.crc32(data) & 0xFFFFFFFF) != manifest["crc32"]:
                if session["decoder"].rank < session["decoder"].code_count:
                    return
                self.sessions.pop(transfer_id, None)
                self.rejected[transfer_id] = time.time() + 600.0
                self.pending_symbols.pop(transfer_id, None)
                return
            self.progress[transfer_id] = {
                "rank": code_count,
                "total": code_count,
                "percentage": 100,
                "last_seen": time.time(),
                "complete": True,
            }
            self._save(transfer_id, data)
            self.sessions.pop(transfer_id, None)
        try:
            self.update_counts()
        except Exception:
            pass

    def _save(self, transfer_id, data):
        """!
        @brief Save verified bytes without overwriting an existing received file.
        @param transfer_id Transfer identifier.
        @param data Verified bytes.
        """
        base = "ble-{0:06X}".format(transfer_id)
        suffix = 0
        while True:
            name = base + ("" if suffix == 0 else "-{}".format(suffix)) + ".bin"
            path = os.path.join(self.output_directory, name)
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            except FileExistsError:
                suffix += 1
                continue
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                self.completed[transfer_id] = time.time() + SESSION_TIMEOUT
                self.saved_count += 1
                if self.app is not None:
                    self.app.add_log("Verified {} bytes -> {}".format(len(data), self._short_path(path)))
                if self.on_transfer_completed is not None:
                    try:
                        self.on_transfer_completed(transfer_id, data)
                    except Exception:
                        pass
                return
            except Exception:
                try:
                    os.remove(path)
                except OSError:
                    pass
                raise

    def _reject(self, transfer_id):
        """!
        @brief Discard and temporarily suppress an invalid transfer.
        @param transfer_id Transfer identifier.
        """
        self.sessions.pop(transfer_id, None)
        self.progress.pop(transfer_id, None)
        self.rejected[transfer_id] = time.time() + SESSION_TIMEOUT

    def _prune(self):
        """!
        @brief Expire inactive transfers and temporary duplicate suppression entries.
        """
        now = time.time()
        if now - self.last_prune < 1.0:
            return
        self.last_prune = now
        for transfer_id, session in list(self.sessions.items()):
            if now - session["last_seen"] > SESSION_TIMEOUT:
                self.sessions.pop(transfer_id, None)
        for transfer_id, progress in list(self.progress.items()):
            if now - progress["last_seen"] > SESSION_TIMEOUT and transfer_id not in self.completed:
                self.progress.pop(transfer_id, None)
        for cache in (self.rejected, self.completed):
            for transfer_id, expires in list(cache.items()):
                if expires <= now:
                    cache.pop(transfer_id, None)
                    self.progress.pop(transfer_id, None)

    def get_progress(self):
        """!
        @brief Return the most recently updated transfer's progress snapshot.
        @return Progress tuple or None.
        """
        if not self.progress:
            return None
        transfer_id = max(self.progress, key=lambda item: self.progress[item]["last_seen"])
        return transfer_id, dict(self.progress[transfer_id])

    def _start_scan(self):
        """!
        @brief Create a CoreBluetooth central manager and begin scanning.
        """
        def centralManager_didDiscoverPeripheral_advertisementData_RSSI_(_self, _cmd, central, peripheral, advertisement_data, rssi):
            """!
            @brief Extract advertisement frames under the ObjC lock and queue only bytes.
            @param _self instance.
            @param _cmd command context.
            @param central central manager.
            @param peripheral peripheral device.
            @param advertisement_data advertisement payload.
            @param rssi received signal strength (dBm).
            """
            try:
                with _OBJC_LOCK:
                    if isinstance(advertisement_data, ObjCInstance):
                        ad = advertisement_data
                    else:
                        ad = ObjCInstance(advertisement_data)
                    service_uuids = ad.objectForKey_("kCBAdvDataServiceUUIDs")
                    if service_uuids is not None:
                        for uuid in service_uuids:
                            try:
                                uuid_string = uuid.UUIDString()
                                if uuid_string is None:
                                    continue
                                text = str(uuid_string)
                                frame = self._uuid_bytes(text)
                                if frame is not None:
                                    self.frames.put(frame)
                            except Exception:
                                pass
                    manufacturer = ad.objectForKey_("kCBAdvDataManufacturerData")
                    if manufacturer is not None:
                        try:
                            if isinstance(manufacturer, (str, bytes, bytearray, memoryview)):
                                raw = FrameCodec.coerce_frame_bytes(manufacturer)
                            else:
                                converted = FrameCodec.nsdata_to_bytes(manufacturer)
                                raw = FrameCodec.coerce_frame_bytes(converted) if converted is not None else None
                            if raw is not None:
                                if len(raw) >= 2 and raw[:2] == b"\xff\xff":
                                    raw = raw[2:]
                                if len(raw) == FRAME_SIZE:
                                    self.frames.put(raw)
                        except Exception:
                            pass
            except Exception:
                pass

        def centralManagerDidUpdateState_(_self, _cmd, central):
            """!
            @brief Extract Bluetooth state and start scanning when powered on.
            @param _self instance.
            @param _cmd command context.
            @param central central manager.
            """
            try:
                with _OBJC_LOCK:
                    if isinstance(central, ObjCInstance):
                        manager = central
                    else:
                        manager = ObjCInstance(central)
                    state = manager.state()
                    if state == 5:
                        manager.scanForPeripheralsWithServices_options_(None, None)
                    self._bt_state = state
            except Exception:
                pass

        self._delegate_class = create_objc_class(
            "BleFountainCentralDelegate",
            ObjCClass("NSObject"),
            methods=[centralManager_didDiscoverPeripheral_advertisementData_RSSI_, centralManagerDidUpdateState_],
            protocols=["CBCentralManagerDelegate"],
        )
        if self._delegate_class is None:
            raise RuntimeError("Failed to create CentralDelegate class")
        self.delegate = self._delegate_class.alloc().init()
        if self.delegate is None:
            raise RuntimeError("Failed to initialize CentralDelegate")
        central_class = ObjCClass("CBCentralManager")
        if central_class is None:
            raise RuntimeError("Failed to load CBCentralManager class")
        self.central = central_class.alloc().initWithDelegate_queue_options_(self.delegate, None, None)
        if self.central is None:
            raise RuntimeError("Failed to initialize CBCentralManager")

    def _stop_scan(self):
        """!
        @brief Stop the active CoreBluetooth scan and release its delegate.
        """
        if self.central is not None:
            self.central.stopScan()
            self.central.setDelegate_(None)
            self.central = None
        self.delegate = None
        self._delegate_class = None
        if self.app is not None:
            self.app.set_status("Stopped")

class BleFountainSender(object):
    """!
    @brief Broadcast a file as the shared protocol's service UUID frames.
    """

    def __init__(self, app=None):
        """!
        @brief Initialize peripheral manager and sender state.
        @param app Optional app instance.
        """
        self.app = app
        self._delegate_class = None
        self._is_active = False
        self.manager = None
        self.delegate = None
        self.broadcaster = None
        self.running = False
        self.powered_on = False
        self.waiting_for_advertisement = False
        self.path = None
        self.sent_frames = 0
        self._fps_count = 0
        self._fps_last_time = time.time()
        self._valid = True

    def start(self, path):
        """!
        @brief Load a file and start CoreBluetooth service UUID advertising.
        @param path Path to file.
        """
        if self.manager is not None:
            try:
                if self.manager.isAdvertising():
                    self.manager.stopAdvertising(restype=ctypes.c_void_p, argtypes=[])
            except Exception:
                pass
            try:
                self.manager.setDelegate_(None)
            except Exception:
                pass
            self.manager = None
        self.delegate = None
        with open(path, "rb") as stream:
            data = stream.read()
        self.path = path
        self.broadcaster = TransferEncoder(data)
        self.sent_frames = 0
        self._fps_count = 0
        self._fps_last_time = time.time()
        self.running = True
        self._is_active = True
        self._valid = True
        message = "Broadcast transfer {:02X}: {}".format(self.broadcaster.stream_id, os.path.basename(path))
        if self.app is not None:
            self.app.add_log(message)

        def peripheralManagerDidUpdateState_(_self, _cmd, peripheral):
            """!
            @brief Begin advertising after CoreBluetooth becomes powered on.
            @param _self instance.
            @param _cmd command context.
            @param peripheral peripheral device.
            """
            if not self._valid or not self._is_active or not self.running:
                return
            with _OBJC_LOCK:
                try:
                    manager = ObjCInstance(peripheral)
                    state = manager.state()
                    if state == 5:
                        self.powered_on = True
                        self._advertise_next()
                        if self.app is not None:
                            self.app.set_status("Starting BLE broadcast")
                    else:
                        self.powered_on = False
                        if self.app is not None:
                            self.app.set_status("Bluetooth unavailable (state {})".format(state))
                except Exception:
                    pass

        def peripheralManagerDidStartAdvertising_error_(_self, _cmd, peripheral, error):
            """!
            @brief Report advertising results and schedule the next frame.
            @param _self instance.
            @param _cmd command context.
            @param peripheral peripheral device.
            @param error error object.
            """
            if not self._valid or not self._is_active or not self.running:
                return
            with _OBJC_LOCK:
                try:
                    self.waiting_for_advertisement = False
                    if error:
                        try:
                            message = str(ObjCInstance(error).localizedDescription())
                        except Exception:
                            message = "unknown error"
                        self.stop()
                        if self.app is not None:
                            self.app.operation_button.title = "Choose File and Send"
                            self.app.set_status("Unable to advertise: {}".format(message))
                            self.app.add_log("BLE advertising failed: {}".format(message))
                        return
                    self.sent_frames += 1
                    self._fps_count += 1
                    now = time.time()
                    if now - self._fps_last_time >= 1.0:
                        fps = self._fps_count / (now - self._fps_last_time)
                        self._fps_count = 0
                        self._fps_last_time = now
                        if self.app is not None:
                            self.app.set_status("Broadcasting {} ({:.1f} fps)".format(os.path.basename(self.path), fps))
                    ui.delay(self._advance, 0.02)
                except Exception:
                    pass

        self._delegate_class = create_objc_class(
            "BleFountainPeripheralDelegate",
            ObjCClass("NSObject"),
            methods=[peripheralManagerDidUpdateState_, peripheralManagerDidStartAdvertising_error_],
            protocols=["CBPeripheralManagerDelegate"],
        )
        self.delegate = self._delegate_class.alloc().init()
        self.manager = ObjCClass("CBPeripheralManager").alloc().initWithDelegate_queue_options_(self.delegate, None, None)

    def _advertise_next(self):
        """!
        @brief Advertise one UUID frame when the manager is ready.
        """
        if not self.running or not self.powered_on or self.manager is None or self.waiting_for_advertisement:
            return
        if self.manager.isAdvertising():
            return
        uuid_text = self.broadcaster.next_uuid()
        uuid = ObjCClass("CBUUID").UUIDWithString_(uuid_text)
        service_uuids = ObjCClass("NSArray").arrayWithObject_(uuid)
        advertisement = ObjCClass("NSDictionary").dictionaryWithObject_forKey_(service_uuids, "kCBAdvDataServiceUUIDs")
        self.waiting_for_advertisement = True
        self.manager.startAdvertising_(advertisement)

    def _advance(self):
        """!
        @brief Replace the current advertisement with the next protocol frame.
        """
        if not self._valid or not self.running or self.manager is None:
            return
        if self.manager.isAdvertising():
            self.manager.stopAdvertising(restype=ctypes.c_void_p, argtypes=[])
            ui.delay(self._advance, 0.01)
            return
        self._advertise_next()

    def stop(self):
        """!
        @brief Stop advertising and release the peripheral manager.
        """
        self._valid = False
        self._is_active = False
        self.running = False
        self.waiting_for_advertisement = False
        if self.manager is not None:
            if self.manager.isAdvertising():
                self.manager.stopAdvertising(restype=ctypes.c_void_p, argtypes=[])
            self.manager.setDelegate_(None)
            self.manager = None
        self.delegate = None
        self._delegate_class = None
        self.powered_on = False

class ProgressBar(ui.View):
    """!
    @brief Custom progress bar replacing the unavailable ui.ProgressView.
    """

    def __init__(self, progress=0.0, progress_tint_color="#16805d", track_tint_color="#d8dde3"):
        """!
        @brief Initialize progress bar colors and flex behavior.
        @param progress progress value (0.0-1.0).
        @param progress_tint_color progress tint color.
        @param track_tint_color track tint color.
        """
        super().__init__()
        self.progress = 0.0
        self.progress_tint_color = progress_tint_color
        self.track_tint_color = track_tint_color
        self.flex = "W"
        self.set_progress(progress)

    def set_progress(self, value):
        """!
        @brief Update progress and schedule the custom view to redraw.
        @param value numeric value.
        """
        self.progress = max(0.0, min(1.0, float(value)))
        self.set_needs_display()

    def draw(self):
        """!
        @brief Draw track and progress fill rectangles.
        """
        ui.set_color(self.track_tint_color)
        ui.fill_rect(0, 0, self.width, self.height)
        fill = max(0.0, min(1.0, self.progress)) * self.width
        if fill > 0:
            ui.set_color(self.progress_tint_color)
            ui.fill_rect(0, 0, fill, self.height)


class DirectoryFilePicker(object):
    """!
    @brief File picker that lets the user drill down into subfolders and select a file.
    """

    def __init__(self, directory):
        """!
        @brief Initialize the picker rooted at the given directory.
        @param directory directory path.
        """
        self.root_directory = os.path.abspath(directory)
        self.current_directory = self.root_directory
        self.history = []
        self.selected_path = None

        self.view = ui.View(frame=(0, 0, ui.get_screen_size()[0], 520))
        self.view.name = "Select File"
        self.view.background_color = "#f2f3f5"
        self.view.flex = "W"

        self.view_width = self.view.width

        self.header = ui.View(frame=(0, 0, self.view_width, 44))
        self.header.background_color = "#e8e8ea"
        self.header.flex = "W"

        self.back_button = ui.Button(title="< Back")
        self.back_button.frame = (10, 8, 70, 28)
        self.back_button.action = self._go_back
        self.back_button.enabled = False

        self.path_label = ui.Label(frame=(85, 5, self.view_width - 165, 34))
        self.path_label.text = self.current_directory
        self.path_label.font = ("<System>", 13)
        self.path_label.text_color = "#000000"
        self.path_label.flex = "W"

        self.cancel_button = ui.Button(title="Cancel")
        self.cancel_button.frame = (self.view_width - 70, 8, 60, 28)
        self.cancel_button.action = self._cancel

        self.header.add_subview(self.back_button)
        self.header.add_subview(self.path_label)
        self.header.add_subview(self.cancel_button)

        self.table_view = ui.TableView(frame=(0, 44, self.view_width, 476))
        self.table_view.data_source = self
        self.table_view.delegate = self
        self.table_view.flex = "W"

        self.view.add_subview(self.header)
        self.view.add_subview(self.table_view)

        self._refresh()

    def _refresh(self):
        """!
        @brief Rebuild the item list for the current directory.
        """
        try:
            entries = os.listdir(self.current_directory)
        except OSError:
            entries = []

        folders = []
        files = []
        for entry in entries:
            full_path = os.path.join(self.current_directory, entry)
            if os.path.isdir(full_path):
                folders.append(entry)
            elif os.path.isfile(full_path):
                files.append(entry)

        self.items = sorted(folders) + sorted(files)
        self.table_view.reload_data()
        self.path_label.text = self._short_path(self.current_directory)
        self.back_button.enabled = len(self.history) > 0

    @staticmethod
    def _short_path(path):
        """!
        @brief Replace the home directory prefix with ~ for display.
        @param path File path.
        @return Shortened path.
        """
        home = os.path.expanduser("~")
        if path.startswith(home):
            return "~" + path[len(home):]
        return path

    def _haptic_feedback(self):
        """!
        @brief Trigger a light haptic feedback on button tap.
        """
        try:
            generator = ObjCClass("UIImpactFeedbackGenerator").alloc().initWithStyle_(1)
            generator.impactOccurred()
        except Exception:
            pass


    def _go_back(self, sender):
        """!
        @brief Navigate to the parent directory.
        @param sender sender object.
        """
        self._haptic_feedback()
        if self.history:
            self.current_directory = self.history.pop()
            self._refresh()

    def _cancel(self, sender):
        """!
        @brief Cancel selection and close the picker.
        @param sender sender object.
        """
        self._haptic_feedback()
        self.selected_path = None
        self.view.close()

    def tableview_number_of_sections(self, table_view):
        """!
        @brief Return the number of sections.
        @param table_view table view.
        @return Number of sections.
        """
        return 1

    def tableview_number_of_rows(self, table_view, section):
        """!
        @brief Return the number of items in the section.
        @param table_view table view.
        @param section section index.
        @return Number of rows.
        """
        return len(self.items)

    def tableview_cell_for_row(self, table_view, section, row):
        """!
        @brief Return a cell for the given row.
        @param table_view table view.
        @param section section index.
        @param row table row.
        @return Table cell.
        """
        cell = ui.TableViewCell()
        item = self.items[row]
        full_path = os.path.join(self.current_directory, item)
        if os.path.isdir(full_path):
            cell.text_label.text = "📁 " + item
        else:
            cell.text_label.text = "📄 " + item
        return cell

    def tableview_did_select(self, table_view, section, row):
        """!
        @brief Handle item selection: descend into folder or confirm file.
        @param table_view table view.
        @param section section index.
        @param row table row.
        """
        item = self.items[row]
        full_path = os.path.join(self.current_directory, item)
        if os.path.isdir(full_path):
            self.history.append(self.current_directory)
            self.current_directory = full_path
            self._refresh()
        else:
            self.selected_path = full_path
            self.view.close()

    def pick(self, title="Select file"):
        """!
        @brief Present the picker modally and return the selected file path, or None on cancel.
        @param title title text.
        @return Selected file path, or None.
        """
        self.current_directory = self.root_directory
        self.history = []
        self.selected_path = None
        self._refresh()
        self.view.name = title
        self.view.present("sheet")
        self.view.wait_modal()
        return self.selected_path


class BleFountainView(ui.View):
    """!
    @brief Provide controls for sending and receiving BLE Fountain broadcasts.
    """

    def __init__(self):
        """!
        @brief Build the mode selector, operation control, and event log.
        """
        self.frame = (0, 0, 400, 590)
        self.name = "BLE Fountain"
        self.background_color = "#f2f3f5"
        self.receiver = BleFountainReceiver(output_directory=OUTPUT_DIRECTORY, app=self)
        self.receiver.on_transfer_completed = self._on_transfer_completed
        self.sender = BleFountainSender(app=self)
        self.mode = "send"
        self.mode_selector = ui.SegmentedControl()
        self.mode_selector.segments = ["Send", "Receive"]
        self.mode_selector.selected_index = 0
        self.mode_selector.action = self.change_mode
        self.operation_button = ui.Button(title="Choose File and Send")
        self.operation_button.background_color = "#16805d"
        self.operation_button.tint_color = "white"
        self.operation_button.corner_radius = 8
        self.operation_button.action = self.toggle_operation
        self.status_label = ui.Label(text="Stopped", alignment=ui.ALIGN_CENTER)
        self.status_label.font = ("<System>", 16)
        self.status_label.text_color = "#202124"
        self.session_label = ui.Label(text="Active transfers: 0", alignment=ui.ALIGN_CENTER)
        self.session_label.text_color = "#5f6368"
        self.output_label = ui.Label(text=self._output_label_text(), alignment=ui.ALIGN_CENTER)
        self.output_label.text_color = "#5f6368"
        self.saved_label = ui.Label(text="Completed transfers: 0", alignment=ui.ALIGN_CENTER)
        self.saved_label.text_color = "#5f6368"
        self.progress_label = ui.Label(text="Progress: waiting for a transfer", alignment=ui.ALIGN_CENTER)
        self.progress_label.text_color = "#5f6368"
        self.progress_bar = ProgressBar()
        self.progress_bar.progress_tint_color = "#16805d"
        self.progress_bar.track_tint_color = "#d8dde3"
        self.log_view = ui.TextView()
        self.log_view.editable = False
        self.log_view.font = ("Menlo", 12)
        self.log_view.background_color = "white"
        self.log_view.corner_radius = 8
        self._valid = True
        self.update_interval = 0.1
        self.add_subview(self.mode_selector)
        self.add_subview(self.operation_button)
        self.add_subview(self.status_label)
        self.add_subview(self.session_label)
        self.add_subview(self.output_label)
        self.add_subview(self.saved_label)
        self.add_subview(self.progress_label)
        self.add_subview(self.progress_bar)
        self.add_subview(self.log_view)

    def layout(self):
        """!
        @brief Lay out controls for the current screen size.
        """
        width, height = self.width, self.height
        margin = 16
        self.mode_selector.frame = (margin, 18, width - margin * 2, 34)
        self.operation_button.frame = (margin, 60, width - margin * 2, 48)
        self.status_label.frame = (margin, 116, width - margin * 2, 28)
        self.session_label.frame = (margin, 146, width - margin * 2, 24)
        self.output_label.frame = (margin, 170, width - margin * 2, 24)
        self.saved_label.frame = (margin, 194, width - margin * 2, 24)
        self.progress_label.frame = (margin, 218, width - margin * 2, 24)
        self.progress_bar.frame = (margin, 245, width - margin * 2, 12)
        log_y = 269
        self.log_view.frame = (margin, log_y, width - margin * 2, max(80, height - log_y - 16))

    def will_close(self):
        """!
        @brief Stop BLE advertising and scanning when the UI is dismissed.
        """
        self._valid = False
        self.sender.stop()
        self.receiver.stop()

    def _haptic_feedback(self):
        """!
        @brief Trigger a light haptic feedback on button tap.
        """
        try:
            generator = ObjCClass("UIImpactFeedbackGenerator").alloc().initWithStyle_(1)
            generator.impactOccurred()
        except Exception:
            pass


    def change_mode(self, sender):
        """!
        @brief Confirm stopping an active operation before switching modes.
        @param sender sender object.
        """
        self._haptic_feedback()
        selected_mode = "send" if sender.selected_index == 0 else "receive"
        if selected_mode == self.mode:
            return
        if self.sender.running or self.receiver.scanning:
            sender.selected_index = 0 if self.mode == "send" else 1
            self._pending_mode_sender = sender
            self._pending_mode_selected = selected_mode
            ui.delay(self._show_change_mode_confirmation, 0.1)
            return
        self._apply_mode_change(selected_mode)

    def _show_change_mode_confirmation(self):
        """!
        @brief Show stop confirmation and apply mode change if confirmed.
        """
        sender = self._pending_mode_sender
        selected_mode = self._pending_mode_selected
        self._pending_mode_sender = None
        self._pending_mode_selected = None
        operation = "transmission" if self.sender.running else "reception"
        result = dialogs.alert(
            "Stop {}?".format(operation.title()),
            "Switching modes will stop the current {}.".format(operation),
            "OK",
        )
        if result is None:
            return
        if self.sender.running:
            self.sender.stop()
            self.add_log("Transmission stopped after confirmation.")
        if self.receiver.scanning:
            self.receiver.stop()
            self.add_log("Reception stopped after confirmation.")
        sender.selected_index = 0 if selected_mode == "send" else 1
        self._apply_mode_change(selected_mode)

    def _apply_mode_change(self, selected_mode=None):
        """!
        @brief Apply the selected mode to the UI controls.
        @param selected_mode selected mode.
        """
        self.mode = selected_mode
        self.operation_button.background_color = "#16805d" if self.mode == "send" else "#1769aa"
        self.operation_button.title = "Choose File and Send" if self.mode == "send" else "Start Receiving"
        self.set_status("Send mode selected" if self.mode == "send" else "Receive mode selected")
        self.update_counts()

    def toggle_operation(self, sender):
        """!
        @brief Confirm stopping, or start, the selected BLE operation.
        @param sender sender object.
        """
        self._haptic_feedback()
        if self.mode == "send":
            if self.sender.running:
                ui.delay(self._confirm_stop_send, 0.1)
                return
            self.operation_button.title = "Stop Sending"
            self.set_status("Waiting for file selection...")
            ui.delay(self._pick_document, 0.1)
            return

        if self.receiver.scanning:
            ui.delay(self._confirm_stop_receive, 0.1)
            return
        self.operation_button.title = "Stop Receiving"
        self.set_status("Starting Bluetooth scan...")
        self.add_log("Waiting for the first broadcast...")
        try:
            self.receiver.start()
        except Exception as error:
            self.receiver.stop()
            self.operation_button.title = "Start Receiving"
            self.set_status("Unable to start: {}".format(error))
            self.add_log("Bluetooth scan could not be started: {}".format(error))
            return
        self.update_counts()

    def _confirm_stop_send(self):
        """!
        @brief Confirm stopping transmission and stop if confirmed.
        """
        result = dialogs.alert(
            "Stop transmission?",
            "The current file broadcast will be stopped.",
            "OK",
        )
        if result not in (1, "OK"):
            self.operation_button.title = "Stop Sending"
            return
        self.sender.stop()
        self.operation_button.title = "Choose File and Send"
        self.set_status("Stopped")
        self.add_log("Transmission stopped after confirmation.")

    def _confirm_stop_receive(self):
        """!
        @brief Confirm stopping reception and stop if confirmed.
        """
        result = dialogs.alert(
            "Stop reception?",
            "The current BLE reception will be stopped.",
            "OK",
        )
        if result not in (1, "OK"):
            self.operation_button.title = "Stop Receiving"
            return
        self.receiver.stop()
        self.operation_button.title = "Start Receiving"
        self.set_status("Stopped")
        self.add_log("Reception stopped after confirmation.")

    def _output_label_text(self):
        """!
        @brief Return the output directory label text with home directory abbreviated as ~.
        @return Label text.
        """
        path = self.receiver.output_directory
        return "Saved files: {}".format(self._short_path(path))

    @staticmethod
    def _short_path(path):
        """!
        @brief Replace the home directory prefix with ~ for display.
        @param path File path.
        @return Shortened path.
        """
        home = os.path.expanduser("~")
        if path.startswith(home):
            return "~" + path[len(home):]
        return path

    def _pick_document(self):
        """!
        @brief Pick a file from the shared output directory and start sending once chosen.
        """
        picker = DirectoryFilePicker(self.receiver.output_directory)
        path = picker.pick(title="Select file to send")
        if not path:
            self.operation_button.title = "Choose File and Send"
            self.set_status("Stopped")
            return
        self.add_log("Sending {}...".format(os.path.basename(path)))
        ui.delay(lambda p=path: self._start_sender(p), 0.1)

    def _start_sender(self, path):
        """!
        @brief Start BLE advertising after the UI has been updated.
        @param path file path.
        """
        try:
            self.sender.start(path)
        except Exception as error:
            self.sender.stop()
            self.operation_button.title = "Choose File and Send"
            self.set_status("Unable to send: {}".format(error))
            self.add_log("BLE broadcast could not be started: {}".format(error))

    def set_status(self, text):
        """!
        @brief Update the status shown above the event log.
        @param text display text.
        """
        self.status_label.text = text

    def add_log(self, text):
        """!
        @brief Append an event to the on-screen log and scroll to the latest entry.
        @param text display text.
        """
        existing = self.log_view.text
        lines = (existing + "\n" if existing else "") + text
        self.log_view.text = "\n".join(lines.splitlines()[-60:])
        self.log_view.content_offset = (0, max(0, self.log_view.content_size[1] - self.log_view.height))

    def update_counts(self):
        """!
        @brief Refresh transfer counts and the decoded-block progress bar.
        """
        if not self._valid:
            return
        try:
            self.session_label.text = "Active transfers: {}".format(len(self.receiver.progress))
            self.saved_label.text = "Completed transfers: {}".format(self.receiver.saved_count)
            current = self.receiver.get_progress()
            if current is None:
                self.progress_label.text = "Progress: waiting for a transfer"
                self.progress_bar.set_progress(0.0)
                return
            transfer_id, progress = current
            percentage = progress["percentage"]
            self.progress_bar.set_progress(percentage / 100.0)
            suffix = " complete" if progress["complete"] else ""
            self.progress_label.text = "Transfer {:04X}: {}/{} ({}%{})".format(
                transfer_id, progress["rank"], progress["total"], percentage, suffix
            )
        except Exception:
            pass

    def _on_transfer_completed(self, transfer_id, data):
        """!
        @brief Handle transfer completion callback from the receiver.
        @param transfer_id transfer id.
        @param data input data.
        """
        self.add_log("Transfer {:04X}: {} bytes received.".format(transfer_id, len(data)))
        self.update_counts()

    def update(self):
        """!
        @brief Drain received frames and refresh the UI every frame (no ui.delay).
        """
        if not self._valid:
            return
        if self.receiver.scanning:
            try:
                self.receiver.process_pending()
            except Exception:
                pass
        try:
            self.update_counts()
        except Exception:
            pass

class AutoLock(object):
    """!
    @brief Keep the device awake while the app runs.
    """

    @staticmethod
    def _apply(flag):
        """!
        @brief Set the idle timer disabled flag on the main thread.
        @param flag True to disable the idle timer, False to re-enable.
        """
        UIApplication = ObjCClass("UIApplication")

        def _set(app):
            app.idleTimerDisabled = flag

        on_main_thread(_set)(UIApplication.sharedApplication())

    @classmethod
    def disable(cls):
        """!
        @brief Disable the idle timer for the current app launch.
        """
        cls._apply(True)

    @classmethod
    def enable(cls):
        """!
        @brief Re-enable the idle timer.
        """
        cls._apply(False)


if __name__ == "__main__":
    AutoLock.disable()
    app = BleFountainView()
    app.present("sheet")
