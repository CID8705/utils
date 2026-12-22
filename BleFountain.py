# /**
#  * @file BleFountain.py
#  * @brief Receives and reconstructs BLE Fountain broadcasts in Pythonista 3.
# */

import hashlib
import os
import queue
import time

import dialogs
import ui
from objc_util import ObjCClass, ObjCInstance, create_objc_class, nsdata_to_bytes, on_main_thread

# The UUID and manufacturer-data paths carry this same 16-byte wire frame.
FRAME_MARKER = b"BF"
VERSION = 1
MANIFEST_KIND = 1
SYMBOL_KIND = 2
FRAME_SIZE = 16
FRAME_PAYLOAD_SIZE = 7
MANIFEST_SIZE = 43
BLOCK_SIZE = FRAME_PAYLOAD_SIZE
SESSION_TIMEOUT = 600.0
OUTPUT_DIRECTORY = os.path.expanduser("~/Documents")
CORE_BLUETOOTH_DELEGATE = None
CORE_BLUETOOTH_RECEIVER = None
CORE_BLUETOOTH_APP = None
CORE_BLUETOOTH_SENDER = None
CORE_BLUETOOTH_SEND_DELEGATE = None

class DotNetRandom(object):
    """Reproduce the .NET Framework System.Random sequence used by the sender."""

    def __init__(self, seed):
        """Initialize the subtractive random number generator."""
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
        """Return a nonnegative value smaller than maximum."""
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

def indexes_for_symbol(sequence, block_count):
    """Return source block indexes using the sender's deterministic selection."""
    if block_count <= 0:
        return []
    if sequence < block_count:
        return [sequence]
    seed = (sequence ^ block_count ^ 0x51F15E) & 0xFFFFFFFF
    random = DotNetRandom(seed)
    if random.next(2) == 0:
        degree = 1
    else:
        degree = 2 + random.next(min(7, max(1, block_count - 1)))
    degree = min(degree, block_count)
    selected = set()
    while len(selected) < degree:
        selected.add(random.next(block_count))
    return list(selected)

def read_uint(data, offset, size):
    """Read an unsigned little-endian integer from bytes."""
    return int.from_bytes(data[offset:offset + size], "little")

def decode_frame(value):
    """Decode the shared 16-byte UUID/manufacturer frame."""
    if value is None or len(value) != FRAME_SIZE:
        return None
    wire = bytearray(value)
    wire[0], wire[3] = wire[3], wire[0]
    wire[1], wire[2] = wire[2], wire[1]
    wire[4], wire[5] = wire[5], wire[4]
    wire[6], wire[7] = wire[7], wire[6]
    if wire[:2] != FRAME_MARKER or wire[2] != VERSION or wire[3] not in (MANIFEST_KIND, SYMBOL_KIND):
        return None
    return (wire[3], read_uint(wire, 4, 2), read_uint(wire, 6, 3), bytes(wire[9:16]))

def encode_frame(kind, transfer_id, sequence, payload):
    """Encode a protocol frame as its canonical service UUID string."""
    wire = bytearray(FRAME_SIZE)
    wire[0:2] = FRAME_MARKER
    wire[2] = VERSION
    wire[3] = kind
    wire[4:6] = transfer_id.to_bytes(2, "little")
    wire[6:9] = sequence.to_bytes(3, "little")
    wire[9:9 + len(payload)] = payload
    text = bytes(wire).hex()
    return "{}-{}-{}-{}-{}".format(text[:8], text[8:12], text[12:16], text[16:20], text[20:])

