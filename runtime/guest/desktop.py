"""Host-only VSOCK remote desktop service (lightweight Openbox + xterm via Xtigervnc).

VNC binds strictly to 127.0.0.1 inside the canvas VM and is reachable only
through the host VSOCK relay (port 5006) after ticket verification.
Supports:
- Per-user independent sessions (`mode: "private"`, `user:<uid>`) on :10..:49
- Shared collaborative sessions (`mode: "shared"`, `shared:<id>`) on :50..:69
- Optional Chromium install/launch (kept out of the base 6 GiB image by default)
"""
import importlib.util
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import threading
import time
import zlib
from pathlib import Path

os.environ.setdefault('PATH', '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin')

PORT = 5006
IDLE_SECONDS = 300
MIN_BROWSER_FREE_BYTES = 800 * 1024 * 1024
MIN_DESKTOP_FREE_BYTES = 1200 * 1024 * 1024
MAX_SESSIONS = 12
PRIVATE_DISPLAYS = range(10, 50)
SHARED_DISPLAYS = range(50, 70)
SESSION_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')
CGROUP_ROOT = Path('/sys/fs/cgroup/agora-desktop')
STATE_ROOT = Path('/var/lib/agora-desktop')
WORKSPACE = Path('/workspace')
ALLOWED_APPS = {'terminal', 'xterm', 'files', 'editor', 'monitor', 'settings', 'chromium'}
XFCE_PACKAGES = (
    'xfce4',
    'xfce4-terminal',
    'thunar',
    'mousepad',
    'xfce4-taskmanager',
    'xfce4-systemload-plugin',
    'xfce4-netload-plugin',
    'xfce4-fsguard-plugin',
    'wmctrl',
    'adwaita-icon-theme',
    'fonts-noto-cjk',
    'dbus-x11',
)
ASSET_VERSION = 'agora-desktop-v3'
FRELOG_SVG = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
  <rect x="4" y="4" width="25" height="25" rx="4.5" fill="#4596F7"/>
  <rect x="35" y="4" width="25" height="25" rx="4.5" fill="#EB7344"/>
  <rect x="4" y="35" width="25" height="25" rx="4.5" fill="#54B586"/>
