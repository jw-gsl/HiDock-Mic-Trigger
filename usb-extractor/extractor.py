#!/usr/bin/env python3
"""Prototype HiDock USB extractor.

Confirmed from captures:
- Vendor/product: 4310:45068
- Out endpoint: 1
- In endpoint: 2
- Command 0x0005 transfers a named `.hda` file
- Returned payload contains MP3 frames

Still inferred:
- End-of-stream framing rules
- Whether a trailing ack is required after the last chunk
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Make `shared/` importable regardless of where the extractor is invoked
# from. The desktop app subprocesses this script with various CWDs,
# and the project's shared/ lives one level up from usb-extractor/.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import usb.core
import usb.util

import plaud_client


def _attach_refreshed_plaud_tokens(payload: dict, account_id: str) -> None:
    """If the Plaud user token was refreshed during this command, attach the
    (possibly rotated) tokens so the app can persist them. The Python side does
    not store secrets, so without this the next run reuses the stale env token."""
    refreshed = plaud_client.pop_refreshed_tokens(account_id)
    if refreshed:
        payload["refreshedTokens"] = refreshed


VENDOR_ID = 4310
PRODUCT_ID = 45068
OUT_ENDPOINT = 1
IN_ENDPOINT = 0x82
USB_READ_SIZE = 512000
HEADER = b"\x12\x34"
CMD_TRANSFER = 0x0005
CMD_QUERY_TIME = 0x0002
CMD_SET_TIME = 0x0003
# Device clock drift tolerated before it is corrected, in seconds.
CLOCK_SYNC_THRESHOLD_S = 120
CMD_QUERY_FILE_LIST = 0x0004
CMD_QUERY_FILE_COUNT = 0x0006
CMD_GET_FILE_BLOCK = 0x000D
CMD_TRANSFER_FILE_PARTIAL = 0x0015
MAX_EMPTY_READS = 4
MAX_PAYLOAD_SIZE = 100 * 1024 * 1024  # 100 MB
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_STATE_PATH = BASE_DIR / "state.json"
DEFAULT_OUTPUT_DIR = BASE_DIR / "out"


class HiDockProtocolError(RuntimeError):
    pass


def _log_warn(message: str) -> None:
    """Print a warning to stderr that the desktop app's log capture picks
    up. Used wherever we previously had a silent `except Exception: pass`
    that could mask real-world breakage (e.g. a missing mutagen dep that
    silently let bad duration estimates flow through to the UI for
    months). Anything noisy enough to log but not fatal goes here."""
    print(f"[extractor] WARN: {message}", file=sys.stderr, flush=True)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_json_file(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def save_json_file(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp name per writer (tempfile.mkstemp) rather than a shared
    # `<name>.tmp`: the Swift app runs `status` polls and downloads as
    # overlapping processes, and two writers sharing one temp path can
    # interleave (writer A renames writer B's half-written temp into place).
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict:
    config = load_json_file(config_path, {})
    output_dir = config.get("output_dir")
    if not output_dir:
        output_dir = str(DEFAULT_OUTPUT_DIR)
    config["output_dir"] = output_dir
    return config


def save_config(config: dict, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    save_json_file(config_path, config)


def load_state(state_path: Path = DEFAULT_STATE_PATH) -> dict:
    state = load_json_file(state_path, {})
    downloads = state.get("downloads")
    if not isinstance(downloads, dict):
        downloads = {}
    state["downloads"] = downloads
    return state


def save_state(state: dict, state_path: Path = DEFAULT_STATE_PATH) -> None:
    save_json_file(state_path, state)


@contextmanager
def state_lock(state_path: Path | None = None):
    """Cross-process exclusive lock guarding state.json read-modify-write.

    The Swift app runs `status` polls and `download`/`download-new` (and the
    volume/plaud equivalents) as overlapping separate processes. Each used to
    do load_state -> mutate -> save_state with no coordination, so whichever
    process saved last silently clobbered the other's changes: lost
    `downloaded` records re-triggered auto-downloads (overwriting locally
    trimmed files) and lost `removed` flags resurrected suppressed rows.

    Every command that writes state must hold this lock across its
    load -> mutate -> save window. Granularity: do NOT hold the lock across a
    long USB/network transfer — do the transfer first, then take the lock,
    re-load the (possibly newer) state, apply this command's mutation, and
    save. That re-load-under-lock is what makes concurrent writers merge
    instead of clobber.

    Implemented as fcntl.flock on a sibling lockfile (`state.json.lock`)
    rather than on state.json itself, because save_json_file replaces
    state.json via rename — a lock on the replaced inode would be useless.
    `state_path=None` resolves DEFAULT_STATE_PATH at call time so tests that
    monkeypatch the module constant are honoured.
    """
    if state_path is None:
        state_path = DEFAULT_STATE_PATH
    lock_path = state_path.with_name(state_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def resolved_output_dir(config: dict) -> Path:
    return Path(config["output_dir"]).expanduser().resolve()


def human_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ["B", "KB", "MB", "GB"]:
        if value < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{int(num_bytes)} B"


def build_transfer_request(request_id: int, filename: str) -> bytes:
    payload = filename.encode("ascii")
    return (
        HEADER
        + struct.pack(">H", CMD_TRANSFER)
        + struct.pack(">I", request_id)
        + struct.pack(">I", len(payload))
        + payload
    )


def build_simple_request(command: int, request_id: int, payload: bytes = b"") -> bytes:
    return (
        HEADER
        + struct.pack(">H", command)
        + struct.pack(">I", request_id)
        + struct.pack(">I", len(payload))
        + payload
    )


def build_name_only_payload(filename: str) -> bytes:
    return filename.encode("ascii")


def build_length_name_payload(filename: str, length: int) -> bytes:
    return struct.pack(">I", length) + filename.encode("ascii")


def build_offset_length_name_payload(filename: str, offset: int, length: int) -> bytes:
    return struct.pack(">I", offset) + struct.pack(">I", length) + filename.encode("ascii")


SAFE_FILENAME_RE = re.compile(r'^[A-Za-z0-9._-]+$')


def validate_filename(filename: str) -> str:
    """Validate a device-provided filename, rejecting path traversal attempts."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HiDockProtocolError(f"unsafe filename from device: {filename!r}")
    if not SAFE_FILENAME_RE.match(filename):
        raise HiDockProtocolError(f"unsafe filename from device: {filename!r}")
    return filename


def output_name_for(filename: str) -> str:
    base = validate_filename(filename)
    if base.lower().endswith(".hda"):
        return base[:-4] + ".mp3"
    return base + ".mp3"


def output_path_for(filename: str, output_dir: Path) -> Path:
    return output_dir / output_name_for(filename)


def md5_hex(text: str) -> str:
    import hashlib

    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _resolve_owner_pid(owner: str) -> str:
    """If owner string contains a PID, resolve it to a human-friendly process name."""
    pid_in_owner = re.search(r"pid (\d+)", owner)
    if pid_in_owner:
        try:
            ps = subprocess.run(
                ["ps", "-p", pid_in_owner.group(1), "-o", "comm="],
                capture_output=True, text=True, timeout=3,
            )
            proc_name = ps.stdout.strip()
            if proc_name:
                # Show just the app name, not the full path
                short_name = proc_name.rsplit("/", 1)[-1]
                return f"{short_name} (pid {pid_in_owner.group(1)})"
        except Exception:
            pass
    return owner


def detect_usb_owner(product_id: int | None = None) -> str | None:
    """On macOS, check ioreg for which process holds the USB device or interface exclusively."""
    if platform.system() != "Darwin":
        return None
    pid = product_id if product_id is not None else PRODUCT_ID
    try:
        # Check interface level first (most specific)
        result = subprocess.run(
            ["ioreg", "-r", "-c", "IOUSBHostInterface", "-l", "-w0"],
            capture_output=True, text=True, timeout=5,
        )
        blocks = re.split(r"\+-o IOUSBHostInterface", result.stdout)
        for block in blocks:
            pid_match = re.search(r'"idProduct"\s*=\s*(\d+)', block)
            vid_match = re.search(r'"idVendor"\s*=\s*(\d+)', block)
            iclass_match = re.search(r'"bInterfaceClass"\s*=\s*(\d+)', block)
            owner_match = re.search(r'"UsbExclusiveOwner"\s*=\s*"(.+?)"', block)
            if (pid_match and int(pid_match.group(1)) == pid and
                    vid_match and int(vid_match.group(1)) == VENDOR_ID and
                    iclass_match and int(iclass_match.group(1)) == 255):
                if owner_match:
                    return _resolve_owner_pid(owner_match.group(1))

        # Check device level too — WebUSB/Chrome may claim at this level
        result = subprocess.run(
            ["ioreg", "-r", "-c", "IOUSBHostDevice", "-l", "-w0"],
            capture_output=True, text=True, timeout=5,
        )
        blocks = re.split(r"\+-o ", result.stdout)
        for block in blocks:
            pid_match = re.search(r'"idProduct"\s*=\s*(\d+)', block)
            vid_match = re.search(r'"idVendor"\s*=\s*(\d+)', block)
            owner_match = re.search(r'"UsbExclusiveOwner"\s*=\s*"(.+?)"', block)
            if (pid_match and int(pid_match.group(1)) == pid and
                    vid_match and int(vid_match.group(1)) == VENDOR_ID):
                if owner_match:
                    return _resolve_owner_pid(owner_match.group(1))

        return None
    except Exception:
        return None


def find_device(product_id: int | None = None):
    pid = product_id if product_id is not None else PRODUCT_ID
    dev = usb.core.find(idVendor=VENDOR_ID, idProduct=pid)
    if dev is None:
        raise FileNotFoundError(f"HiDock device {VENDOR_ID}:{pid} not found")
    return dev


def prepare_device(dev):
    """Claim the HiDock's vendor interface.

    Historically this called ``dev.reset()`` unconditionally before every
    command. That sends a USB bus reset to the device, which:
      - yanks any other process (e.g. ffmpeg holding the audio-class
        interface) out of the middle of a read/write, and
      - forces the HiDock firmware to re-initialise its USB stack.
    On a HiDock H1 the latter occasionally wedges the firmware
    completely — subsequent opens hang for 30+ seconds until the user
    physically unplugs the device. The reset was there as a "kitchen
    sink" recovery for devices left in a weird state by a previous
    session, but paying that cost on every status query is too
    expensive for a device shared with ffmpeg.

    New flow: try the normal claim path first. Only fall back to a full
    reset if ``claim_interface`` raises ``USBError`` (i.e. the device
    really is in a state that needs recovery).
    """
    def _claim_once():
        try:
            dev.set_configuration()
        except usb.core.USBError:
            pass

        cfg = dev.get_active_configuration()
        intf = cfg[(0, 0)]
        try:
            if dev.is_kernel_driver_active(intf.bInterfaceNumber):
                try:
                    dev.detach_kernel_driver(intf.bInterfaceNumber)
                except usb.core.USBError:
                    # On macOS this is often unsupported or blocked even when we can
                    # still continue to talk to the device directly.
                    pass
        except (NotImplementedError, usb.core.USBError):
            pass
        usb.util.claim_interface(dev, intf.bInterfaceNumber)
        return intf.bInterfaceNumber

    try:
        return _claim_once()
    except usb.core.USBError:
        # Recovery path: the device is probably in a stuck state. Reset
        # the bus and retry once. This used to run on every invocation;
        # now it only runs when the fast path genuinely fails.
        try:
            dev.reset()
        except usb.core.USBError:
            pass
        return _claim_once()


def release_device(dev, interface_number: int) -> None:
    try:
        usb.util.release_interface(dev, interface_number)
    except usb.core.USBError:
        pass
    usb.util.dispose_resources(dev)


# Global reference for signal handler cleanup
_active_dev = None
_active_intf = None


def _sigterm_handler(signum, frame):
    if _active_dev is not None and _active_intf is not None:
        release_device(_active_dev, _active_intf)
    sys.exit(143)


signal.signal(signal.SIGTERM, _sigterm_handler)


def split_length_field(raw: int) -> tuple[int, int]:
    """Split a frame's 4-byte length field into (payload length, padding).

    Only the low 24 bits are the payload length. The top byte counts padding
    bytes the device sends after the payload, which belong to the frame but
    not to the data. Most frames have no padding, so reading all 32 bits
    used to work, until a recording's last transfer frame arrived with
    `01 00 05 f4`: 1,524 bytes of audio plus 1 padding byte, read as a
    16,778,740-byte payload. The download then waited for bytes that were
    never coming and failed 1,524 bytes short, every time
    (2026Nov30-134727-Rec82.hda, 2026-11-30).
    """
    return raw & 0x00FFFFFF, raw >> 24