class FountainFrameBroadcaster(object):
    """Create the shared manifest and fountain symbol UUID frames."""

    def __init__(self, data):
        """Prepare source blocks and a transfer manifest for the given file."""
        self.transfer_id = int.from_bytes(os.urandom(2), "little")
        self.blocks = []
        for offset in range(0, len(data), BLOCK_SIZE):
            block = bytearray(BLOCK_SIZE)
            part = data[offset:offset + BLOCK_SIZE]
            block[:len(part)] = part
            self.blocks.append(bytes(block))
        manifest = bytearray()
        manifest.extend(self.transfer_id.to_bytes(2, "little"))
        manifest.extend(len(data).to_bytes(4, "little"))
        manifest.append(BLOCK_SIZE)
        manifest.extend(len(self.blocks).to_bytes(4, "little"))
        manifest.extend(hashlib.sha256(data).digest())
        self.manifest = bytes(manifest)
        self.manifest_offset = 0
        self.sequence = 0
        self.symbols_since_manifest = 0

    def next_uuid(self):
        """Return the next manifest or fountain symbol service UUID."""
        if self.manifest_offset < len(self.manifest):
            sequence = self.manifest_offset // FRAME_PAYLOAD_SIZE
            payload = self.manifest[self.manifest_offset:self.manifest_offset + FRAME_PAYLOAD_SIZE]
            self.manifest_offset += len(payload)
            return encode_frame(MANIFEST_KIND, self.transfer_id, sequence, payload)
        if not self.blocks:
            self.manifest_offset = 0
            return self.next_uuid()
        if self.symbols_since_manifest >= 128 or self.sequence > 0xFFFFFF:
            self.symbols_since_manifest = 0
            self.sequence = 0 if self.sequence > 0xFFFFFF else self.sequence
            self.manifest_offset = 0
            return self.next_uuid()
        sequence = self.sequence
        self.sequence += 1
        payload = bytearray(BLOCK_SIZE)
        for index in indexes_for_symbol(sequence, len(self.blocks)):
            for byte_index, value in enumerate(self.blocks[index]):
                payload[byte_index] ^= value
        self.symbols_since_manifest += 1
        return encode_frame(SYMBOL_KIND, self.transfer_id, sequence, bytes(payload))

def decode_manifest(value, transfer_id):
    """Validate and parse the shared 43-byte transfer manifest."""
    if len(value) != MANIFEST_SIZE:
        raise ValueError("Invalid manifest length")
    manifest_id = read_uint(value, 0, 2)
    data_length = read_uint(value, 2, 4)
    block_size = value[6]
    block_count = read_uint(value, 7, 4)
    if manifest_id != transfer_id:
        raise ValueError("Transfer identifier mismatch")
    if data_length > 0x7FFFFFFF:
        raise ValueError("Transfer exceeds the maximum byte-array size")
    if block_size != BLOCK_SIZE:
        raise ValueError("Unsupported source block size")
    expected = (data_length + block_size - 1) // block_size if data_length else 0
    if expected != block_count or block_count > 0x7FFFFFFF:
        raise ValueError("Inconsistent coding parameters")
    return {
        "data_length": data_length,
        "block_size": block_size,
        "block_count": block_count,
        "sha256": value[11:43],
    }

class TransferDecoder(object):
    """Recover fountain-coded blocks with incremental GF(2) elimination."""

    def __init__(self, manifest):
        """Initialize decoder state for one validated manifest."""
        self.manifest = manifest
        self.seen = set()
        self.rows = {}
        self.solved = {}
        self.rank = 0

    def add(self, sequence, payload):
        """Add a symbol and return reconstructed data when verification succeeds."""
        count = self.manifest["block_count"]
        size = self.manifest["block_size"]
        if count == 0:
            return b""
        if len(self.seen) >= count * 2 + 128:
            return None
        if len(payload) != size or sequence in self.seen:
            return None
        self.seen.add(sequence)
        variables = 0
        for index in indexes_for_symbol(sequence, count):
            variables |= 1 << index
        reduced = bytearray(payload)
        while variables:
            lowest_bit = variables & -variables
            pivot = lowest_bit.bit_length() - 1
            row = self.rows.get(pivot)
            if row is None:
                row_variables = variables
                row_value = bytes(reduced)
                for other_pivot, (other_variables, other_value) in list(self.rows.items()):
                    if (other_variables >> pivot) & 1:
                        self.rows[other_pivot] = (
                            other_variables ^ row_variables,
                            bytes(left ^ right for left, right in zip(other_value, row_value)),
                        )
                self.rows[pivot] = (row_variables, row_value)
                self.rank += 1
                self.solved = {
                    row_variables.bit_length() - 1: row_value
                    for row_variables, row_value in self.rows.values()
                    if row_variables & (row_variables - 1) == 0
                }
                break
            variables ^= row[0]
            for index in range(size):
                reduced[index] ^= row[1][index]

        if self.rank != count:
            return None
        for pivot in sorted(self.rows, reverse=True):
            row_variables, row_value = self.rows[pivot]
            value = bytearray(row_value)
            for variable in row_variables:
                if variable != pivot:
                    solved_value = self.solved[variable]
                    for index in range(size):
                        value[index] ^= solved_value[index]
            self.solved[pivot] = bytes(value)
        data = bytearray(self.manifest["data_length"])
        for block_index, block in self.solved.items():
            offset = block_index * size
            length = min(size, len(data) - offset)
            if length > 0:
                data[offset:offset + length] = block[:length]
        result = bytes(data)
        if hashlib.sha256(result).digest() == self.manifest["sha256"]:
            return result
        self._reset()
        return None

    def _reset(self):
        """Clear accumulated equations after a digest mismatch."""
        self.seen.clear()
        self.rows.clear()
        self.solved.clear()
        self.rank = 0

