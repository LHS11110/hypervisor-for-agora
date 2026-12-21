"""Host-side hardware NVENC H.264 desktop streamer with zero-dependency RFB capture.

Reads raw/CopyRect BGRX frames from either:
- QEMU's local virtio-gpu-gl scanout VNC Unix socket (zero VSOCK pixel hop), or
- A guest Xtigervnc session over VSOCK (private per-user sessions).

Encodes frames using NVIDIA NVENC (`ffmpeg -c:v h264_nvenc -preset p1 -tune ull -zerolatency 1 -bf 0`)
into Annex-B H.264 access units, framed as:
    [u32be payloadLen][u8 flags][u32be width][u32be height][u32be tsMs][Annex-B H.264]
where flags bit 0 denotes an IDR keyframe.

Falls back cleanly when `ffmpeg`/`h264_nvenc` is unavailable or the host NVENC session
cap is reached so `manager.py` can transparently use standard RFB (noVNC).
"""
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

MAX_NVENC_SESSIONS = 4
_nvenc_slots = threading.BoundedSemaphore(MAX_NVENC_SESSIONS)
_nvenc_probe_cache = {'checked': False, 'ok': False, 'at': 0.0}
_probe_lock = threading.Lock()

# RFB encoding constants
ENC_RAW = 0
ENC_COPYRECT = 1
ENC_DESKTOP_SIZE = -223
ENC_LAST_RECT = -224

FRAME_HEADER = struct.Struct('>BIII')
LENGTH_PREFIX = struct.Struct('>I')


def nvenc_available(ttl_seconds=30.0):
    now = time.monotonic()
    with _probe_lock:
        if _nvenc_probe_cache['checked'] and now - _nvenc_probe_cache['at'] < ttl_seconds:
            return _nvenc_probe_cache['ok']
    ok = False
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg and Path('/dev/nvidia0').exists():
        try:
            out = subprocess.run(
                [ffmpeg, '-hide_banner', '-loglevel', 'error', '-encoders'],
                capture_output=True, text=True, timeout=5,
            ).stdout
            ok = 'h264_nvenc' in out
        except (OSError, subprocess.SubprocessError):
            ok = False
    with _probe_lock:
        _nvenc_probe_cache['checked'] = True
        _nvenc_probe_cache['ok'] = ok
        _nvenc_probe_cache['at'] = now
    return ok


def acquire_nvenc_slot():
    return _nvenc_slots.acquire(blocking=False)


def release_nvenc_slot():
    try:
        _nvenc_slots.release()
    except ValueError:
        pass


def _recv_exact(sock, size, pending=None):
    buf = bytearray(size)
    view = memoryview(buf)
    got = 0
    if pending:
        take = min(len(pending), size)
        view[:take] = pending[:take]
        del pending[:take]
        got = take
    while got < size:
        n = sock.recv_into(view[got:])
        if n <= 0:
            raise ConnectionError('RFB socket closed')
        got += n
    return bytes(buf)


def _split_annex_b_access_units(buffer):
    """Split an Annex-B byte stream into complete NAL-unit batches at AUD/SPS/IDR boundaries.

    Returns (list_of_(is_keyframe, au_bytes), remaining_buffer).
    """
    starts = []
    i = 0
    n = len(buffer)
    while i + 3 < n:
        pos = buffer.find(b'\x00\x00\x01', i)
        if pos < 0:
            break
        if pos > 0 and buffer[pos - 1] == 0:
            start = pos - 1
            header_pos = pos + 3
        else:
            start = pos
            header_pos = pos + 3
        if header_pos >= n:
            break
        nal_type = buffer[header_pos] & 0x1F
        starts.append((start, nal_type))
        i = header_pos + 1

    if len(starts) < 2:
        return [], buffer

    # Group contiguous parameter sets (SPS=7, PPS=8, SEI=6, AUD=9) with the following slice (1 or 5).
    units = []
    au_start = starts[0][0]
    au_key = False
    au_has_slice = False
    consumed_to = 0

    for idx in range(len(starts)):
        pos, nal = starts[idx]
        if idx > 0 and au_has_slice and nal in (1, 5, 6, 7, 9):
            units.append((au_key, bytes(buffer[au_start:pos])))
            consumed_to = pos
            au_start = pos
            au_key = False
            au_has_slice = False
        if nal in (5, 7, 8):
            if nal == 5:
                au_key = True
        if nal in (1, 5):
            au_has_slice = True

    return units, buffer[consumed_to:]