def parse_frame(buf: bytes) -> tuple[int, int, bytes]:
    if len(buf) < 12:
        raise HiDockProtocolError(f"short frame: {len(buf)} bytes")
    if buf[:2] != HEADER:
        raise HiDockProtocolError(f"unexpected frame header: {buf[:8].hex(' ')}")
    cmd = struct.unpack(">H", buf[2:4])[0]
    req_id = struct.unpack(">I", buf[4:8])[0]
    payload_len, _padding = split_length_field(struct.unpack(">I", buf[8:12])[0])
    if payload_len > MAX_PAYLOAD_SIZE:
        raise HiDockProtocolError(f"payload too large: {payload_len} bytes (max {MAX_PAYLOAD_SIZE})")
    payload = buf[12 : 12 + payload_len]
    return cmd, req_id, payload


def extract_frames(buffer: bytes) -> tuple[list[tuple[int, int, bytes]], bytes]:
    frames: list[tuple[int, int, bytes]] = []
    cursor = 0

    while True:
        start = buffer.find(HEADER, cursor)
        if start == -1:
            # Keep a small tail in case the next read completes the header.
            return frames, buffer[-1:] if buffer else b""
        if len(buffer) - start < 12:
            return frames, buffer[start:]

        payload_len, padding = split_length_field(
            struct.unpack(">I", buffer[start + 8 : start + 12])[0]
        )
        frame_len = 12 + payload_len + padding
        if len(buffer) - start < frame_len:
            return frames, buffer[start:]

        frame = buffer[start : start + frame_len]
        frames.append(parse_frame(frame))
        cursor = start + frame_len
        if cursor >= len(buffer):
            return frames, b""


def looks_like_mp3(payload: bytes) -> bool:
    return b"\xff\xf3" in payload or b"\xff\xfb" in payload


def bcdish_filename_to_datetime(filename: str):
    import datetime as dt
    import re

    m = re.match(r"^(?:\d{2})?(\d{2})([A-Z][a-z]{2})(\d{2})-(\d{2})(\d{2})(\d{2})-.*\.(?:hda|wav)$", filename)
    if not m:
        return None
    year, mon, day, hh, mm, ss = m.groups()
    try:
        return dt.datetime.strptime(f"20{year} {mon} {day} {hh}:{mm}:{ss}", "%Y %b %d %H:%M:%S")
    except ValueError:
        return None


def parse_query_file_list_payload(raw_payloads: list[bytes], expected_count: int | None = None) -> list[dict]:
    data: list[int] = []
    for part in raw_payloads:
        data.extend(part)

    total = -1
    cursor = 0
    if len(data) >= 6 and data[0] == 0xFF and data[1] == 0xFF:
        total = (data[2] << 24) | (data[3] << 16) | (data[4] << 8) | data[5]
        cursor = 6

    items: list[dict] = []
    while cursor < len(data):
        if cursor + 4 >= len(data):
            break
        version = data[cursor]
        cursor += 1
        length = (data[cursor] << 16) | (data[cursor + 1] << 8) | data[cursor + 2]
        cursor += 3

        if cursor + length > len(data):
            break
        name_bytes = [b for b in data[cursor : cursor + length] if b > 0]
        cursor += length
        name = bytes(name_bytes).decode("ascii", errors="ignore")

        if cursor + 4 + 6 + 16 > len(data):
            break
        file_len = (data[cursor] << 24) | (data[cursor + 1] << 16) | (data[cursor + 2] << 8) | data[cursor + 3]
        cursor += 4
        cursor += 6
        signature = "".join(f"{data[cursor + i]:02x}" for i in range(16))
        cursor += 16

        ts = bcdish_filename_to_datetime(name)
        if ts is None:
            continue

        # Downloaded recordings are 16 kHz mono MP3 at ~64 kbps, so duration is
        # well approximated by bytes / 8000. The earlier version-based formulas
        # produced wildly incorrect values for current devices.
        duration = max(file_len / 8000.0, 0.0)

        mode = "room"
        upper_name = name.upper()
        if upper_name.startswith("WHSP") or upper_name.startswith("WIP"):
            mode = "whisper"
        elif upper_name.startswith("CALL"):
            mode = "call"

        items.append(
            {
                "name": name,
                "createDate": ts.strftime("%Y/%m/%d"),
                "createTime": ts.strftime("%H:%M:%S"),
                "length": file_len,
                "duration": duration,
                "version": version,
                "mode": mode,
                "signature": signature,
            }
        )

    seen: dict[str, int] = {}
    for item in items:
        seen[item["signature"]] = seen.get(item["signature"], 0) + 1
    for item in items:
        if seen[item["signature"]] > 1:
            item["signature"] = md5_hex(f'{item["name"]}{item["length"]}')

    if expected_count is not None and len(items) >= expected_count:
        return items
    if total > -1 and len(items) >= total:
        return items
    return items


def send_and_collect(
    dev,
    command: int,
    request_id: int,
    payload: bytes = b"",
    timeout_ms: int = 5000,
    max_reads: int = 32,
) -> list[tuple[int, int, bytes]]:
    request = build_simple_request(command, request_id, payload)
    dev.write(OUT_ENDPOINT, request, timeout=timeout_ms)

    pending = b""
    frames: list[tuple[int, int, bytes]] = []
    empty_reads = 0

    for _ in range(max_reads):
        try:
            data = bytes(dev.read(IN_ENDPOINT, USB_READ_SIZE, timeout=timeout_ms))
        except usb.core.USBTimeoutError:
            empty_reads += 1
            if empty_reads >= 4:
                break
            continue
        empty_reads = 0
        pending += data
        parsed, pending = extract_frames(pending)
        for frame in parsed:
            cmd, req, body = frame
            if req == request_id:
                frames.append(frame)
    return frames


def drain_input(dev, timeout_ms: int = 100) -> None:
    while True:
        try:
            dev.read(IN_ENDPOINT, USB_READ_SIZE, timeout=timeout_ms)
        except usb.core.USBTimeoutError:
            break


def read_raw_response_payload(
    dev,
    command: int,
    request_id: int,
    timeout_ms: int = 5000,
    idle_timeout_ms: int = 250,
) -> bytes:
    request = build_simple_request(command, request_id)
    drain_input(dev)
    dev.write(OUT_ENDPOINT, request, timeout=timeout_ms)

    pending = b""
    started = False
    payload_len = None
    total_needed = None
    deadline = time.time() + (timeout_ms / 1000.0)

    while time.time() < deadline:
        try:
            chunk = bytes(dev.read(IN_ENDPOINT, USB_READ_SIZE, timeout=idle_timeout_ms))
        except usb.core.USBTimeoutError:
            if started:
                break
            continue

        pending += chunk

        if not started:
            header = HEADER + struct.pack(">H", command) + struct.pack(">I", request_id)
            start = pending.find(header)
            if start == -1 or len(pending) - start < 12:
                continue
            payload_len, padding = split_length_field(
                struct.unpack(">I", pending[start + 8 : start + 12])[0]
            )
            # Bounds-check the device-reported payload length the same way
            # parse_frame() does. Without this, a corrupted or malicious
            # length field can cause the loop below to wait indefinitely
            # for an impossible byte count, then fall through to the
            # best-effort return below — silently truncating the payload.
            if payload_len > MAX_PAYLOAD_SIZE:
                raise HiDockProtocolError(
                    f"payload too large: {payload_len} bytes (max {MAX_PAYLOAD_SIZE})"
                )
            pending = pending[start:]
            # Measured from the frame start, now at 0. This used to add
            # `start` too, so any bytes before the frame made it wait for
            # (and return) that many extra bytes.
            total_needed = 12 + payload_len + padding
            started = True

        if total_needed is not None and len(pending) >= total_needed:
            return pending[12 : 12 + payload_len]

    if started and payload_len is not None and len(pending) >= 12:
        available = min(len(pending) - 12, payload_len)
        return pending[12 : 12 + available]
    raise HiDockProtocolError(f"no response payload received for command 0x{command:04x}")


def send_and_stream(
    dev,
    command: int,
    request_id: int,
    payload: bytes,
    expected_length: int,
    timeout_ms: int = 5000,
    max_timeouts: int = 4,
) -> bytes:
    request = build_simple_request(command, request_id, payload)
    dev.write(OUT_ENDPOINT, request, timeout=timeout_ms)

    pending = b""
    chunks: list[bytes] = []
    received = 0
    timeouts = 0

    while True:
        try:
            data = bytes(dev.read(IN_ENDPOINT, USB_READ_SIZE, timeout=timeout_ms))
        except usb.core.USBTimeoutError:
            timeouts += 1
            if received and timeouts >= max_timeouts:
                break
            if timeouts >= max_timeouts:
                raise TimeoutError("timed out waiting for HiDock stream data")
            continue

        timeouts = 0
        pending += data
        frames, pending = extract_frames(pending)
        for cmd, req, body in frames:
            if req != request_id:
                continue
            if cmd != command:
                continue
            if not body:
                if received:
                    return b"".join(chunks)
                continue
            chunks.append(body)
            received += len(body)
            if received >= expected_length:
                return b"".join(chunks)[:expected_length]

    return b"".join(chunks)


def query_file_count(dev, request_id: int = 1, timeout_ms: int = 5000) -> int:
    frames = send_and_collect(dev, CMD_QUERY_FILE_COUNT, request_id, timeout_ms=timeout_ms)
    for cmd, _, payload in frames:
        if cmd == CMD_QUERY_FILE_COUNT and len(payload) >= 4:
            return struct.unpack(">I", payload[:4])[0]
    raise HiDockProtocolError("no file count response received")