</svg>
'''
WINDOW_ID_RE = re.compile(r'^0x[0-9a-fA-F]{1,16}$')


def _png_chunk(tag, data):
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', crc)


def _write_png_rgb(path, width, height, raw_rows):
    ihdr = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(raw_rows, level=3)
    png = b'\x89PNG\r\n\x1a\n' + _png_chunk(b'IHDR', ihdr) + _png_chunk(b'IDAT', compressed) + _png_chunk(b'IEND', b'')
    path.write_bytes(png)


def _inside_round_rect(px, py, x0, y0, size, radius):
    dx = max(x0 + radius - px, 0, px - (x0 + size - radius - 1))
    dy = max(y0 + radius - py, 0, py - (y0 + size - radius - 1))
    return dx * dx + dy * dy <= radius * radius


def _generate_logo_png(path, size=64):
    bg = (19, 22, 38)
    blue = (69, 150, 247)
    coral = (235, 115, 68)
    emerald = (84, 181, 134)
    tile = int(size * 25 / 64)
    gap0 = int(size * 4 / 64)
    gap1 = int(size * 35 / 64)
    rad = max(2, int(size * 4.5 / 64))
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            c = bg
            if _inside_round_rect(x, y, gap0, gap0, tile, rad):
                c = blue
            elif _inside_round_rect(x, y, gap1, gap0, tile, rad):
                c = coral
            elif _inside_round_rect(x, y, gap0, gap1, tile, rad):
                c = emerald
            rows.extend(c)
    _write_png_rgb(path, size, size, bytes(rows))


def _generate_wallpaper_png(path, width=960, height=540):
    # Smooth low-noise indigo aurora matching FreLog palette — compresses very small over VNC.
    rows = bytearray((width * 3 + 1) * height)
    stride = width * 3 + 1
    mark_size = 76
    mx = (width - mark_size) // 2
    my = (height - mark_size) // 2 - 12
    tile = 30
    g1 = 38
    rad = 6
    tiles = (
        (mx, my, (69, 150, 247)),
        (mx + g1, my, (235, 115, 68)),
        (mx, my + g1, (84, 181, 134)),
    )
    for y in range(height):
        yn = y / height
        base_r = 16 + int(14 * yn)
        base_g = 20 + int(12 * yn)
        base_b = 40 + int(28 * (1.0 - yn * 0.5))
        grid_y = (y % 48 == 0)
        off = y * stride
        rows[off] = 0
        pos = off + 1
        # Horizontal ambient aurora weights sampled coarsely for speed.
        glow1_y = max(0.0, 1.0 - abs(yn - 0.24) * 2.2)
        glow2_y = max(0.0, 1.0 - abs(yn - 0.72) * 2.0)
        glow3_y = max(0.0, 1.0 - abs(yn - 0.28) * 2.4)
        for x in range(width):
            xn = x / width
            g1x = max(0.0, 1.0 - abs(xn - 0.18) * 1.9) * glow1_y
            g2x = max(0.0, 1.0 - abs(xn - 0.80) * 1.8) * glow2_y
            g3x = max(0.0, 1.0 - abs(xn - 0.55) * 2.0) * glow3_y
            r = base_r + int(18 * g1x + 56 * g2x + 8 * g3x)
            g = base_g + int(42 * g1x + 22 * g2x + 48 * g3x)
            b = base_b + int(76 * g1x + 28 * g2x + 36 * g3x)
            if grid_y or (x % 48 == 0):
                r += 4
                g += 5
                b += 9
            if mx <= x < mx + mark_size and my <= y < my + mark_size:
                for tx, ty, tc in tiles:
                    if tx <= x < tx + tile and ty <= y < ty + tile and _inside_round_rect(x, y, tx, ty, tile, rad):
                        r = int(r * 0.78 + tc[0] * 0.22)
                        g = int(g * 0.78 + tc[1] * 0.22)
                        b = int(b * 0.78 + tc[2] * 0.22)
                        break
            rows[pos] = 255 if r > 255 else r
            rows[pos + 1] = 255 if g > 255 else g
            rows[pos + 2] = 255 if b > 255 else b
            pos += 3
    _write_png_rgb(path, width, height, bytes(rows))


def _chown_tree(path, uid, gid):
    try:
        os.chown(path, uid, gid)
    except OSError:
        return
    if path.is_dir():
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    os.chown(os.path.join(root, name), uid, gid)
                except OSError:
                    pass


def ensure_brand_assets(home_dir, uid, gid):
    home = Path(home_dir)
    icons_dir = home / '.local' / 'share' / 'icons'
    asset_dir = home / '.local' / 'share' / 'agora-desktop'
    marker = asset_dir / 'asset-version'
    logo_svg = icons_dir / 'agora-frelog.svg'
    logo_png = icons_dir / 'agora-frelog.png'
    wallpaper = asset_dir / 'wallpaper.png'
    try:
        if marker.exists() and marker.read_text().strip() == ASSET_VERSION and wallpaper.is_file() and logo_png.is_file():
            return wallpaper, logo_png
        icons_dir.mkdir(parents=True, exist_ok=True)
        asset_dir.mkdir(parents=True, exist_ok=True)
        logo_svg.write_text(FRELOG_SVG)
        _generate_logo_png(logo_png, 64)
        _generate_wallpaper_png(wallpaper, 960, 540)
        marker.write_text(ASSET_VERSION)
        _chown_tree(home / '.local', uid, gid)
    except OSError:
        pass
    return wallpaper, logo_png


def ensure_desktop_items(home_dir, uid, gid, has_browser=False):
    home = Path(home_dir)
    desktop_dir = home / 'Desktop'
    try:
        desktop_dir.mkdir(parents=True, exist_ok=True)
        os.chown(desktop_dir, uid, gid)
    except OSError:
        return

    ws_link = desktop_dir / 'Workspace'
    if WORKSPACE.is_dir() and not ws_link.exists() and not ws_link.is_symlink():
        try:
            ws_link.symlink_to(WORKSPACE)
        except OSError:
            pass

    projects_dir = desktop_dir / 'Projects'
    if not projects_dir.exists():
        try:
            projects_dir.mkdir(exist_ok=True)
            os.chown(projects_dir, uid, gid)
        except OSError:
            pass

    readme = desktop_dir / 'README.txt'
    if not readme.exists():
        try:
            readme.write_text(
                'Agora / FreLog Remote Desktop\n'
                '=============================\n\n'
                '- Workspace/   : Canvas shared workspace (/workspace)\n'
                '- Projects/    : Personal/team project folder\n'
                '- Right-click the desktop to create files, folders, or launchers.\n'
                '- Use the top FreLog menu or bottom taskbar to switch open apps.\n'
            )
            os.chown(readme, uid, gid)
        except OSError:
            pass

    term_exec = 'xfce4-terminal' if shutil.which('xfce4-terminal') else 'xterm -fa Monospace -fs 11'
    launchers = [
        ('Terminal.desktop', 'Terminal', 'Open terminal shell', term_exec, 'utilities-terminal'),
        ('Files.desktop', 'Files', 'Browse canvas workspace', 'thunar /workspace', 'system-file-manager'),
        ('Editor.desktop', 'Editor', 'Edit text and code files', 'mousepad', 'accessories-text-editor'),
        ('System-Monitor.desktop', 'System Monitor', 'Inspect CPU, memory, and tasks', 'xfce4-taskmanager', 'utilities-system-monitor'),
        ('Settings.desktop', 'Settings', 'Desktop and display settings', 'xfce4-settings-manager', 'preferences-desktop'),
    ]
    if has_browser:
        browser_exec = 'chromium --no-sandbox --disable-dev-shm-usage --disable-smooth-scrolling' if shutil.which('chromium') else 'chromium-browser --no-sandbox --disable-dev-shm-usage --disable-smooth-scrolling'
        if gpu_accelerated():
            browser_exec += ' --ignore-gpu-blocklist --enable-webgl --use-gl=angle --use-angle=gl-egl'
        launchers.append(('Chromium.desktop', 'Chromium', 'Web browser', browser_exec, 'web-browser'))

    gio_bin = shutil.which('gio')
    for filename, name, comment, exec_cmd, icon in launchers:
        target = desktop_dir / filename
        if target.exists():
            continue
        try:
            target.write_text(
                f'[Desktop Entry]\n'
                f'Version=1.0\n'
                f'Type=Application\n'
                f'Name={name}\n'
                f'Comment={comment}\n'
                f'Exec={exec_cmd}\n'
                f'Icon={icon}\n'
                f'Terminal=false\n'
                f'StartupNotify=true\n'
            )
            os.chmod(target, 0o755)
            os.chown(target, uid, gid)
            if gio_bin:
                subprocess.run(
                    [gio_bin, 'set', str(target), 'metadata::trusted', 'true'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
        except (OSError, subprocess.SubprocessError):
            pass


def _xfce_plugin_available(name):
    return Path(f'/usr/share/xfce4/panel/plugins/{name}.desktop').is_file()


def ensure_xfce_config(home_dir, uid, gid, wallpaper, logo_png):
    home = Path(home_dir)
    xfconf_dir = home / '.config' / 'xfce4' / 'xfconf' / 'xfce-perchannel-xml'
    marker = home / '.local' / 'share' / 'agora-desktop' / 'xfce-config-version'
    try:
        if marker.exists() and marker.read_text().strip() == ASSET_VERSION:
            return
        xfconf_dir.mkdir(parents=True, exist_ok=True)
        panel_plugins_top = [1, 2, 3]  # applicationsmenu, separator(expand), optional monitors, clock, actions
        extra_entries = []
        next_id = 10
        if _xfce_plugin_available('systemload'):
            panel_plugins_top.insert(-1, next_id)
            extra_entries.append(f'''    <property name="plugin-{next_id}" type="string" value="systemload">
      <property name="cpu" type="empty"><property name="enabled" type="bool" value="true"/><property name="label" type="string" value="CPU"/></property>
      <property name="memory" type="empty"><property name="enabled" type="bool" value="true"/><property name="label" type="string" value="MEM"/></property>
      <property name="swap" type="empty"><property name="enabled" type="bool" value="false"/></property>
      <property name="uptime" type="empty"><property name="enabled" type="bool" value="false"/></property>
    </property>''')
            next_id += 1
        if _xfce_plugin_available('netload'):
            panel_plugins_top.insert(-1, next_id)
            extra_entries.append(f'''    <property name="plugin-{next_id}" type="string" value="netload">
      <property name="show-bars" type="bool" value="true"/>
      <property name="show-values" type="bool" value="true"/>
      <property name="text" type="string" value="NET"/>
    </property>''')
            next_id += 1
        if _xfce_plugin_available('fsguard'):
            panel_plugins_top.insert(-1, next_id)
            extra_entries.append(f'''    <property name="plugin-{next_id}" type="string" value="fsguard">
      <property name="mntpnt" type="string" value="/"/>
      <property name="show-size" type="bool" value="true"/>
      <property name="show-progress-bar" type="bool" value="true"/>
    </property>''')
            next_id += 1
        panel_plugins_top.append(4)  # actions

        top_ids_xml = '\n'.join(f'        <value type="int" value="{pid}"/>' for pid in panel_plugins_top)
        extra_xml = '\n'.join(extra_entries)

        panel_xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-panel" version="1.0">
  <property name="configver" type="int" value="2"/>
  <property name="panels" type="array">
    <value type="int" value="1"/>
    <value type="int" value="2"/>
    <property name="dark-mode" type="bool" value="true"/>
    <property name="panel-1" type="empty">
      <property name="position" type="string" value="p=6;x=0;y=0"/>
      <property name="length" type="uint" value="100"/>
      <property name="position-locked" type="bool" value="true"/>
      <property name="size" type="uint" value="30"/>
      <property name="icon-size" type="uint" value="18"/>
      <property name="plugin-ids" type="array">
{top_ids_xml}
      </property>
    </property>
    <property name="panel-2" type="empty">
      <property name="position" type="string" value="p=10;x=0;y=0"/>
      <property name="length" type="uint" value="100"/>
      <property name="position-locked" type="bool" value="true"/>
      <property name="size" type="uint" value="36"/>
      <property name="icon-size" type="uint" value="22"/>
      <property name="plugin-ids" type="array">
        <value type="int" value="5"/>
        <value type="int" value="6"/>
        <value type="int" value="7"/>
        <value type="int" value="8"/>
      </property>
    </property>
  </property>
  <property name="plugins" type="empty">
    <property name="plugin-1" type="string" value="applicationsmenu">
      <property name="button-icon" type="string" value="{logo_png}"/>
      <property name="button-title" type="string" value=" FreLog"/>
      <property name="show-button-title" type="bool" value="true"/>
    </property>
    <property name="plugin-2" type="string" value="separator">
      <property name="expand" type="bool" value="true"/>
      <property name="style" type="uint" value="0"/>
    </property>
    <property name="plugin-3" type="string" value="clock">
      <property name="digital-time-format" type="string" value="%m/%d %H:%M"/>
    </property>
    <property name="plugin-4" type="string" value="actions"/>
    <property name="plugin-5" type="string" value="showdesktop"/>
    <property name="plugin-6" type="string" value="tasklist">
      <property name="grouping" type="uint" value="0"/>
      <property name="flat-buttons" type="bool" value="true"/>
      <property name="show-handle" type="bool" value="false"/>
      <property name="show-labels" type="bool" value="true"/>
      <property name="include-all-workspaces" type="bool" value="false"/>
    </property>
    <property name="plugin-7" type="string" value="separator">
      <property name="expand" type="bool" value="true"/>
      <property name="style" type="uint" value="0"/>
    </property>
    <property name="plugin-8" type="string" value="pager">
      <property name="rows" type="uint" value="1"/>
    </property>
{extra_xml}
  </property>
</channel>
'''
        (xfconf_dir / 'xfce4-panel.xml').write_text(panel_xml)

        monitors = ('monitor0', 'monitorVNC-0', 'monitorVirtual-0', 'monitorVirtual-1', 'monitordefault')
        monitor_xml = '\n'.join(
            f'''      <property name="{mon}" type="empty">
        <property name="workspace0" type="empty">
          <property name="last-image" type="string" value="{wallpaper}"/>
          <property name="image-style" type="int" value="5"/>
          <property name="color-style" type="int" value="0"/>
        </property>
      </property>''' for mon in monitors
        )
        desktop_xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfce4-desktop" version="1.0">
  <property name="backdrop" type="empty">
    <property name="screen0" type="empty">
{monitor_xml}
    </property>
  </property>
  <property name="desktop-icons" type="empty">
    <property name="style" type="int" value="2"/>
    <property name="single-click" type="bool" value="false"/>
    <property name="icon-size" type="uint" value="44"/>
    <property name="font-size" type="double" value="10.0"/>
    <property name="use-custom-font-size" type="bool" value="true"/>
    <property name="file-icons" type="empty">
      <property name="show-home" type="bool" value="true"/>
      <property name="show-filesystem" type="bool" value="false"/>
      <property name="show-trash" type="bool" value="true"/>
    </property>
  </property>