class BleFountainReceiver(object):
    """Scan BLE advertisements, reconstruct transfers, and save verified files."""

    def __init__(self):
        """Create a receiver and its thread-safe advertisement queue."""
        self.frames = queue.Queue()
        self.sessions = {}
        self.rejected = {}
        self.completed = {}
        self.progress = {}
        self.reported_transfers = set()
        self.saved_count = 0
        self.reported_start = False
        self.last_prune = 0.0
        self.central = None
        self.delegate = None
        self.scanning = False

    def did_discover(self, advertisement_data):
        """Queue frames carried by service UUIDs or manufacturer-specific data."""
        service_uuids = advertisement_data.objectForKey_("kCBAdvDataServiceUUIDs")
        if service_uuids is not None:
            for uuid in service_uuids:
                text = uuid.UUIDString()
                self.frames.put(self._uuid_bytes(text))
        manufacturer = advertisement_data.objectForKey_("kCBAdvDataManufacturerData")
        if manufacturer is not None:
            raw = nsdata_to_bytes(manufacturer)
            if len(raw) >= 2 and raw[:2] == b"\xff\xff":
                raw = raw[2:]
            if len(raw) == FRAME_SIZE:
                self.frames.put(raw)

    @staticmethod
    def _uuid_bytes(value):
        """Convert a displayed UUID string to .NET Guid byte-array order."""
        compact = value.replace("-", "")
        wire = bytearray(bytes.fromhex(compact))
        wire[0], wire[3] = wire[3], wire[0]
        wire[1], wire[2] = wire[2], wire[1]
        wire[4], wire[5] = wire[5], wire[4]
        wire[6], wire[7] = wire[7], wire[6]
        return bytes(wire)

    def start(self):
        """Start scanning and initialize a new reception session."""
        if self.scanning:
            return
        self._clear_pending_frames()
        os.makedirs(OUTPUT_DIRECTORY, exist_ok=True)
        self.reported_start = False
        self.scanning = True
        self._start_scan()

    def stop(self):
        """Stop scanning and clear incomplete transfer state."""
        if not self.scanning:
            return
        self.scanning = False
        self._stop_scan()
        self.sessions.clear()
        self.rejected.clear()
        self.completed.clear()
        self.progress.clear()
        self.reported_transfers.clear()
        self._clear_pending_frames()

    def process_pending(self):
        """Process queued BLE frames without blocking the UI event loop."""
        processed = 0
        while self.scanning and processed < 100:
            try:
                value = self.frames.get_nowait()
            except queue.Empty:
                break
            frame = decode_frame(value)
            if frame is None:
                continue
            if not self.reported_start:
                self.reported_start = True
                print("BLE reception started.")
                if CORE_BLUETOOTH_APP is not None:
                    CORE_BLUETOOTH_APP.set_status("Receiving BLE broadcast")
                    CORE_BLUETOOTH_APP.add_log("BLE reception started.")
            transfer_id = frame[1]
            if transfer_id not in self.reported_transfers:
                self.reported_transfers.add(transfer_id)
                frame_name = "manifest" if frame[0] == MANIFEST_KIND else "symbol"
                message = "Transfer {:04X}: first {} frame received.".format(transfer_id, frame_name)
                print(message)
                if CORE_BLUETOOTH_APP is not None:
                    CORE_BLUETOOTH_APP.add_log(message)
            if transfer_id not in self.rejected and transfer_id not in self.completed:
                self._process_frame(frame)
            processed += 1
        self._prune()
        return processed

    def _clear_pending_frames(self):
        """Discard advertisements queued before the current scan session."""
        while True:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                return

    def _process_frame(self, frame):
        """Update one transfer session and save it once integrity is verified."""
        kind, transfer_id, sequence, payload = frame
        now = time.time()
        session = self.sessions.setdefault(transfer_id, {
            "last_seen": now,
            "manifest_parts": {},
            "manifest": None,
            "decoder": None,
        })
        session["last_seen"] = now
        if kind == MANIFEST_KIND:
            capacity = FRAME_PAYLOAD_SIZE
            part_count = (MANIFEST_SIZE + capacity - 1) // capacity
            if sequence >= part_count:
                return
            fragment_length = min(capacity, MANIFEST_SIZE - sequence * capacity)
            session["manifest_parts"][sequence] = payload[:fragment_length]
            if len(session["manifest_parts"]) != part_count or session["manifest"] is not None:
                return
            assembled = bytearray()
            for part_index in range(part_count):
                part = session["manifest_parts"].get(part_index)
                expected = capacity if part_index < part_count - 1 else MANIFEST_SIZE - capacity * (part_count - 1)
                if part is None or len(part) != expected:
                    self._reject(transfer_id)
                    return
                assembled.extend(part)
            try:
                manifest = decode_manifest(bytes(assembled), transfer_id)
            except (ValueError, OverflowError):
                self._reject(transfer_id)
                return
            session["manifest"] = manifest
            self.progress[transfer_id] = {
                "rank": 0,
                "total": manifest["block_count"],
                "percentage": 0,
                "last_seen": now,
                "complete": False,
            }
            if manifest["data_length"] == 0:
                if hashlib.sha256(b"").digest() == manifest["sha256"]:
                    self._save(transfer_id, b"")
                self.sessions.pop(transfer_id, None)
            else:
                session["decoder"] = TransferDecoder(manifest)
        elif session["decoder"] is not None:
            data = session["decoder"].add(sequence, payload)
            progress = self.progress.get(transfer_id)
            if progress is not None:
                rank = session["decoder"].rank
                total = session["manifest"]["block_count"]
                percentage = rank * 100 // total if total else 0
                progress["rank"] = rank
                progress["total"] = total
                progress["percentage"] = min(99, percentage)
                progress["last_seen"] = now
            if data is not None:
                self._save(transfer_id, data)
                self.sessions.pop(transfer_id, None)

    def _save(self, transfer_id, data):
        """Save verified bytes without overwriting an existing received file."""
        base = "ble-{0:06X}".format(transfer_id)
        suffix = 0
        while True:
            name = base + ("" if suffix == 0 else "-{}".format(suffix)) + ".bin"
            path = os.path.join(OUTPUT_DIRECTORY, name)
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            except FileExistsError:
                suffix += 1
                continue
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                print("Verified {} bytes -> {}".format(len(data), path))
                self.completed[transfer_id] = time.time() + SESSION_TIMEOUT
                self.progress[transfer_id] = {
                    "rank": self.sessions.get(transfer_id, {}).get("manifest", {}).get("block_count", 0),
                    "total": self.sessions.get(transfer_id, {}).get("manifest", {}).get("block_count", 0),
                    "percentage": 100,
                    "last_seen": time.time(),
                    "complete": True,
                }
                self.saved_count += 1
                if CORE_BLUETOOTH_APP is not None:
                    CORE_BLUETOOTH_APP.add_log("Verified {} bytes -> {}".format(len(data), path))
                return
            except Exception:
                try:
                    os.remove(path)
                except OSError:
                    pass
                raise

    def _reject(self, transfer_id):
        """Discard and temporarily suppress an invalid transfer."""
        self.sessions.pop(transfer_id, None)
        self.progress.pop(transfer_id, None)
        self.rejected[transfer_id] = time.time() + SESSION_TIMEOUT

    def _prune(self):
        """Expire inactive transfers and temporary duplicate suppression entries."""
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
        """Return the most recently updated transfer's progress snapshot."""
        if not self.progress:
            return None
        transfer_id = max(self.progress, key=lambda item: self.progress[item]["last_seen"])
        return transfer_id, dict(self.progress[transfer_id])

    @on_main_thread
    def _start_scan(self):
        """Create a CoreBluetooth central manager and begin scanning."""
        global CORE_BLUETOOTH_DELEGATE, CORE_BLUETOOTH_RECEIVER, CORE_BLUETOOTH_APP

        def centralManager_didDiscoverPeripheral_advertisementData_RSSI_(_self, _cmd, central, peripheral, advertisement_data, rssi):
            """Forward one advertisement callback to the active receiver."""
            if CORE_BLUETOOTH_RECEIVER is not None:
                CORE_BLUETOOTH_RECEIVER.did_discover(ObjCInstance(advertisement_data))

        def centralManagerDidUpdateState_(_self, _cmd, central):
            """Start scanning once CoreBluetooth becomes powered on."""
            manager = ObjCInstance(central)
            if manager.state() == 5:
                manager.scanForPeripheralsWithServices_options_(None, None)
                if CORE_BLUETOOTH_APP is not None:
                    CORE_BLUETOOTH_APP.set_status("Waiting for first broadcast")
            elif CORE_BLUETOOTH_APP is not None:
                CORE_BLUETOOTH_APP.set_status("Bluetooth unavailable (state {})".format(manager.state()))

        CORE_BLUETOOTH_DELEGATE = create_objc_class(
            "BleFountainCentralDelegate",
            ObjCClass("NSObject"),
            methods=[centralManager_didDiscoverPeripheral_advertisementData_RSSI_, centralManagerDidUpdateState_],
            protocols=["CBCentralManagerDelegate"],
        )
        CORE_BLUETOOTH_RECEIVER = self
        self.delegate = CORE_BLUETOOTH_DELEGATE.alloc().init()
        self.central = ObjCClass("CBCentralManager").alloc().initWithDelegate_queue_options_(self.delegate, None, None)

    @on_main_thread
    def _stop_scan(self):
        """Stop the active CoreBluetooth scan and release its delegate."""
        global CORE_BLUETOOTH_RECEIVER, CORE_BLUETOOTH_APP

        if self.central is not None:
            self.central.stopScan()
            self.central.setDelegate_(None)
            self.central = None
        self.delegate = None
        CORE_BLUETOOTH_RECEIVER = None
        if CORE_BLUETOOTH_APP is not None:
            CORE_BLUETOOTH_APP.set_status("Stopped")