def query_file_list(dev, request_id: int = 2, timeout_ms: int = 5000) -> list[dict]:
    """Fetch the device's full recording catalog.

    HiDock firmware behaviour discovered 2026-04-23 via raw USB capture:

    - **P1** packs the entire catalog into one USB transfer with multiple
      frames. One request, one read.

    - **H1** auto-paginates across multiple USB transfers. We send ONE
      ``CMD_QUERY_FILE_LIST`` request; the device returns the first chunk
      (~8KB, up to ~143 records) almost immediately with the original
      request_id, then a few seconds later streams a second frame with
      the remaining records — but the firmware **increments the
      request_id** on that continuation frame (from N to N+1). For 282
      records we observed frame 0 (req=N, 8180b) then frame 1
      (req=N+1, 7900b). Large catalogs may have three or more frames.

    The previous implementation missed this because ``send_and_collect``
    filtered on matching request_id, silently discarding every
    continuation frame. It also sent its own offset-based continuation
    requests which the firmware ignores (they get the same first batch
    back, or nothing), leaving us stuck at ~143 records.

    New approach: send one request, keep reading every frame whose
    command ID is ``CMD_QUERY_FILE_LIST`` until the device goes quiet
    for long enough that we're confident no more frames are coming.
    Sort by request_id to reassemble ordering, then parse.
    """
    # IMPORTANT: don't issue QUERY_FILE_COUNT or QUERY_TIME here.
    # Empirically (2026-04-23) any other command between our two
    # back-to-back QUERY_FILE_LIST writes resets the firmware's
    # "continuation pending" state and we end up with only the first
    # frame. Pull expected_count out of the header payload instead
    # (it's encoded in the first 4 bytes after the 0xFFFF marker).
    expected_count: int | None = None

    # Drain any stale data buffered from a previous aborted transaction
    # so our first read doesn't pick up orphaned continuation bytes
    # without their header. Safe here (before we've sent anything).
    drain_input(dev, timeout_ms=100)

    # H1 catalog protocol (discovered 2026-04-23 via USB capture):
    #   - A single QUERY_FILE_LIST returns one 8180-byte frame with the
    #     header (0xFFFF + total count) + the first-buffer-worth of
    #     records (~143 for modern filename length).
    #   - The firmware ALSO QUEUES the remainder internally. That
    #     queued continuation is only released when the device sees the
    #     next OUT request on the endpoint — and crucially, it is
    #     flushed as the FIRST frame of that next transaction. The
    #     second transaction's own response then follows.
    #   - So to get the full catalog in one shot: send request #1,
    #     drain what comes back (header + batch1); send request #2,
    #     which returns <queued continuation batch2> + <header + batch1
    #     again>. Merge + de-dupe.
    #   - Frame request_ids are firmware-assigned and effectively
    #     random; we collect by cmd, not by rid.
    def _read_all_frames(deadline: float, idle_stop_s: float = 3.0) -> list[bytes]:
        pending_local = b""
        out: list[bytes] = []
        last_data = time.time()
        while time.time() < deadline:
            try:
                chunk = bytes(dev.read(IN_ENDPOINT, USB_READ_SIZE, timeout=500))
            except usb.core.USBTimeoutError:
                if out and (time.time() - last_data) > idle_stop_s:
                    break
                continue
            if not chunk:
                continue
            last_data = time.time()
            pending_local += chunk
            parsed_frames, pending_local = extract_frames(pending_local)
            for cmd, _rid, body in parsed_frames:
                if cmd == CMD_QUERY_FILE_LIST and body:
                    out.append(body)
        return out

    # Peek helper: dedupe frames, reassemble header-first, parse, and return
    # (record_count, declared_total) so the pagination loop knows when it has
    # collected the whole catalog.
    def _peek(frames: list[bytes]) -> tuple[int, int | None]:
        seen_b: set[bytes] = set()
        uniq: list[bytes] = []
        for b in frames:
            if b not in seen_b:
                seen_b.add(b)
                uniq.append(b)
        hidx = next((i for i, b in enumerate(uniq) if len(b) >= 2 and b[0] == 0xFF and b[1] == 0xFF), None)
        if hidx is None:
            return 0, None
        payloads_local = [uniq[hidx]] + [b for i, b in enumerate(uniq) if i != hidx]
        exp = None
        h = payloads_local[0]
        if len(h) >= 6:
            exp = struct.unpack(">I", h[2:6])[0]
        recs = parse_query_file_list_payload(payloads_local, expected_count=exp)
        return len(recs), exp

    # H1 pagination: each QUERY_FILE_LIST request releases the next queued
    # continuation batch (~143 records). A catalog of N records therefore needs
    # ceil(N/143)+1 requests — NOT a fixed two. Loop, sending a fresh request
    # each round, until we've collected the device's DECLARED total (or stop
    # making progress). This is what recovers recordings a two-request read
    # would leave truncated (e.g. 371 records: 286 after 2 requests, all 371
    # after 3).
    total_budget_s = max(min(timeout_ms / 1000.0, 45.0), 20.0)
    deadline_all = time.time() + total_budget_s
    per_request_s = 6.0
    MAX_REQUESTS = 12

    collected: list[bytes] = []
    rid = request_id
    expected_count = None
    for i in range(MAX_REQUESTS):
        req = build_simple_request(CMD_QUERY_FILE_LIST, rid)
        rid += 1
        dev.write(OUT_ENDPOINT, req, timeout=timeout_ms)
        batch = _read_all_frames(min(time.time() + per_request_s, deadline_all), idle_stop_s=2.0)
        before = len(collected)
        collected += batch

        count, exp = _peek(collected)
        if exp is not None:
            expected_count = exp
        if expected_count is not None and count >= expected_count:
            break
        # No new frames this round (and we've done the priming pair) → the
        # device has no more to give; stop rather than spin to the cap.
        if i >= 1 and len(collected) == before:
            break
        if time.time() >= deadline_all:
            break

    # The firmware may still have a continuation queued; CMD_QUERY_TIME clears
    # that pending state so the NEXT command (CMD_TRANSFER for a download)
    # doesn't get the leftover frames prepended and time out.
    try:
        send_and_collect(dev, CMD_QUERY_TIME, rid + 1, timeout_ms=1000, max_reads=4)
    except Exception:
        pass
    drain_input(dev, timeout_ms=150)

    if not collected:
        raise HiDockProtocolError("no file list response received")

    # De-dupe exact-duplicate frames (small catalog = both requests
    # return the same header frame).
    seen: set[bytes] = set()
    unique: list[bytes] = []
    for body in collected:
        if body not in seen:
            seen.add(body)
            unique.append(body)

    # Reassembly: header frame (starts with 0xFFFF + 4-byte total)
    # must go first so the parser finds the record stream. The
    # continuation frames go after, keeping their arrival order.
    header_idx = next(
        (i for i, body in enumerate(unique) if len(body) >= 2 and body[0] == 0xFF and body[1] == 0xFF),
        None,
    )
    if header_idx is None:
        raise HiDockProtocolError(
            f"no header frame in file-list response "
            f"({len(unique)} frame(s), totalling {sum(len(b) for b in unique)} bytes)"
        )
    payloads = [unique[header_idx]] + [b for i, b in enumerate(unique) if i != header_idx]

    # Read the declared total count from the header frame (0xFFFF +
    # 4-byte big-endian count). Used below for the truncation warning
    # and stashed on the function object so cmd_status can read it.
    header = payloads[0]
    if len(header) >= 6:
        expected_count = struct.unpack(">I", header[2:6])[0]
    query_file_list._last_declared_total = expected_count  # type: ignore[attr-defined]

    result = parse_query_file_list_payload(payloads, expected_count=expected_count)

    # Warn only if we truly couldn't get all records. With the new
    # multi-frame collector this should be rare — mainly for catalogs
    # that exceed the firmware's own buffer regardless of pagination.
    if expected_count is not None and len(result) < expected_count:
        missing = expected_count - len(result)
        import sys
        print(
            f"WARNING: Device has {expected_count} recordings but firmware only returned {len(result)}. "
            f"{missing} newest recordings are hidden. Delete old recordings from the device to free space.",
            file=sys.stderr,
        )

    return result


def get_file_metadata(dev, request_id: int = 3, timeout_ms: int = 5000) -> dict | None:
    frames = send_and_collect(dev, 0x0012, request_id, timeout_ms=timeout_ms)
    for _cmd, _req, payload in frames:
        if payload:
            return {"raw": payload.hex(" ")}
    return None


def get_file_block(dev, filename: str, length: int, request_id: int = 4, timeout_ms: int = 5000) -> bytes:
    payload = build_length_name_payload(filename, length)
    return send_and_stream(
        dev,
        CMD_GET_FILE_BLOCK,
        request_id,
        payload,
        expected_length=length,
        timeout_ms=timeout_ms,
    )


def transfer_file_stream(
    dev,
    filename: str,
    total_length: int,
    request_id: int = 6,
    timeout_ms: int = 5000,
) -> bytes:
    out_path = Path("/tmp") / output_name_for(filename)
    written = transfer_file_stream_to_path(
        dev,
        filename,
        total_length=total_length,
        out_path=out_path,
        request_id=request_id,
        timeout_ms=timeout_ms,
    )
    return out_path.read_bytes()[:written]