</channel>
'''
        (xfconf_dir / 'xfce4-desktop.xml').write_text(desktop_xml)

        xsettings_xml = '''<?xml version="1.0" encoding="UTF-8"?>
<channel name="xsettings" version="1.0">
  <property name="Net" type="empty">
    <property name="ThemeName" type="string" value="Adwaita-dark"/>
    <property name="IconThemeName" type="string" value="Adwaita"/>
  </property>
  <property name="Gtk" type="empty">
    <property name="FontName" type="string" value="Noto Sans CJK KR 10"/>
    <property name="MonospaceFontName" type="string" value="DejaVu Sans Mono 10"/>
  </property>
  <property name="Xft" type="empty">
    <property name="DPI" type="int" value="96"/>
    <property name="Antialias" type="int" value="1"/>
    <property name="Hinting" type="int" value="1"/>
    <property name="HintStyle" type="string" value="hintslight"/>
  </property>
</channel>
'''
        (xfconf_dir / 'xsettings.xml').write_text(xsettings_xml)

        # Disable xfwm4 software compositing/shadows/animations for low-latency VNC window drags.
        xfwm4_xml = '''<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfwm4" version="1.0">
  <property name="general" type="empty">
    <property name="use_compositing" type="bool" value="false"/>
    <property name="show_frame_shadow" type="bool" value="false"/>
    <property name="show_popup_shadow" type="bool" value="false"/>
    <property name="show_dock_shadow" type="bool" value="false"/>
    <property name="box_move" type="bool" value="false"/>
    <property name="box_resize" type="bool" value="false"/>
    <property name="zoom_desktop" type="bool" value="false"/>
    <property name="theme" type="string" value="Default"/>
  </property>
