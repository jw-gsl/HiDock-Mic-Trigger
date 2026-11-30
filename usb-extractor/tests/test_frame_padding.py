"""The top byte of a frame's length field counts padding, not payload.

2026Nov30-134727-Rec82.hda failed to download twice, 1,524 bytes short:
its last transfer frame's length field was `01 00 05 f4`, 1,524 bytes of
audio plus 1 padding byte, which the extractor read as a 16,778,740-byte
payload and then waited for.
"""
from __future__ import annotations

import struct

import extractor
from extractor import (
    CMD_TRANSFER,
    HEADER,
    extract_frames,
    parse_frame,
    split_length_field,
    transfer_file_stream_to_path,
)


def frame(cmd: int, req: int, payload: bytes, padding: int = 0) -> bytes:
    return (
        HEADER
        + struct.pack(">H", cmd)
        + struct.pack(">I", req)
        + struct.pack(">I", (padding << 24) | len(payload))
        + payload
        + b"\x00" * padding
    )


def test_split_length_field():
    assert split_length_field(0x010005F4) == (1524, 1)
    assert split_length_field(8180) == (8180, 0)


def test_parse_frame_ignores_padding():
    assert parse_frame(frame(5, 7, b"abc", padding=1)) == (5, 7, b"abc")


def test_extract_frames_skips_padding_before_the_next_frame():
    buf = frame(5, 1, b"abc", padding=2) + frame(5, 2, b"def")
    frames, rest = extract_frames(buf)
    assert [f[2] for f in frames] == [b"abc", b"def"]
    assert rest == b""


class FakeDevice:
    """Replays the transfer once the CMD_TRANSFER request is written."""

    def __init__(self, chunks: list[bytes]):
        self.chunks = chunks
        self.armed = False

    def write(self, _endpoint, data, timeout=None):
        if struct.unpack(">H", bytes(data[2:4]))[0] == CMD_TRANSFER:
            self.armed = True
        return len(data)

    def read(self, _endpoint, _size, timeout=None):
        if self.armed and self.chunks:
            return self.chunks.pop(0)
        raise extractor.usb.core.USBTimeoutError()


def test_download_completes_when_the_last_frame_is_padded(tmp_path):
    body = bytes(range(256)) * 32  # 8,192 bytes
    tail = b"\xff" * 1524
    req = 0x100
    dev = FakeDevice([frame(CMD_TRANSFER, req, body), frame(CMD_TRANSFER, req, tail, padding=1)])
    out = tmp_path / "rec.mp3"
    n = transfer_file_stream_to_path(
        dev, "2026Nov30-134727-Rec82.hda", total_length=len(body) + len(tail),
        out_path=out, request_id=req, timeout_ms=1,
    )
    assert n == len(body) + len(tail)
    assert out.read_bytes() == body + tail