class RfbFrameClient:
    """Minimal RFB 3.8 client requesting 32bpp BGRX Raw + CopyRect + DesktopSize."""

    def __init__(self, sock, initial_bytes=b''):
        self.sock = sock
        self.send_lock = threading.Lock()
        self.fb_lock = threading.Lock()
        self._pending = bytearray(initial_bytes)
        self.width = 0
        self.height = 0
        self.fb = bytearray()
        self.dirty = False
        self.closed = False
        self.version = ''

    def _read(self, size):
        return _recv_exact(self.sock, size, self._pending)

    def handshake(self):
        greeting = self._read(12)
        if not greeting.startswith(b'RFB '):
            raise ConnectionError('Invalid RFB greeting')
        self.version = greeting.decode('ascii', 'ignore').strip()
        # Use RFB 003.008.
        self.sock.sendall(b'RFB 003.008\n')
        num_types = self._read(1)[0]
        if num_types == 0:
            reason_len = struct.unpack('>I', self._read(4))[0]
            reason = self._read(min(reason_len, 256)).decode('utf-8', 'ignore')
            raise ConnectionError(f'RFB rejected: {reason}')
        sec_types = list(self._read(num_types))
        if 1 not in sec_types:
            raise ConnectionError('RFB SecurityType None not offered')
        self.sock.sendall(b'\x01')
        sec_result = struct.unpack('>I', self._read(4))[0]
        if sec_result != 0:
            raise ConnectionError('RFB security handshake failed')
        # ClientInit: shared = 1
        self.sock.sendall(b'\x01')
        # ServerInit: width(2), height(2), pixel_format(16), name_len(4), name
        init = self._read(24)
        self.width, self.height = struct.unpack('>HH', init[:4])
        name_len = struct.unpack('>I', init[20:24])[0]
        if name_len > 0:
            self._read(min(name_len, 4096))
        with self.fb_lock:
            self.fb = bytearray(self.width * self.height * 4)

        # SetPixelFormat (20 bytes): 32bpp, depth 24, little-endian, true-color, BGRX (matches ffmpeg bgr0)
        pixfmt = struct.pack(
            '>BxxxBBBBHHHBBBxxx',
            0,
            32, 24, 0, 1,
            255, 255, 255,
            16, 8, 0,
        )
        encs = (ENC_COPYRECT, ENC_RAW, ENC_DESKTOP_SIZE, ENC_LAST_RECT)
        set_enc = struct.pack('>BxH', 2, len(encs)) + b''.join(struct.pack('>i', e) for e in encs)
        with self.send_lock:
            self.sock.sendall(pixfmt + set_enc)
        self.request_update(incremental=False)

    def request_update(self, incremental=True):
        req = struct.pack('>BBHHHH', 3, 1 if incremental else 0, 0, 0, self.width, self.height)
        with self.send_lock:
            if not self.closed:
                self.sock.sendall(req)

    def send_pointer(self, x, y, buttons):
        px = max(0, min(self.width - 1, int(x))) if self.width else 0
        py = max(0, min(self.height - 1, int(y))) if self.height else 0
        msg = struct.pack('>BBHH', 5, int(buttons) & 0xFF, px, py)
        with self.send_lock:
            if not self.closed:
                self.sock.sendall(msg)

    def send_wheel(self, x, y, dx, dy, steps=1):
        count = max(1, min(10, int(steps)))
        px = max(0, min(self.width - 1, int(x))) if self.width else 0
        py = max(0, min(self.height - 1, int(y))) if self.height else 0
        packets = bytearray()
        for _ in range(count):
            if dy < 0:
                packets += struct.pack('>BBHH', 5, 1 << 3, px, py) + struct.pack('>BBHH', 5, 0, px, py)
            elif dy > 0:
                packets += struct.pack('>BBHH', 5, 1 << 4, px, py) + struct.pack('>BBHH', 5, 0, px, py)
            if dx < 0:
                packets += struct.pack('>BBHH', 5, 1 << 5, px, py) + struct.pack('>BBHH', 5, 0, px, py)
            elif dx > 0:
                packets += struct.pack('>BBHH', 5, 1 << 6, px, py) + struct.pack('>BBHH', 5, 0, px, py)
        if packets:
            with self.send_lock:
                if not self.closed:
                    self.sock.sendall(packets)

    def send_key(self, keysym, down):
        msg = struct.pack('>BBxxI', 4, 1 if down else 0, int(keysym) & 0xFFFFFFFF)
        with self.send_lock:
            if not self.closed:
                self.sock.sendall(msg)

    def read_one_message(self):
        """Process one RFB server message. Returns True when framebuffer changed."""
        msg_type = self._read(1)[0]
        if msg_type == 0:  # FramebufferUpdate
            (num_rects,) = struct.unpack('>xH', self._read(3))
            changed = False
            for _ in range(num_rects):
                rx, ry, rw, rh, enc = struct.unpack('>HHHHi', self._read(12))
                if enc == ENC_LAST_RECT:
                    break
                if enc == ENC_DESKTOP_SIZE:
                    if 0 < rw <= 3840 and 0 < rh <= 2160:
                        with self.fb_lock:
                            self.width, self.height = rw, rh
                            self.fb = bytearray(rw * rh * 4)
                        changed = True
                    continue
                if enc == ENC_RAW:
                    raw = self._read(rw * rh * 4)
                    with self.fb_lock:
                        stride = self.width * 4
                        if rw == self.width and rx == 0 and ry + rh <= self.height:
                            off = ry * stride
                            self.fb[off:off + len(raw)] = raw
                        else:
                            row_bytes = rw * 4
                            for row in range(rh):
                                if ry + row >= self.height:
                                    break
                                dst = (ry + row) * stride + rx * 4
                                src = row * row_bytes
                                self.fb[dst:dst + row_bytes] = raw[src:src + row_bytes]
                    changed = True
                elif enc == ENC_COPYRECT:
                    sx, sy = struct.unpack('>HH', self._read(4))
                    with self.fb_lock:
                        stride = self.width * 4
                        row_bytes = rw * 4
                        copy_buf = bytearray(rh * row_bytes)
                        for row in range(rh):
                            s_off = (sy + row) * stride + sx * 4
                            copy_buf[row * row_bytes:(row + 1) * row_bytes] = self.fb[s_off:s_off + row_bytes]
                        for row in range(rh):
                            d_off = (ry + row) * stride + rx * 4
                            self.fb[d_off:d_off + row_bytes] = copy_buf[row * row_bytes:(row + 1) * row_bytes]
                    changed = True
                else:
                    raise ConnectionError(f'Unsupported RFB encoding: {enc}')
            if changed:
                self.dirty = True
            return changed
        if msg_type == 1:  # SetColourMapEntries
            self._read(3)
            count = struct.unpack('>H', self._read(2))[0]
            self._read(count * 6)
        elif msg_type == 2:  # Bell
            pass
        elif msg_type == 3:  # ServerCutText
            self._read(3)
            length = struct.unpack('>I', self._read(4))[0]
            if length > 0:
                self._read(min(length, 1024 * 1024))
        return False


