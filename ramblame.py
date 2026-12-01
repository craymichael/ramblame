#!/usr/bin/env python3
"""
ramblame - which *applications* are using my RAM?

Tools like htop list hundreds of processes, and adding up their RSS
over-counts badly: a browser with 40 processes counts the same shared
libraries and shared memory 40 times. ramblame instead:

  * measures PSS (Proportional Set Size): each shared page is split evenly
    between the processes that share it, so per-app numbers add up to the
    real total. Also shows Private/USS (roughly what you get back by closing
    the app), swap, GPU memory (NVIDIA), and summed RSS for comparison.
  * groups processes into applications using the process tree. Every
    firefox/slack/steam helper is counted under the app that started it.
    Shells, terminals, tmux and sudo are treated as containers, so a
    program you run in a terminal counts as its own app, not as "kitty".
  * re-runs only the data-collection step through sudo when it isn't
    already root (other users' processes can't be measured without it).
    The display stays with your user.

Examples:
  ramblame              top 20 apps
  ramblame -w           live view (like htop, but per application)
  ramblame -t           also break each app down by process type
  ramblame -f firefox   just firefox, broken down
  ramblame -g name      group by process name instead of process tree
  ramblame --gui        treemap in a window (needs matplotlib)
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

# ════════════════════════════════════════════════════════════════════════════
# Collection (stdlib only - this part may run as root via sudo)
# ════════════════════════════════════════════════════════════════════════════

_ROLLUP_FIELDS = {
    b'Rss': 'rss', b'Pss': 'pss', b'Pss_Anon': 'pss_anon',
    b'Pss_File': 'pss_file', b'Pss_Shmem': 'pss_shmem',
    b'Private_Clean': 'uss', b'Private_Dirty': 'uss', b'SwapPss': 'swap',
}
_KEEP_ARGS, _ARG_LEN = 12, 300


def _read_rollup(base):
    """Memory stats for one process (bytes), or None if permission denied."""
    mem = dict.fromkeys(set(_ROLLUP_FIELDS.values()), 0)
    try:
        with open(base + '/smaps_rollup', 'rb') as f:
            data = f.read()
    except PermissionError:
        return None
    for line in data.splitlines():
        key, _, rest = line.partition(b':')
        field = _ROLLUP_FIELDS.get(key)
        if field:
            mem[field] += int(rest.split()[0]) * 1024
    return mem


def _users():
    users = {}
    try:
        with open('/etc/passwd') as f:
            for line in f:
                parts = line.split(':')
                if len(parts) > 2:
                    users.setdefault(int(parts[2]), parts[0])
    except OSError:
        pass
    return users


def _meminfo():
    out = {}
    with open('/proc/meminfo') as f:
        for line in f:
            key, _, rest = line.partition(':')
            vals = rest.split()
            if vals:
                out[key] = int(vals[0]) * (1024 if len(vals) > 1 else 1)
    try:  # ZFS ARC shows up as "used" memory, which confuses people
        with open('/proc/spl/kstat/zfs/arcstats') as f:
            for line in f:
                parts = line.split()
                if parts and parts[0] == 'size':
                    out['ZfsArc'] = int(parts[2])
    except OSError:
        pass
    return out


def _nvidia():
    """Per-PID VRAM usage plus totals per GPU, via nvidia-smi."""
    exe = shutil.which('nvidia-smi')
    if not exe:
        return {}, []
    try:
        import xml.etree.ElementTree as ET
        xml = subprocess.run([exe, '-q', '-x'], capture_output=True,
                             timeout=4, check=True).stdout
        root = ET.fromstring(xml)
    except Exception:
        return {}, []

    def mib(text):
        m = re.match(r'\s*(\d+)\s*MiB', text or '')
        return int(m.group(1)) * 1024 ** 2 if m else 0

    per_pid, gpus = {}, []
    for gpu in root.iter('gpu'):
        fb = gpu.find('fb_memory_usage')
        if fb is not None:
            gpus.append({'name': gpu.findtext('product_name', 'GPU'),
                         'used': mib(fb.findtext('used')),
                         'total': mib(fb.findtext('total'))})
        for p in gpu.iter('process_info'):
            try:
                pid = int(p.findtext('pid'))
            except (TypeError, ValueError):
                continue
            per_pid[pid] = per_pid.get(pid, 0) + mib(p.findtext('used_memory'))
    return per_pid, gpus


def collect(exclude=()):
    """Snapshot of every process's memory + system memory info."""
    users = _users()
    page = os.sysconf('SC_PAGE_SIZE')
    procs, unreadable, unreadable_rss = [], 0, 0
    exclude = set(exclude) | {os.getpid()}
    for d in os.listdir('/proc'):
        if not d.isdigit() or int(d) in exclude:
            continue
        pid, base = int(d), '/proc/' + d
        try:
            with open(base + '/stat', 'rb') as f:
                stat = f.read().decode(errors='replace')
            comm = stat[stat.index('(') + 1:stat.rindex(')')]
            ppid = int(stat[stat.rindex(')') + 2:].split()[1])
            if pid == 2 or ppid == 2:      # kernel threads
                continue
            with open(base + '/cmdline', 'rb') as f:
                raw = f.read()
            uid = os.stat(base).st_uid
            mem = _read_rollup(base)
            if mem is None:
                with open(base + '/statm') as f:
                    unreadable_rss += int(f.read().split()[1]) * page
                unreadable += 1
                continue
            with open(base + '/cgroup') as f:
                cg = next((ln.strip()[3:] for ln in f if ln.startswith('0::')), '')
        except (OSError, ValueError, IndexError):
            continue                       # process exited meanwhile, etc.
        if not raw and not mem['rss']:
            continue                       # zombie
        args = [a.decode(errors='replace') for a in raw.rstrip(b'\0').split(b'\0')] if raw else []
        ptype = next((a[7:] for a in args if a.startswith('--type=')), None)
        procs.append({
            'pid': pid, 'ppid': ppid, 'comm': comm, 'uid': uid,
            'user': users.get(uid, str(uid)), 'cg': cg, 'type': ptype,
            'cmd': [a[:_ARG_LEN] for a in args[:_KEEP_ARGS]], **mem,
        })
    vram, gpus = _nvidia()
    return {
        'ts': time.time(), 'root': os.geteuid() == 0, 'procs': procs,
        'meminfo': _meminfo(), 'vram': vram, 'gpus': gpus,
        'unreadable': unreadable, 'unreadable_rss': unreadable_rss,
    }