def transfer_file_stream_to_path(
    dev,
    filename: str,
    total_length: int,
    out_path: Path,
    request_id: int = 6,
    timeout_ms: int = 5000,
    progress=None,
) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + '.downloading')

    # Clear stuck firmware queue state before issuing CMD_TRANSFER.
    # Empirically (2026-05-07): a HiDock H1 with leftover queued state
    # from a previous transaction (a file-list continuation, an aborted
    # transfer, or an earlier transfer that ended uncleanly) will
    # silently swallow the next CMD_TRANSFER request — the read loop
    # times out with zero bytes after 40s. Reproduced on Rec70 (47MB,
    # not corrupt — HiDock's own app downloaded it fine) which had
    # failed three times with three different transfer commands
    # (CMD_TRANSFER, CMD_TRANSFER_FILE_PARTIAL, CMD_GET_FILE_BLOCK)
    # until this warm-up was added; with it, the same file pulled
    # cleanly in 23s on the first try.
    #
    # CMD_QUERY_TIME has a side-effect of resetting the firmware's
    # "continuation pending" state — a property already exploited at
    # the end of query_file_list to avoid breaking the next command.
    # Drain before AND after to mop up any orphaned bytes.
    drain_input(dev, timeout_ms=200)
    try:
        send_and_collect(dev, CMD_QUERY_TIME, request_id - 1, timeout_ms=1000, max_reads=4)
    except Exception:
        # Warm-up is best-effort. If it fails we still try the transfer;
        # most files don't need the warm-up at all.
        pass
    drain_input(dev, timeout_ms=200)

    payload = build_name_only_payload(filename)
    request = build_simple_request(CMD_TRANSFER, request_id, payload)
    dev.write(OUT_ENDPOINT, request, timeout=timeout_ms)

    pending = b""
    received = 0
    timeouts = 0
    started = False
    last_seq = request_id

    try:
        with tmp_path.open("wb") as fh:
            while received < total_length:
                try:
                    data = bytes(dev.read(IN_ENDPOINT, USB_READ_SIZE, timeout=timeout_ms))
                except usb.core.USBTimeoutError:
                    timeouts += 1
                    if timeouts >= 8:
                        # Never promote a partial temp file to the final
                        # path: a truncated MP3 there looks complete to the
                        # transcription pipeline and to download-new (which
                        # would re-request only the partial size and then
                        # mark the file downloaded). Raising lets the
                        # BaseException handler below delete the temp file
                        # and the caller record last_error for a retry.
                        raise TimeoutError(
                            f"transfer stalled after {received} of {total_length} bytes for {filename}"
                        )
                    continue

                timeouts = 0
                pending += data
                frames, pending = extract_frames(pending)
                for cmd, req, body in frames:
                    if cmd != CMD_TRANSFER:
                        continue
                    if not started:
                        if req != request_id:
                            continue
                        started = True
                    else:
                        if req < last_seq:
                            continue
                    last_seq = req
                    if not body:
                        if received:
                            # Empty frame is the device's end-of-transfer
                            # terminator, but we only get here when fewer
                            # than total_length bytes arrived (a complete
                            # transfer returns below). Treat it as a failed
                            # transfer rather than promoting a truncated
                            # file to the final path.
                            raise HiDockProtocolError(
                                f"device ended transfer early: {received} of {total_length} bytes for {filename}"
                            )
                        continue
                    if received + len(body) > total_length:
                        body = body[: total_length - received]
                    fh.write(body)
                    received += len(body)
                    if progress is not None:
                        progress(received, total_length)
                    if received >= total_length:
                        os.replace(str(tmp_path), str(out_path))
                        return received
        os.replace(str(tmp_path), str(out_path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return received


def read_file_partial(
    dev,
    filename: str,
    offset: int,
    length: int,
    request_id: int = 5,
    timeout_ms: int = 5000,
) -> bytes:
    payload = build_offset_length_name_payload(filename, offset, length)
    return send_and_stream(
        dev,
        CMD_TRANSFER_FILE_PARTIAL,
        request_id,
        payload,
        expected_length=length,
        timeout_ms=timeout_ms,
    )


def pull_file_by_partials(
    dev,
    filename: str,
    total_length: int,
    chunk_size: int = 8180,
    request_id_start: int = 5,
    timeout_ms: int = 5000,
) -> bytes:
    parts: list[bytes] = []
    offset = 0
    request_id = request_id_start

    while offset < total_length:
        want = min(chunk_size, total_length - offset)
        chunk = read_file_partial(
            dev,
            filename,
            offset=offset,
            length=want,
            request_id=request_id,
            timeout_ms=timeout_ms,
        )
        if not chunk:
            raise HiDockProtocolError(f"empty chunk at offset {offset} for {filename}")
        parts.append(chunk)
        offset += len(chunk)
        request_id += 1

    data = b"".join(parts)
    return data[:total_length]


def pull_file_by_partials_to_path(
    dev,
    filename: str,
    total_length: int,
    out_path: Path,
    chunk_size: int = 8180,
    request_id_start: int = 5,
    timeout_ms: int = 5000,
    progress_every: int = 20,
    progress=None,
) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    offset = 0
    request_id = request_id_start
    chunk_index = 0

    with out_path.open("wb") as fh:
        while offset < total_length:
            want = min(chunk_size, total_length - offset)
            chunk = read_file_partial(
                dev,
                filename,
                offset=offset,
                length=want,
                request_id=request_id,
                timeout_ms=timeout_ms,
            )
            if not chunk:
                raise HiDockProtocolError(f"empty chunk at offset {offset} for {filename}")
            fh.write(chunk)
            offset += len(chunk)
            request_id += 1
            chunk_index += 1
            if progress is not None:
                progress(offset, total_length)
            elif chunk_index == 1 or chunk_index % progress_every == 0 or offset >= total_length:
                print(f"{offset}/{total_length}")

    return offset


def _enrich_usb_error(error_str: str, product_id: int | None = None) -> str:
    """If a USB access error occurs, try to identify which process holds the device."""
    owner = detect_usb_owner(product_id)
    if owner:
        return f"{error_str} — device held by {owner}"
    # On macOS, "Access denied" with no ioreg owner often means WebUSB (Chrome/Edge)
    if "Access denied" in error_str or "Errno 13" in error_str:
        return f"{error_str} — another app (possibly a browser with WebUSB) may have the device open"
    return error_str


def probe_device(timeout_ms: int = 2000) -> dict:
    try:
        dev = find_device()
    except FileNotFoundError:
        owner = detect_usb_owner()
        error = "HiDock device not found"
        if owner:
            error += f" — device held by {owner}"
        return {"connected": False, "available": False, "error": error}

    try:
        interface_number = prepare_device(dev)
    except usb.core.USBError as exc:
        return {"connected": False, "available": True, "error": _enrich_usb_error(str(exc))}

    try:
        items = query_file_list(dev, request_id=2, timeout_ms=timeout_ms)
        return {"connected": True, "available": True, "file_count": len(items)}
    except Exception as exc:
        return {"connected": False, "available": True, "error": str(exc)}
    finally:
        release_device(dev, interface_number)


def clock_offset_seconds(output_path: Path) -> float:
    """Seconds the recorder's clock was ahead when it named this recording.

    Read from `clock_offset_seconds` in the `<stem>_recording_time.json`
    sidecar beside the audio (0 if absent). The HiDock keeps local time with
    no time zone, so after the clocks change it names recordings an hour out
    until its clock is set again.
    """
    sidecar = output_path.with_name(f"{output_path.stem}_recording_time.json")
    try:
        offset = json.loads(sidecar.read_text()).get("clock_offset_seconds", 0)
        return float(offset or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0


def with_clock_offset(item: dict, output_path: Path) -> dict:
    """Shift an item's createDate/createTime back by its recorded clock offset."""
    offset = clock_offset_seconds(output_path)
    if not offset:
        return item
    try:
        stamped = datetime.strptime(f'{item["createDate"]} {item["createTime"]}', "%Y/%m/%d %H:%M:%S")
    except (KeyError, ValueError):
        return item
    corrected = stamped - timedelta(seconds=offset)
    return {
        **item,
        "createDate": corrected.strftime("%Y/%m/%d"),
        "createTime": corrected.strftime("%H:%M:%S"),
        "clockOffsetSeconds": offset,
    }


def build_recording_status_items(recordings: list[dict], state: dict, output_dir: Path, product_id: int | None = None) -> list[dict]:
    downloads = state.get("downloads", {})
    items: list[dict] = []
    seen_names: set[str] = set()
    for recording in recordings:
        name = recording["name"]
        seen_names.add(name)
        stored = downloads.get(name, {})
        stored_path = Path(stored["output_path"]) if "output_path" in stored else None
        expected_path = output_path_for(name, output_dir)
        # Prefer the stored path if it exists, otherwise check the current output dir
        if stored_path and stored_path.exists():
            output_path = stored_path
        elif expected_path.exists():
            output_path = expected_path
        else:
            output_path = stored_path or expected_path
        local_exists = output_path.exists()
        downloaded = bool(stored.get("downloaded"))
        status = "downloaded" if downloaded else "on_device"
        if stored.get("last_error") and not downloaded:
            status = "failed"
        duration = recording.get("duration", 0.0)
        # When the file exists locally, prefer filesystem truth for
        # length and duration over the device's catalog numbers.
        # Rationale: the user may have trimmed the local file in-place
        # (Mac app's Trim action), producing a shorter file than the
        # device still reports. Without this override the UI flips back
        # to the device-reported (pre-trim) size and duration on every
        # refresh, confusing the user. Duration from mutagen is
        # frame-accurate; size is the filesystem byte count.
        length_for_display = recording.get("length", 0)
        # `duration_estimated` flips false the moment we successfully
        # read the duration from the local MP3 via mutagen. The flag
        # rides through to the desktop UI so the column can show "~"
        # for any value that is still a `bytes / 8000` guess — useful
        # when the file is downloaded but the metadata read failed
        # (e.g. mutagen missing from the venv, which is the bug that
        # made every P1 recording show ~50% over its real length).
        duration_estimated = True
        if local_exists:
            try:
                local_size = output_path.stat().st_size
                if local_size > 0:
                    length_for_display = local_size
            except OSError as exc:
                _log_warn(f"length stat failed for {output_path}: {exc}")
            try:
                from mutagen.mp3 import MP3
                audio = MP3(str(output_path))
                duration = audio.info.length
                duration_estimated = False
            except ImportError as exc:
                # Hard dependency missing — don't swallow it. Previously
                # this `except Exception: pass` kept the bad estimate
                # silently. Log loudly so the next time a venv is missing
                # mutagen it's obvious in the desktop log.
                _log_warn(
                    f"mutagen unavailable; duration for {output_path.name} "
                    f"is the size/8000 estimate, not the real value ({exc})"
                )
            except Exception as exc:
                _log_warn(f"mutagen read failed for {output_path}: {exc}")
        # Derive the "trimmed" flag two ways:
        #   1. Explicit: state.json has `trimmed: true` from a Mac-app
        #      Trim that ran after the mark-trimmed feature shipped.
        #   2. Inferred: the local file is meaningfully smaller than the
        #      device-reported length. Catches files trimmed BEFORE
        #      mark-trimmed existed — without this, every historical
        #      trim shows no scissors icon. 5% slack absorbs ID3 / minor
        #      tag-rewrite differences from non-trim post-processing.
        device_length = recording.get("length", 0) or 0
        size_inferred_trim = (
            local_exists
            and device_length > 0
            and length_for_display > 0
            and length_for_display < device_length * 0.95
        )
        trimmed_flag = bool(stored.get("trimmed")) or size_inferred_trim
        items.append(
            {
                **recording,
                "length": length_for_display,
                # Authoritative device-catalog byte count. `length` above is
                # a *display* value that prefers the local file's size (trim
                # support) — a transfer must never use it as the expected
                # length, or a partial local file caps the re-download at
                # the partial size and gets marked complete.
                "deviceLength": device_length,
                "duration": duration,
                "durationEstimated": duration_estimated,
                "outputPath": str(output_path),
                "outputName": output_name_for(name),
                "downloaded": downloaded,
                "localExists": local_exists,
                "downloadedAt": stored.get("downloaded_at"),
                "lastError": stored.get("last_error"),
                "status": status,
                "humanLength": human_size(length_for_display),
                "trimmed": trimmed_flag,
                "removed": bool(stored.get("removed")),
            }
        )
        items[-1] = with_clock_offset(items[-1], output_path)

    for name, stored in downloads.items():
        if name in seen_names:
            continue
        # Skip orphan records that don't belong to this device
        stored_pid = stored.get("product_id")
        if product_id is not None and stored_pid != product_id:
            continue
        stored_path = Path(stored["output_path"]) if "output_path" in stored else None
        expected_path = output_path_for(name, output_dir)
        if stored_path and stored_path.exists():
            output_path = stored_path
        elif expected_path.exists():
            output_path = expected_path
        else:
            output_path = stored_path or expected_path
        local_exists = output_path.exists()
        length = int(stored.get("length", 0))
        duration = 0.0
        duration_estimated = True
        if local_exists:
            try:
                from mutagen.mp3 import MP3
                audio = MP3(str(output_path))
                duration = audio.info.length
                duration_estimated = False
            except ImportError as exc:
                _log_warn(
                    f"mutagen unavailable; orphan duration for {output_path.name} "
                    f"falling back to size/8000 estimate ({exc})"
                )
                duration = max(length / 8000.0, 0.0)
            except Exception as exc:
                _log_warn(f"mutagen read failed for orphan {output_path}: {exc}")
                duration = max(length / 8000.0, 0.0)
        ts = bcdish_filename_to_datetime(name)
        items.append(
            {
                "name": name,
                "createDate": ts.strftime("%Y/%m/%d") if ts else "",
                "createTime": ts.strftime("%H:%M:%S") if ts else "",
                "length": length,
                "deviceLength": length,
                "duration": duration,
                "durationEstimated": duration_estimated,
                "version": 0,
                "mode": "unknown",
                "signature": stored.get("signature", md5_hex(name)),
                "outputPath": str(output_path),
                "outputName": output_name_for(name),
                "downloaded": bool(stored.get("downloaded")),
                "localExists": local_exists,
                "downloadedAt": stored.get("downloaded_at"),
                "lastError": stored.get("last_error"),
                "status": "downloaded" if bool(stored.get("downloaded")) else "missing_local",
                "humanLength": human_size(length),
                "trimmed": bool(stored.get("trimmed")),
                "removed": bool(stored.get("removed")),
            }
        )
        items[-1] = with_clock_offset(items[-1], output_path)
    items.sort(key=lambda item: f'{item["createDate"]} {item["createTime"]}', reverse=True)
    return items


def cached_status_payload(
    config_path: Path = DEFAULT_CONFIG_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
    product_id: int | None = None,
) -> dict:
    """Return what `status_payload` returns, without touching USB.

    Reads the cached catalog from state.json and enriches it with
    local download/transcription metadata. `connected` is always
    False — we haven't verified the device is live; the desktop
    client can use this for instant startup paint and then do the
    real USB probe asynchronously to update.
    """
    config = load_config(config_path)
    output_dir = resolved_output_dir(config)
    state = load_state(state_path)
    cache_key = str(product_id) if product_id else "default"
    cached_recs = state.get("catalogs", {}).get(cache_key, {}).get("recordings", [])
    return {
        "connected": False,
        "outputDir": str(output_dir),
        "statePath": str(state_path.resolve()),
        "configPath": str(config_path.resolve()),
        "recordings": build_recording_status_items(
            cached_recs, state, output_dir, product_id=product_id
        ),
        "cached": True,
    }


def sync_device_clock(dev, request_id: int = 90) -> dict | None:
    """Set the HiDock's clock to the Mac's local time when it has drifted.

    The device stamps each recording's file name with its own wall-clock
    time and nothing ever set it, so after the clocks went back (BST -> GMT,
    25 Oct 2026) every recording was named an hour late and matched the wrong
    calendar meeting. The device has no time zone: it keeps local time, so it
    needs correcting at each change. Best-effort; never raises.
    Returns {device, mac, drift_s, corrected} or None if the clock can't be read.
    """
    try:
        frames = send_and_collect(dev, CMD_QUERY_TIME, request_id, timeout_ms=1000, max_reads=4)
        body = next((b for c, _r, b in frames if c == CMD_QUERY_TIME and len(b) >= 7), None)
        if body is None:
            return None
        device_text = body[:7].hex()
        device_time = datetime.strptime(device_text, "%Y%m%d%H%M%S")
        now = datetime.now()
        drift = round((device_time - now).total_seconds())
        info = {"device": device_time.isoformat(), "mac": now.replace(microsecond=0).isoformat(),
                "drift_s": drift, "corrected": False}
        if abs(drift) > CLOCK_SYNC_THRESHOLD_S:
            stamp = bytes.fromhex(datetime.now().strftime("%Y%m%d%H%M%S"))
            reply = send_and_collect(dev, CMD_SET_TIME, request_id + 1, payload=stamp, timeout_ms=1000, max_reads=4)
            info["corrected"] = any(c == CMD_SET_TIME and b[:1] == b"\x00" for c, _r, b in reply)
        return info
    except Exception:
        return None


def status_payload(timeout_ms: int = 5000, config_path: Path = DEFAULT_CONFIG_PATH, state_path: Path = DEFAULT_STATE_PATH, product_id: int | None = None) -> dict:
    config = load_config(config_path)
    output_dir = resolved_output_dir(config)
    state = load_state(state_path)
    payload = {
        "connected": False,
        "outputDir": str(output_dir),
        "statePath": str(state_path.resolve()),
        "configPath": str(config_path.resolve()),
        "recordings": [],
    }

    try:
        dev = find_device(product_id=product_id)
    except FileNotFoundError:
        owner = detect_usb_owner(product_id)
        error = "HiDock device not found"
        if owner:
            error += f" — device held by {owner}"
        payload["error"] = error
        # Use cached catalog so recordings persist when device is disconnected
        cache_key = str(product_id) if product_id else "default"
        cached_recs = state.get("catalogs", {}).get(cache_key, {}).get("recordings", [])
        payload["recordings"] = build_recording_status_items(cached_recs, state, output_dir, product_id=product_id)
        return payload

    try:
        interface_number = prepare_device(dev)
    except usb.core.USBError as exc:
        payload["error"] = _enrich_usb_error(str(exc), product_id)
        cache_key = str(product_id) if product_id else "default"
        cached_recs = state.get("catalogs", {}).get(cache_key, {}).get("recordings", [])
        payload["recordings"] = build_recording_status_items(cached_recs, state, output_dir, product_id=product_id)
        # The device was found but couldn't be opened (busy / held by another
        # process) — connected:false here is NOT an authoritative disconnect, so
        # flag it cached so the client doesn't reset its Connected baseline.
        payload["cached"] = True
        return payload

    try:
        # Previously we called query_file_count here as a cache-fast-path
        # optimisation, but it consumed firmware state in a way that
        # prevented query_file_list from picking up the full catalog on
        # the H1. Now we always do a full query_file_list and derive
        # the declared total from its header frame.
        cache_key = str(product_id) if product_id else "default"

        recordings = query_file_list(dev, request_id=2, timeout_ms=timeout_ms)
        declared = getattr(query_file_list, "_last_declared_total", None)

        # Self-heal a partial read: the firmware can return fewer frames than it
        # holds under load (esp. while the device is actively recording), and it
        # drops the NEWEST first. When the device declares more than it returned,
        # re-read a few times and keep the most complete result — this recovers
        # the newest recordings without needing the device to be idle.
        MAX_LIST_ATTEMPTS = 3
        attempt = 1
        while declared is not None and len(recordings) < declared and attempt < MAX_LIST_ATTEMPTS:
            attempt += 1
            time.sleep(0.15)   # brief settle so the firmware can refill its buffer
            try:
                retry = query_file_list(dev, request_id=2 + attempt, timeout_ms=timeout_ms)
            except Exception as retry_exc:
                print(f"file-list retry {attempt} failed: {retry_exc}", file=sys.stderr, flush=True)
                break
            retry_declared = getattr(query_file_list, "_last_declared_total", None)
            if len(retry) > len(recordings):
                recordings = retry          # keep the most complete read
            if retry_declared is not None:
                declared = retry_declared
        if attempt > 1:
            print(f"file-list: read {len(recordings)}/{declared} after {attempt} attempt(s)", file=sys.stderr, flush=True)

        # Keep the device's clock (which names its recordings) on Mac time.
        clock = sync_device_clock(dev)
        if clock is not None:
            payload["clock"] = clock
            if clock["corrected"]:
                print(f"device clock was {clock['drift_s']:+d}s off; set to Mac time", file=sys.stderr, flush=True)

        # Persist the catalog under the cross-process lock. The USB read above
        # can take tens of seconds, during which a concurrent download process
        # may have recorded new `downloaded` entries — so re-load state HERE
        # (not the copy from function entry) and mutate that, otherwise this
        # save would clobber the download's record and re-trigger
        # auto-download on the next cycle.
        with state_lock(state_path):
            state = load_state(state_path)
            catalogs = state.get("catalogs", {})
            prev_recs = catalogs.get(cache_key, {}).get("recordings", [])

            # Don't let a PARTIAL read evict recordings we've already seen
            # (see merge_partial_catalog).
            recordings = merge_partial_catalog(recordings, declared, prev_recs)

            # Cache the (merged) catalog for next time
            catalogs[cache_key] = {"recordings": recordings}
            state["catalogs"] = catalogs
            save_state(state, state_path)

        payload["connected"] = True
        payload["recordings"] = build_recording_status_items(recordings, state, output_dir, product_id=product_id)

        # Storage stats — the HiDock USB protocol we've implemented doesn't
        # expose a 'free space' query, so we derive usage from summed file
        # sizes. If the firmware truncated the list, the sum is a minimum
        # bound — we flag that to the client.
        total_bytes = sum(int(r.get("length", 0)) for r in recordings)
        # query_file_list sets a module-level hint on the function
        # object when it detects a declared-count > returned-count
        # scenario, so we can surface truncation accurately.
        declared = getattr(query_file_list, "_last_declared_total", None)
        truncated = declared is not None and declared > len(recordings)
        payload["storage"] = {
            "totalFiles": declared if declared is not None else len(recordings),
            "returnedFiles": len(recordings),
            "totalBytesReturned": total_bytes,
            "truncated": truncated,
        }

        if truncated:
            missing = declared - len(recordings)
            payload["warning"] = (
                f"{missing} newest recordings are hidden due to device firmware limits. "
                f"Delete old recordings from the device to see them all."
            )
    except Exception as exc:
        payload["error"] = f"Failed to query device: {exc}"
        # Fall back to the cached catalog so the desktop UI can still
        # show rows the user has already downloaded/transcribed. Covers
        # the timeout kill, protocol errors after prepare_device
        # succeeded, JSON decode failures, etc. The two earlier error
        # paths (FileNotFoundError, USBError on prepare_device) already
        # did this; this closes the gap for everything in between.
        #
        # The device was present (find_device + prepare_device succeeded) — the
        # live read just didn't complete (e.g. timeout). connected:false here is
        # NOT an authoritative disconnect, so flag it cached so the client keeps
        # its Connected baseline instead of treating the next live probe as a
        # fresh connect (the flapping that re-fired auto-download).
        payload["cached"] = True
        cache_key = str(product_id) if product_id else "default"
        cached_recs = state.get("catalogs", {}).get(cache_key, {}).get("recordings", [])
        if cached_recs:
            payload["recordings"] = build_recording_status_items(cached_recs, state, output_dir, product_id=product_id)
    finally:
        release_device(dev, interface_number)
    return payload


def download_one(
    filename: str,
    length: int | None = None,
    output_dir: Path | None = None,
    timeout_ms: int = 5000,
    config_path: Path = DEFAULT_CONFIG_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
    product_id: int | None = None,
) -> dict:
    config = load_config(config_path)
    if output_dir is None:
        output_dir = resolved_output_dir(config)
    else:
        output_dir = output_dir.expanduser().resolve()

    global _active_dev, _active_intf
    dev = find_device(product_id=product_id)
    interface_number = prepare_device(dev)
    _active_dev = dev
    _active_intf = interface_number
    try:
        if length is None:
            recordings = query_file_list(dev, request_id=2, timeout_ms=timeout_ms)
            match = next((item for item in recordings if item["name"] == filename), None)
            if match is None:
                raise HiDockProtocolError(f"recording not found on device: {filename}")
            length = int(match["length"])
            signature = match["signature"]
        else:
            signature = None

        out_path = output_path_for(filename, output_dir)

        def _progress(received, total):
            pct = int(received * 100 / total) if total else 0
            print(f"PROGRESS:{received}:{total}:{pct}", file=sys.stderr, flush=True)

        written = transfer_file_stream_to_path(
            dev,
            filename,
            total_length=length,
            out_path=out_path,
            request_id=0x100,
            timeout_ms=timeout_ms,
            progress=_progress,
        )
    except Exception as exc:
        # Take the lock and re-load state only now (the transfer above can run
        # for minutes) so a concurrent status/download process's records
        # survive this save.
        with state_lock(state_path):
            state = load_state(state_path)
            downloads = state["downloads"]
            error_record = {
                **downloads.get(filename, {}),
                "downloaded": False,
                "last_error": str(exc),
                "output_path": str(output_path_for(filename, output_dir)),
                "updated_at": utc_now_iso(),
            }
            if product_id is not None:
                error_record["product_id"] = product_id
            downloads[filename] = error_record
            save_state(state, state_path)
        raise
    finally:
        release_device(dev, interface_number)
        _active_dev = None
        _active_intf = None

    # Same pattern as the error path: lock + fresh load right before saving,
    # never across the (long) transfer itself.
    with state_lock(state_path):
        state = load_state(state_path)
        downloads = state["downloads"]
        record = {
            **downloads.get(filename, {}),
            "downloaded": written == length,
            "downloaded_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "output_path": str(out_path),
            "length": length,
            "last_error": None,
        }
        if product_id is not None:
            record["product_id"] = product_id
        if signature is not None:
            record["signature"] = signature
        downloads[filename] = record
        save_state(state, state_path)
    return {
        "filename": filename,
        "written": written,
        "expectedLength": length,
        "outputPath": str(out_path),
        "downloaded": written == length,
    }


def merge_partial_catalog(
    live: list[dict],
    declared: int | None,
    prev: list[dict],
) -> list[dict]:
    """Union a possibly-truncated live file-list read with the cached catalog.

    The H1 firmware truncates its file list under load (and especially while the
    device is actively recording), returning fewer recordings than it actually
    holds — and it drops the NEWEST first. A plain overwrite of the cache would
    then make the newest recordings vanish from the catalog and from
    download-new, even though they're still physically on the device.

    So when the read looks partial — the device *declares* more than it returned
    (``declared > len(live)``), or we simply got fewer than we had cached — keep
    the cached recordings the live read omitted (matched by name; the live entry
    wins for any name present in both). A genuinely-complete read
    (``declared == len(live)``) is authoritative and is allowed to shrink, so
    real on-device deletions still propagate.
    """
    returned = len(live)
    if declared is not None:
        # Authoritative count from the device header: partial iff it returned
        # fewer than it declared. A complete read (declared == returned) is
        # trusted and may shrink (real deletions propagate).
        likely_partial = declared > returned
    else:
        # No declared count to compare against — fall back to "we got fewer
        # than we had cached" as a partial-read signal.
        likely_partial = returned < len(prev)
    if not (likely_partial and prev):
        return live
    live_names = {r.get("name") for r in live}
    extras = [r for r in prev if r.get("name") not in live_names]
    return live + extras if extras else live


def download_new(
    timeout_ms: int = 5000,
    config_path: Path = DEFAULT_CONFIG_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
    product_id: int | None = None,
) -> dict:
    status = status_payload(timeout_ms=timeout_ms, config_path=config_path, state_path=state_path, product_id=product_id)
    if not status["connected"]:
        return {
            "connected": False,
            "outputDir": status["outputDir"],
            "downloaded": [],
            "skipped": [],
            "errors": [],
            "error": status.get("error"),
        }

    downloaded: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    for item in status["recordings"]:
        if item["downloaded"]:
            skipped.append({"filename": item["name"], "reason": "already_downloaded"})
            continue
        if item.get("removed"):
            # User deleted the local copy via the Mac app's Remove. Don't
            # silently re-pull it on the next auto-download cycle —
            # they'll have to explicitly Unremove first.
            skipped.append({"filename": item["name"], "reason": "user_removed"})
            continue
        # Emit a per-file marker on stderr so the Mac app can paint the
        # currently-downloading row as "Downloading" (yellow) instead of
        # leaving every not-yet-downloaded row stuck on "On device" until
        # the whole batch finishes. PROGRESS lines on the same channel
        # cover transfer percent; FILE_START / FILE_DONE bracket the file.
        print(f"FILE_START:{item['name']}", file=sys.stderr, flush=True)
        try:
            result = download_one(
                item["name"],
                # item["length"] is the display value and reflects the local
                # file's size when one exists (trim support) — using it here
                # would truncate a re-download to a partial file's size and
                # then mark it complete. deviceLength is the device catalog
                # value; None makes download_one re-query the device.
                length=item.get("deviceLength") or None,
                output_dir=Path(status["outputDir"]),
                timeout_ms=timeout_ms,
                config_path=config_path,
                state_path=state_path,
                product_id=product_id,
            )
            downloaded.append(result)
        except Exception as exc:
            # Resilience: one bad file (transient USB error, a recording the
            # device is still finalising, etc.) must NOT abort the whole batch
            # and leave every later recording un-downloaded. Record it and move
            # on — the next auto-download cycle retries it.
            print(f"download-new: failed for {item['name']}: {exc}", file=sys.stderr, flush=True)
            errors.append({"filename": item["name"], "error": str(exc)})
        finally:
            print(f"FILE_DONE:{item['name']}", file=sys.stderr, flush=True)

    return {
        "connected": True,
        "outputDir": status["outputDir"],
        "downloaded": downloaded,
        "skipped": skipped,
        "errors": errors,
    }


def pull_file(filename: str, out_dir: Path, request_id: int = 1, timeout_ms: int = 5000) -> Path:
    dev = find_device()
    interface_number = prepare_device(dev)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / output_name_for(filename)

    request = build_transfer_request(request_id, filename)
    dev.write(OUT_ENDPOINT, request, timeout=timeout_ms)

    written = 0
    empty_reads = 0
    pending = b""

    with out_path.open("wb") as fh:
        while True:
            try:
                data = bytes(dev.read(IN_ENDPOINT, USB_READ_SIZE, timeout=timeout_ms))
            except usb.core.USBTimeoutError:
                empty_reads += 1
                if written and empty_reads >= MAX_EMPTY_READS:
                    break
                if empty_reads >= MAX_EMPTY_READS:
                    raise TimeoutError("timed out waiting for HiDock transfer data")
                continue

            empty_reads = 0
            pending += data
            frames, pending = extract_frames(pending)

            for cmd, req_id, payload in frames:
                if cmd != CMD_TRANSFER:
                    continue
                if req_id != request_id:
                    continue
                if not payload:
                    if written:
                        break
                    continue

                fh.write(payload)
                written += len(payload)

                # Current captures show framed chunks containing MP3 data.
                # Stop after the stream goes silent; do not try to trim yet.
                if written and not looks_like_mp3(payload) and len(payload) < 1024:
                    break

    release_device(dev, interface_number)
    if written == 0:
        raise HiDockProtocolError(f"no transfer payload received for {filename}")
    return out_path


# ── Volume (mass-storage) support ──────────────────────────────────────────────

VOLUME_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".wma"}

# Overridable for tests (a tmp dir can stand in for /Volumes).
VOLUMES_ROOT = Path("/Volumes")


def _find_volumes() -> list[Path]:
    """Return mount points of removable/external volumes."""
    volumes_root = VOLUMES_ROOT
    if not volumes_root.exists():
        return []
    mounts = []
    for entry in volumes_root.iterdir():
        if entry.is_dir() and not entry.is_symlink() and entry.name != "Macintosh HD":
            mounts.append(entry)
    return sorted(mounts, key=lambda p: p.name)


def _safe_resolve(base: Path, user_path: str | None) -> Path:
    """Resolve a user-supplied subpath within a base directory safely.

    Raises ValueError if the resolved path escapes the base directory.
    """
    if user_path is None:
        return base
    # Reject obvious traversal attempts
    if ".." in user_path:
        raise ValueError(f"Path traversal detected in: {user_path}")
    resolved = (base / user_path).resolve()
    if not resolved.is_relative_to(base.resolve()):
        raise ValueError(f"Path escapes base directory: {user_path}")
    return resolved


def _is_safe_volume_relpath(name: str) -> bool:
    """Validate a volume file identifier: a basename or a relative subpath.

    Unlike HiDock device names (SAFE_FILENAME_RE), volume filenames may
    contain spaces/parentheses; we only reject traversal shapes. Forward
    slashes ARE allowed — volume_status names duplicated basenames by their
    scan-root-relative path (e.g. FOLDER01/REC0001.wav) and the app passes
    that back verbatim.
    """
    if not name or "\\" in name or name.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in name.split("/"))


def _volume_output_name(relpath: str, basename_is_unique: bool) -> str:
    """Local output filename for a volume file.

    Unique basenames keep the plain basename — matching historical behaviour,
    so existing users' already-imported files keep their paths. When the same
    basename appears in more than one subdirectory of the scan root, flatten
    the relpath into the filename (FOLDER01/REC0001.wav -> FOLDER01_REC0001.wav)
    so both files survive instead of the second import silently overwriting
    the first.
    """
    if basename_is_unique:
        return relpath.rsplit("/", 1)[-1]
    return relpath.replace("/", "_")


def _volume_scan_index(mount: Path, subpath: str | None) -> tuple[Path, list[Path], dict[Path, str], dict[str, int]]:
    """Scan a volume and return (scan_root, files, relpath-per-file,
    basename occurrence counts). The relpath (POSIX separators, relative to
    the scan root) is the stable per-file identity used for state keys."""
    scan_root = _safe_resolve(mount, subpath)
    files = _scan_audio_files(mount, subpath)
    relpaths: dict[Path, str] = {}
    basename_counts: dict[str, int] = {}
    for path in files:
        try:
            rel = path.relative_to(scan_root).as_posix()
        except ValueError:
            rel = path.name
        relpaths[path] = rel
        basename_counts[path.name] = basename_counts.get(path.name, 0) + 1
    return scan_root, files, relpaths, basename_counts


def _scan_audio_files(mount_point: Path, subpath: str | None = None) -> list[Path]:
    """Return all audio files under a volume mount point."""
    scan_root = _safe_resolve(mount_point, subpath)
    if not scan_root.is_dir():
        return []
    files = []
    for entry in scan_root.rglob("*"):
        if entry.is_file() and entry.suffix.lower() in VOLUME_AUDIO_EXTENSIONS:
            files.append(entry)

    def _mtime(p: Path) -> float:
        # A file can vanish between rglob and stat (volume ejected mid-scan);
        # don't let one missing file turn the whole scan into a traceback.
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    return sorted(files, key=_mtime, reverse=True)


def _audio_file_metadata(audio_path: Path) -> dict:
    """Build a recording-like metadata dict from a filesystem audio file."""
    stat = audio_path.stat()
    # Local time, not UTC: these feed createDate/createTime strings shown
    # verbatim in the app, and UTC shifts recordings by the timezone offset
    # (a late-night recording even lands on the wrong day). Same fix as
    # plaud_client._date_parts.
    mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).astimezone()

    duration = stat.st_size / 16000.0  # rough estimate
    duration_estimated = True
    try:
        from mutagen import File as MutagenFile
        mf = MutagenFile(str(audio_path))
        if mf and mf.info:
            duration = mf.info.length
            duration_estimated = False
    except ImportError as exc:
        _log_warn(
            f"mutagen unavailable; volume duration for {audio_path.name} "
            f"falling back to size/16000 estimate ({exc})"
        )
    except Exception as exc:
        _log_warn(f"mutagen read failed for volume file {audio_path}: {exc}")

    return {
        "name": audio_path.name,
        "createDate": mtime.strftime("%Y/%m/%d"),
        "createTime": mtime.strftime("%H:%M:%S"),
        "length": stat.st_size,
        "duration": round(duration, 1),
        "durationEstimated": duration_estimated,
        "version": 0,
        "mode": "external",
        "signature": md5_hex(f"{audio_path.name}:{stat.st_size}:{int(stat.st_mtime)}"),
    }