def _spawn_nvenc_ffmpeg(width, height, fps, bitrate_kbps):
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise RuntimeError('ffmpeg not installed')
    br = max(500, min(20000, int(bitrate_kbps)))
    cmd = [
        ffmpeg, '-hide_banner', '-loglevel', 'error',
        '-f', 'rawvideo', '-pix_fmt', 'bgr0',
        '-s', f'{width}x{height}', '-r', str(fps),
        '-i', 'pipe:0',
        '-c:v', 'h264_nvenc',
        '-preset', 'p1',
        '-tune', 'ull',
        '-rc', 'cbr',
        '-b:v', f'{br}k',
        '-maxrate', f'{br}k',
        '-bufsize', f'{max(500, br // 2)}k',
        '-zerolatency', '1',
        '-bf', '0',
        '-g', str(fps),
        '-forced-idr', '1',
        '-pix_fmt', 'yuv420p',
        '-f', 'h264', 'pipe:1',
    ]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)


def relay_h264_stream(client_conn, client_rfile, vnc_sock, session_info, ack_state=None,
                      bitrate_kbps=5000, fps=60, touch_fn=None, initial_bytes=b''):
    """Run full-duplex NVENC H.264 stream (downstream) + JSON input channel (upstream)."""
    rfb = RfbFrameClient(vnc_sock, initial_bytes=initial_bytes)
    rfb.handshake()
    width = (rfb.width // 2) * 2
    height = (rfb.height // 2) * 2
    if width < 64 or height < 64:
        raise RuntimeError('Invalid framebuffer geometry')

    fps = max(15, min(60, int(fps or 60)))
    bitrate_kbps = max(500, min(20000, int(bitrate_kbps or 5000)))
    enc = _spawn_nvenc_ffmpeg(width, height, fps, bitrate_kbps)

    ack = {
        **session_info,
        'ok': True,
        'transport': 'h264',
        'codec': 'avc1.42e01f',
        'encoder': 'h264_nvenc',
        'width': width,
        'height': height,
        'fps': fps,
        'bitrateKbps': bitrate_kbps,
    }
    if ack_state is not None:
        ack_state['sent'] = True
    client_conn.sendall((json.dumps(ack) + '\n').encode())

    stop_event = threading.Event()
    send_lock = threading.Lock()
    state = {'width': width, 'height': height, 'enc': enc, 'bitrate': bitrate_kbps, 'force_idr': True}
    start_ns = time.monotonic_ns()

    def write_frame(is_key, au_bytes):
        ts_ms = int((time.monotonic_ns() - start_ns) // 1_000_000) & 0xFFFFFFFF
        header = FRAME_HEADER.pack(1 if is_key else 0, state['width'], state['height'], ts_ms)
        packet = LENGTH_PREFIX.pack(len(header) + len(au_bytes)) + header + au_bytes
        with send_lock:
            if not stop_event.is_set():
                client_conn.sendall(packet)

    def rfb_reader():
        try:
            while not stop_event.is_set():
                rfb.read_one_message()
                rfb.request_update(incremental=True)
        except Exception:
            stop_event.set()

    def h264_reader(proc):
        buf = bytearray()
        try:
            while not stop_event.is_set():
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                units, buf = _split_annex_b_access_units(buf)
                for is_key, au in units:
                    if au:
                        write_frame(is_key, au)
        except Exception:
            pass
        finally:
            if proc is state['enc']:
                stop_event.set()

    def frame_feeder():
        interval = 1.0 / fps
        last_touch = time.monotonic()
        try:
            while not stop_event.is_set():
                t0 = time.monotonic()
                proc = state['enc']
                if proc and proc.poll() is None and (rfb.dirty or state['force_idr']):
                    if rfb.width != state['width'] or rfb.height != state['height']:
                        nw = (rfb.width // 2) * 2
                        nh = (rfb.height // 2) * 2
                        if nw >= 64 and nh >= 64:
                            old = proc
                            proc = _spawn_nvenc_ffmpeg(nw, nh, fps, state['bitrate'])
                            state['width'], state['height'], state['enc'] = nw, nh, proc
                            threading.Thread(target=h264_reader, args=(proc,), daemon=True).start()
                            try:
                                old.kill()
                            except OSError:
                                pass
                    rfb.dirty = False
                    state['force_idr'] = False
                    with rfb.fb_lock:
                        fb_bytes = bytes(rfb.fb)
                    expected = state['width'] * state['height'] * 4
                    if len(fb_bytes) >= expected:
                        proc.stdin.write(fb_bytes[:expected])
                        proc.stdin.flush()
                if touch_fn and t0 - last_touch >= 5.0:
                    touch_fn()
                    last_touch = t0
                elapsed = time.monotonic() - t0
                remain = interval - elapsed
                if remain > 0.001:
                    stop_event.wait(remain)
        except Exception:
            stop_event.set()

    threading.Thread(target=rfb_reader, daemon=True).start()
    threading.Thread(target=h264_reader, args=(enc,), daemon=True).start()
    threading.Thread(target=frame_feeder, daemon=True).start()

    try:
        while not stop_event.is_set():
            line = client_rfile.readline(16384)
            if not line:
                break
            try:
                cmd = json.loads(line)
            except ValueError:
                continue
            ctype = cmd.get('type')
            if ctype == 'ptr':
                rfb.send_pointer(cmd.get('x', 0), cmd.get('y', 0), cmd.get('buttons', 0))
            elif ctype == 'wheel':
                rfb.send_wheel(cmd.get('x', 0), cmd.get('y', 0), cmd.get('dx', 0), cmd.get('dy', 0), cmd.get('steps', 1))
            elif ctype == 'key':
                rfb.send_key(cmd.get('keysym', 0), bool(cmd.get('down')))
            elif ctype == 'keyframe':
                state['force_idr'] = True
                rfb.request_update(incremental=False)
            elif ctype == 'bitrate':
                new_br = max(500, min(20000, int(cmd.get('bitrateKbps', state['bitrate']))))
                if new_br != state['bitrate']:
                    state['bitrate'] = new_br
                    old = state['enc']
                    proc = _spawn_nvenc_ffmpeg(state['width'], state['height'], fps, new_br)
                    state['enc'] = proc
                    state['force_idr'] = True
                    threading.Thread(target=h264_reader, args=(proc,), daemon=True).start()
                    try:
                        old.kill()
                    except OSError:
                        pass
            elif ctype == 'close':
                break
    finally:
        stop_event.set()
        rfb.closed = True
        proc = state['enc']
        if proc:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