def collector_main(exclude, interval):
    """Hidden --_collect mode: stream JSON snapshots on stdout (one per line)."""
    try:
        while True:
            sys.stdout.write(json.dumps(collect(exclude)) + '\n')
            sys.stdout.flush()
            if not interval:
                return
            time.sleep(interval)
    except (KeyboardInterrupt, BrokenPipeError):
        try:
            sys.stdout.close()
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════════
# Privilege escalation
# ════════════════════════════════════════════════════════════════════════════

def _warn(msg):
    sys.stderr.write(f'\033[33mramblame: {msg}\033[0m\n' if sys.stderr.isatty()
                     else f'ramblame: {msg}\n')


def _escalation_prefix():
    if shutil.which('sudo'):
        ok = subprocess.run(['sudo', '-n', 'true'], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if ok.returncode == 0:
            return ['sudo', '-n']
        if sys.stdin.isatty():
            return ['sudo', '-p', '[sudo] password for %u (needed to measure every process): ']
    if shutil.which('pkexec') and (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        return ['pkexec']
    return None


def snapshots(args):
    """Yield snapshots forever (watch mode) or once. Uses sudo when needed."""
    interval = args.watch
    if os.geteuid() != 0 and not args.no_sudo:
        prefix = _escalation_prefix()
        if prefix:
            # -I: isolated mode, so root never imports anything from the user's
            # environment / site-packages. The collector is stdlib-only.
            cmd = prefix + [sys.executable, '-I', os.path.abspath(__file__), '--_collect',
                            '--_exclude', str(os.getpid())]
            if interval:
                cmd += ['--_interval', str(interval)]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
            got_any = False
            try:
                for line in proc.stdout:
                    got_any = True
                    yield json.loads(line)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait()
            if got_any:
                return
            _warn('could not get root; showing only processes readable as your user '
                  '(use sudo, or --no-sudo to skip this attempt)')
        else:
            _warn('no way to escalate (no tty for sudo); results are partial')
    while True:
        yield collect([os.getpid()])
        if not interval:
            return
        time.sleep(interval)


# ════════════════════════════════════════════════════════════════════════════
# Grouping processes into applications
# ════════════════════════════════════════════════════════════════════════════

# Processes whose children are separate applications (init, display managers,
# window managers, launchers, ...).
SESSION = {
    'systemd', 'init', 'lightdm', 'sddm', 'sddm-helper', 'gdm', 'gdm3',
    'gdm-session-wor', 'gdm-x-session', 'gdm-wayland-ses', 'greetd', 'ly',
    'login', 'agetty', 'xinit', 'startx', 'sshd', 'i3', 'sway', 'hyprland',
    'river', 'niri', 'bspwm', 'openbox', 'awesome', 'dwm', 'xmonad',
    'xmonad-x86_64-l', 'herbstluftwm', 'qtile', 'spectrwm', 'fluxbox', 'icewm',
    'jwm', 'wayfire', 'labwc', 'dwl', 'kwin_x11', 'kwin_wayland',
    'kwin_wayland_wr', 'plasmashell', 'ksmserver', 'startplasma-x11',
    'startplasma-way', 'plasma_session', 'gnome-shell', 'gnome-session-b',
    'xfce4-session', 'xfwm4', 'xfdesktop', 'xfce4-panel', 'cinnamon-sessio',
    'cinnamon', 'mate-session', 'lxsession', 'lxqt-session', 'uwsm',
    'dbus-daemon', 'dbus-broker', 'dbus-broker-lau', 'reaper', 'setsid',
    'nohup', 'timeout', 'xdg-open', 'gtk-launch', 'kioclient', 'kioclient5',
    'kstart', 'kstart5', 'krunner', 'rofi', 'dmenu', 'dmenu_run', 'wofi',
    'fuzzel', 'ulauncher', 'albert', 'sxhkd', 'xbindkeys', 'supervisord',
    'runsv', 's6-supervise', 'systemd-run', 'flatpak-portal',
}
# Terminals, multiplexers, privilege wrappers: they are counted with whatever
# contains them, and anything they run is its own app.
CONTAINERS = {
    'kitty', 'alacritty', 'foot', 'footclient', 'wezterm', 'wezterm-gui',
    'wezterm-mux-ser', 'konsole', 'yakuake', 'gnome-terminal-', 'xfce4-terminal',
    'terminator', 'tilix', 'xterm', 'uxterm', 'urxvt', 'urxvtd', 'rxvt', 'st',
    'termite', 'ghostty', 'kgx', 'ptyxis', 'ptyxis-agent', 'qterminal',
    'lxterminal', 'mate-terminal', 'sakura', 'terminology', 'tmux', 'tmux: server',
    'tmux: client', 'screen', 'zellij', 'abduco', 'dtach', 'sudo', 'su', 'doas',
    'run0', 'pkexec', 'sshd-session', 'sshd-auth', 'kitten',
}
SHELLS = {'bash', 'zsh', 'fish', 'sh', 'dash', 'ksh', 'mksh', 'tcsh', 'csh',
          'nu', 'xonsh', 'elvish', 'oksh', 'yash'}

# Runtimes whose name says nothing about the app; look at their arguments.
_RUNTIME_RE = re.compile(
    r'^(python|pypy|node|nodejs|bun|deno|java|ruby|perl|php|lua|luajit|gjs|'
    r'electron|dotnet|mono|wine|wine64|wine-preloader|wine64-preloader|Rscript|'
    r'julia|bwrap|flatpak|flatpak-spawn|AppRun|' + '|'.join(SHELLS) + r')[\d.]*$')
_SHOW_RUNTIME = {'python', 'pypy', 'node', 'nodejs', 'bun', 'deno', 'java',
                 'ruby', 'perl', 'php', 'lua', 'luajit', 'julia', 'Rscript'}
_ARG_WITH_VALUE = {'-cp', '-classpath', '--class-path', '-X', '-W', '-r',
                   '--require', '--import', '--loader', '--config'}
_BORING_PATH_PARTS = {
    '__main__', 'main', 'index', 'app', 'cli', 'run', 'server', 'start',
    'resources', 'lib', 'lib64', 'dist', 'src', 'bin', 'build', 'out', 'share',
    'usr', 'opt', 'local', 'scripts', '.venv', 'venv', 'node_modules', '.bin',
    'current', 'libexec', '__init__',
}
_EXT_RE = re.compile(r'\.(py[cw]?|[mc]?js|ts|jar|rb|pl|php|lua|sh|bash|asar|exe|appimage)$', re.I)
_APPIMAGE_RE = re.compile(r'/tmp/\.mount_([A-Za-z][A-Za-z0-9_-]*?)[A-Za-z0-9]{6}/')

# Labels merged by prefix (case-insensitive) so swarms of small daemons show
# up as one line. Disable with --no-merge.
CUSTOM_GROUPS = [
    'ssh', 'xdg-', 'systemd', 'polkit', 'pipewire', 'gvfs', 'dbus', 'at-spi',
]
# Nicer names for Firefox's (truncated) helper process names.
_PRETTY_COMM = {
    'Isolated Web Co': 'Isolated Web Content (tabs)', 'Web Content': 'Web Content',
    'WebExtensions': 'WebExtensions', 'Privileged Cont': 'Privileged Content',
    'RDD Process': 'RDD Process (media)', 'Socket Process': 'Socket Process (net)',
    'Utility Process': 'Utility Process', 'file:// Content': 'file:// Content',
    'Isolated Servic': 'Isolated Service Worker',
}


def _first_args(p):
    cmd = p['cmd']
    if (len(cmd) == 1 and ' ' in cmd[0] and '\\' not in cmd[0]
            and not os.path.exists(cmd[0])):     # process rewrote its argv
        cmd = cmd[0].split()
    return cmd


def exe_name(p):
    cmd = _first_args(p)
    if not cmd or not cmd[0]:
        return p['comm']
    m = _APPIMAGE_RE.search(cmd[0])
    if m:
        return m.group(1)
    base = re.split(r'[\\/]', cmd[0])[-1]
    if ':' in base:                              # "postgres: writer", "sshd: x"
        base = base.split(':')[0]
    base = re.sub(r'\.exe$', '', base.strip(), flags=re.I)
    return base or p['comm']


def _meaningful(path):
    """'/usr/lib/mailspring/app.asar' -> 'mailspring', 'x/dictate.py' -> 'dictate'."""
    parts = [s for s in re.split(r'[\\/]', path) if s]
    for part in reversed(parts):
        stem = _EXT_RE.sub('', part)
        if stem and stem.lower() not in _BORING_PATH_PARTS:
            return stem
    return parts[-1] if parts else path


def _runtime_target(args):
    """First real argument of an interpreter (script, module, jar, main class)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in ('-m', '-jar') and i + 1 < len(args):
            return args[i + 1] if a == '-m' else _meaningful(args[i + 1])
        if a in ('-c', '-e', '--eval', '-p', '--print'):
            return None
        if a.startswith('-') or not a:
            i += 2 if a in _ARG_WITH_VALUE else 1
            continue
        if '/' not in a and '\\' not in a and re.fullmatch(r'[\w$]+(\.[\w$]+)+', a) \
                and not _EXT_RE.search(a):
            return a.rsplit('.', 1)[-1]          # java main class
        return _meaningful(a)
    return None


def unit_label(cg):
    """Friendly name from a systemd cgroup (app scopes / services), else None."""
    last = cg.rstrip('/').rsplit('/', 1)[-1]
    last = re.sub(r'\\x([0-9a-f]{2})', lambda m: chr(int(m.group(1), 16)), last)
    m = re.match(r'app-(?:flatpak-|gnome-|kde-|dbus-:[\d.]+-)?(.+?)(?:@[^.]*)?(?:-\d+)?(?:-\d+)?\.(?:scope|service)$', last)
    if m:
        name = m.group(1)
        if name.count('.') >= 2:                 # reverse-DNS app id
            parts = name.split('.')
            name = parts[-1]
            if name.lower() in {'client', 'desktop', 'app', 'browser', 'application'}:
                name = parts[-2]
        return name
    if last.endswith('.service') and not last.startswith('user@'):
        return last[:-8].split('@')[0]
    return None


def unit_raw(cg):
    return cg.rstrip('/').rsplit('/', 1)[-1] or '/'


class Grouper:
    def __init__(self, procs):
        self.procs = {p['pid']: p for p in procs}
        self._root = {}
        self._exe = {}
        self._steam = {}

    def exe(self, p):
        e = self._exe.get(p['pid'])
        if e is None:
            e = self._exe[p['pid']] = exe_name(p)
        return e

    def _shell_container(self, p):
        cmd = _first_args(p)
        return len(cmd) < 2 or cmd[1].startswith('-')   # interactive or `sh -c`

    def is_session(self, p):
        return p['pid'] == 1 or p['comm'] in SESSION or self.exe(p) in SESSION

    def is_container(self, p):
        name = p['comm']
        if name in SHELLS or self.exe(p) in SHELLS:
            return self._shell_container(p)
        return name in CONTAINERS or self.exe(p) in CONTAINERS

    def parent(self, p):
        return self.procs.get(p['ppid'])

    def root(self, p):
        """The process that represents the application `p` belongs to."""
        pid = p['pid']
        if pid in self._root:
            return self._root[pid]
        node = p
        while self.is_container(node):           # shells -> their terminal
            par = self.parent(node)
            if par is None or self.is_session(par):
                break
            node = par
        r, chain = node, [p, node]
        while True:
            par = self.parent(r)
            if par is None or self.is_session(par) or self.is_container(par):
                break
            if par['pid'] in self._root:
                r = self._root[par['pid']]
                break
            r = par
            chain.append(r)
        for c in chain:
            self._root[c['pid']] = r
        return r

    def steam_game(self, p):
        """Name of a Steam game, if `p` was launched by Steam's reaper."""
        par = self.parent(p)
        if not par or par['comm'] != 'reaper':
            return None
        appid = next((a.split('=', 1)[1] for a in par['cmd'] if a.startswith('AppId=')), None)
        if not appid:
            return None
        steam_root = os.path.dirname(os.path.dirname(par['cmd'][0]))
        key = (steam_root, appid)
        if key not in self._steam:
            name = f'Steam game {appid}'
            libs = [steam_root]
            try:
                with open(os.path.join(steam_root, 'steamapps', 'libraryfolders.vdf')) as f:
                    libs += re.findall(r'"path"\s+"([^"]+)"', f.read())
            except OSError:
                pass
            for lib in libs:
                try:
                    with open(os.path.join(lib, 'steamapps', f'appmanifest_{appid}.acf')) as f:
                        m = re.search(r'"name"\s+"([^"]+)"', f.read())
                    if m:
                        name = m.group(1)
                        break
                except OSError:
                    continue
            self._steam[key] = name
        return self._steam[key]

    def label(self, p, use_unit=True):
        """Human name for the application whose main process is `p`."""
        game = self.steam_game(p)
        if game:
            return game
        exe = self.exe(p)
        m = _RUNTIME_RE.match(exe)
        if not m:
            return exe
        if use_unit:
            u = unit_label(p['cg'])
            if u:
                return u
        runtime = m.group(1)
        target = _runtime_target(_first_args(p)[1:])
        if not target:
            return exe
        return f'{target} ({runtime})' if runtime in _SHOW_RUNTIME else target

    def sub_label(self, p):
        """Finer label used in the per-app breakdown."""
        if p['type']:
            exe = self.exe(p)
            return f"{p['comm'] if exe == 'exe' else exe} ({p['type']})"
        if p['comm'] in _PRETTY_COMM:
            return _PRETTY_COMM[p['comm']]
        if _RUNTIME_RE.match(self.exe(p)):
            return self.label(p, use_unit=False)
        return p['comm']


def alias(label):
    low = label.lower()
    for prefix in CUSTOM_GROUPS:
        if low.startswith(prefix):
            return prefix.rstrip('-')
    return label


_METRICS = ('pss', 'uss', 'rss', 'swap', 'vram', 'pss_file', 'pss_shmem')


def build_groups(snap, mode='app', merge=True):
    g = Grouper(snap['procs'])
    vram = {int(k): v for k, v in snap['vram'].items()}
    groups = {}
    for p in snap['procs']:
        p['vram'] = vram.get(p['pid'], 0)
        if mode == 'app':
            r = g.root(p)
            name = g.label(r)
        elif mode == 'name':
            r = p
            name = g.label(p)
        elif mode == 'unit':
            r = p
            name = unit_raw(p['cg'])
        else:
            r = p
            name = p['user']
        if merge and mode in ('app', 'name'):
            name = alias(name)
        grp = groups.get(name.lower())
        if grp is None:
            cg = r['cg']
            grp = groups[name.lower()] = {
                'name': name, 'procs': 0, 'roots': set(), 'subs': {},
                'owner': r['user'],
                'kind': 'service' if (unit_raw(cg).endswith('.service') or
                                      unit_raw(cg) == 'init.scope') else 'app',
                **dict.fromkeys(_METRICS, 0),
            }
        grp['procs'] += 1
        grp['roots'].add(r['pid'])
        for k in _METRICS:
            grp[k] += p.get(k, 0)
        sub = grp['subs'].setdefault(g.sub_label(p), dict.fromkeys(_METRICS + ('n',), 0))
        sub['n'] += 1
        for k in _METRICS:
            sub[k] += p.get(k, 0)
    for grp in groups.values():
        grp['instances'] = len(grp.pop('roots'))
    return list(groups.values())


SORT_KEYS = {'mem': 'pss', 'pss': 'pss', 'private': 'uss', 'uss': 'uss',
             'swap': 'swap', 'vram': 'vram', 'rss': 'rss', 'procs': 'procs',
             'name': 'name'}


def sort_groups(groups, by):
    key = SORT_KEYS[by]
    if key == 'name':
        return sorted(groups, key=lambda g: g['name'].lower())
    return sorted(groups, key=lambda g: (g[key], g['pss']), reverse=True)


def system_breakdown(snap, groups):
    """Split MemTotal into apps / kernel+other / reclaimable cache / free."""
    mi = snap['meminfo']
    total, free = mi['MemTotal'], mi['MemFree']
    avail = mi.get('MemAvailable', free)
    apps = sum(g['pss'] for g in groups)
    rest = max(0, total - free - apps)
    cache = min(rest, max(0, avail - free))
    return {
        'total': total, 'free': free, 'available': avail, 'used': total - avail,
        'apps': apps, 'cache': cache, 'kernel': rest - cache,
        'swap_total': mi.get('SwapTotal', 0),
        'swap_used': mi.get('SwapTotal', 0) - mi.get('SwapFree', 0),
        'zfs_arc': mi.get('ZfsArc', 0), 'shmem': mi.get('Shmem', 0),
    }


# ════════════════════════════════════════════════════════════════════════════
# Terminal rendering
# ════════════════════════════════════════════════════════════════════════════

PALETTE = ['#4e9af1', '#f28e2b', '#59c96b', '#e15759', '#b07aa1', '#edc948',
           '#4cc9c0', '#ff9da7', '#9c755f', '#a0cbe8']
OTHER_COLOR = '#8a8a8a'


def human(n, signed=False):
    sign = ('+' if n > 0 else '-' if n < 0 else '') if signed else ''
    n = abs(n)
    for unit, div in (('G', 1024 ** 3), ('M', 1024 ** 2), ('K', 1024)):
        if n >= div:
            v = n / div
            return f'{sign}{v:.1f}{unit}' if v < 100 and unit != 'K' else f'{sign}{v:.0f}{unit}'
    return f'{sign}{n:.0f}B'


def _split_widths(values, width):
    """Integer widths proportional to values that sum exactly to `width`."""
    total = sum(values) or 1
    raw = [v * width / total for v in values]
    out = [int(r) for r in raw]
    for i in sorted(range(len(raw)), key=lambda i: raw[i] - out[i], reverse=True)[:width - sum(out)]:
        out[i] += 1
    return out


class Renderer:
    def __init__(self, args, console):
        self.args = args
        self.console = console
        self.baseline = None        # watch mode: first-seen PSS per app

    def colors(self, groups):
        top = sorted(groups, key=lambda g: g['pss'], reverse=True)[:len(PALETTE)]
        return {g['name']: PALETTE[i] for i, g in enumerate(top)}

    def header(self, snap, groups, sysm, colors):
        from rich.text import Text
        t = Text()
        pct = sysm['used'] / sysm['total'] * 100
        t.append('RAM ', style='bold')
        t.append(f"{human(sysm['used'])} used", style='bold red' if pct > 85 else 'bold yellow' if pct > 65 else 'bold green')
        t.append(f" of {human(sysm['total'])} ({pct:.0f}%)  ·  {human(sysm['available'])} available")
        if sysm['swap_total']:
            t.append(f"  ·  swap {human(sysm['swap_used'])}/{human(sysm['swap_total'])}")
        for gpu in snap['gpus']:
            t.append(f"  ·  VRAM {human(gpu['used'])}/{human(gpu['total'])}")
        t.append('\n')

        # Stacked strip of the whole of RAM.
        width = max(30, min(self.console.width, 160) - 1)
        top = [g for g in sorted(groups, key=lambda g: g['pss'], reverse=True) if g['name'] in colors]
        other = sysm['apps'] - sum(g['pss'] for g in top)
        segs = [(g['pss'], '█', colors[g['name']]) for g in top]
        segs += [(other, '█', OTHER_COLOR), (sysm['kernel'], '▓', '#666666'),
                 (sysm['cache'], '▒', '#555555'), (sysm['free'], '░', '#444444')]
        for (v, ch, col), w in zip(segs, _split_widths([s[0] for s in segs], width)):
            t.append(ch * w, style=col)
        t.append('\n')
        t.append('█', style=OTHER_COLOR)
        t.append(f" apps {human(sysm['apps'])}   ", style='dim')
        t.append('▓', style='#666666')
        kern = f" kernel & other {human(sysm['kernel'])}"
        if sysm['zfs_arc']:
            kern += f" (incl. ZFS ARC {human(sysm['zfs_arc'])})"
        t.append(kern + '   ', style='dim')
        t.append('▒', style='#555555')
        t.append(f" cache {human(sysm['cache'])} (reclaimable)   ", style='dim')
        t.append('░', style='#444444')
        t.append(f" free {human(sysm['free'])}", style='dim')
        return t

    def bar(self, g, scale, color, width):
        from rich.text import Text
        if scale <= 0:
            return Text()
        cells = lambda v: v / scale * width
        uss = cells(g['uss'])
        shared = cells(max(0, g['pss'] - g['uss']))
        swap = cells(g['swap'])
        a = round(uss)
        b = round(uss + shared) - a
        c = round(uss + shared + swap) - a - b
        if a + b == 0 and g['pss'] >= 1024 ** 2:
            a = 1
        t = Text('█' * a, style=color)
        t.append('▒' * b, style=color)
        t.append('░' * c, style='#b07aa1')
        t.append(' ' * max(0, width - a - b - c))
        return t

    def table(self, snap, groups, sysm, colors, n):
        from rich import box
        from rich.table import Table
        from rich.text import Text
        a = self.args
        show_vram = any(g['vram'] for g in groups)
        show_delta = self.baseline is not None
        me = os.environ.get('SUDO_USER') or _current_user()

        shown = groups[:n] if n else groups
        hidden = groups[len(shown):]
        scale = max((g['pss'] + g['swap'] for g in groups), default=0)
        bar_w = max(8, min(30, self.console.width - 92))

        tbl = Table(box=box.SIMPLE_HEAD, pad_edge=False, header_style='bold', expand=False)
        tbl.add_column('Application', no_wrap=True, max_width=40, overflow='ellipsis')
        tbl.add_column('Procs', justify='right')
        tbl.add_column('Memory', justify='right', style='bold')
        tbl.add_column('', no_wrap=True, width=bar_w)
        tbl.add_column('% RAM', justify='right')
        tbl.add_column('Private', justify='right')
        tbl.add_column('Swap', justify='right')
        if show_vram:
            tbl.add_column('VRAM', justify='right')
        tbl.add_column('Σ RSS', justify='right', style='dim')
        if show_delta:
            tbl.add_column('Δ', justify='right')

        def cells(item, name_text, color, procs_text):
            row = [name_text, procs_text, human(item['pss']), self.bar(item, scale, color, bar_w),
                   f"{item['pss'] / sysm['total'] * 100:.1f}%", human(item['uss']),
                   human(item['swap']) if item['swap'] >= 1024 ** 2 else '']
            if show_vram:
                row.append(human(item['vram']) if item['vram'] else '')
            row.append(human(item['rss']))
            return row

        tree = a.tree or bool(a.filter)
        for gi, g in enumerate(shown):
            color = colors.get(g['name'], OTHER_COLOR)
            name = Text(g['name'], style=f"bold {color}" if g['kind'] == 'app' else f"italic {color}")
            if g['instances'] > 1 and a.group == 'app':
                name.append(f" ×{g['instances']}", style='dim')
            if g['owner'] != me and a.group != 'user':
                name.append(f" [{g['owner']}]", style='dim')
            row = cells(g, name, color, str(g['procs']))
            if show_delta:
                d = g['pss'] - self.baseline.get(g['name'].lower(), 0)
                row.append(Text(human(d, True), style='red' if d > 0 else 'green')
                           if abs(d) >= 1024 ** 2 else '')
            tbl.add_row(*row)
            if tree:
                subs = sorted(g['subs'].items(), key=lambda kv: kv[1]['pss'], reverse=True)
                limit = len(subs) if a.filter else 6
                for si, (sname, s) in enumerate(subs[:limit]):
                    last = si == min(limit, len(subs)) - 1 and len(subs) <= limit
                    label = Text(('└─ ' if last else '├─ '), style='dim')
                    label.append(sname, style='')
                    if s['n'] > 1:
                        label.append(f" ×{s['n']}", style='dim')
                    row = cells(s, label, color, str(s['n']))
                    row = [c if isinstance(c, Text) else Text(c, style='dim') for c in row]
                    if show_delta:
                        row.append('')
                    tbl.add_row(*row)
                if len(subs) > limit:
                    rest = subs[limit:]
                    tbl.add_row(Text(f"└─ … {len(rest)} more", style='dim'), '',
                                Text(human(sum(s['pss'] for _, s in rest)), style='dim'))
                if gi != len(shown) - 1:
                    tbl.add_row()
        if hidden:
            tbl.add_row(Text(f"… {len(hidden)} more", style='dim'),
                        Text(str(sum(g['procs'] for g in hidden)), style='dim'),
                        Text(human(sum(g['pss'] for g in hidden)), style='dim'))
        return tbl

    def footer(self, snap, groups, sysm):
        from rich.text import Text
        t = Text(style='dim')
        if not self.args.quiet:
            t.append('█', style='#4e9af1')
            t.append(' private (freed if you close it)  ')
            t.append('▒', style='#4e9af1')
            t.append(' shared with other processes (split fairly)  ')
            t.append('░', style='#b07aa1')
            t.append(' swapped out\n')
            rss = sum(g['rss'] for g in groups)
            t.append(f"Memory = PSS. Adding up RSS like htop gives {human(rss)} for these processes; "
                     f"counting each shared page once, they actually use {human(sysm['apps'])}.\n")
        if snap['unreadable']:
            t.append(f"⚠ {snap['unreadable']} processes (~{human(snap['unreadable_rss'])} RSS) could "
                     f"not be measured without root.\n", style='yellow')
        if self.args.watch:
            t.append(time.strftime('%H:%M:%S', time.localtime(snap['ts'])) +
                     f"  ·  refresh {self.args.watch:g}s  ·  Δ since start  ·  Ctrl-C to quit")
        return t

    def render(self, snap):
        from rich.console import Group
        a = self.args
        groups = build_groups(snap, a.group, not a.no_merge)
        sysm = system_breakdown(snap, groups)
        colors = self.colors(groups)
        shown = groups
        if a.filter:
            rx = re.compile(a.filter, re.I)
            shown = [g for g in groups if rx.search(g['name'])]
        if a.apps_only:
            shown = [g for g in shown if g['kind'] == 'app']
        shown = sort_groups(shown, a.sort)
        n = a.n
        if a.watch and n is None:
            n = max(5, self.console.height - 14)
        elif n is None:
            n = 20
        if self.baseline is None and a.watch:
            self.baseline = {g['name'].lower(): g['pss'] for g in groups}
        return Group(self.header(snap, groups, sysm, colors), '',
                     self.table(snap, shown, sysm, colors, n),
                     self.footer(snap, groups, sysm))


def _current_user():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:
        return os.environ.get('USER', '')


# ════════════════════════════════════════════════════════════════════════════
# GUI treemap
# ════════════════════════════════════════════════════════════════════════════

def _squarify(values, x, y, w, h):
    """Squarified treemap layout (Bruls et al.). values sorted descending."""
    total = sum(values)
    if total <= 0:
        return []
    vals = [v * w * h / total for v in values]
    rects, row = [], []

    def worst(r, side):
        s = sum(r)
        return max(max(side * side * v / (s * s), (s * s) / (side * side * v)) for v in r)

    def layout(r, x, y, w, h):
        s, out = sum(r), []
        if w >= h:                      # fill a column on the left
            rw, cy = s / h, y
            for v in r:
                out.append((x, cy, rw, v / rw))
                cy += v / rw
            return out, (x + rw, y, w - rw, h)
        rh, cx = s / w, x               # fill a row along the top
        for v in r:
            out.append((cx, y, v / rh, rh))
            cx += v / rh
        return out, (x, y + rh, w, h - rh)

    i = 0
    while i < len(vals):
        side = min(w, h)
        if not row or worst(row + [vals[i]], side) <= worst(row, side):
            row.append(vals[i])
            i += 1
        else:
            out, (x, y, w, h) = layout(row, x, y, w, h)
            rects += out
            row = []
    if row:
        rects += layout(row, x, y, w, h)[0]
    return rects


def _drop_privileges():
    """If launched with sudo, draw the window as the real user."""
    if os.geteuid() == 0 and os.environ.get('SUDO_UID'):
        import pwd
        uid, gid = int(os.environ['SUDO_UID']), int(os.environ.get('SUDO_GID', 0))
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
        home = pwd.getpwuid(uid).pw_dir
        os.environ['HOME'] = home
        os.environ.setdefault('XAUTHORITY', os.path.join(home, '.Xauthority'))


def show_gui(snap, args):
    groups = build_groups(snap, args.group, not args.no_merge)
    sysm = system_breakdown(snap, groups)
    groups = [g for g in sort_groups(groups, 'pss') if g['pss'] > 0]
    if args.filter:
        rx = re.compile(args.filter, re.I)
        groups = [g for g in groups if rx.search(g['name'])]
    _drop_privileges()
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    n = args.n or 40
    top, rest = groups[:n], groups[n:]
    items = [(g['name'], g['pss'], PALETTE[i] if i < len(PALETTE) else
              ('#9d9d9d', '#8c8c8c', '#7f7f7f')[i % 3], g) for i, g in enumerate(top)]
    if rest:
        items.append((f'{len(rest)} other apps', sum(g['pss'] for g in rest), '#707070', None))
    if not args.filter:
        items.append(('kernel & other', sysm['kernel'], '#505050', None))
        items.append(('available (cache + free)', sysm['cache'] + sysm['free'], '#e4e4e4', None))
    items = sorted([it for it in items if it[1] > 0], key=lambda it: it[1], reverse=True)

    fig, ax = plt.subplots(figsize=(14, 8))
    fig.canvas.manager.set_window_title('ramblame')
    W, H = 100.0, 60.0
    PT_X, PT_Y = 9.5, 8.5          # approx. points per data unit at this figure size
    for (name, val, color, g), (x, y, w, h) in zip(items, _squarify([it[1] for it in items], 0, 0, W, H)):
        ax.add_patch(Rectangle((x, y), w, h, facecolor=color, edgecolor='white', linewidth=1.5))
        lines = [name, human(val)]
        if g:
            detail = f"{g['procs']} procs · private {human(g['uss'])}"
            if g['swap'] > 1024 ** 2:
                detail += f" · swap {human(g['swap'])}"
            lines.append(detail)

        def fit(ls):  # largest font that fits the box
            return min(18.0, w * PT_X * 0.9 / (0.62 * max(map(len, ls))),
                       h * PT_Y * 0.85 / (1.3 * len(ls)))
        fs = fit(lines)
        if len(lines) > 2 and fs < 8:
            lines = lines[:2]
            fs = fit(lines)
        if fs < 5.5:
            continue
        dark_text = color in ('#e4e4e4', '#edc948', '#a0cbe8', '#ff9da7', '#9d9d9d')
        ax.text(x + w / 2, y + h / 2, '\n'.join(lines), ha='center', va='center', fontsize=fs,
                color='#222222' if dark_text else 'white', clip_on=True)
    ax.set_xlim(0, W)
    ax.set_ylim(H, 0)
    ax.axis('off')
    ax.set_title(f"RAM: {human(sysm['used'])} used of {human(sysm['total'])}  ·  "
                 f"apps {human(sysm['apps'])} (PSS)  ·  swap {human(sysm['swap_used'])}", fontsize=13)
    plt.tight_layout()
    plt.show()


# ════════════════════════════════════════════════════════════════════════════
# main
# ════════════════════════════════════════════════════════════════════════════

def parse_args():
    ap = argparse.ArgumentParser(
        prog='ramblame', description='Show which applications use your memory (PSS, grouped by app).',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='Examples:' + __doc__.split('Examples:', 1)[1])
    ap.add_argument('-n', type=int, default=None, metavar='N',
                    help='rows to show (default 20, or fit the terminal with -w; 0 = all)')
    ap.add_argument('-s', '--sort', choices=SORT_KEYS, default='pss',
                    help='sort column (default: pss)')
    ap.add_argument('-g', '--group', choices=('app', 'name', 'unit', 'user'), default='app',
                    help='app: process tree (default) · name: process name · '
                         'unit: systemd unit/scope · user: owner')
    ap.add_argument('-t', '--tree', action='store_true',
                    help='break each app down by process type')
    ap.add_argument('-f', '--filter', metavar='REGEX',
                    help='only apps matching REGEX (implies --tree)')
    ap.add_argument('-a', '--apps-only', action='store_true',
                    help='hide background services')
    ap.add_argument('-w', '--watch', type=float, nargs='?', const=2.0, metavar='SECS',
                    help='live view, refresh every SECS (default 2)')
    ap.add_argument('--gui', action='store_true', help='show a treemap window (matplotlib)')
    ap.add_argument('--json', action='store_true', help='print grouped data as JSON')
    ap.add_argument('--no-merge', action='store_true',
                    help=f'do not merge daemons by prefix ({", ".join(CUSTOM_GROUPS)})')
    ap.add_argument('--no-sudo', action='store_true',
                    help='never escalate; only your own processes are measured')
    ap.add_argument('-q', '--quiet', action='store_true', help='hide the explanation footer')
    ap.add_argument('--_collect', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--_exclude', type=int, action='append', default=[], help=argparse.SUPPRESS)
    ap.add_argument('--_interval', type=float, default=0, help=argparse.SUPPRESS)
    return ap.parse_args()


def main():
    args = parse_args()
    if args._collect:
        return collector_main(args._exclude, args._interval)
    if args.gui or args.json:
        args.watch = None

    try:
        stream = snapshots(args)
        if args.json:
            snap = next(stream)
            groups = sort_groups(build_groups(snap, args.group, not args.no_merge), args.sort)
            json.dump({'system': system_breakdown(snap, groups), 'gpus': snap['gpus'],
                       'groups': groups[:args.n] if args.n else groups}, sys.stdout, indent=1)
            print()
            return
        if args.gui:
            return show_gui(next(stream), args)

        try:
            from rich.console import Console
            from rich.live import Live
        except ImportError:
            sys.exit(f'ramblame: needs the "rich" package for {sys.executable} '
                     '(pip install rich), or use --json')
        console = Console()
        renderer = Renderer(args, console)
        if not args.watch:
            console.print(renderer.render(next(stream)))
            return
        with Live(console=console, screen=True, auto_refresh=False) as live:
            for snap in stream:
                live.update(renderer.render(snap), refresh=True)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
