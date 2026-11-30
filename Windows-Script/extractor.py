#!/usr/bin/env python3
"""HiDock USB extractor — Windows-compatible version.

Confirmed from captures:
- Vendor/product: 4310:45068
- Out endpoint: 1
- In endpoint: 2
- Command 0x0005 transfers a named `.hda` file
- Returned payload contains MP3 frames

Still inferred:
- End-of-stream framing rules
- Whether a trailing ack is required after the last chunk

Windows notes:
- Requires WinUSB or libusb-win32 driver bound to the HiDock device
  (use Zadig to install: https://zadig.akeo.ie/)
- Uses libusb-package to bundle libusb DLLs automatically
- Kernel driver detach is not applicable on Windows
- Temp files use the system temp directory via tempfile.gettempdir()
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import signal
import struct
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

# On Windows, ensure libusb DLLs are available via libusb-package before
# importing pyusb.  This is a no-op on non-Windows platforms.
if platform.system() == "Windows":
    try:
        import libusb_package
        libusb_package.get_libusb1_backend()
    except ImportError:
        pass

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


# On Windows, explicitly use the libusb1 backend so pyusb can find the DLL
# bundled by libusb-package.
_backend = None
if platform.system() == "Windows":
    try:
        import usb.backend.libusb1
        import libusb_package
        _backend = usb.backend.libusb1.get_backend(
            find_library=libusb_package.find_library
        )
    except ImportError:
        _backend = None


VENDOR_ID = 4310
PRODUCT_ID = 45068
OUT_ENDPOINT = 1
IN_ENDPOINT = 0x82
USB_READ_SIZE = 512000
HEADER = b"\x12\x34"
CMD_TRANSFER = 0x0005
CMD_QUERY_TIME = 0x0002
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
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    os.replace(str(tmp), str(path))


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


def find_device(product_id: int | None = None):
    pid = product_id if product_id is not None else PRODUCT_ID
    dev = usb.core.find(idVendor=VENDOR_ID, idProduct=pid, backend=_backend)
    if dev is None:
        raise FileNotFoundError(
            f"HiDock device {VENDOR_ID}:{pid} not found. "
            f"On Windows, ensure the WinUSB driver is installed via Zadig."
        )
    return dev


def prepare_device(dev):
    try:
        dev.reset()
    except usb.core.USBError:
        pass
    try:
        dev.set_configuration()
    except usb.core.USBError:
        pass

    cfg = dev.get_active_configuration()
    intf = cfg[(0, 0)]

    # Kernel driver detach is only relevant on Linux/macOS.
    # On Windows with WinUSB/libusb-win32 this is not needed.
    if platform.system() != "Windows":
        try:
            if dev.is_kernel_driver_active(intf.bInterfaceNumber):
                try:
                    dev.detach_kernel_driver(intf.bInterfaceNumber)
                except usb.core.USBError:
                    pass
        except (NotImplementedError, usb.core.USBError):
            pass

    usb.util.claim_interface(dev, intf.bInterfaceNumber)
    return intf.bInterfaceNumber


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
    if len(data) >= 6 and (data[0] & ~0xFF) == 0 and (data[1] & ~0xFF) == 0:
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
            # Bounds-check the device-reported payload length the same
            # way parse_frame() does. Without this, a corrupted length
            # field causes the loop below to wait until the deadline
            # then silently return a truncated payload to query_file_list,
            # producing a wrong catalog. Catalog responses are typically
            # tens of KB — the 100 MB ceiling has ample headroom for
            # legitimate growth.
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
    expected_count = None
    try:
        expected_count = query_file_count(
            dev,
            request_id=request_id - 1,
            timeout_ms=min(timeout_ms, 1000),
        )
    except Exception:
        pass

    try:
        send_and_collect(dev, CMD_QUERY_TIME, request_id - 1, timeout_ms=min(timeout_ms, 1000), max_reads=8)
    except Exception:
        pass

    payloads: list[bytes] = []
    first_payload = read_raw_response_payload(dev, CMD_QUERY_FILE_LIST, request_id, timeout_ms=timeout_ms)
    if first_payload:
        payloads.append(first_payload)
        declared_count = None
        if len(first_payload) >= 6 and first_payload[:2] == b"\xff\xff":
            declared_count = struct.unpack(">I", first_payload[2:6])[0]
        if declared_count is None or len(parse_query_file_list_payload(payloads, expected_count=declared_count)) < declared_count:
            try:
                continuation = read_raw_response_payload(
                    dev,
                    CMD_QUERY_FILE_LIST,
                    request_id + 1,
                    timeout_ms=min(timeout_ms, 2000),
                )
                if continuation:
                    payloads.append(continuation)
            except HiDockProtocolError:
                pass

    if not payloads:
        raise HiDockProtocolError("no file list response received")
    return parse_query_file_list_payload(payloads, expected_count=expected_count)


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
    out_path = Path(tempfile.gettempdir()) / output_name_for(filename)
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
                    if received and timeouts >= 8:
                        break
                    if timeouts >= 8:
                        raise TimeoutError("timed out waiting for HiDock transfer stream")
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
                            os.replace(str(tmp_path), str(out_path))
                            return received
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


def probe_device(timeout_ms: int = 2000, product_id: int | None = None) -> dict:
    try:
        dev = find_device(product_id=product_id)
    except FileNotFoundError:
        return {"connected": False, "available": False, "error": "HiDock device not found"}

    try:
        interface_number = prepare_device(dev)
    except usb.core.USBError as exc:
        return {"connected": False, "available": True, "error": str(exc)}

    try:
        items = query_file_list(dev, request_id=2, timeout_ms=timeout_ms)
        return {"connected": True, "available": True, "file_count": len(items)}
    except Exception as exc:
        return {"connected": False, "available": True, "error": str(exc)}
    finally:
        release_device(dev, interface_number)


def build_recording_status_items(recordings: list[dict], state: dict, output_dir: Path, product_id: int | None = None) -> list[dict]:
    downloads = state.get("downloads", {})
    items: list[dict] = []
    seen_names: set[str] = set()
    for recording in recordings:
        name = recording["name"]
        seen_names.add(name)
        stored = downloads.get(name, {})
        output_path = Path(stored.get("output_path", output_path_for(name, output_dir)))
        local_exists = output_path.exists()
        downloaded = bool(stored.get("downloaded")) and local_exists
        status = "downloaded" if downloaded else "on_device"
        if stored.get("last_error") and not downloaded:
            status = "failed"
        items.append(
            {
                **recording,
                "outputPath": str(output_path),
                "outputName": output_name_for(name),
                "downloaded": downloaded,
                "localExists": local_exists,
                "downloadedAt": stored.get("downloaded_at"),
                "lastError": stored.get("last_error"),
                "status": status,
                "humanLength": human_size(recording["length"]),
            }
        )

    for name, stored in downloads.items():
        if name in seen_names:
            continue
        # Volume/Plaud downloads share state.json under prefixed keys
        # ("vol:<name>/<file>", "plaud:<acct>:<id>") that are not valid HiDock
        # filenames — they belong to volume-status / plaud-status, and feeding
        # them to output_path_for()/output_name_for() raises HiDockProtocolError.
        if name.startswith("vol:") or name.startswith("plaud:"):
            continue
        # Skip orphan records that don't belong to this device (mirrors the
        # macOS extractor's per-product filtering of state-only entries).
        stored_pid = stored.get("product_id")
        if product_id is not None and stored_pid != product_id:
            continue
        # Lazy fallback: dict.get() evaluates its default eagerly, which would
        # validate `name` even when a stored output_path makes that redundant.
        if "output_path" in stored:
            output_path = Path(stored["output_path"])
        else:
            output_path = output_path_for(name, output_dir)
        local_exists = output_path.exists()
        length = int(stored.get("length", 0))
        items.append(
            {
                "name": name,
                "createDate": "",
                "createTime": "",
                "length": length,
                "duration": 0.0,
                "version": 0,
                "mode": "unknown",
                "signature": stored.get("signature", md5_hex(name)),
                "outputPath": str(output_path),
                "outputName": output_name_for(name),
                "downloaded": bool(stored.get("downloaded")) and local_exists,
                "localExists": local_exists,
                "downloadedAt": stored.get("downloaded_at"),
                "lastError": stored.get("last_error"),
                "status": "downloaded" if bool(stored.get("downloaded")) and local_exists else "missing_local",
                "humanLength": human_size(length),
            }
        )
    items.sort(key=lambda item: f'{item["createDate"]} {item["createTime"]}', reverse=True)
    return items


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
        payload["error"] = "HiDock device not found"
        return payload

    try:
        interface_number = prepare_device(dev)
    except usb.core.USBError as exc:
        payload["error"] = str(exc)
        return payload

    try:
        recordings = query_file_list(dev, request_id=2, timeout_ms=timeout_ms)
        payload["connected"] = True
        payload["recordings"] = build_recording_status_items(recordings, state, output_dir, product_id=product_id)
    finally:
        release_device(dev, interface_number)
    return payload


def cached_status_payload(config_path: Path = DEFAULT_CONFIG_PATH, state_path: Path = DEFAULT_STATE_PATH, product_id: int | None = None) -> dict:
    """Report the cached recording catalogue from state.json WITHOUT a USB probe.

    Lets the desktop app paint instantly on launch before the (slower) live
    `status` probe — mirrors `plaud-cached-status` and the macOS launch
    cache-paint. Passing an empty live-recordings list makes
    build_recording_status_items synthesize items purely from stored downloads.
    """
    config = load_config(config_path)
    output_dir = resolved_output_dir(config)
    state = load_state(state_path)
    return {
        "connected": False,
        "cached": True,
        "outputDir": str(output_dir),
        "statePath": str(state_path.resolve()),
        "configPath": str(config_path.resolve()),
        "recordings": build_recording_status_items([], state, output_dir, product_id=product_id),
    }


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
    state = load_state(state_path)
    downloads = state["downloads"]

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
        written = transfer_file_stream_to_path(
            dev,
            filename,
            total_length=length,
            out_path=out_path,
            request_id=0x100,
            timeout_ms=timeout_ms,
        )
    except Exception as exc:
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

    record = {
        **downloads.get(filename, {}),
        "downloaded": written == length,
        "downloaded_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "output_path": str(out_path),
        "length": length,
        "last_error": None,
    }
    if signature is not None:
        record["signature"] = signature
    if product_id is not None:
        record["product_id"] = product_id
    downloads[filename] = record
    save_state(state, state_path)
    return {
        "filename": filename,
        "written": written,
        "expectedLength": length,
        "outputPath": str(out_path),
        "downloaded": written == length,
    }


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
            "error": status.get("error"),
        }

    downloaded: list[dict] = []
    skipped: list[dict] = []
    for item in status["recordings"]:
        if item["downloaded"]:
            skipped.append({"filename": item["name"], "reason": "already_downloaded"})
            continue
        result = download_one(
            item["name"],
            length=item["length"],
            output_dir=Path(status["outputDir"]),
            timeout_ms=timeout_ms,
            config_path=config_path,
            state_path=state_path,
            product_id=product_id,
        )
        downloaded.append(result)

    return {
        "connected": True,
        "outputDir": status["outputDir"],
        "downloaded": downloaded,
        "skipped": skipped,
    }


def pull_file(filename: str, out_dir: Path, request_id: int = 1, timeout_ms: int = 5000, product_id: int | None = None) -> Path:
    dev = find_device(product_id=product_id)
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

                if written and not looks_like_mp3(payload) and len(payload) < 1024:
                    break

    release_device(dev, interface_number)
    if written == 0:
        raise HiDockProtocolError(f"no transfer payload received for {filename}")
    return out_path


# ── Volume (mass-storage) support ──────────────────────────────────────────────

VOLUME_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".wma"}


def _find_volumes() -> list[Path]:
    """Return mount points of removable/external drives.

    On Windows, iterates drive letters and checks for removable or fixed non-C drives.
    On Linux, checks /media and /mnt for mounted directories.
    """
    if platform.system() == "Windows":
        import ctypes
        drives = []
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                letter = chr(ord("A") + i)
                drive_path = Path(f"{letter}:\\")
                # Skip C: (system drive)
                if letter == "C":
                    continue
                drive_type = ctypes.windll.kernel32.GetDriveTypeW(str(drive_path))
                # 2=REMOVABLE, 3=FIXED (external USB drives often report as FIXED)
                if drive_type in (2, 3) and drive_path.exists():
                    drives.append(drive_path)
        return sorted(drives, key=lambda p: str(p))
    else:
        # Linux: check /media/<user>/ and /mnt/
        mounts: list[Path] = []
        for base in [Path("/media"), Path("/mnt")]:
            if not base.exists():
                continue
            for entry in base.iterdir():
                if entry.is_dir():
                    # /media often has a username subdirectory
                    if base == Path("/media"):
                        for sub_entry in entry.iterdir():
                            if sub_entry.is_dir() and not sub_entry.is_symlink():
                                mounts.append(sub_entry)
                    else:
                        if not entry.is_symlink():
                            mounts.append(entry)
        return sorted(mounts, key=lambda p: p.name)


def _volume_mount_path(volume_name: str) -> Path:
    """Resolve a volume name to its mount path on the current platform.

    On Windows, volume_name is a drive letter like "D" or "E".
    On Linux, volume_name is the directory name under /media/<user>/ or /mnt/.
    """
    if platform.system() == "Windows":
        # volume_name is the drive letter
        return Path(f"{volume_name}:\\")
    else:
        # Check /media/<user>/<name> first, then /mnt/<name>
        for base in [Path("/media"), Path("/mnt")]:
            if not base.exists():
                continue
            if base == Path("/media"):
                for user_dir in base.iterdir():
                    candidate = user_dir / volume_name
                    if candidate.is_dir():
                        return candidate
            else:
                candidate = base / volume_name
                if candidate.is_dir():
                    return candidate
        return Path("/mnt") / volume_name


def _safe_resolve(base: Path, user_path: str | None) -> Path:
    """Resolve a user-supplied subpath within a base directory safely.

    Raises ValueError if the resolved path escapes the base directory.
    """
    if user_path is None:
        return base
    if ".." in user_path:
        raise ValueError(f"Path traversal detected in: {user_path}")
    resolved = (base / user_path).resolve()
    base_resolved = base.resolve()
    if not str(resolved).startswith(str(base_resolved)):
        raise ValueError(f"Path escapes base directory: {user_path}")
    return resolved


def _scan_audio_files(mount_point: Path, subpath: str | None = None) -> list[Path]:
    """Return all audio files under a volume mount point."""
    scan_root = _safe_resolve(mount_point, subpath)
    if not scan_root.is_dir():
        return []
    files = []
    for entry in scan_root.rglob("*"):
        if entry.is_file() and entry.suffix.lower() in VOLUME_AUDIO_EXTENSIONS:
            files.append(entry)
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def _audio_file_metadata(audio_path: Path) -> dict:
    """Build a recording-like metadata dict from a filesystem audio file."""
    stat = audio_path.stat()
    mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)

    duration = stat.st_size / 16000.0  # rough estimate
    try:
        from mutagen import File as MutagenFile
        mf = MutagenFile(str(audio_path))
        if mf and mf.info:
            duration = mf.info.length
    except Exception:
        pass

    return {
        "name": audio_path.name,
        "createDate": mtime.strftime("%Y/%m/%d"),
        "createTime": mtime.strftime("%H:%M:%S"),
        "length": stat.st_size,
        "duration": round(duration, 1),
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
            "volumeName": mount.name if platform.system() != "Windows" else mount.drive.rstrip(":"),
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

    mount = _volume_mount_path(volume_name)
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

    audio_files = _scan_audio_files(mount, subpath)
    items: list[dict] = []
    seen_names: set[str] = set()

    for audio_path in audio_files:
        meta = _audio_file_metadata(audio_path)
        name = meta["name"]
        state_key = f"vol:{volume_name}/{name}"
        seen_names.add(state_key)
        stored = downloads.get(state_key, {})
        output_path = Path(stored["output_path"]) if "output_path" in stored else output_dir / name
        local_exists = output_path.exists()
        downloaded = bool(stored.get("downloaded"))
        status = "downloaded" if downloaded else "on_device"
        if stored.get("last_error") and not downloaded:
            status = "failed"

        items.append({
            **meta,
            "sourcePath": str(audio_path),
            "outputPath": str(output_path),
            "outputName": name,
            "downloaded": downloaded,
            "localExists": local_exists,
            "downloadedAt": stored.get("downloaded_at"),
            "lastError": stored.get("last_error"),
            "status": status,
            "humanLength": human_size(meta["length"]),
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
            "version": 0,
            "mode": "external",
            "signature": stored.get("signature", ""),
            "sourcePath": "",
            "outputPath": str(output_path) if output_path else "",
            "outputName": state_key.split("/", 1)[1],
            "downloaded": bool(stored.get("downloaded")),
            "localExists": local_exists,
            "downloadedAt": stored.get("downloaded_at"),
            "lastError": stored.get("last_error"),
            "status": "downloaded" if stored.get("downloaded") else "missing_local",
            "humanLength": human_size(stored.get("length", 0)),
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
) -> dict:
    """Copy one audio file from a mounted volume to the recordings folder."""
    # Validate filename to prevent path traversal
    if not filename or ".." in filename or "/" in filename or "\\" in filename:
        return {
            "filename": filename,
            "written": 0,
            "expectedLength": 0,
            "outputPath": "",
            "downloaded": False,
            "error": f"Invalid filename: {filename}",
        }

    if output_dir is None:
        config = load_config(config_path)
        output_dir = resolved_output_dir(config)
    output_dir.mkdir(parents=True, exist_ok=True)

    mount = _volume_mount_path(volume_name)
    scan_root = _safe_resolve(mount, subpath)
    source = scan_root / filename

    # Verify source doesn't escape scan_root after resolution
    if not str(source.resolve()).startswith(str(scan_root.resolve())):
        return {
            "filename": filename,
            "written": 0,
            "expectedLength": 0,
            "outputPath": "",
            "downloaded": False,
            "error": f"Path traversal detected: {filename}",
        }

    state_key = f"vol:{volume_name}/{filename}"
    state = load_state(state_path)
    downloads = state.get("downloads", {})

    if not source.is_file():
        downloads[state_key] = {
            **downloads.get(state_key, {}),
            "downloaded": False,
            "updated_at": utc_now_iso(),
            "last_error": f"Source file not found: {source}",
        }
        save_state(state, state_path)
        return {
            "filename": filename,
            "written": 0,
            "expectedLength": 0,
            "outputPath": "",
            "downloaded": False,
            "error": f"Source file not found: {source}",
        }

    stat = source.stat()
    out_path = output_dir / filename
    shutil.copy2(str(source), str(out_path))
    written = out_path.stat().st_size

    meta = _audio_file_metadata(source)
    downloads[state_key] = {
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
            "error": status.get("error"),
        }

    downloaded: list[dict] = []
    skipped: list[dict] = []
    for item in status["recordings"]:
        if item["downloaded"]:
            skipped.append({"filename": item["name"], "reason": "already_downloaded"})
            continue
        result = volume_import_one(
            item["name"],
            volume_name,
            subpath=subpath,
            output_dir=Path(status["outputDir"]),
            config_path=config_path,
            state_path=state_path,
        )
        downloaded.append(result)

    return {
        "connected": True,
        "outputDir": status["outputDir"],
        "downloaded": downloaded,
        "skipped": skipped,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--product-id", type=int, default=None, help="USB product ID of the target device")
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="Report sync status and device recordings as JSON")
    status.add_argument("--timeout-ms", type=int, default=5000, help="USB read/write timeout")

    set_output = sub.add_parser("set-output", help="Persist the default output directory")
    set_output.add_argument("path", help="Directory for downloaded recordings")

    download = sub.add_parser("download", help="Download one recording directly from the dock")
    download.add_argument("filename", help="Device-side filename, e.g. 2026Mar09-131439-Rec39.hda")
    download.add_argument("--length", type=int, default=None, help="Known device-side length in bytes")
    download.add_argument("--timeout-ms", type=int, default=5000, help="USB read/write timeout")

    download_new_cmd = sub.add_parser("download-new", help="Download every recording not yet present in local state")
    download_new_cmd.add_argument("--timeout-ms", type=int, default=5000, help="USB read/write timeout")

    mark_dl = sub.add_parser("mark-downloaded", help="Mark recordings as already downloaded without transferring")
    mark_dl.add_argument("filenames", nargs="+", help="Device-side filenames to mark")
    mark_dl.add_argument("--volume-name", default=None, help="For volume devices: prefix state keys with vol:<name>/")
    mark_dl.add_argument("--plaud-account", default=None, help="For Plaud devices: prefix state keys with plaud:<account>/")

    unmark_dl = sub.add_parser("unmark-downloaded", help="Unmark recordings so they show as on-device / can be re-downloaded")
    unmark_dl.add_argument("filenames", nargs="+", help="Device-side filenames to unmark")
    unmark_dl.add_argument("--volume-name", default=None, help="For volume devices: prefix state keys with vol:<name>/")
    unmark_dl.add_argument("--plaud-account", default=None, help="For Plaud devices")

    mark_removed_p = sub.add_parser("mark-removed", help="Flag recordings as locally removed (excluded from auto-download)")
    mark_removed_p.add_argument("filenames", nargs="+", help="Device-side filenames to flag as removed")
    mark_removed_p.add_argument("--plaud-account", default=None, help="For Plaud devices")

    unmark_removed_p = sub.add_parser("unmark-removed", help="Clear the removed flag on recordings")
    unmark_removed_p.add_argument("filenames", nargs="+", help="Device-side filenames to clear removed flag on")
    unmark_removed_p.add_argument("--plaud-account", default=None, help="For Plaud devices")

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

    sub.add_parser("cached-status", help="Report the cached recording catalogue from state.json WITHOUT a USB probe (instant launch paint)")

    # Volume (mass-storage) commands
    sub.add_parser("scan-volumes", help="List mounted volumes with audio files")

    vol_status = sub.add_parser("volume-status", help="Report recordings on a mounted volume as JSON")
    vol_status.add_argument("--volume-name", required=True, help="Name/letter of the mounted volume")
    vol_status.add_argument("--subpath", default=None, help="Subdirectory within the volume to scan")

    vol_import = sub.add_parser("volume-import", help="Import one audio file from a mounted volume")
    vol_import.add_argument("filename", help="Audio filename on the volume")
    vol_import.add_argument("--volume-name", required=True, help="Name/letter of the mounted volume")
    vol_import.add_argument("--subpath", default=None, help="Subdirectory within the volume")

    vol_import_new = sub.add_parser("volume-import-new", help="Import all new audio files from a mounted volume")
    vol_import_new.add_argument("--volume-name", required=True, help="Name/letter of the mounted volume")
    vol_import_new.add_argument("--subpath", default=None, help="Subdirectory within the volume")

    # Plaud (cloud) commands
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

    if args.command == "status":
        print(json.dumps(status_payload(timeout_ms=args.timeout_ms, product_id=args.product_id), indent=2))
        return 0

    if args.command == "cached-status":
        print(json.dumps(cached_status_payload(product_id=args.product_id), indent=2))
        return 0
    if args.command == "set-output":
        config = load_config()
        output_dir = str(Path(args.path).expanduser().resolve())
        config["output_dir"] = output_dir
        save_config(config)
        print(json.dumps({"outputDir": output_dir, "configPath": str(DEFAULT_CONFIG_PATH.resolve())}, indent=2))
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
    if args.command == "plaud-status":
        config = load_config()
        state = load_state()
        output_dir = resolved_output_dir(config)
        payload = plaud_client.status_payload(output_dir, state, account_id=args.account_id)
        payload["statePath"] = str(DEFAULT_STATE_PATH.resolve())
        payload["configPath"] = str(DEFAULT_CONFIG_PATH.resolve())
        _attach_refreshed_plaud_tokens(payload, args.account_id)
        save_state(state)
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
            save_state(state)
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
            save_state(state)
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
        save_state(state)
        print(json.dumps(payload, indent=2))
        return 0
    if args.command == "mark-downloaded":
        state = load_state()
        downloads = state["downloads"]
        marked = []
        vol_prefix = f"vol:{args.volume_name}/" if args.volume_name else ""
        plaud_prefix = f"plaud:{args.plaud_account}:" if args.plaud_account else ""
        for filename in args.filenames:
            state_key = f"{plaud_prefix}{vol_prefix}{filename}"
            record = {
                **downloads.get(state_key, {}),
                "downloaded": True,
                "downloaded_at": utc_now_iso(),
                "updated_at": utc_now_iso(),
                "last_error": None,
            }
            if args.product_id is not None:
                record["product_id"] = args.product_id
            if args.plaud_account:
                record["source"] = "plaud"
                record["account_id"] = args.plaud_account
            downloads[state_key] = record
            marked.append(filename)
        save_state(state)
        print(json.dumps({"marked": marked}, indent=2))
        return 0

    if args.command == "unmark-downloaded":
        state = load_state()
        downloads = state["downloads"]
        unmarked = []
        vol_prefix = f"vol:{args.volume_name}/" if args.volume_name else ""
        plaud_prefix = f"plaud:{args.plaud_account}:" if args.plaud_account else ""
        for filename in args.filenames:
            state_key = f"{plaud_prefix}{vol_prefix}{filename}"
            record = downloads.get(state_key)
            if record is not None:
                record["downloaded"] = False
                record["downloaded_at"] = None
                record["updated_at"] = utc_now_iso()
                downloads[state_key] = record
            unmarked.append(filename)
        save_state(state)
        print(json.dumps({"unmarked": unmarked}, indent=2))
        return 0

    if args.command == "mark-removed":
        state = load_state()
        downloads = state["downloads"]
        flagged = []
        plaud_prefix = f"plaud:{args.plaud_account}:" if args.plaud_account else ""
        for filename in args.filenames:
            state_key = f"{plaud_prefix}{filename}"
            if state_key not in downloads:
                downloads[state_key] = {"downloaded": False}
            downloads[state_key]["removed"] = True
            downloads[state_key]["updated_at"] = utc_now_iso()
            flagged.append(filename)
        save_state(state)
        print(json.dumps({"removed": flagged}, indent=2))
        return 0

    if args.command == "unmark-removed":
        state = load_state()
        downloads = state["downloads"]
        cleared = []
        plaud_prefix = f"plaud:{args.plaud_account}:" if args.plaud_account else ""
        for filename in args.filenames:
            state_key = f"{plaud_prefix}{filename}"
            if state_key in downloads and "removed" in downloads[state_key]:
                del downloads[state_key]["removed"]
                downloads[state_key]["updated_at"] = utc_now_iso()
                cleared.append(filename)
        save_state(state)
        print(json.dumps({"unremoved": cleared}, indent=2))
        return 0

    if args.command == "pull":
        out_path = pull_file(
            filename=args.filename,
            out_dir=Path(args.out),
            request_id=args.request_id,
            timeout_ms=args.timeout_ms,
            product_id=args.product_id,
        )
        print(out_path)
        return 0
    if args.command == "list-files":
        dev = find_device(product_id=args.product_id)
        interface_number = prepare_device(dev)
        try:
            items = query_file_list(dev, request_id=args.request_id, timeout_ms=args.timeout_ms)
        finally:
            release_device(dev, interface_number)
        print(json.dumps(items, indent=2))
        return 0
    if args.command == "pull-block":
        dev = find_device(product_id=args.product_id)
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
        dev = find_device(product_id=args.product_id)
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
        dev = find_device(product_id=args.product_id)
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
        dev = find_device(product_id=args.product_id)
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
        result = volume_import_one(args.filename, args.volume_name, subpath=args.subpath)
        print(json.dumps(result, indent=2))
        return 0 if result.get("downloaded") else 1
    if args.command == "volume-import-new":
        result = volume_import_new(args.volume_name, subpath=args.subpath)
        print(json.dumps(result, indent=2))
        return 0

    raise AssertionError("unreachable")


if __name__ == "__main__":
    raise SystemExit(main())