def scan_volumes() -> dict:
    """Enumerate mounted volumes and count audio files on each."""
    results = []
    for mount in _find_volumes():
        audio_files = _scan_audio_files(mount)
        if not audio_files:
            continue
        total_size = sum(f.stat().st_size for f in audio_files)
        extensions = sorted({f.suffix.lower() for f in audio_files})
        results.append({
            "volumeName": mount.name,
            "mountPoint": str(mount),
            "audioFileCount": len(audio_files),
            "totalSizeBytes": total_size,
            "audioExtensions": extensions,
        })
    return {"volumes": results}


def volume_status(
    volume_name: str,
    subpath: str | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
) -> dict:
    """Return recording status for a mounted volume (same shape as HiDock status)."""
    config = load_config(config_path)
    output_dir = resolved_output_dir(config)
    state = load_state(state_path)
    downloads = state.get("downloads", {})

    mount = VOLUMES_ROOT / volume_name
    connected = mount.is_dir()

    payload = {
        "connected": connected,
        "outputDir": str(output_dir),
        "statePath": str(state_path.resolve()),
        "configPath": str(config_path.resolve()),
        "recordings": [],
    }

    if not connected:
        payload["error"] = f"Volume '{volume_name}' is not mounted"
        return payload

    _scan_root, audio_files, relpaths, basename_counts = _volume_scan_index(mount, subpath)
    items: list[dict] = []
    seen_names: set[str] = set()

    for audio_path in audio_files:
        meta = _audio_file_metadata(audio_path)
        basename = meta["name"]
        relpath = relpaths[audio_path]
        unique = basename_counts.get(basename, 1) == 1
        # State identity is the path relative to the scan root, NOT the
        # basename: FOLDER01/REC0001.wav and FOLDER02/REC0001.wav are
        # different recordings and must not share one state record (the old
        # basename keying made the second import silently overwrite the
        # first while both rows showed downloaded).
        state_key = f"vol:{volume_name}/{relpath}"
        legacy_key = f"vol:{volume_name}/{basename}"
        seen_names.add(state_key)
        stored = downloads.get(state_key)
        if stored is None and relpath != basename and unique and legacy_key in downloads:
            # Read-time migration: older releases keyed subdirectory files by
            # basename only. Honor the legacy record when the basename is
            # unambiguous in this scan, so existing users' imported files
            # don't all flip back to not-downloaded. (Ambiguous basenames get
            # a fresh record — we can't tell which file the legacy key meant.)
            stored = downloads[legacy_key]
            seen_names.add(legacy_key)  # suppress the ghost "state-only" row below
        stored = stored or {}
        output_name = _volume_output_name(relpath, unique)
        output_path = Path(stored["output_path"]) if "output_path" in stored else output_dir / output_name
        local_exists = output_path.exists()
        downloaded = bool(stored.get("downloaded"))
        status = "downloaded" if downloaded else "on_device"
        if stored.get("last_error") and not downloaded:
            status = "failed"

        items.append({
            **meta,
            # `name` is what the app displays AND passes back to
            # volume-import / mark commands. Keep the plain basename when it
            # is unique (least-breaking); use the relpath when duplicated so
            # the round-trip identifies exactly one file. sourceRelpath
            # always carries the relpath for clients that want it.
            "name": basename if unique else relpath,
            "sourceRelpath": relpath,
            "sourcePath": str(audio_path),
            "outputPath": str(output_path),
            "outputName": output_name,
            "downloaded": downloaded,
            "localExists": local_exists,
            "downloadedAt": stored.get("downloaded_at"),
            "lastError": stored.get("last_error"),
            "status": status,
            "humanLength": human_size(meta["length"]),
            "trimmed": bool(stored.get("trimmed")),
            "removed": bool(stored.get("removed")),
        })

    # Include state-only entries for files no longer on the volume
    for state_key, stored in downloads.items():
        if not state_key.startswith(f"vol:{volume_name}/"):
            continue
        if state_key in seen_names:
            continue
        output_path = Path(stored["output_path"]) if "output_path" in stored else None
        local_exists = output_path.exists() if output_path else False
        items.append({
            "name": state_key.split("/", 1)[1],
            "createDate": "",
            "createTime": "",
            "length": stored.get("length", 0),
            "duration": 0,
            "durationEstimated": True,
            "version": 0,
            "mode": "external",
            "signature": stored.get("signature", ""),
            "sourceRelpath": state_key.split("/", 1)[1],
            "sourcePath": "",
            "outputPath": str(output_path) if output_path else "",
            "outputName": state_key.split("/", 1)[1],
            "downloaded": bool(stored.get("downloaded")),
            "localExists": local_exists,
            "downloadedAt": stored.get("downloaded_at"),
            "lastError": stored.get("last_error"),
            "status": "downloaded" if stored.get("downloaded") else "missing_local",
            "humanLength": human_size(stored.get("length", 0)),
            "trimmed": bool(stored.get("trimmed")),
            "removed": bool(stored.get("removed")),
        })

    items.sort(key=lambda item: f'{item["createDate"]} {item["createTime"]}', reverse=True)
    payload["recordings"] = items
    return payload