class BleFountainSender(object):
    """Broadcast a file as the shared protocol's service UUID frames."""

    def __init__(self):
        """Initialize peripheral manager and sender state."""
        self.manager = None
        self.delegate = None
        self.broadcaster = None
        self.running = False
        self.powered_on = False
        self.waiting_for_advertisement = False
        self.path = None
        self.sent_frames = 0

    def start(self, path):
        """Load a file and start CoreBluetooth service UUID advertising."""
        global CORE_BLUETOOTH_SEND_DELEGATE, CORE_BLUETOOTH_SENDER
        with open(path, "rb") as stream:
            data = stream.read()
        self.path = path
        self.broadcaster = FountainFrameBroadcaster(data)
        self.sent_frames = 0
        self.running = True
        CORE_BLUETOOTH_SENDER = self
        message = "Broadcast transfer {:04X}: {}".format(self.broadcaster.transfer_id, os.path.basename(path))
        print(message)
        if CORE_BLUETOOTH_APP is not None:
            CORE_BLUETOOTH_APP.add_log(message)

        def peripheralManagerDidUpdateState_(_self, _cmd, peripheral):
            """Begin advertising after CoreBluetooth becomes powered on."""
            manager = ObjCInstance(peripheral)
            if CORE_BLUETOOTH_SENDER is not self or not self.running:
                return
            if manager.state() == 5:
                self.powered_on = True
                self._advertise_next()
                if CORE_BLUETOOTH_APP is not None:
                    CORE_BLUETOOTH_APP.set_status("Starting BLE broadcast")
            else:
                self.powered_on = False
                if CORE_BLUETOOTH_APP is not None:
                    CORE_BLUETOOTH_APP.set_status("Bluetooth unavailable (state {})".format(manager.state()))

        def peripheralManagerDidStartAdvertising_error_(_self, _cmd, peripheral, error):
            """Report advertising results and schedule the next frame."""
            if CORE_BLUETOOTH_SENDER is not self or not self.running:
                return
            self.waiting_for_advertisement = False
            if error:
                message = str(ObjCInstance(error).localizedDescription())
                self.stop()
                if CORE_BLUETOOTH_APP is not None:
                    CORE_BLUETOOTH_APP.operation_button.title = "Choose File and Send"
                    CORE_BLUETOOTH_APP.set_status("Unable to advertise: {}".format(message))
                    CORE_BLUETOOTH_APP.add_log("BLE advertising failed: {}".format(message))
                return
            self.sent_frames += 1
            if CORE_BLUETOOTH_APP is not None:
                CORE_BLUETOOTH_APP.set_status("Broadcasting {} ({} frames)".format(os.path.basename(self.path), self.sent_frames))
            ui.delay(self._advance, 0.02)

        CORE_BLUETOOTH_SEND_DELEGATE = create_objc_class(
            "BleFountainPeripheralDelegate",
            ObjCClass("NSObject"),
            methods=[peripheralManagerDidUpdateState_, peripheralManagerDidStartAdvertising_error_],
            protocols=["CBPeripheralManagerDelegate"],
        )
        self.delegate = CORE_BLUETOOTH_SEND_DELEGATE.alloc().init()
        self.manager = ObjCClass("CBPeripheralManager").alloc().initWithDelegate_queue_options_(self.delegate, None, None)

    @on_main_thread
    def _advertise_next(self):
        """Advertise one UUID frame when the manager is ready."""
        if not self.running or not self.powered_on or self.manager is None or self.waiting_for_advertisement:
            return
        uuid_text = self.broadcaster.next_uuid()
        uuid = ObjCClass("CBUUID").UUIDWithString_(uuid_text)
        service_uuids = ObjCClass("NSArray").arrayWithObject_(uuid)
        advertisement = ObjCClass("NSDictionary").dictionaryWithObject_forKey_(service_uuids, "kCBAdvDataServiceUUIDs")
        self.waiting_for_advertisement = True
        self.manager.startAdvertising_(advertisement)

    @on_main_thread
    def _advance(self):
        """Replace the current advertisement with the next protocol frame."""
        if not self.running or self.manager is None:
            return
        self.manager.stopAdvertising()
        self._advertise_next()

    @on_main_thread
    def stop(self):
        """Stop advertising and release the peripheral manager delegate."""
        global CORE_BLUETOOTH_SENDER
        self.running = False
        self.waiting_for_advertisement = False
        if self.manager is not None:
            self.manager.stopAdvertising()
            self.manager.setDelegate_(None)
            self.manager = None
        self.delegate = None
        self.powered_on = False
        if CORE_BLUETOOTH_SENDER is self:
            CORE_BLUETOOTH_SENDER = None