</channel>
'''
        (xfconf_dir / 'xfwm4.xml').write_text(xfwm4_xml)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(ASSET_VERSION)
        _chown_tree(home / '.config', uid, gid)
    except OSError:
        pass


def _read_proc_cpu():
    try:
        parts = Path('/proc/stat').read_text().splitlines()[0].split()[1:]
        nums = [int(v) for v in parts[:8]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        return sum(nums), idle
    except (OSError, ValueError, IndexError):
        return 0, 0


def _read_proc_net():
    rx = 0
    tx = 0
    try:
        for line in Path('/proc/net/dev').read_text().splitlines()[2:]:
            if ':' not in line:
                continue
            iface, data = line.split(':', 1)
            if iface.strip() == 'lo':
                continue
            cols = data.split()
            if len(cols) >= 9:
                rx += int(cols[0])
                tx += int(cols[8])
    except (OSError, ValueError):
        pass
    return rx, tx


def _read_proc_mem():
    total = 0
    avail = 0
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemTotal:'):
                total = int(line.split()[1]) * 1024
            elif line.startswith('MemAvailable:'):
                avail = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    used = max(0, total - avail)
    pct = round((used / total) * 100, 1) if total > 0 else 0.0
    return {'usedBytes': used, 'totalBytes': total, 'percent': pct}


def _read_disk_usage():
    try:
        st = os.statvfs('/')
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = max(0, total - free)
        pct = round((used / total) * 100, 1) if total > 0 else 0.0
        return {'usedBytes': used, 'totalBytes': total, 'freeBytes': free, 'percent': pct}
    except OSError:
        return {'usedBytes': 0, 'totalBytes': 0, 'freeBytes': 0, 'percent': 0.0}


def list_open_windows(display_num):
    xprop = shutil.which('xprop')
    if not xprop:
        return [], ''
    env = {**os.environ, 'DISPLAY': f':{display_num}'}
    try:
        root_out = subprocess.check_output(
            [xprop, '-root', '_NET_CLIENT_LIST', '_NET_ACTIVE_WINDOW'],
            env=env,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return [], ''
    ids = []
    active_id = ''
    for line in root_out.splitlines():
        if '_NET_CLIENT_LIST' in line and '#' in line:
            rhs = line.split('#', 1)[1]
            for token in rhs.split(','):
                wid = token.strip()
                if WINDOW_ID_RE.fullmatch(wid):
                    ids.append(wid)
        elif '_NET_ACTIVE_WINDOW' in line and '#' in line:
            candidate = line.split('#', 1)[1].strip()
            if WINDOW_ID_RE.fullmatch(candidate) and candidate != '0x0':
                active_id = candidate
    windows = []
    for wid in ids[:24]:
        title = ''
        app_class = ''
        skip = False
        try:
            info = subprocess.check_output(
                [xprop, '-id', wid, '_NET_WM_NAME', 'WM_NAME', 'WM_CLASS', '_NET_WM_WINDOW_TYPE'],
                env=env,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.5,
            )
            for line in info.splitlines():
                if line.startswith('_NET_WM_WINDOW_TYPE'):
                    if any(k in line for k in ('DOCK', 'DESKTOP', 'SPLASH', 'NOTIFICATION')):
                        skip = True
                elif line.startswith('_NET_WM_NAME') and '=' in line:
                    m = re.search(r'"(.*)"', line.split('=', 1)[1])
                    if m and m.group(1):
                        title = m.group(1)
                elif not title and line.startswith('WM_NAME') and '=' in line:
                    m = re.search(r'"(.*)"', line.split('=', 1)[1])
                    if m and m.group(1):
                        title = m.group(1)
                elif line.startswith('WM_CLASS') and '=' in line:
                    found = re.findall(r'"([^"]+)"', line.split('=', 1)[1])
                    if found:
                        app_class = found[-1]
        except (OSError, subprocess.SubprocessError):
            continue
        if skip or not (title or app_class):
            continue
        windows.append({
            'id': wid,
            'title': (title or app_class)[:64],
            'appClass': app_class[:40],
            'active': wid.lower() == active_id.lower(),
        })
    return windows, active_id


def focus_x11_window(display_num, window_id):
    if not isinstance(window_id, str) or not WINDOW_ID_RE.fullmatch(window_id):
        return {'ok': False, 'error': 'INVALID_WINDOW', 'message': 'Invalid window id'}
    env = {**os.environ, 'DISPLAY': f':{display_num}'}
    wmctrl = shutil.which('wmctrl')
    if wmctrl:
        res = subprocess.run([wmctrl, '-i', '-a', window_id], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        return {'ok': res.returncode == 0}
    xdotool = shutil.which('xdotool')
    if xdotool:
        dec = str(int(window_id, 16))
        res = subprocess.run([xdotool, 'windowactivate', dec], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        return {'ok': res.returncode == 0}
    return {'ok': False, 'error': 'WMCTRL_MISSING', 'message': '창 전환 도구(wmctrl)가 없습니다. XFCE4를 설치하거나 재설치하세요.'}


def _load_accounts():
    spec = importlib.util.spec_from_file_location('agora_accounts', Path(__file__).with_name('accounts.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


accounts = _load_accounts()


def gpu_accelerated():
    return Path('/dev/dri/renderD128').exists()


def hw_gpu_display_ready():
    return Path('/dev/dri/card0').exists() and bool(shutil.which('Xorg'))


def _ensure_xorg_gpu_config():
    conf = Path('/etc/X11/xorg-agora-gpu.conf')
    content = (
        'Section "Device"\n'
        '  Identifier "VirtioGPU"\n'
        '  Driver "modesetting"\n'
        '  Option "AccelMethod" "glamor"\n'
        '  Option "DRI" "3"\n'
        'EndSection\n'
        'Section "Screen"\n'
        '  Identifier "Screen0"\n'
        '  Device "VirtioGPU"\n'
        'EndSection\n'
    )
    try:
        conf.parent.mkdir(parents=True, exist_ok=True)
        if not conf.exists() or conf.read_text() != content:
            conf.write_text(content)
    except OSError:
        pass
    return conf


def browser_binary():
    for candidate in ('chromium', 'chromium-browser'):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def vnc_binary():
    return shutil.which('Xtigervnc')


def xfce_binary():
    return shutil.which('startxfce4') or shutil.which('xfce4-session')


def desktop_profile():
    return 'xfce4' if xfce_binary() else 'openbox'


def installed_apps():
    return {
        'terminal': bool(shutil.which('xfce4-terminal') or shutil.which('xterm')),
        'xterm': bool(shutil.which('xterm')),
        'files': bool(shutil.which('thunar') or shutil.which('pcmanfm')),
        'editor': bool(shutil.which('mousepad') or shutil.which('leafpad')),
        'monitor': bool(shutil.which('xfce4-taskmanager')),
        'settings': bool(shutil.which('xfce4-settings-manager')),
        'chromium': bool(browser_binary()),
    }


def clamp_geometry(width, height):
    w = int(width) if isinstance(width, (int, float)) else 1280
    h = int(height) if isinstance(height, (int, float)) else 720
    w = max(640, min(1920, (w // 2) * 2))
    h = max(480, min(1080, (h // 2) * 2))
    return w, h


def session_key_and_range(mode, owner, session_id):
    if mode == 'shared':
        sid = str(session_id or 'main')
        if not SESSION_ID_RE.fullmatch(sid):
            raise ValueError('Invalid shared desktop session id')
        return f'shared:{sid}', SHARED_DISPLAYS
    if type(owner) is not int or owner <= 0:
        raise ValueError('Invalid desktop owner')
    return f'user:{owner}', PRIVATE_DISPLAYS


def _free_bytes():
    try:
        st = os.statvfs('/')
        return st.f_bavail * st.f_frsize
    except OSError:
        return 0


class DesktopSession:
    def __init__(self, key, mode, display, width, height, account):
        self.key = key
        self.mode = mode
        self.display = display
        self.port = 5900 + display
        self.width = width
        self.height = height
        self.account = account
        self.uid = int(account['uid'])
        self.gid = int(account['gid'])
        self.username = str(account['username'])
        self.home_dir = str(account['homeDir'])
        self.runtime_dir = STATE_ROOT / re.sub(r'[^a-zA-Z0-9_-]', '_', key)
        self.group = None
        self.vnc_proc = None
        self.wm_proc = None
        self.hw_gpu_display = False
        self.clients = 0
        self.last_active = time.monotonic()
        self.lock = threading.Lock()
        self._start()

    def _demote(self):
        def apply():
            os.setsid()
            os.setgid(self.gid)
            os.setuid(self.uid)
        return apply

    def _env(self):
        xdg = self.runtime_dir / 'xdg'
        xdg.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(xdg, self.uid, self.gid)
            os.chmod(xdg, 0o700)
        except OSError:
            pass
        return {
            'HOME': self.home_dir,
            'USER': self.username,
            'LOGNAME': self.username,
            'DISPLAY': f':{self.display}',
            'XDG_RUNTIME_DIR': str(xdg),
            'LANG': 'C.UTF-8',
            'PATH': f'{self.home_dir}/.local/bin:/opt/node/22/bin:/opt/agora/python-tools:/workspace/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
        }

    def _start(self):
        binary = vnc_binary()
        if not binary:
            raise RuntimeError('DESKTOP_NOT_INSTALLED')
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(self.runtime_dir, self.uid, self.gid)
            os.chmod(self.runtime_dir, 0o700)
        except OSError:
            pass
        # Bounded cgroup per desktop session so runaway GUI apps cannot exhaust the VM.
        try:
            CGROUP_ROOT.mkdir(parents=True, exist_ok=True)
            (CGROUP_ROOT / 'cgroup.subtree_control').write_text('+memory +pids')
            grp = CGROUP_ROOT / re.sub(r'[^a-zA-Z0-9_-]', '_', self.key)
            grp.mkdir(exist_ok=True)
            (grp / 'pids.max').write_text('256')
            self.group = grp
        except OSError:
            self.group = None

        # Pre-generate branded wallpaper, logo, desktop launchers, and XFCE4 two-panel layout (cached).
        wallpaper, logo_png = ensure_brand_assets(self.home_dir, self.uid, self.gid)
        ensure_desktop_items(self.home_dir, self.uid, self.gid, has_browser=bool(browser_binary()))
        ensure_xfce_config(self.home_dir, self.uid, self.gid, wallpaper, logo_png)

        env = self._env()
        Path('/tmp/.X11-unix').mkdir(parents=True, exist_ok=True)
        lock_file = Path(f'/tmp/.X{self.display}-lock')
        sock_file = Path(f'/tmp/.X11-unix/X{self.display}')
        lock_file.unlink(missing_ok=True)
        sock_file.unlink(missing_ok=True)

        if self.mode == 'shared' and self.display == 0 and hw_gpu_display_ready():
            xorg_bin = shutil.which('Xorg')
            xorg_conf = _ensure_xorg_gpu_config()
            self.hw_gpu_display = True
            self.vnc_proc = subprocess.Popen(
                [xorg_bin, ':0', '-config', str(xorg_conf), '-nolisten', 'tcp', '-noreset', '-keeptty'],
                env=env,
                cwd=self.home_dir if Path(self.home_dir).is_dir() else str(WORKSPACE),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if self.vnc_proc.poll() is not None:
                    self.hw_gpu_display = False
                    raise RuntimeError('DESKTOP_GPU_XORG_FAILED')
                if sock_file.exists():
                    break
                time.sleep(0.02)
            else:
                self.stop()
                raise RuntimeError('DESKTOP_START_TIMEOUT')
        else:
            self.hw_gpu_display = False
            self.vnc_proc = subprocess.Popen(
                [
                    binary, f':{self.display}',
                    '-localhost', 'yes',
                    '-rfbport', str(self.port),
                    '-SecurityTypes', 'None',
                    '-geometry', f'{self.width}x{self.height}',
                    '-depth', '24',
                    '-dpi', '96',
                    '-AlwaysShared',
                    '-AcceptSetDesktopSize=1',
                    '-AcceptCutText=1',
                    '-SendCutText=1',
                    '-nolisten', 'tcp',
                    '-desktop', f'FreLog {self.mode} ({desktop_profile()})',
                ],
                env=env,
                cwd=self.home_dir if Path(self.home_dir).is_dir() else str(WORKSPACE),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                preexec_fn=self._demote(),
            )
            # Poll loopback RFB port at 20ms for faster first-frame readiness.
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if self.vnc_proc.poll() is not None:
                    raise RuntimeError('DESKTOP_START_FAILED')
                try:
                    with socket.create_connection(('127.0.0.1', self.port), timeout=0.15):
                        break
                except OSError:
                    time.sleep(0.02)
            else:
                self.stop()
                raise RuntimeError('DESKTOP_START_TIMEOUT')

        if self.group:
            try:
                (self.group / 'cgroup.procs').write_text(str(self.vnc_proc.pid))
            except OSError:
                pass

        # Paint a matching dark indigo backdrop immediately before the WM finishes rendering.
        xsetroot = shutil.which('xsetroot')
        if xsetroot:
            try:
                subprocess.Popen([xsetroot, '-solid', '#151a30'], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=self._demote())
            except OSError:
                pass

        self.profile = desktop_profile()
        wm_cmd = None
        if self.profile == 'xfce4':
            xfce_bin = xfce_binary()
            dbus_run = shutil.which('dbus-run-session')
            wm_cmd = [dbus_run, xfce_bin] if dbus_run else [xfce_bin]
            env['XDG_CURRENT_DESKTOP'] = 'XFCE'
            env['DESKTOP_SESSION'] = 'xfce'
        else:
            wm_bin = shutil.which('openbox-session') or shutil.which('openbox')
            if wm_bin:
                wm_cmd = [wm_bin]
        if wm_cmd:
            self.wm_proc = subprocess.Popen(
                wm_cmd,
                env=env,
                cwd=str(WORKSPACE) if WORKSPACE.is_dir() else self.home_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                preexec_fn=self._demote(),
            )
            if self.group:
                try:
                    (self.group / 'cgroup.procs').write_text(str(self.wm_proc.pid))
                except OSError:
                    pass
        if self.profile == 'xfce4' and wallpaper.is_file():
            threading.Thread(target=self._apply_live_wallpaper, args=(env, wallpaper), daemon=True).start()
        elif self.profile != 'xfce4':
            self.launch_app('xterm')

    def _apply_live_wallpaper(self, env, wallpaper):
        xfconf_q = shutil.which('xfconf-query')
        if not xfconf_q:
            return
        for _ in range(12):
            time.sleep(0.5)
            if not self.alive():
                return
            try:
                out = subprocess.check_output(
                    [xfconf_q, '-c', 'xfce4-desktop', '-l'],
                    env=env,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=2,
                    preexec_fn=self._demote(),
                )
            except (OSError, subprocess.SubprocessError):
                continue
            props = [line.strip() for line in out.splitlines() if line.strip().endswith('/last-image')]
            if not props:
                continue
            for prop in props:
                subprocess.run([xfconf_q, '-c', 'xfce4-desktop', '-p', prop, '-s', str(wallpaper)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, preexec_fn=self._demote())
                style_prop = prop.rsplit('/', 1)[0] + '/image-style'
                subprocess.run([xfconf_q, '-c', 'xfce4-desktop', '-p', style_prop, '-s', '5'], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, preexec_fn=self._demote())
            return

    def alive(self):
        return self.vnc_proc is not None and self.vnc_proc.poll() is None

    def launch_app(self, app):
        if app not in ALLOWED_APPS:
            raise ValueError('Unsupported desktop application')
        if app == 'chromium':
            exe = browser_binary()
            if not exe:
                return {'ok': False, 'error': 'BROWSER_NOT_INSTALLED', 'message': 'Chromium이 아직 설치되어 있지 않습니다.'}
            if gpu_accelerated():
                cmd = [exe, '--no-sandbox', '--disable-dev-shm-usage', '--disable-smooth-scrolling', '--ignore-gpu-blocklist', '--enable-webgl', '--use-gl=angle', '--use-angle=gl-egl']
            else:
                cmd = [exe, '--no-sandbox', '--disable-dev-shm-usage', '--disable-smooth-scrolling', '--disable-gpu']
        elif app == 'terminal':
            exe = shutil.which('xfce4-terminal') or shutil.which('xterm')
            if not exe:
                return {'ok': False, 'error': 'APP_MISSING', 'message': '터미널을 찾을 수 없습니다.'}
            cmd = [exe] if Path(exe).name == 'xfce4-terminal' else [exe, '-fa', 'Monospace', '-fs', '11']
        elif app == 'files':
            exe = shutil.which('thunar') or shutil.which('pcmanfm')
            if not exe:
                return {'ok': False, 'error': 'APP_MISSING', 'message': '파일 관리자(Thunar)가 설치되어 있지 않습니다. XFCE 데스크톱을 설치하세요.'}
            cmd = [exe, str(WORKSPACE) if WORKSPACE.is_dir() else self.home_dir]
        elif app == 'editor':
            exe = shutil.which('mousepad') or shutil.which('leafpad')
            if not exe:
                return {'ok': False, 'error': 'APP_MISSING', 'message': '텍스트 편집기(Mousepad)가 설치되어 있지 않습니다. XFCE 데스크톱을 설치하세요.'}
            cmd = [exe]
        elif app == 'monitor':
            exe = shutil.which('xfce4-taskmanager')
            if not exe:
                return {'ok': False, 'error': 'APP_MISSING', 'message': '작업 관리자(xfce4-taskmanager)가 설치되어 있지 않습니다. XFCE 데스크톱을 설치하세요.'}
            cmd = [exe]
        elif app == 'settings':
            exe = shutil.which('xfce4-settings-manager')
            if not exe:
                return {'ok': False, 'error': 'APP_MISSING', 'message': '설정 관리자(xfce4-settings-manager)가 설치되어 있지 않습니다. XFCE 데스크톱을 설치하세요.'}
            cmd = [exe]
        else:
            exe = shutil.which('xterm')
            if not exe:
                return {'ok': False, 'error': 'APP_MISSING', 'message': 'xterm을 찾을 수 없습니다.'}
            cmd = [exe, '-fa', 'Monospace', '-fs', '11']
        proc = subprocess.Popen(
            cmd,
            env=self._env(),
            cwd=str(WORKSPACE) if WORKSPACE.is_dir() else self.home_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=self._demote(),
        )
        if self.group:
            try:
                (self.group / 'cgroup.procs').write_text(str(proc.pid))
            except OSError:
                pass
        self.last_active = time.monotonic()
        return {'ok': True, 'app': app, 'pid': proc.pid}

    def info(self):
        return {
            'session': self.key,
            'mode': self.mode,
            'display': self.display,
            'width': self.width,
            'height': self.height,
            'clients': self.clients,
            'alive': self.alive(),
            'desktopProfile': getattr(self, 'profile', desktop_profile()),
            'xfceInstalled': bool(xfce_binary()),
            'browserInstalled': bool(browser_binary()),
            'installedApps': installed_apps(),
            'gpuAccelerated': gpu_accelerated(),
            'hwGpuDisplay': self.hw_gpu_display,
        }

    def stop(self):
        for proc in (self.wm_proc, self.vnc_proc):
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
        if self.group:
            try:
                (self.group / 'cgroup.kill').write_text('1')
            except OSError:
                pass
        for proc in (self.wm_proc, self.vnc_proc):
            if proc:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
        if self.group:
            try:
                self.group.rmdir()
            except OSError:
                pass
        Path(f'/tmp/.X{self.display}-lock').unlink(missing_ok=True)
        Path(f'/tmp/.X11-unix/X{self.display}').unlink(missing_ok=True)


class DesktopService:
    def __init__(self):
        self.sessions = {}
        self.lock = threading.RLock()
        self.browser_job = None
        self.browser_error = ''
        self.desktop_job = None
        self.desktop_error = ''
        self._last_cpu = _read_proc_cpu()
        self._last_net = _read_proc_net()
        self._last_sample_at = time.monotonic()

    def sample_system_stats(self):
        now = time.monotonic()
        with self.lock:
            dt = max(0.05, now - self._last_sample_at)
            cur_cpu = _read_proc_cpu()
            cur_net = _read_proc_net()
            prev_cpu = self._last_cpu
            prev_net = self._last_net
            self._last_cpu = cur_cpu
            self._last_net = cur_net
            self._last_sample_at = now
        total_delta = max(0, cur_cpu[0] - prev_cpu[0])
        idle_delta = max(0, cur_cpu[1] - prev_cpu[1])
        cpu_pct = round((1.0 - idle_delta / total_delta) * 100, 1) if total_delta > 0 else 0.0
        cpu_pct = max(0.0, min(100.0, cpu_pct))
        rx_rate = max(0.0, (cur_net[0] - prev_net[0]) / dt)
        tx_rate = max(0.0, (cur_net[1] - prev_net[1]) / dt)
        return {
            'cpuPercent': cpu_pct,
            'memory': _read_proc_mem(),
            'network': {'rxBytesPerSec': round(rx_rate), 'txBytesPerSec': round(tx_rate), 'rxTotalBytes': cur_net[0], 'txTotalBytes': cur_net[1]},
            'disk': _read_disk_usage(),
        }

    def _reap(self):
        now = time.monotonic()
        dead = []
        for key, session in self.sessions.items():
            if not session.alive() or (session.clients <= 0 and now - session.last_active > IDLE_SECONDS):
                dead.append(key)
        for key in dead:
            sess = self.sessions.pop(key, None)
            if sess:
                try:
                    sess.stop()
                except OSError:
                    pass

    def _pick_display(self, display_range):
        used = {s.display for s in self.sessions.values()}
        for candidate in display_range:
            if candidate not in used:
                return candidate
        raise RuntimeError('DESKTOP_CAPACITY_FULL')

    def ensure_session(self, mode, owner, session_id, width, height, is_admin=False, nickname=''):
        if not vnc_binary():
            return None, {'error': 'DESKTOP_NOT_INSTALLED', 'message': '원격 데스크톱 패키지가 포함된 VM 이미지로 업그레이드하세요.'}
        key, display_range = session_key_and_range(mode, owner, session_id)
        w, h = clamp_geometry(width, height)
        with self.lock:
            self._reap()
            existing = self.sessions.get(key)
            if existing and existing.alive():
                existing.last_active = time.monotonic()
                return existing, None
            if len(self.sessions) >= MAX_SESSIONS:
                return None, {'error': 'DESKTOP_CAPACITY_FULL', 'message': '실행 중인 원격 데스크톱 세션 한도에 도달했습니다.'}
            # Shared desktop runs under the shared workspace account (owner=1 or initiator account).
            account = accounts.get_account(owner if mode == 'private' else max(1, int(owner)), is_admin=bool(is_admin), nickname=str(nickname or ''))
            if mode == 'shared' and hw_gpu_display_ready() and 0 not in {s.display for s in self.sessions.values()}:
                display = 0
            else:
                display = self._pick_display(display_range)
            try:
                sess = DesktopSession(key, mode, display, w, h, account)
            except RuntimeError as err:
                code = str(err)
                return None, {'error': code, 'message': '원격 데스크톱을 시작하지 못했습니다.'}
            self.sessions[key] = sess
            return sess, None

    def _start_browser_install(self):
        if browser_binary():
            return {'ok': True, 'browserInstalled': True, 'installing': False}
        free = _free_bytes()
        if free < MIN_BROWSER_FREE_BYTES:
            return {'ok': False, 'error': 'DISK_LOW', 'message': 'Chromium 설치에는 최소 800MB의 디스크 여유 공간이 필요합니다.'}
        with self.lock:
            if self.browser_job and self.browser_job.is_alive():
                return {'ok': True, 'browserInstalled': False, 'installing': True}
            self.browser_error = ''

            def run_install():
                env = {**os.environ, 'DEBIAN_FRONTEND': 'noninteractive'}
                try:
                    subprocess.run(['apt-get', 'update'], env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
                    subprocess.run(['apt-get', 'install', '-y', '--no-install-recommends', 'chromium'], env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300)
                except subprocess.SubprocessError as err:
                    self.browser_error = str(err)[:240]

            t = threading.Thread(target=run_install, daemon=True)
            self.browser_job = t
            t.start()
            return {'ok': True, 'browserInstalled': False, 'installing': True}

    def _start_desktop_install(self):
        if xfce_binary():
            return {'ok': True, 'xfceInstalled': True, 'xfceInstalling': False, 'desktopProfile': 'xfce4'}
        free = _free_bytes()
        if free < MIN_DESKTOP_FREE_BYTES:
            return {'ok': False, 'error': 'DISK_LOW_DESKTOP', 'message': 'XFCE4 데스크톱 설치에는 최소 1.2GB의 디스크 여유 공간이 필요합니다.'}
        with self.lock:
            if self.desktop_job and self.desktop_job.is_alive():
                return {'ok': True, 'xfceInstalled': False, 'xfceInstalling': True, 'desktopProfile': desktop_profile()}
            self.desktop_error = ''

            def run_install():
                env = {**os.environ, 'DEBIAN_FRONTEND': 'noninteractive'}
                try:
                    subprocess.run(['apt-get', 'update'], env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
                    subprocess.run(['apt-get', 'install', '-y', '--no-install-recommends', *XFCE_PACKAGES], env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=420)
                except subprocess.SubprocessError as err:
                    self.desktop_error = str(err)[:240]

            t = threading.Thread(target=run_install, daemon=True)
            self.desktop_job = t
            t.start()
            return {'ok': True, 'xfceInstalled': False, 'xfceInstalling': True, 'desktopProfile': desktop_profile()}

    def handle(self, request):
        if not isinstance(request, dict):
            return {'error': 'INVALID_REQUEST', 'message': 'Invalid desktop request'}
        op = request.get('operation')
        if op == 'activity':
            with self.lock:
                self._reap()
                active_clients = sum(max(0, s.clients) for s in self.sessions.values())
                return {'sessions': len(self.sessions), 'clients': active_clients}
        if op == 'status':
            with self.lock:
                self._reap()
                installing = bool(self.browser_job and self.browser_job.is_alive())
                desktop_installing = bool(self.desktop_job and self.desktop_job.is_alive())
                return {
                    'installed': bool(vnc_binary()),
                    'desktopProfile': desktop_profile(),
                    'xfceInstalled': bool(xfce_binary()),
                    'xfceInstalling': desktop_installing,
                    'xfceError': self.desktop_error,
                    'installedApps': installed_apps(),
                    'browserInstalled': bool(browser_binary()),
                    'browserInstalling': installing,
                    'browserError': self.browser_error,
                    'gpuAccelerated': gpu_accelerated(),
                    'sessions': [s.info() for s in self.sessions.values()],
                    'freeBytes': _free_bytes(),
                }
        if op == 'install_browser':
            return self._start_browser_install()
        if op == 'install_desktop':
            return self._start_desktop_install()
        mode = request.get('mode', 'private')
        if mode not in ('private', 'shared'):
            return {'error': 'INVALID_MODE', 'message': 'Invalid desktop mode'}
        owner = request.get('owner')
        session_id = request.get('sessionId', 'main')
        if op == 'start':
            sess, err = self.ensure_session(mode, owner, session_id, request.get('width', 1280), request.get('height', 720), request.get('isAdmin', False), request.get('nickname', ''))
            return err if err else {'ok': True, **sess.info()}
        if op == 'stop':
            key, _ = session_key_and_range(mode, owner, session_id)
            with self.lock:
                sess = self.sessions.pop(key, None)
            if sess:
                sess.stop()
            return {'ok': True, 'stopped': bool(sess)}
        if op == 'telemetry':
            mode = request.get('mode', 'private')
            owner = request.get('owner')
            session_id = request.get('sessionId', 'main')
            target_display = None
            with self.lock:
                self._reap()
                installing = bool(self.browser_job and self.browser_job.is_alive())
                desktop_installing = bool(self.desktop_job and self.desktop_job.is_alive())
                sess = None
                if mode in ('private', 'shared'):
                    try:
                        key, _ = session_key_and_range(mode, owner, session_id)
                        sess = self.sessions.get(key)
                    except ValueError:
                        sess = None
                if sess and sess.alive():
                    target_display = sess.display
            # Query X11 windows outside self.lock so xprop subprocesses never stall VNC session operations.
            windows, active_window_id = list_open_windows(target_display) if target_display is not None else ([], '')
            return {
                'ok': True,
                'stats': self.sample_system_stats(),
                'windows': windows,
                'activeWindowId': active_window_id,
                'desktopProfile': desktop_profile(),
                'xfceInstalled': bool(xfce_binary()),
                'xfceInstalling': desktop_installing,
                'xfceError': self.desktop_error,
                'installedApps': installed_apps(),
                'browserInstalled': bool(browser_binary()),
                'browserInstalling': installing,
                'browserError': self.browser_error,
                'gpuAccelerated': gpu_accelerated(),
            }
        if op == 'focus_window':
            mode = request.get('mode', 'private')
            if mode not in ('private', 'shared'):
                return {'error': 'INVALID_MODE', 'message': 'Invalid desktop mode'}
            key, _ = session_key_and_range(mode, request.get('owner'), request.get('sessionId', 'main'))
            with self.lock:
                sess = self.sessions.get(key)
            if not sess or not sess.alive():
                return {'ok': False, 'error': 'DESKTOP_NOT_RUNNING', 'message': 'Desktop session is not running'}
            return focus_x11_window(sess.display, request.get('windowId'))
        if op == 'launch_app':
            sess, err = self.ensure_session(mode, owner, session_id, request.get('width', 1280), request.get('height', 720), request.get('isAdmin', False), request.get('nickname', ''))
            if err:
                return err
            return sess.launch_app(request.get('app'))
        return {'error': 'INVALID_OPERATION', 'message': 'Unsupported desktop operation'}

    def _pipe_connect(self, conn, request, initial_bytes=b''):
        mode = request.get('mode', 'private')
        if mode not in ('private', 'shared'):
            conn.sendall((json.dumps({'ok': False, 'error': 'INVALID_MODE', 'message': 'Invalid desktop mode'}) + '\n').encode())
            return
        sess, err = self.ensure_session(
            mode,
            request.get('owner'),
            request.get('sessionId', 'main'),
            request.get('width', 1280),
            request.get('height', 720),
            request.get('isAdmin', False),
            request.get('nickname', ''),
        )
        if err:
            conn.sendall((json.dumps({'ok': False, **err}) + '\n').encode())
            return
        if sess.hw_gpu_display:
            # Host reads QEMU's virtio-gpu-gl scanout directly via qemu-vnc.sock (zero VSOCK pixel copy);
            # keep this control socket open purely to hold the session client reference count.
            with self.lock:
                sess.clients += 1
                sess.last_active = time.monotonic()
            try:
                conn.sendall((json.dumps({'ok': True, **sess.info()}) + '\n').encode())
                while True:
                    data = conn.recv(256)
                    if not data:
                        return
                    sess.last_active = time.monotonic()
            finally:
                with self.lock:
                    sess.clients = max(0, sess.clients - 1)
                    sess.last_active = time.monotonic()
        try:
            vnc = socket.create_connection(('127.0.0.1', sess.port), timeout=5)
            vnc.setblocking(True)
            # Disable Nagle on loopback TCP so 6-byte mouse and 8-byte key events flush immediately.
            vnc.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            conn.sendall((json.dumps({'ok': False, 'error': 'DESKTOP_UNREACHABLE', 'message': 'VNC 서버에 연결할 수 없습니다.'}) + '\n').encode())
            return
        with self.lock:
            sess.clients += 1
            sess.last_active = time.monotonic()
        try:
            conn.sendall((json.dumps({'ok': True, **sess.info()}) + '\n').encode())
            if initial_bytes:
                vnc.sendall(initial_bytes)
            buf = bytearray(131072)
            view = memoryview(buf)
            last_touch = time.monotonic()
            while True:
                readable, _, _ = select.select([conn, vnc], [], [], 30)
                if not readable:
                    sess.last_active = time.monotonic()
                    last_touch = sess.last_active
                    continue
                for src in readable:
                    count = src.recv_into(view)
                    if count <= 0:
                        return
                    (vnc if src is conn else conn).sendall(view[:count])
                now = time.monotonic()
                if now - last_touch >= 0.5:
                    sess.last_active = now
                    last_touch = now
        finally:
            try:
                vnc.close()
            except OSError:
                pass
            with self.lock:
                sess.clients = max(0, sess.clients - 1)
                sess.last_active = time.monotonic()

    def _client(self, conn):
        try:
            conn.settimeout(30)
            buf = bytearray()
            while b'\n' not in buf:
                if len(buf) > 65536:
                    return
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf.extend(chunk)
            line, _, extra = bytes(buf).partition(b'\n')
            request = json.loads(line)
            if request.get('operation') == 'connect':
                self._pipe_connect(conn, request, extra)
                return
            response = self.handle(request)
            conn.sendall((json.dumps(response) + '\n').encode())
        except Exception as err:
            try:
                conn.sendall((json.dumps({'error': 'DESKTOP_ERROR', 'message': str(err)[:240]}) + '\n').encode())
            except OSError:
                pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def serve(self):
        listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        listener.bind((socket.VMADDR_CID_ANY, PORT))
        listener.listen(16)
        while True:
            conn, _ = listener.accept()
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()