def volume_import_one(
    filename: str,
    volume_name: str,
    subpath: str | None = None,
    output_dir: Path | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
    source_relpath: str | None = None,
) -> dict:
    """Copy one audio file from a mounted volume to the recordings folder.

    File identity design (least-breaking for the Swift app, which passes the
    item's `name` back as `filename`): `filename` may be either a plain
    basename (what volume_status reports for basenames unique in the scan) or
    a scan-root-relative path like FOLDER01/REC0001.wav (what volume_status
    reports when the basename is duplicated). `source_relpath`
    (`--source-relpath`) explicitly pins the file regardless of `filename`,
    which volume_import_new uses. An ambiguous bare basename (duplicated in
    the scan, no relpath given) is refused rather than guessing.
    """
    requested = source_relpath or filename

    # Validate to prevent path traversal. Forward slashes are allowed (safe
    # relative subpaths); "..", backslashes and absolute paths are not.
    if not _is_safe_volume_relpath(requested):
        return {
            "filename": filename,
            "written": 0,
            "expectedLength": 0,
            "outputPath": "",
            "downloaded": False,
            "error": f"Invalid filename: {requested}",
        }

    if output_dir is None:
        config = load_config(config_path)
        output_dir = resolved_output_dir(config)
    output_dir.mkdir(parents=True, exist_ok=True)

    mount = VOLUMES_ROOT / volume_name

    def _failure(message: str, state_key: str | None = None) -> dict:
        if state_key is not None:
            with state_lock(state_path):
                state = load_state(state_path)
                downloads = state["downloads"]
                downloads[state_key] = {
                    **downloads.get(state_key, {}),
                    "downloaded": False,
                    "updated_at": utc_now_iso(),
                    "last_error": message,
                }
                save_state(state, state_path)
        return {
            "filename": filename,
            "written": 0,
            "expectedLength": 0,
            "outputPath": "",
            "downloaded": False,
            "error": message,
        }

    try:
        scan_root, _audio_files, relpaths, basename_counts = _volume_scan_index(mount, subpath)
    except ValueError as exc:
        return _failure(str(exc))

    # Resolve the requested name to exactly one file under the scan root.
    source: Path | None = None
    candidate = scan_root / requested
    if not candidate.resolve().is_relative_to(scan_root.resolve()):
        return _failure(f"Path traversal detected: {requested}")
    if candidate.is_file():
        source = candidate
    elif "/" not in requested:
        # Bare basename not at the scan root: volume_status scans
        # recursively, so it may identify a unique subdirectory file by
        # basename alone. Refuse ambiguous matches — importing the wrong
        # FOLDERxx/REC0001.wav would corrupt state silently.
        matches = [p for p in relpaths if p.name == requested]
        if len(matches) == 1:
            source = matches[0]
        elif len(matches) > 1:
            options = ", ".join(sorted(relpaths[p] for p in matches))
            return _failure(
                f"Ambiguous filename {requested!r} matches multiple files ({options}); "
                f"pass the relative path"
            )

    if source is None or not source.is_file():
        missing = scan_root / requested
        return _failure(
            f"Source file not found: {missing}",
            state_key=f"vol:{volume_name}/{requested}",
        )

    relpath = relpaths.get(source) or source.relative_to(scan_root).as_posix()
    basename = source.name
    unique = basename_counts.get(basename, 1) == 1
    state_key = f"vol:{volume_name}/{relpath}"
    legacy_key = f"vol:{volume_name}/{basename}"

    stat = source.stat()
    out_path = output_dir / _volume_output_name(relpath, unique)
    # Copy via a temp file so an interrupted copy (yanked volume, I/O error)
    # never leaves a partial file at the final path, where it would look like
    # a complete recording to the transcription pipeline.
    tmp_path = out_path.with_suffix(out_path.suffix + ".importing")
    try:
        shutil.copy2(str(source), str(tmp_path))
        os.replace(str(tmp_path), str(out_path))
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    written = out_path.stat().st_size

    meta = _audio_file_metadata(source)
    # Lock + fresh load only around the state write (never across the copy),
    # so overlapping status/import processes merge instead of clobbering.
    with state_lock(state_path):
        state = load_state(state_path)
        downloads = state["downloads"]
        existing = downloads.get(state_key, {})
        if not existing and relpath != basename and unique:
            # Write-time migration of a legacy basename-keyed record (see
            # volume_status): fold it into the relpath key so it stops
            # appearing as a stale "no longer on volume" row.
            existing = downloads.pop(legacy_key, {})
        downloads[state_key] = {
            **existing,
            "downloaded": written == stat.st_size,
            "downloaded_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "output_path": str(out_path),
            "length": stat.st_size,
            "last_error": None,
            "volume_name": volume_name,
            "signature": meta["signature"],
        }
        save_state(state, state_path)

    return {
        "filename": filename,
        "written": written,
        "expectedLength": stat.st_size,
        "outputPath": str(out_path),
        "downloaded": written == stat.st_size,
    }