class ProgressBar(ui.View):
    """Custom progress bar replacing the unavailable ui.ProgressView."""

    def __init__(self, progress=0.0, progress_tint_color="#16805d", track_tint_color="#d8dde3"):
        """Initialize progress bar colors and flex behavior."""
        self.progress = progress
        self.progress_tint_color = progress_tint_color
        self.track_tint_color = track_tint_color
        self.flex = "W"
        super().__init__()

    def draw(self):
        """Draw track and progress fill rectangles."""
        ui.set_color(self.track_tint_color)
        ui.fill_rect(0, 0, self.width, self.height)
        fill = max(0.0, min(1.0, self.progress)) * self.width
        if fill > 0:
            ui.set_color(self.progress_tint_color)
            ui.fill_rect(0, 0, fill, self.height)


class BleFountainView(ui.View):
    """Provide controls for sending and receiving BLE Fountain broadcasts."""

    def __init__(self):
        """Build the mode selector, operation control, and event log."""
        self.frame = (0, 0, 400, 590)
        self.name = "BLE Fountain"
        self.background_color = "#f2f3f5"
        self.receiver = BleFountainReceiver()
        self.sender = BleFountainSender()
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
        self.output_label = ui.Label(text="Saved files: Documents", alignment=ui.ALIGN_CENTER)
        self.output_label.text_color = "#5f6368"
        self.saved_label = ui.Label(text="Completed transfers: 0", alignment=ui.ALIGN_CENTER)
        self.saved_label.text_color = "#5f6368"
        self.progress_label = ui.Label(text="Progress: waiting for a transfer", alignment=ui.ALIGN_CENTER)
        self.progress_label.text_color = "#5f6368"
        self.progress_bar = ProgressBar()
        self.progress_bar.progress = 0.0
        self.progress_bar.progress_tint_color = "#16805d"
        self.progress_bar.track_tint_color = "#d8dde3"
        self.log_view = ui.TextView()
        self.log_view.editable = False
        self.log_view.font = ("Menlo", 12)
        self.log_view.background_color = "white"
        self.log_view.corner_radius = 8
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
        """Lay out controls for the current screen size."""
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
        """Stop BLE advertising and scanning when the UI is dismissed."""
        self.sender.stop()
        self.receiver.stop()

    def change_mode(self, sender):
        """Switch between sending and receiving, stopping the current operation."""
        self.mode = "send" if sender.selected_index == 0 else "receive"
        if self.sender.running:
            self.sender.stop()
            self.add_log("Transmission stopped after changing mode.")
        if self.receiver.scanning:
            self.receiver.stop()
            self.add_log("Reception stopped after changing mode.")
        self.operation_button.background_color = "#16805d" if self.mode == "send" else "#1769aa"
        self.operation_button.title = "Choose File and Send" if self.mode == "send" else "Start Receiving"
        self.set_status("Send mode selected" if self.mode == "send" else "Receive mode selected")
        self.update_counts()

    def toggle_operation(self, sender):
        """Start or stop only the operation selected by the mode toggle."""
        if self.mode == "send":
            if self.sender.running:
                self.sender.stop()
                self.operation_button.title = "Choose File and Send"
                self.set_status("Stopped")
                self.add_log("Transmission stopped.")
                return
            self.operation_button.title = "Stop Sending"
            self.set_status("Waiting for file selection...")
            ui.delay(self._pick_document, 0.1)
            return

        if self.receiver.scanning:
            self.receiver.stop()
            self.operation_button.title = "Start Receiving"
            self.set_status("Stopped")
            self.add_log("Reception stopped.")
        else:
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

    def _pick_document(self):
        """Open the document picker and start sending once a path is chosen."""
        path = dialogs.pick_document()
        if not path:
            self.operation_button.title = "Choose File and Send"
            self.set_status("Stopped")
            return
        self.add_log("Sending {}...".format(os.path.basename(path)))
        ui.delay(lambda p=path: self._start_sender(p), 0.1)

    def _start_sender(self, path):
        """Start BLE advertising after the UI has been updated."""
        try:
            self.sender.start(path)
        except Exception as error:
            self.sender.stop()
            self.operation_button.title = "Choose File and Send"
            self.set_status("Unable to send: {}".format(error))
            self.add_log("BLE broadcast could not be started: {}".format(error))

    def set_status(self, text):
        """Update the status shown above the event log."""
        self.status_label.text = text

    def add_log(self, text):
        """Append an event to the on-screen log and scroll to the latest entry."""
        existing = self.log_view.text
        lines = (existing + "\n" if existing else "") + text
        self.log_view.text = "\n".join(lines.splitlines()[-60:])
        self.log_view.content_offset = (0, max(0, self.log_view.content_size[1] - self.log_view.height))

    def update_counts(self):
        """Refresh transfer counts and the decoded-block progress bar."""
        self.session_label.text = "Active transfers: {}".format(len(self.receiver.sessions))
        self.saved_label.text = "Completed transfers: {}".format(self.receiver.saved_count)
        current = self.receiver.get_progress()
        if current is None:
            self.progress_label.text = "Progress: waiting for a transfer"
            self.progress_bar.progress = 0.0
            return
        transfer_id, progress = current
        percentage = progress["percentage"]
        self.progress_bar.progress = percentage / 100.0
        suffix = " SHA-256 verified" if progress["complete"] else ""
        self.progress_label.text = "Transfer {:04X}: rank {}/{} equations ({}%{})".format(
            transfer_id, progress["rank"], progress["total"], percentage, suffix
        )

    def poll_receiver(self):
        """Drain received frames periodically while leaving the UI responsive."""
        if not self.on_screen:
            if self.receiver.scanning:
                self.receiver.stop()
            return
        if self.receiver.scanning:
            try:
                self.receiver.process_pending()
            except Exception as error:
                self.add_log("Receive error: {}".format(error))
                self.receiver.stop()
                self.operation_button.title = "Start Receiving"
                self.set_status("Stopped after receive error")
            self.update_counts()
        ui.delay(self.poll_receiver, 0.15)

if __name__ == "__main__":
    CORE_BLUETOOTH_APP = BleFountainView()
    CORE_BLUETOOTH_APP.present("sheet")
    ui.delay(CORE_BLUETOOTH_APP.poll_receiver, 0.15)