def volume_import_new(
    volume_name: str,
    subpath: str | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
) -> dict:
    """Import all new audio files from a mounted volume."""
    status = volume_status(volume_name, subpath=subpath, config_path=config_path, state_path=state_path)
    if not status["connected"]:
        return {
            "connected": False,
            "outputDir": status["outputDir"],
            "downloaded": [],
            "skipped": [],
            "errors": [],
            "error": status.get("error"),
        }

    downloaded: list[dict] = []
    skipped: list[dict] = []
    errors: list[dict] = []
    for item in status["recordings"]:
        if item["downloaded"]:
            skipped.append({"filename": item["name"], "reason": "already_downloaded"})
            continue
        if item.get("removed"):
            # Same contract as HiDock download_new: a file the user removed
            # via the Mac app must not be silently re-imported on the next
            # auto-sync cycle.
            skipped.append({"filename": item["name"], "reason": "user_removed"})
            continue
        try:
            result = volume_import_one(
                item["name"],
                volume_name,
                subpath=subpath,
                output_dir=Path(status["outputDir"]),
                config_path=config_path,
                state_path=state_path,
                # Pin the exact file: with duplicate basenames the bare name
                # is ambiguous, and volume_status already computed the relpath.
                source_relpath=item.get("sourceRelpath"),
            )
        except Exception as exc:
            # One unreadable file (flaky SD card, permissions) must not abort
            # the batch or the JSON output the desktop app parses.
            message = str(exc)
            _log_warn(f"volume import failed for {item['name']}: {message}")
            errors.append({"filename": item["name"], "error": message})
            continue
        downloaded.append(result)

    return {
        "connected": True,
        "outputDir": status["outputDir"],
        "errors": errors,
        "downloaded": downloaded,
        "skipped": skipped,
    }


def _save_plaud_state(state: dict, account_id: str, state_path: Path = DEFAULT_STATE_PATH) -> None:
    """Persist the Plaud-owned slices of a mutated state dict under the
    cross-process lock.

    plaud_client mutates the state dict we pass it (catalog cache + download
    records) over a potentially long network session. Saving that whole dict
    would clobber whatever a concurrent HiDock status/download process wrote
    meanwhile — so instead re-load fresh state under the lock and overlay only
    the keys a Plaud command can legitimately own: `downloads` entries
    prefixed `plaud:<account>:` and the `plaud:<account>` catalog.
    """
    with state_lock(state_path):
        fresh = load_state(state_path)
        prefix = f"plaud:{account_id}:"
        for key, record in (state.get("downloads") or {}).items():
            if key.startswith(prefix):
                fresh["downloads"][key] = record
        catalog_key = f"plaud:{account_id}"
        catalog = (state.get("catalogs") or {}).get(catalog_key)
        if catalog is not None:
            fresh.setdefault("catalogs", {})[catalog_key] = catalog
        save_state(fresh, state_path)


def main() -> int:
    """CLI entry point.

    Wraps the real dispatcher so any unexpected exception still puts a JSON
    error object on stdout. The desktop app parses stdout as JSON for every
    command it runs; a bare traceback (e.g. usb.core.NoBackendError when
    libusb is missing — NOT a USBError subclass, so nothing below catches it)
    used to leave stdout empty and break the Swift parser. KeyboardInterrupt
    and SystemExit (argparse --help/usage errors) are not Exception subclasses
    and propagate unchanged.
    """
    try:
        return _main()
    except Exception as exc:
        # Keep the traceback for humans on stderr; machines get JSON on stdout.
        import traceback
        traceback.print_exc()
        print(json.dumps({"error": str(exc) or exc.__class__.__name__, "connected": False}, indent=2))
        return 1


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--product-id", type=int, default=None, help="USB product ID to target a specific HiDock model")
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="Report sync status and device recordings as JSON")
    status.add_argument("--timeout-ms", type=int, default=5000, help="USB read/write timeout")

    # `cached-status` returns what `status` returns when the device is
    # unreachable: connected=false, recordings from state.json's cached
    # catalog. Meant for instant startup — desktop clients can show
    # already-downloaded rows immediately without waiting 10s+ for USB
    # enumeration to complete.
    sub.add_parser("cached-status", help="Report cached catalog from state.json without touching USB")

    set_output = sub.add_parser("set-output", help="Persist the default output directory")
    set_output.add_argument("path", help="Directory for downloaded recordings")

    download = sub.add_parser("download", help="Download one recording directly from the dock")
    download.add_argument("filename", help="Device-side filename, e.g. 2026Mar09-131439-Rec39.hda")
    download.add_argument("--length", type=int, default=None, help="Known device-side length in bytes")
    download.add_argument("--timeout-ms", type=int, default=5000, help="USB read/write timeout")

    sub.add_parser("list-devices", help="List all connected HiDock devices as JSON")

    mark_dl = sub.add_parser("mark-downloaded", help="Mark recordings as already downloaded without transferring")
    mark_dl.add_argument("filenames", nargs="+", help="Device-side filenames to mark")
    mark_dl.add_argument("--volume-name", default=None, help="For volume devices: prefix state keys with vol:<name>/")
    mark_dl.add_argument("--plaud-account", default=None, help="For Plaud devices: prefix state keys with plaud:<account>/")

    unmark_dl = sub.add_parser("unmark-downloaded", help="Unmark recordings so they can be re-downloaded")
    unmark_dl.add_argument("filenames", nargs="+", help="Device-side filenames to unmark")
    unmark_dl.add_argument("--volume-name", default=None, help="For volume devices")
    unmark_dl.add_argument("--plaud-account", default=None, help="For Plaud devices")

    mark_trim = sub.add_parser("mark-trimmed", help="Flag recordings as locally trimmed (UI icon + re-download warning)")
    mark_trim.add_argument("filenames", nargs="+", help="Device-side filenames to flag as trimmed")

    unmark_trim = sub.add_parser("unmark-trimmed", help="Clear the trimmed flag on recordings")
    unmark_trim.add_argument("filenames", nargs="+", help="Device-side filenames to clear trimmed flag on")

    mark_removed_p = sub.add_parser("mark-removed", help="Flag recordings as locally removed (excluded from auto-download/transcribe)")
    mark_removed_p.add_argument("filenames", nargs="+", help="Device-side filenames to flag as removed")
    mark_removed_p.add_argument("--volume-name", default=None, help="For volume devices: prefix state keys with vol:<name>/")
    mark_removed_p.add_argument("--plaud-account", default=None, help="For Plaud devices")

    unmark_removed_p = sub.add_parser("unmark-removed", help="Clear the removed flag on recordings")
    unmark_removed_p.add_argument("filenames", nargs="+", help="Device-side filenames to clear removed flag on")
    unmark_removed_p.add_argument("--volume-name", default=None, help="For volume devices: prefix state keys with vol:<name>/")
    unmark_removed_p.add_argument("--plaud-account", default=None, help="For Plaud devices")

    cand_p = sub.add_parser("merge-candidates",
                            help="List groups of recordings that look like one conversation split across files")
    cand_p.add_argument("--include-low-confidence", action="store_true",
                        help="Also surface candidates below the high-confidence cutoff (score < 8)")

    dismiss_p = sub.add_parser("dismiss-merge-pair",
                               help="Mark a chain of recordings as 'not the same conversation' (sticky)")
    dismiss_p.add_argument("filenames", nargs="+", help="Ordered device-side filenames in the chain to dismiss")

    download_new_cmd = sub.add_parser("download-new", help="Download every recording not yet present in local state")
    download_new_cmd.add_argument("--timeout-ms", type=int, default=5000, help="USB read/write timeout")

    pull = sub.add_parser("pull", help="Pull one known device-side .hda file")
    pull.add_argument("filename", help="Device-side filename, e.g. 2026Feb26-160117-Rec35.hda")
    pull.add_argument("--out", default="out", help="Output directory")
    pull.add_argument("--request-id", type=lambda s: int(s, 0), default=1, help="Request id to use")
    pull.add_argument("--timeout-ms", type=int, default=5000, help="USB read/write timeout")

    ls = sub.add_parser("list-files", help="List files reported by the dock")
    ls.add_argument("--request-id", type=lambda s: int(s, 0), default=2, help="Request id to use")
    ls.add_argument("--timeout-ms", type=int, default=5000, help="USB read/write timeout")

    block = sub.add_parser("pull-block", help="Pull one file using GET_FILE_BLOCK")
    block.add_argument("filename")
    block.add_argument("length", type=int)
    block.add_argument("--out", default="out")
    block.add_argument("--request-id", type=lambda s: int(s, 0), default=4)
    block.add_argument("--timeout-ms", type=int, default=5000)

    partial = sub.add_parser("pull-partial", help="Pull one file chunk using TRANSFER_FILE_PARTIAL")
    partial.add_argument("filename")
    partial.add_argument("length", type=int)
    partial.add_argument("--offset", type=int, default=0)
    partial.add_argument("--out", default="out")
    partial.add_argument("--request-id", type=lambda s: int(s, 0), default=5)
    partial.add_argument("--timeout-ms", type=int, default=5000)

    full = sub.add_parser("pull-full", help="Pull one full file by looping TRANSFER_FILE_PARTIAL")
    full.add_argument("filename")
    full.add_argument("length", type=int)
    full.add_argument("--out", default="out")
    full.add_argument("--chunk-size", type=int, default=8180)
    full.add_argument("--request-id-start", type=lambda s: int(s, 0), default=5)
    full.add_argument("--timeout-ms", type=int, default=5000)

    transfer = sub.add_parser("pull-transfer", help="Pull one full file using TRANSFER_FILE stream")
    transfer.add_argument("filename")
    transfer.add_argument("length", type=int)
    transfer.add_argument("--out", default="out")
    transfer.add_argument("--request-id", type=lambda s: int(s, 0), default=6)
    transfer.add_argument("--timeout-ms", type=int, default=5000)

    # Volume (mass-storage) commands
    sub.add_parser("scan-volumes", help="List mounted volumes with audio files")

    vol_status = sub.add_parser("volume-status", help="Report recordings on a mounted volume as JSON")
    vol_status.add_argument("--volume-name", required=True, help="Name of the mounted volume")
    vol_status.add_argument("--subpath", default=None, help="Subdirectory within the volume to scan")

    vol_import = sub.add_parser("volume-import", help="Import one audio file from a mounted volume")
    vol_import.add_argument("filename", help="Audio filename on the volume (basename, or path relative to the scan root for duplicated basenames)")
    vol_import.add_argument("--volume-name", required=True, help="Name of the mounted volume")
    vol_import.add_argument("--subpath", default=None, help="Subdirectory within the volume")
    vol_import.add_argument("--source-relpath", default=None, help="Scan-root-relative path pinning the exact source file (overrides filename resolution)")

    vol_import_new = sub.add_parser("volume-import-new", help="Import all new audio files from a mounted volume")
    vol_import_new.add_argument("--volume-name", required=True, help="Name of the mounted volume")
    vol_import_new.add_argument("--subpath", default=None, help="Subdirectory within the volume")

    plaud_status = sub.add_parser("plaud-status", help="Report Plaud cloud recordings as JSON")
    plaud_status.add_argument("--account-id", required=True, help="Stable Plaud account identifier")

    plaud_cached = sub.add_parser("plaud-cached-status", help="Report cached Plaud catalog / local downloads from state.json without touching the network")
    plaud_cached.add_argument("--account-id", required=True, help="Stable Plaud account identifier")

    plaud_download = sub.add_parser("plaud-download", help="Download one Plaud cloud recording")
    plaud_download.add_argument("recording_id", help="Plaud file id")
    plaud_download.add_argument("--account-id", required=True, help="Stable Plaud account identifier")

    plaud_download_new = sub.add_parser("plaud-download-new", help="Download every new Plaud cloud recording")
    plaud_download_new.add_argument("--account-id", required=True, help="Stable Plaud account identifier")

    args = parser.parse_args()

    if args.command == "list-devices":
        devices = []
        for dev in usb.core.find(idVendor=VENDOR_ID, find_all=True):
            devices.append({
                "vendorId": dev.idVendor,
                "productId": dev.idProduct,
                "productName": usb.util.get_string(dev, dev.iProduct) if dev.iProduct else None,
                "serialNumber": usb.util.get_string(dev, dev.iSerialNumber) if dev.iSerialNumber else None,
                "bus": dev.bus,
                "address": dev.address,
            })
        print(json.dumps({"devices": devices}, indent=2))
        return 0
    if args.command == "plaud-status":
        config = load_config()
        state = load_state()
        output_dir = resolved_output_dir(config)
        payload = plaud_client.status_payload(output_dir, state, account_id=args.account_id)
        payload["statePath"] = str(DEFAULT_STATE_PATH.resolve())
        payload["configPath"] = str(DEFAULT_CONFIG_PATH.resolve())
        _attach_refreshed_plaud_tokens(payload, args.account_id)
        _save_plaud_state(state, args.account_id)
        print(json.dumps(payload, indent=2))
        return 0
    if args.command == "plaud-cached-status":
        # Network-free: paint cached catalog / local downloads instantly on
        # launch, before the live plaud-status cloud probe resolves.
        config = load_config()
        state = load_state()
        output_dir = resolved_output_dir(config)
        payload = plaud_client.cached_status_payload(output_dir, state, account_id=args.account_id)
        payload["statePath"] = str(DEFAULT_STATE_PATH.resolve())
        payload["configPath"] = str(DEFAULT_CONFIG_PATH.resolve())
        print(json.dumps(payload, indent=2))
        return 0
    if args.command == "plaud-download":
        config = load_config()
        state = load_state()
        output_dir = resolved_output_dir(config)
        try:
            payload = plaud_client.download_one(
                args.recording_id,
                output_dir,
                state,
                account_id=args.account_id,
            )
            _save_plaud_state(state, args.account_id)
        except Exception as exc:
            state_key = f"plaud:{args.account_id}:{args.recording_id}"
            downloads = state.setdefault("downloads", {})
            downloads[state_key] = {
                **downloads.get(state_key, {}),
                "downloaded": False,
                "updated_at": utc_now_iso(),
                "last_error": str(exc),
                "source": "plaud",
                "account_id": args.account_id,
            }
            _save_plaud_state(state, args.account_id)
            raise
        _attach_refreshed_plaud_tokens(payload, args.account_id)
        print(json.dumps(payload, indent=2))
        return 0
    if args.command == "plaud-download-new":
        config = load_config()
        state = load_state()
        output_dir = resolved_output_dir(config)
        payload = plaud_client.download_new(output_dir, state, account_id=args.account_id)
        _attach_refreshed_plaud_tokens(payload, args.account_id)
        _save_plaud_state(state, args.account_id)
        print(json.dumps(payload, indent=2))
        return 0
    if args.command == "mark-downloaded":
        config = load_config()
        output_dir = resolved_output_dir(config)
        marked = []
        vol_prefix = f"vol:{args.volume_name}/" if args.volume_name else ""
        plaud_prefix = f"plaud:{args.plaud_account}:" if args.plaud_account else ""
        with state_lock():
            state = load_state()
            downloads = state["downloads"]
            # Look up catalog for size info when marking new entries
            cache_key = str(args.product_id) if args.product_id else "default"
            cached_recs = {r["name"]: r for r in state.get("catalogs", {}).get(cache_key, {}).get("recordings", [])}
            for filename in args.filenames:
                state_key = f"{plaud_prefix}{vol_prefix}{filename}"
                existing = downloads.get(state_key, {})
                # Populate length/output_path from the HiDock catalog if not
                # already set. Skip output_path_for entirely for volume/plaud
                # keys: it validates against the HiDock-only filename charset
                # (raising on spaces/parens common in volume filenames) and
                # unconditionally appends .mp3, storing a bogus path like
                # `rec.wav.mp3`. volume_status/plaud status derive the correct
                # default output path at read time when none is stored.
                if not args.volume_name and not args.plaud_account:
                    if not existing.get("length") and filename in cached_recs:
                        existing.setdefault("length", cached_recs[filename].get("length"))
                    if not existing.get("output_path"):
                        existing["output_path"] = str(output_path_for(filename, output_dir))
                record = {
                    **existing,
                    "downloaded": True,
                    "downloaded_at": utc_now_iso(),
                    "updated_at": utc_now_iso(),
                    "last_error": None,
                }
                if args.product_id is not None:
                    record["product_id"] = args.product_id
                if args.volume_name:
                    record["volume_name"] = args.volume_name
                if args.plaud_account:
                    record["source"] = "plaud"
                    record["account_id"] = args.plaud_account
                downloads[state_key] = record
                marked.append(filename)
            save_state(state)
        print(json.dumps({"marked": marked}, indent=2))
        return 0
    if args.command == "unmark-downloaded":
        unmarked = []
        vol_prefix = f"vol:{args.volume_name}/" if args.volume_name else ""
        plaud_prefix = f"plaud:{args.plaud_account}:" if args.plaud_account else ""
        with state_lock():
            state = load_state()
            downloads = state["downloads"]
            for filename in args.filenames:
                state_key = f"{plaud_prefix}{vol_prefix}{filename}"
                if state_key in downloads:
                    downloads[state_key]["downloaded"] = False
                    downloads[state_key]["updated_at"] = utc_now_iso()
                    unmarked.append(filename)
            save_state(state)
        print(json.dumps({"unmarked": unmarked}, indent=2))
        return 0
    if args.command == "mark-trimmed":
        flagged = []
        with state_lock():
            state = load_state()
            downloads = state["downloads"]
            for filename in args.filenames:
                if filename in downloads:
                    downloads[filename]["trimmed"] = True
                    downloads[filename]["updated_at"] = utc_now_iso()
                    flagged.append(filename)
            save_state(state)
        print(json.dumps({"trimmed": flagged}, indent=2))
        return 0
    if args.command == "unmark-trimmed":
        cleared = []
        with state_lock():
            state = load_state()
            downloads = state["downloads"]
            for filename in args.filenames:
                if filename in downloads and "trimmed" in downloads[filename]:
                    del downloads[filename]["trimmed"]
                    downloads[filename]["updated_at"] = utc_now_iso()
                    cleared.append(filename)
            save_state(state)
        print(json.dumps({"untrimmed": cleared}, indent=2))
        return 0
    if args.command == "mark-removed":
        flagged = []
        # Volume rows must be keyed vol:<volume>/<name> — a bare-name record
        # would pollute the HiDock namespace and never match the volume row.
        vol_prefix = f"vol:{args.volume_name}/" if args.volume_name else ""
        plaud_prefix = f"plaud:{args.plaud_account}:" if args.plaud_account else ""
        with state_lock():
            state = load_state()
            downloads = state["downloads"]
            for filename in args.filenames:
                state_key = f"{plaud_prefix}{vol_prefix}{filename}"
                if state_key not in downloads:
                    downloads[state_key] = {"downloaded": False}
                downloads[state_key]["removed"] = True
                downloads[state_key]["updated_at"] = utc_now_iso()
                if args.volume_name:
                    downloads[state_key]["volume_name"] = args.volume_name
                flagged.append(filename)
            save_state(state)
        print(json.dumps({"removed": flagged}, indent=2))
        return 0
    if args.command == "unmark-removed":
        cleared = []
        vol_prefix = f"vol:{args.volume_name}/" if args.volume_name else ""
        plaud_prefix = f"plaud:{args.plaud_account}:" if args.plaud_account else ""
        with state_lock():
            state = load_state()
            downloads = state["downloads"]
            for filename in args.filenames:
                state_key = f"{plaud_prefix}{vol_prefix}{filename}"
                if state_key in downloads and "removed" in downloads[state_key]:
                    del downloads[state_key]["removed"]
                    downloads[state_key]["updated_at"] = utc_now_iso()
                    cleared.append(filename)
            save_state(state)
        print(json.dumps({"unremoved": cleared}, indent=2))
        return 0
    if args.command == "merge-candidates":
        from shared.merge_finder import find_candidates, candidates_to_payload
        state = load_state()
        chains = find_candidates(state.get("downloads", {}))
        if not args.include_low_confidence:
            chains = [c for c in chains if c.score >= 8]
        print(json.dumps(candidates_to_payload(chains), indent=2))
        return 0
    if args.command == "dismiss-merge-pair":
        from shared.merge_finder import dismiss_chain
        dismiss_chain(args.filenames)
        print(json.dumps({"dismissed": args.filenames}, indent=2))
        return 0
    if args.command == "status":
        print(json.dumps(status_payload(timeout_ms=args.timeout_ms, product_id=args.product_id), indent=2))
        return 0
    if args.command == "cached-status":
        print(json.dumps(cached_status_payload(product_id=args.product_id), indent=2))
        return 0
    if args.command == "set-output":
        config = load_config()
        output_dir = Path(args.path).expanduser().resolve()
        config["output_dir"] = str(output_dir)
        save_config(config)

        # Scan new folder and remap state entries to match existing files
        with state_lock():
            state = load_state()
            downloads = state.get("downloads", {})
            remapped = 0
            for name, record in downloads.items():
                # Only HiDock device names map through output_name_for();
                # volume/plaud keys would raise (slashes, spaces) and their
                # output paths are derived by their own status commands.
                if name.startswith("vol:") or name.startswith("plaud:"):
                    continue
                expected = output_dir / output_name_for(name)
                old_path = record.get("output_path", "")
                if expected.exists():
                    if str(expected) != old_path:
                        record["output_path"] = str(expected)
                        remapped += 1
                elif not Path(old_path).exists() if old_path else True:
                    # Old path gone and not in new folder either — clear the path
                    record["output_path"] = str(expected)
                    remapped += 1
            if remapped:
                save_state(state)

        print(json.dumps({"outputDir": str(output_dir), "configPath": str(DEFAULT_CONFIG_PATH.resolve()), "remapped": remapped}, indent=2))
        return 0
    if args.command == "download":
        result = download_one(
            args.filename,
            length=args.length,
            timeout_ms=args.timeout_ms,
            product_id=args.product_id,
        )
        print(json.dumps(result, indent=2))
        return 0
    if args.command == "download-new":
        print(json.dumps(download_new(timeout_ms=args.timeout_ms, product_id=args.product_id), indent=2))
        return 0

    if args.command == "pull":
        out_path = pull_file(
            filename=args.filename,
            out_dir=Path(args.out),
            request_id=args.request_id,
            timeout_ms=args.timeout_ms,
        )
        print(out_path)
        return 0
    if args.command == "list-files":
        dev = find_device()
        interface_number = prepare_device(dev)
        try:
            items = query_file_list(dev, request_id=args.request_id, timeout_ms=args.timeout_ms)
        finally:
            release_device(dev, interface_number)
        print(json.dumps(items, indent=2))
        return 0
    if args.command == "pull-block":
        dev = find_device()
        interface_number = prepare_device(dev)
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / output_name_for(args.filename)
        try:
            data = get_file_block(dev, args.filename, args.length, request_id=args.request_id, timeout_ms=args.timeout_ms)
        finally:
            release_device(dev, interface_number)
        out_path.write_bytes(data)
        print(out_path)
        return 0
    if args.command == "pull-partial":
        dev = find_device()
        interface_number = prepare_device(dev)
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / output_name_for(args.filename)
        try:
            data = read_file_partial(
                dev,
                args.filename,
                offset=args.offset,
                length=args.length,
                request_id=args.request_id,
                timeout_ms=args.timeout_ms,
            )
        finally:
            release_device(dev, interface_number)
        out_path.write_bytes(data)
        print(out_path)
        return 0
    if args.command == "pull-full":
        dev = find_device()
        interface_number = prepare_device(dev)
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / output_name_for(args.filename)
        try:
            written = pull_file_by_partials_to_path(
                dev,
                args.filename,
                total_length=args.length,
                out_path=out_path,
                chunk_size=args.chunk_size,
                request_id_start=args.request_id_start,
                timeout_ms=args.timeout_ms,
            )
        finally:
            release_device(dev, interface_number)
        print(f"written={written}")
        print(out_path)
        return 0
    if args.command == "pull-transfer":
        dev = find_device()
        interface_number = prepare_device(dev)
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / output_name_for(args.filename)
        try:
            written = transfer_file_stream_to_path(
                dev,
                args.filename,
                total_length=args.length,
                out_path=out_path,
                request_id=args.request_id,
                timeout_ms=args.timeout_ms,
            )
        finally:
            release_device(dev, interface_number)
        print(f"written={written}")
        print(out_path)
        return 0

    if args.command == "scan-volumes":
        print(json.dumps(scan_volumes(), indent=2))
        return 0
    if args.command == "volume-status":
        result = volume_status(args.volume_name, subpath=args.subpath)
        print(json.dumps(result, indent=2))
        return 0
    if args.command == "volume-import":
        result = volume_import_one(
            args.filename,
            args.volume_name,
            subpath=args.subpath,
            source_relpath=args.source_relpath,
        )
        print(json.dumps(result, indent=2))
        return 0 if result.get("downloaded") else 1
    if args.command == "volume-import-new":
        result = volume_import_new(args.volume_name, subpath=args.subpath)
        print(json.dumps(result, indent=2))
        return 0

    raise AssertionError("unreachable")


if __name__ == "__main__":
    raise SystemExit(main())
