"""Zero-dependency LAN PKG transfer backend (FTP uploader, Range-capable HTTP server, RPI push, & LAN discovery)."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
import ftplib
import ipaddress
import json
import os
import re
import select
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from ..common import ROOT

DEFAULT_FTP_PORT = 2121
PS5_ETAHEN_FTP_PORT = 1337
DEFAULT_FTP_DIR = '/data/pkg/'
NEXHEN_FTP_DIR = '/data/nexHEN/pkgs/'
DEFAULT_HTTP_PORT = 8088
DEFAULT_RPI_PORT = 12800
DEFAULT_PS5_DPI_PORT = 9090
DDP_PS4_PORT = 987
DDP_PS5_PORT = 9302
DDP_PS4_PROTOCOL_VERSION = '00020020'
DDP_PS5_PROTOCOL_VERSION = '00030010'
DEFAULT_FTP_CHUNK_SIZE = 512 * 1024  # 512 KiB
DEFAULT_HTTP_CHUNK_SIZE = 512 * 1024  # 512 KiB
MIB = 1024 ** 2
GIB = 1024 ** 3


class TransferCancelledError(RuntimeError):
    """Raised when the user cancels an active LAN transfer."""


@dataclass
class FtpTestResult:
    ok: bool
    host: str
    port: int
    welcome: str = ''
    remote_dir: str = DEFAULT_FTP_DIR
    remote_dir_exists: bool = False
    message: str = ''


@dataclass
class FtpTransferProgress:
    bytes_sent: int
    total_bytes: int
    percent: int
    speed_mb_s: float
    eta_seconds: float | None
    elapsed_seconds: float


@dataclass
class FtpTransferResult:
    host: str
    port: int
    remote_path: str
    bytes_sent: int
    elapsed_seconds: float
    avg_mb_per_s: float


@dataclass
class HttpServerStats:
    running: bool
    port: int
    requests: int
    bytes_served: int
    active_downloads: int
    last_client: str = ''


@dataclass
class HttpTransferStats:
    running: bool
    port: int
    unique_bytes_served: int
    raw_bytes_served: int
    total_bytes: int
    percent: int
    speed_mb_s: float
    eta_seconds: float | None
    elapsed_seconds: float
    request_count: int
    active_requests: int
    is_complete: bool
    last_client: str = ''


@dataclass
class RpiPushResult:
    ok: bool
    status_code: int
    endpoint: str
    task_id: str = ''
    raw_body: str = ''
    message: str = ''


@dataclass
class RpiTaskProgress:
    ok: bool
    task_id: str
    length: int
    transferred: int
    percent: int
    rest_sec: float | None = None
    status_text: str = ''
    is_complete: bool = False


@dataclass
class DiscoveredConsole:
    ip: str
    console_type: str = 'Console'  # 'PS5', 'PS4', or 'Console'
    host_name: str = ''
    power_state: str = ''          # 'Awake', 'Standby', or ''
    ftp_ports: list[int] = field(default_factory=list)
    rpi_available: bool = False
    ps5_dpi_available: bool = False
    ftp_banner: str = ''
    source: str = ''               # 'ddp', 'tcp', or 'ddp+tcp'

    @property
    def preferred_ftp_port(self) -> int | None:
        if DEFAULT_FTP_PORT in self.ftp_ports:
            return DEFAULT_FTP_PORT
        if PS5_ETAHEN_FTP_PORT in self.ftp_ports:
            return PS5_ETAHEN_FTP_PORT
        return self.ftp_ports[0] if self.ftp_ports else None

    @property
    def has_active_service(self) -> bool:
        return bool(self.ftp_ports or self.rpi_available or self.ps5_dpi_available)


def format_discovered_console(console: DiscoveredConsole) -> str:
    """Format a DiscoveredConsole cleanly for the LAN Sender selector."""
    name = (console.host_name or '').strip() or (console.console_type or 'Console')
    services = [f'FTP :{p}' for p in console.ftp_ports]
    if console.rpi_available:
        services.append(f'RPI :{DEFAULT_RPI_PORT}')
    if console.ps5_dpi_available and console.console_type == 'PS5':
        services.append(f'DPI :{DEFAULT_PS5_DPI_PORT}')
    if len(services) == 1:
        status = f'{services[0]} ready'
    elif len(services) > 1:
        status = ' · '.join(services)
    elif console.power_state == 'Standby':
        status = 'Standby / FTP not running'
    else:
        status = 'FTP not running'
    return f'{name} · {console.ip} ({status})'


def merge_byte_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent inclusive [start, end] byte intervals."""
    valid = sorted((int(a), int(b)) for a, b in intervals if int(b) >= int(a))
    if not valid:
        return []
    merged = [valid[0]]
    for start, end in valid[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end + 1:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def intervals_byte_total(intervals: list[tuple[int, int]]) -> int:
    """Return total unique byte count covered by merged inclusive [start, end] intervals."""
    return sum((end - start + 1) for start, end in merge_byte_intervals(intervals))


def resolve_direct_install_target(
    console_target: str = 'auto',
    discovered_console: DiscoveredConsole | None = None,
) -> str:
    """Resolve effective direct install protocol ('ps4_rpi' HTTP :12800 vs 'ps5_dpi' TCP :9090).

    Safety guard: In 'auto' mode, NEVER target TCP :9090 unless discovered_console is confirmed PS5
    (port 9090 is BIN Loader on PS4).
    """
    choice = str(console_target or 'auto').strip().lower()
    if choice in ('ps4_rpi', 'ps4'):
        return 'ps4_rpi'
    if choice in ('ps5_dpi', 'ps5'):
        return 'ps5_dpi'
    if discovered_console is not None and discovered_console.console_type == 'PS5':
        if discovered_console.ps5_dpi_available or not discovered_console.rpi_available:
            return 'ps5_dpi'
    return 'ps4_rpi'


def format_eta(seconds: float | None) -> str:
    """Format ETA in seconds as mm:ss (or h:mm:ss) or '--:--' when unknown."""
    if seconds is None or seconds < 0 or seconds == float('inf'):
        return '--:--'
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f'{hours:d}:{mins:02d}:{secs:02d}'
    return f'{mins:02d}:{secs:02d}'


def normalize_remote_dir(remote_dir: str) -> str:
    """Normalize a console FTP target directory to a clean POSIX path starting with '/'."""
    raw = str(remote_dir or DEFAULT_FTP_DIR).strip().replace('\\', '/')
    if not raw:
        raw = DEFAULT_FTP_DIR
    if not raw.startswith('/'):
        raw = '/' + raw
    parts = [p for p in PurePosixPath(raw).parts if p not in ('', '/', '.')]
    if any(p == '..' for p in parts):
        raise ValueError(f'Invalid remote FTP directory: {remote_dir}')
    return '/' + '/'.join(parts) if parts else '/'


_RFC1918_NETWORKS = (
    ipaddress.ip_network('192.168.0.0/16'),
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('172.16.0.0/12'),
)
_CGNAT_NETWORK = ipaddress.ip_network('100.64.0.0/10')
_LINK_LOCAL_NETWORK = ipaddress.ip_network('169.254.0.0/16')
_LOOPBACK_NETWORK = ipaddress.ip_network('127.0.0.0/8')


def _parse_ipv4(text: str) -> ipaddress.IPv4Address | None:
    try:
        addr = ipaddress.ip_address(str(text or '').strip())
        return addr if isinstance(addr, ipaddress.IPv4Address) else None
    except ValueError:
        return None


def _is_rfc1918(addr: ipaddress.IPv4Address) -> bool:
    return any(addr in net for net in _RFC1918_NETWORKS)


def is_cgnat_or_non_lan_ip(ip_text: str) -> bool:
    """Return True if ip_text is empty, loopback, link-local, unspecified, or CGNAT/Tailscale (100.64.0.0/10)."""
    addr = _parse_ipv4(ip_text)
    if addr is None or str(addr) == '0.0.0.0':
        return True
    return addr in _LOOPBACK_NETWORK or addr in _LINK_LOCAL_NETWORK or addr in _CGNAT_NETWORK


def _default_udp_route_probe(host: str, port: int = 80) -> str | None:
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.connect((host, port))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _default_host_ipv4_addrs() -> list[str]:
    found = []
    seen = set()
    try:
        _, _, addrs = socket.gethostbyname_ex(socket.gethostname())
        for addr in addrs:
            if addr not in seen:
                seen.add(addr)
                found.append(addr)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr not in seen:
                seen.add(addr)
                found.append(addr)
    except OSError:
        pass
    return found


def _rank_lan_candidate(
    addr: ipaddress.IPv4Address,
    *,
    target_addr: ipaddress.IPv4Address | None,
    from_target_probe: bool,
    order_index: int,
) -> tuple[int, int, int]:
    """Lower tuple sorts first: strongly prefer RFC 1918 LAN IPs (especially same subnet as target) over CGNAT/VPN."""
    if str(addr) == '0.0.0.0':
        return (9, 0, order_index)
    if addr in _LOOPBACK_NETWORK:
        return (6, 0, order_index)
    if addr in _LINK_LOCAL_NETWORK:
        return (5, 0, order_index)
    if addr in _CGNAT_NETWORK:
        # CGNAT / Tailscale 100.64.0.0/10 — deprioritized behind all real LAN/RFC1918 interfaces
        same_target_cgnat = 0 if (target_addr is not None and target_addr in _CGNAT_NETWORK) else 1
        return (4, same_target_cgnat, order_index)

    if _is_rfc1918(addr):
        # Prefer 192.168/16, then 10/8, then 172.16/12 as tie-breaker
        rfc_pref = 0 if addr in _RFC1918_NETWORKS[0] else (1 if addr in _RFC1918_NETWORKS[1] else 2)
        if target_addr is not None and _is_rfc1918(target_addr):
            if addr.packed[:3] == target_addr.packed[:3]:
                return (0, 0 if from_target_probe else 1, order_index)
            if addr.packed[:2] == target_addr.packed[:2]:
                return (1, 0 if from_target_probe else 1, order_index)
        if from_target_probe:
            return (1, rfc_pref, order_index)
        return (2, rfc_pref, order_index)

    return (3, 0 if from_target_probe else 1, order_index)


def detect_local_lan_ip(
    target_ip: str = '',
    *,
    route_probe=None,
    host_addrs_provider=None,
) -> str:
    """Detect the PC's local IPv4 address, strongly preferring private RFC 1918 LAN interfaces.

    Prefers an RFC 1918 address matching target_ip's subnet and avoids loopback (127.0.0.0/8),
    link-local (169.254.0.0/16), and CGNAT/Tailscale (100.64.0.0/10) whenever a LAN interface exists.
    """
    probe_fn = route_probe or _default_udp_route_probe
    host_fn = host_addrs_provider or _default_host_ipv4_addrs

    cleaned_target = str(target_ip or '').strip()
    target_addr = _parse_ipv4(cleaned_target)

    # Collect (ip_str, from_target_probe) in priority probe order
    raw_candidates = []
    if cleaned_target:
        probed = probe_fn(cleaned_target, 80)
        if probed:
            raw_candidates.append((probed, True))
    for host in ('192.168.1.1', '10.0.0.1', '172.16.0.1', '8.8.8.8'):
        probed = probe_fn(host, 80)
        if probed:
            raw_candidates.append((probed, False))
    for addr in host_fn() or ():
        raw_candidates.append((addr, False))

    dedup = {}
    for idx, (raw_ip, from_target) in enumerate(raw_candidates):
        parsed = _parse_ipv4(raw_ip)
        if parsed is None or str(parsed) == '0.0.0.0':
            continue
        key = str(parsed)
        if key not in dedup:
            dedup[key] = (parsed, from_target, idx)
        elif from_target and not dedup[key][1]:
            dedup[key] = (parsed, True, dedup[key][2])

    if not dedup:
        return '127.0.0.1'

    best_ip, _, _ = min(
        dedup.values(),
        key=lambda item: _rank_lan_candidate(
            item[0],
            target_addr=target_addr,
            from_target_probe=item[1],
            order_index=item[2],
        ),
    )
    return str(best_ip)


def find_newest_pkg_in_path(path) -> Path | None:
    """Return the newest .pkg file at path (if a .pkg file) or inside path (if a build output directory)."""
    if not path:
        return None
    target = Path(path)
    if target.is_file():
        return target.resolve() if target.suffix.lower() == '.pkg' else None
    if not target.is_dir():
        return None
    newest = None
    newest_mtime = -1.0
    for candidate in target.rglob('*.pkg'):
        try:
            if not candidate.is_file():
                continue
            st = candidate.stat()
            if st.st_size <= 0:
                continue
            if st.st_mtime > newest_mtime:
                newest_mtime = st.st_mtime
                newest = candidate.resolve()
        except OSError:
            continue
    return newest


def find_latest_dist_pkg(root=None) -> Path | None:
    """Return the most recently modified .pkg file under <root>/dist/, or None if none exist."""
    dist_dir = (Path(root) if root is not None else ROOT) / 'dist'
    return find_newest_pkg_in_path(dist_dir)


def _ftp_login(ftp, username: str, password: str):
    user = str(username or '').strip()
    if user:
        ftp.login(user, str(password or ''))
    else:
        ftp.login('anonymous', 'anonymous')


def _ensure_ftp_directory(ftp, remote_dir: str):
    """Change into remote_dir, creating missing directory segments when supported."""
    norm = normalize_remote_dir(remote_dir)
    if norm == '/':
        ftp.cwd('/')
        return
    try:
        ftp.cwd(norm)
        return
    except ftplib.error_perm:
        pass

    current = ''
    for segment in [p for p in norm.split('/') if p]:
        current = f'{current}/{segment}'
        try:
            ftp.cwd(current)
        except ftplib.error_perm:
            try:
                ftp.mkd(current)
            except ftplib.error_perm:
                pass
            ftp.cwd(current)


def test_ftp_connection(
    host: str,
    port: int = DEFAULT_FTP_PORT,
    *,
    remote_dir: str = DEFAULT_FTP_DIR,
    username: str = '',
    password: str = '',
    timeout: float = 10.0,
    ftp_cls=ftplib.FTP,
) -> FtpTestResult:
    """Test passive-mode FTP connectivity to a PS4/PS5 console and check remote_dir."""
    clean_host = str(host or '').strip()
    if not clean_host:
        return FtpTestResult(ok=False, host='', port=int(port), message='Enter a Console IP address first.')
    norm_dir = normalize_remote_dir(remote_dir)
    ftp = ftp_cls()
    try:
        welcome = str(ftp.connect(clean_host, int(port), timeout=timeout) or '').strip()
        _ftp_login(ftp, username, password)
        ftp.set_pasv(True)
        dir_exists = False
        try:
            ftp.cwd(norm_dir)
            dir_exists = True
        except ftplib.error_perm:
            dir_exists = False
        try:
            ftp.quit()
        except Exception:
            ftp.close()
        dir_note = f'{norm_dir} ready' if dir_exists else f'{norm_dir} will be created on upload'
        return FtpTestResult(
            ok=True,
            host=clean_host,
            port=int(port),
            welcome=welcome,
            remote_dir=norm_dir,
            remote_dir_exists=dir_exists,
            message=f'Connected to {clean_host}:{int(port)} ({dir_note}).',
        )
    except Exception as exc:
        try:
            ftp.close()
        except Exception:
            pass
        return FtpTestResult(
            ok=False,
            host=clean_host,
            port=int(port),
            remote_dir=norm_dir,
            message=f'FTP connection failed ({clean_host}:{int(port)}): {exc}',
        )


class _CancellableFileReader:
    """File reader wrapper that checks cancellation before each chunk read."""

    def __init__(self, stream, cancel_check=None):
        self._stream = stream
        self._cancel_check = cancel_check

    def read(self, size=-1):
        if self._cancel_check and self._cancel_check():
            raise TransferCancelledError('FTP upload cancelled by user.')
        return self._stream.read(size)


def upload_pkg_via_ftp(
    local_path,
    host: str,
    port: int = DEFAULT_FTP_PORT,
    *,
    remote_dir: str = DEFAULT_FTP_DIR,
    username: str = '',
    password: str = '',
    chunk_size: int = DEFAULT_FTP_CHUNK_SIZE,
    timeout: float = 30.0,
    log_cb=None,
    progress_cb=None,
    telemetry_cb=None,
    cancel_check=None,
    ftp_cls=ftplib.FTP,
) -> FtpTransferResult:
    """Upload a .pkg to a console over passive-mode FTP with live speed/ETA and clean cancellation."""
    pkg = Path(local_path)
    if not pkg.is_file():
        raise FileNotFoundError(f'Selected PKG file does not exist: {pkg}')
    clean_host = str(host or '').strip()
    if not clean_host:
        raise ValueError('Enter a Console IP address before sending via FTP.')

    norm_dir = normalize_remote_dir(remote_dir)
    remote_path = f'{norm_dir.rstrip("/")}/{pkg.name}'
    total_bytes = pkg.stat().st_size
    block_size = max(64 * 1024, min(int(chunk_size), 1024 * 1024))

    if cancel_check and cancel_check():
        raise TransferCancelledError('FTP upload cancelled by user.')

    if log_cb:
        log_cb(f'[FTP] Connecting to {clean_host}:{int(port)} (passive mode)...')
    if progress_cb:
        progress_cb(0, 100, f'Connecting to FTP {clean_host}:{int(port)}...')

    ftp = ftp_cls()
    started = time.monotonic()
    last_emit = 0.0
    bytes_sent = 0
    try:
        ftp.connect(clean_host, int(port), timeout=timeout)
        _ftp_login(ftp, username, password)
        ftp.set_pasv(True)
        _ensure_ftp_directory(ftp, norm_dir)

        if log_cb:
            log_cb(f'[FTP] Uploading {pkg.name} ({total_bytes / MIB:.1f} MiB) -> {remote_path}')
        started = time.monotonic()

        def _emit_stats(force=False):
            nonlocal last_emit
            now = time.monotonic()
            if not force and (now - last_emit) < 0.2:
                return
            last_emit = now
            elapsed = max(0.001, now - started)
            speed_mb_s = (bytes_sent / MIB) / elapsed
            remaining = max(0, total_bytes - bytes_sent)
            eta = (remaining / (bytes_sent / elapsed)) if bytes_sent > 0 and remaining > 0 else (0.0 if remaining == 0 else None)
            pct = 100 if total_bytes == 0 else min(100, int((bytes_sent * 100) // total_bytes))
            stats = FtpTransferProgress(
                bytes_sent=bytes_sent,
                total_bytes=total_bytes,
                percent=pct,
                speed_mb_s=speed_mb_s,
                eta_seconds=eta,
                elapsed_seconds=elapsed,
            )
            if telemetry_cb:
                telemetry_cb(stats)
            if progress_cb:
                progress_cb(
                    pct,
                    100,
                    f'FTP {pct}% · {speed_mb_s:.1f} MB/s · ETA {format_eta(eta)}',
                )

        def _on_chunk(buf):
            nonlocal bytes_sent
            bytes_sent += len(buf)
            if cancel_check and cancel_check():
                raise TransferCancelledError('FTP upload cancelled by user.')
            _emit_stats(force=False)

        with pkg.open('rb') as raw_fh:
            reader = _CancellableFileReader(raw_fh, cancel_check=cancel_check)
            ftp.storbinary(f'STOR {pkg.name}', reader, blocksize=block_size, callback=_on_chunk)

        _emit_stats(force=True)
        elapsed = max(0.001, time.monotonic() - started)
        avg_speed = (bytes_sent / MIB) / elapsed
        try:
            ftp.quit()
        except Exception:
            ftp.close()
        if log_cb:
            log_cb(f'[FTP] Upload complete: {remote_path} ({bytes_sent / MIB:.1f} MiB in {elapsed:.1f}s, {avg_speed:.1f} MB/s).')
        return FtpTransferResult(
            host=clean_host,
            port=int(port),
            remote_path=remote_path,
            bytes_sent=bytes_sent,
            elapsed_seconds=elapsed,
            avg_mb_per_s=avg_speed,
        )
    except TransferCancelledError:
        try:
            ftp.close()
        except Exception:
            pass
        if log_cb:
            log_cb('[FTP] Upload cancelled by user.')
        raise
    except Exception:
        try:
            ftp.close()
        except Exception:
            pass
        raise


def parse_byte_range(range_header: str, total_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP Range header ('bytes=start-end', 'bytes=start-', or 'bytes=-suffix').

    Returns inclusive (start, end) byte offsets, or None if invalid/unsatisfiable (HTTP 416).
    """
    if total_size <= 0 or not range_header:
        return None
    header = str(range_header).strip()
    if not header.lower().startswith('bytes='):
        return None
    spec = header[6:].strip()
    if not spec or ',' in spec:
        return None
    match = re.fullmatch(r'(\d*)-(\d*)', spec)
    if not match:
        return None
    start_s, end_s = match.group(1), match.group(2)
    if not start_s and not end_s:
        return None
    if not start_s:
        # Suffix range: last N bytes
        suffix = int(end_s)
        if suffix <= 0:
            return None
        start = max(0, total_size - suffix)
        return (start, total_size - 1)
    start = int(start_s)
    if start >= total_size:
        return None
    if not end_s:
        return (start, total_size - 1)
    end = int(end_s)
    if end < start:
        return None
    return (start, min(end, total_size - 1))


class _PkgThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class SingleFilePkgServer:
    """Single-file Range-capable HTTP server exposing ONLY one selected .pkg file."""

    def __init__(
        self,
        pkg_path,
        *,
        port: int = DEFAULT_HTTP_PORT,
        bind_host: str = '0.0.0.0',
        chunk_size: int = DEFAULT_HTTP_CHUNK_SIZE,
        log_cb=None,
        stats_cb=None,
    ):
        self.pkg_path = Path(pkg_path).resolve()
        if not self.pkg_path.is_file():
            raise FileNotFoundError(f'Selected PKG file does not exist: {self.pkg_path}')
        self.bind_host = str(bind_host or '0.0.0.0')
        self.requested_port = int(port)
        self.chunk_size = max(64 * 1024, int(chunk_size))
        self._log_cb = log_cb
        self._stats_cb = stats_cb

        self.url_path = '/' + urllib.parse.quote(self.pkg_path.name, safe='')
        self._total_bytes = int(self.pkg_path.stat().st_size)
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._httpd = None
        self._thread = None
        self._requests = 0
        self._bytes_served = 0
        self._served_intervals: list[tuple[int, int]] = []
        self._unique_bytes_served = 0
        self._speed_samples: list[tuple[float, int]] = []
        self._transfer_started: float | None = None
        self._active_downloads = 0
        self._last_client = ''

    def reset_transfer_stats(self):
        """Reset merged byte-range progress, throughput, and request telemetry for a fresh install."""
        with self._lock:
            try:
                self._total_bytes = int(self.pkg_path.stat().st_size)
            except OSError:
                pass
            self._requests = 0
            self._bytes_served = 0
            self._served_intervals = []
            self._unique_bytes_served = 0
            self._speed_samples = []
            self._transfer_started = None
            self._last_client = ''
        self._notify_stats()

    @property
    def is_running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    @property
    def actual_port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.requested_port

    def pkg_url(self, lan_ip: str) -> str:
        host = str(lan_ip or '').strip() or detect_local_lan_ip()
        return f'http://{host}:{self.actual_port}{self.url_path}'

    def matches_request_path(self, raw_request_path: str) -> bool:
        """Strictly allow ONLY the single selected .pkg filename at root; reject traversal/other paths."""
        path_only = urllib.parse.urlsplit(str(raw_request_path or '')).path
        if not path_only or '\\' in path_only or '..' in path_only:
            return False
        if path_only == self.url_path:
            return True
        decoded = urllib.parse.unquote(path_only)
        if '\\' in decoded or '..' in decoded:
            return False
        if not decoded.startswith('/'):
            return False
        leaf = decoded[1:]
        if '/' in leaf:
            return False
        return leaf == self.pkg_path.name

    def get_stats(self) -> HttpServerStats:
        with self._lock:
            return HttpServerStats(
                running=self.is_running,
                port=self.actual_port,
                requests=self._requests,
                bytes_served=self._bytes_served,
                active_downloads=self._active_downloads,
                last_client=self._last_client,
            )

    def get_transfer_stats(self) -> HttpTransferStats:
        """Return deduplicated byte-range progress, rolling MB/s throughput, and ETA telemetry."""
        now = time.monotonic()
        with self._lock:
            total = max(0, int(self._total_bytes))
            unique = min(total, int(self._unique_bytes_served)) if total > 0 else 0
            raw = int(self._bytes_served)
            req_count = int(self._requests)
            active = int(self._active_downloads)
            started = self._transfer_started
            last_client = self._last_client

            # Rolling 3-second throughput window for responsive live MB/s
            cutoff = now - 3.0
            recent = [(ts, n) for ts, n in self._speed_samples if ts >= cutoff]
            self._speed_samples = recent

            elapsed = max(0.0, now - started) if started is not None else 0.0
            speed_bytes_s = 0.0
            if recent:
                window_bytes = sum(n for _, n in recent)
                span = max(0.25, now - recent[0][0]) if len(recent) > 1 else max(0.25, min(elapsed, 1.0))
                speed_bytes_s = window_bytes / span
            elif started is not None and elapsed > 0.05 and raw > 0 and active > 0:
                speed_bytes_s = raw / elapsed

            speed_mb_s = speed_bytes_s / MIB
            pct = 100 if (total > 0 and unique >= total) else (int((unique * 100) // total) if total > 0 else 0)
            is_complete = bool(total > 0 and unique >= total)
            remaining = max(0, total - unique)
            if is_complete:
                eta = 0.0
            elif speed_bytes_s > 1024.0:
                eta = remaining / speed_bytes_s
            else:
                eta = None

            return HttpTransferStats(
                running=self.is_running,
                port=self.actual_port,
                unique_bytes_served=unique,
                raw_bytes_served=raw,
                total_bytes=total,
                percent=max(0, min(100, pct)),
                speed_mb_s=speed_mb_s,
                eta_seconds=eta,
                elapsed_seconds=elapsed,
                request_count=req_count,
                active_requests=active,
                is_complete=is_complete,
                last_client=last_client,
            )

    def _record_request(self, client_ip: str):
        with self._lock:
            self._requests += 1
            self._last_client = client_ip
        self._notify_stats()

    def _add_active(self, delta: int):
        with self._lock:
            self._active_downloads = max(0, self._active_downloads + delta)
        self._notify_stats()

    def _record_served_range(self, start_offset: int, end_offset: int):
        if end_offset < start_offset:
            return
        count = end_offset - start_offset + 1
        now = time.monotonic()
        with self._lock:
            if self._transfer_started is None:
                self._transfer_started = now
            self._bytes_served += count
            self._served_intervals.append((start_offset, end_offset))
            self._served_intervals = merge_byte_intervals(self._served_intervals)
            unique = intervals_byte_total(self._served_intervals)
            self._unique_bytes_served = min(self._total_bytes, unique) if self._total_bytes > 0 else unique
            self._speed_samples.append((now, count))
            if len(self._speed_samples) > 256:
                cutoff = now - 3.5
                self._speed_samples = [(ts, n) for ts, n in self._speed_samples if ts >= cutoff]
        self._notify_stats()

    def _notify_stats(self):
        if self._stats_cb:
            try:
                self._stats_cb(self.get_stats())
            except Exception:
                pass

    def _emit_log(self, msg: str):
        if self._log_cb:
            try:
                self._log_cb(msg)
            except Exception:
                pass

    def start(self):
        if self.is_running:
            return self.actual_port
        self._stopping.clear()
        owner = self

        class _SinglePkgHandler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, format, *args):
                return

            def _send_not_found(self):
                body = b'404 Not Found\n'
                self.send_response(404)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'close')
                self.end_headers()
                if self.command != 'HEAD':
                    try:
                        self.wfile.write(body)
                    except OSError:
                        pass

            def _serve(self, send_body: bool):
                client_ip = self.client_address[0] if self.client_address else ''
                if not owner.matches_request_path(self.path):
                    self._send_not_found()
                    return

                owner._record_request(client_ip)
                try:
                    total_size = owner.pkg_path.stat().st_size
                except OSError:
                    self._send_not_found()
                    return

                range_header = self.headers.get('Range')
                if range_header is not None:
                    byte_range = parse_byte_range(range_header, total_size)
                    if byte_range is None:
                        self.send_response(416)
                        self.send_header('Content-Range', f'bytes */{total_size}')
                        self.send_header('Accept-Ranges', 'bytes')
                        self.send_header('Content-Length', '0')
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        return
                    start, end = byte_range
                    status = 206
                else:
                    start = 0
                    end = total_size - 1
                    status = 200

                content_length = (end - start + 1) if total_size > 0 else 0
                self.send_response(status)
                self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Length', str(content_length))
                self.send_header('Content-Disposition', f'attachment; filename="{owner.pkg_path.name}"')
                if status == 206:
                    self.send_header('Content-Range', f'bytes {start}-{end}/{total_size}')
                self.send_header('Connection', 'close')
                self.end_headers()

                if not send_body or content_length == 0:
                    return

                owner._add_active(1)
                remaining = content_length
                pos = start
                try:
                    with owner.pkg_path.open('rb') as fh:
                        fh.seek(start)
                        while remaining > 0 and not owner._stopping.is_set():
                            chunk = fh.read(min(owner.chunk_size, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            chunk_len = len(chunk)
                            owner._record_served_range(pos, pos + chunk_len - 1)
                            pos += chunk_len
                            remaining -= chunk_len
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    owner._add_active(-1)

            def do_HEAD(self):
                self._serve(send_body=False)

            def do_GET(self):
                self._serve(send_body=True)

        self._httpd = _PkgThreadingHTTPServer((self.bind_host, self.requested_port), _SinglePkgHandler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={'poll_interval': 0.2},
            name='RB4DX-HTTP-PkgServer',
            daemon=True,
        )
        self._thread.start()
        self._emit_log(f'[HTTP] Serving {self.pkg_path.name} on port {self.actual_port} ({self.url_path})')
        self._notify_stats()
        return self.actual_port

    def stop(self):
        self._stopping.set()
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self._emit_log('[HTTP] Server stopped.')
        self._notify_stats()


def build_rpi_install_payload(pkg_url: str) -> dict:
    """Build the JSON request body expected by Remote Package Installer /api/install."""
    url = str(pkg_url or '').strip()
    if not url:
        raise ValueError('Package HTTP URL cannot be empty.')
    return {
        'type': 'direct',
        'packages': [url],
    }


def push_to_remote_package_installer(
    console_ip: str,
    pkg_url: str,
    *,
    rpi_port: int = DEFAULT_RPI_PORT,
    timeout: float = 15.0,
    opener=None,
) -> RpiPushResult:
    """Send an HTTP POST to http://<console-ip>:<rpi-port>/api/install for Remote Package Installer."""
    host = str(console_ip or '').strip()
    if not host:
        raise ValueError('Enter a Console IP address before pushing to Remote Package Installer.')
    payload = build_rpi_install_payload(pkg_url)
    endpoint = f'http://{host}:{int(rpi_port)}/api/install'
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            'Content-Type': 'application/json',
            'User-Agent': 'RB4DX-PKGDX/0.4',
        },
        method='POST',
    )
    open_fn = opener or (lambda r: urllib.request.urlopen(r, timeout=timeout))

    try:
        with open_fn(req) as resp:
            status_code = int(getattr(resp, 'status', 200) or 200)
            raw_text = resp.read().decode('utf-8', errors='replace').strip()
    except urllib.error.HTTPError as exc:
        err_body = ''
        try:
            err_body = exc.read().decode('utf-8', errors='replace').strip()
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        detail = err_body or exc.reason or f'HTTP {exc.code}'
        return RpiPushResult(
            ok=False,
            status_code=int(exc.code),
            endpoint=endpoint,
            raw_body=err_body,
            message=f'Remote Package Installer returned HTTP {exc.code}: {detail}',
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, 'reason', exc)
        return RpiPushResult(
            ok=False,
            status_code=0,
            endpoint=endpoint,
            message=(
                f'Could not reach Remote Package Installer at {endpoint}: {reason}. '
                'Ensure Remote Package Installer is open on the console and both devices are on the same LAN.'
            ),
        )

    task_id = ''
    try:
        parsed = json.loads(raw_text) if raw_text else {}
    except Exception:
        parsed = {}
    if isinstance(parsed, dict):
        if parsed.get('task_id') is not None:
            task_id = str(parsed['task_id'])
        if str(parsed.get('status', '')).lower() == 'fail' or parsed.get('error'):
            err_msg = parsed.get('error') or parsed.get('error_code') or raw_text
            return RpiPushResult(
                ok=False,
                status_code=status_code,
                endpoint=endpoint,
                task_id=task_id,
                raw_body=raw_text,
                message=f'Console rejected install request: {err_msg}',
            )

    ok = 200 <= status_code < 300
    msg = (
        f'Install task queued on {host}:{int(rpi_port)}'
        + (f' (task_id={task_id})' if task_id else '')
        + '.'
    ) if ok else f'Unexpected response (HTTP {status_code}): {raw_text}'
    return RpiPushResult(
        ok=ok,
        status_code=status_code,
        endpoint=endpoint,
        task_id=task_id,
        raw_body=raw_text,
        message=msg,
    )


def build_ps5_dpi_payload(pkg_url: str) -> bytes:
    """Build newline-terminated UTF-8 JSON payload expected by PS5 nexHEN / etaHEN DPI on TCP :9090."""
    url = str(pkg_url or '').strip()
    if not url:
        raise ValueError('Package HTTP URL cannot be empty.')
    return (json.dumps({'url': url}) + '\n').encode('utf-8')


def push_to_nexhen_ps5_dpi(
    console_ip: str,
    pkg_url: str,
    *,
    port: int = DEFAULT_PS5_DPI_PORT,
    timeout: float = 10.0,
    sock_factory=None,
) -> RpiPushResult:
    """Push a direct PKG HTTP URL to PS5 nexHEN / etaHEN Direct Package Installer over raw TCP :9090."""
    host = str(console_ip or '').strip()
    if not host:
        raise ValueError('Enter a PS5 Console IP address before pushing to nexHEN / etaHEN DPI.')
    payload = build_ps5_dpi_payload(pkg_url)
    endpoint = f'tcp://{host}:{int(port)}'
    connect_fn = sock_factory or (lambda addr, t: socket.create_connection(addr, timeout=t))

    sock = None
    raw_chunks = []
    try:
        sock = connect_fn((host, int(port)), timeout)
        sock.settimeout(timeout)
        sock.sendall(payload)
        try:
            sock.settimeout(min(3.0, timeout))
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                raw_chunks.append(data)
                if b'\n' in data or b'}' in data:
                    break
        except TimeoutError:
            pass
        except OSError:
            pass
    except (TimeoutError, OSError) as exc:
        return RpiPushResult(
            ok=False,
            status_code=0,
            endpoint=endpoint,
            message=(
                f'Could not reach PS5 nexHEN / etaHEN DPI at {endpoint}: {exc}. '
                'Ensure Direct Package Installer is enabled on your PS5 and both devices are on the same LAN.'
            ),
        )
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    raw_text = b''.join(raw_chunks).decode('utf-8', errors='replace').strip()
    parsed = None
    if raw_text:
        try:
            parsed = json.loads(raw_text)
        except Exception:
            parsed = None

    accepted = False
    if isinstance(parsed, dict):
        res_val = parsed.get('res')
        status_val = str(parsed.get('status', '')).strip().lower()
        if res_val in (0, '0') or status_val in ('ok', 'success'):
            accepted = True
        elif parsed.get('error') or (res_val is not None and res_val not in (0, '0')):
            err_detail = parsed.get('error') or f'res={res_val}'
            return RpiPushResult(
                ok=False,
                status_code=500,
                endpoint=endpoint,
                raw_body=raw_text,
                message=f'PS5 DPI rejected install request: {err_detail}',
            )
    elif raw_text:
        low = raw_text.lower()
        if low in ('0', 'ok', 'success') or '"res":0' in low.replace(' ', ''):
            accepted = True
        elif 'error' in low or 'fail' in low:
            return RpiPushResult(
                ok=False,
                status_code=500,
                endpoint=endpoint,
                raw_body=raw_text,
                message=f'PS5 DPI rejected install request: {raw_text}',
            )
        else:
            accepted = True
    else:
        # Some DPI builds accept the payload and close quietly without echoing JSON
        accepted = True

    return RpiPushResult(
        ok=accepted,
        status_code=200 if accepted else 500,
        endpoint=endpoint,
        raw_body=raw_text,
        message=(
            f'Install request accepted by PS5 DPI ({host}:{int(port)}).'
            if accepted else f'Unexpected PS5 DPI response: {raw_text}'
        ),
    )


def query_rpi_task_progress(
    console_ip: str,
    task_id,
    *,
    port: int = DEFAULT_RPI_PORT,
    timeout: float = 4.0,
    opener=None,
) -> RpiTaskProgress | None:
    """Best-effort POST /api/get_task_progress for PS4 RPI/nexHEN installs; returns None if unsupported."""
    host = str(console_ip or '').strip()
    tid_str = str(task_id or '').strip()
    if not host or not tid_str:
        return None
    tid_val = int(tid_str) if tid_str.isdigit() else tid_str
    endpoint = f'http://{host}:{int(port)}/api/get_task_progress'
    body = json.dumps({'task_id': tid_val}).encode('utf-8')
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={'Content-Type': 'application/json', 'User-Agent': 'RB4DX-PKGDX/0.5'},
        method='POST',
    )
    open_fn = opener or (lambda r: urllib.request.urlopen(r, timeout=timeout))
    try:
        with open_fn(req) as resp:
            raw = resp.read().decode('utf-8', errors='replace').strip()
    except Exception:
        return None
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        return None
    if not isinstance(data, dict) or str(data.get('status', '')).lower() == 'fail':
        return None

    length = int(data.get('length_total') or data.get('length') or 0)
    transferred = int(data.get('transferred_total') or data.get('transferred') or 0)
    pct = max(0, min(100, int((transferred * 100) // length))) if length > 0 else 0
    rest_raw = data.get('rest_sec')
    rest_sec = float(rest_raw) if isinstance(rest_raw, (int, float)) and rest_raw >= 0 else None
    is_done = bool(
        (length > 0 and transferred >= length)
        or str(data.get('status', '')).lower() in ('completed', 'done', 'installed')
    )
    return RpiTaskProgress(
        ok=True,
        task_id=tid_str,
        length=length,
        transferred=transferred,
        percent=100 if is_done else pct,
        rest_sec=0.0 if is_done else rest_sec,
        status_text=str(data.get('status', '') or ''),
        is_complete=is_done,
    )


def build_ddp_search_packet(protocol_version: str) -> bytes:
    """Build a Sony PlayStation Device Discovery Protocol (DDP) UDP search packet."""
    return (
        f'SRCH * HTTP/1.1\r\n'
        f'device-discovery-protocol-version:{protocol_version}\r\n'
        f'\r\n'
    ).encode('ascii')


def parse_ddp_response(
    raw_bytes: bytes,
    source_ip: str,
    *,
    default_console_type: str = 'Console',
) -> DiscoveredConsole | None:
    """Parse a PlayStation DDP UDP reply (PS4 987 or PS5 9302) into a DiscoveredConsole."""
    if not raw_bytes or not _parse_ipv4(source_ip):
        return None
    text = raw_bytes.decode('utf-8', errors='replace')
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    status_line = lines[0]
    m = re.match(r'^HTTP/\d+\.\d+\s+(\d{3})\b(.*)$', status_line, flags=re.IGNORECASE)
    if not m:
        return None
    code = int(m.group(1))
    reason = m.group(2).strip().lower()
    if code == 200:
        power_state = 'Awake'
    elif code == 620 or 'standby' in reason:
        power_state = 'Standby'
    else:
        power_state = f'HTTP {code}'

    headers = {}
    for line in lines[1:]:
        if ':' not in line:
            continue
        k, v = line.split(':', 1)
        headers[k.strip().lower()] = v.strip()

    host_type_raw = headers.get('host-type', '')
    host_name = headers.get('host-name', '')
    combined = f'{host_type_raw} {host_name}'.lower()
    if 'ps5' in combined:
        console_type = 'PS5'
    elif 'ps4' in combined:
        console_type = 'PS4'
    else:
        console_type = default_console_type

    return DiscoveredConsole(
        ip=str(_parse_ipv4(source_ip)),
        console_type=console_type,
        host_name=host_name,
        power_state=power_state,
        source='ddp',
    )


def _scan_ddp_udp(local_ip: str, *, listen_seconds: float = 0.7, cancel_event=None) -> list[DiscoveredConsole]:
    """Broadcast Sony DDP probes on UDP 987 (PS4) and UDP 9302 (PS5) from an RFC 1918 local LAN IP."""
    addr = _parse_ipv4(local_ip)
    if addr is None or not _is_rfc1918(addr):
        return []
    subnet_bcast = str(ipaddress.ip_network(f'{addr}/24', strict=False).broadcast_address)
    targets = [subnet_bcast, '255.255.255.255']

    sockets = []
    sock_defaults = {}
    try:
        for port, proto_ver, default_type in (
            (DDP_PS4_PORT, DDP_PS4_PROTOCOL_VERSION, 'PS4'),
            (DDP_PS5_PORT, DDP_PS5_PROTOCOL_VERSION, 'PS5'),
        ):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setblocking(False)
            sock.bind((str(addr), 0))
            payload = build_ddp_search_packet(proto_ver)
            for bcast in targets:
                try:
                    sock.sendto(payload, (bcast, port))
                except OSError:
                    pass
            sockets.append(sock)
            sock_defaults[sock] = default_type

        found = {}
        deadline = time.monotonic() + max(0.1, float(listen_seconds))
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                break
            remaining = max(0.02, min(0.1, deadline - time.monotonic()))
            readable, _, _ = select.select(sockets, [], [], remaining)
            for sock in readable:
                try:
                    data, sender = sock.recvfrom(4096)
                except OSError:
                    continue
                sender_ip = sender[0] if sender else ''
                if sender_ip == str(addr):
                    continue
                parsed = parse_ddp_response(
                    data, sender_ip, default_console_type=sock_defaults[sock],
                )
                if parsed is not None:
                    existing = found.get(parsed.ip)
                    if existing is None or (not existing.host_name and parsed.host_name):
                        found[parsed.ip] = parsed
        return list(found.values())
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass


def probe_console_services(
    ip: str,
    *,
    ftp_ports=(DEFAULT_FTP_PORT, PS5_ETAHEN_FTP_PORT),
    rpi_port: int = DEFAULT_RPI_PORT,
    check_ps5_dpi: bool = False,
    ps5_dpi_port: int = DEFAULT_PS5_DPI_PORT,
    timeout: float = 0.3,
    cancel_event=None,
) -> tuple[list[int], bool, str] | tuple[list[int], bool, str, bool]:
    """Probe a host for PlayStation homebrew FTP (2121, 1337), RPI (12800), and optionally PS5 DPI (9090).

    Safety guard: TCP :9090 is ONLY probed when check_ps5_dpi=True (confirmed PS5 host).
    Never probes :9090 on PS4 or unknown hosts because port 9090 is BIN Loader on PS4.
    """
    open_ftp = []
    rpi_open = False
    dpi_open = False
    banner = ''

    for port in ftp_ports:
        if cancel_event is not None and cancel_event.is_set():
            return (open_ftp, rpi_open, banner, dpi_open) if check_ps5_dpi else (open_ftp, rpi_open, banner)
        sock = None
        try:
            sock = socket.create_connection((ip, int(port)), timeout=timeout)
            sock.settimeout(min(0.25, timeout))
            line = ''
            try:
                chunk = sock.recv(256)
                if chunk:
                    line = chunk.decode('utf-8', errors='replace').splitlines()[0].strip()
            except OSError:
                line = ''
            # Skip obvious non-FTP HTTP responses on the port; accept 220 FTP banners or silent FTP accepts
            if line and line.upper().startswith('HTTP/'):
                continue
            open_ftp.append(int(port))
            if line and not banner:
                banner = line
        except OSError:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    if cancel_event is None or not cancel_event.is_set():
        sock = None
        try:
            sock = socket.create_connection((ip, int(rpi_port)), timeout=timeout)
            rpi_open = True
        except OSError:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    if check_ps5_dpi and (cancel_event is None or not cancel_event.is_set()):
        sock = None
        try:
            sock = socket.create_connection((ip, int(ps5_dpi_port)), timeout=timeout)
            dpi_open = True
        except OSError:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    if check_ps5_dpi:
        return open_ftp, rpi_open, banner, dpi_open
    return open_ftp, rpi_open, banner


def _infer_console_type_from_banner(banner: str, ftp_ports: list[int]) -> str:
    low = str(banner or '').lower()
    if 'ps5' in low or 'etahen' in low or 'nexhen' in low:
        return 'PS5'
    if 'ps4' in low or 'goldhen' in low:
        return 'PS4'
    if PS5_ETAHEN_FTP_PORT in ftp_ports and DEFAULT_FTP_PORT not in ftp_ports:
        return 'PS5'
    return 'Console'


def _sort_discovered_consoles(consoles: list[DiscoveredConsole]) -> list[DiscoveredConsole]:
    def _key(c: DiscoveredConsole):
        service_rank = 0 if c.ftp_ports else (1 if c.rpi_available else 2)
        type_rank = 0 if c.console_type in ('PS5', 'PS4') else 1
        power_rank = 0 if c.power_state == 'Awake' else 1
        parsed = _parse_ipv4(c.ip)
        ip_num = int(parsed) if parsed is not None else 0
        return (service_rank, type_rank, power_rank, ip_num)

    return sorted(consoles, key=_key)


def discover_consoles_on_lan(
    local_ip: str | None = None,
    subnet_fallback: bool = True,
    cancel_event=None,
    *,
    ddp_scanner=None,
    tcp_prober=None,
    max_workers: int = 64,
    log_cb=None,
    progress_cb=None,
) -> list[DiscoveredConsole]:
    """On-demand two-stage PS4/PS5 LAN discovery: Sony DDP broadcast + TCP FTP/RPI probe & /24 sweep.

    Strictly on-demand only — never runs automatically on startup.
    """
    lan_ip = str(local_ip or '').strip() or detect_local_lan_ip()
    parsed_local = _parse_ipv4(lan_ip)
    if parsed_local is None or not _is_rfc1918(parsed_local):
        raise RuntimeError(
            f'Cannot scan LAN without a private RFC 1918 IPv4 interface (detected: {lan_ip or "none"}). '
            'Connect to your local router or enter the Console IP manually.'
        )

    is_cancelled = lambda: (cancel_event is not None and cancel_event.is_set())
    ddp_fn = ddp_scanner or _scan_ddp_udp
    tcp_fn = tcp_prober or probe_console_services

    if log_cb:
        log_cb(f'[LAN] Scanning {ipaddress.ip_network(f"{parsed_local}/24", strict=False)} from {parsed_local}...')
    if progress_cb:
        progress_cb(1, 3, 'Broadcasting PlayStation DDP discovery (PS4 / PS5)...')

    by_ip: dict[str, DiscoveredConsole] = {}
    ddp_hits = ddp_fn(str(parsed_local), cancel_event=cancel_event) or []
    for hit in ddp_hits:
        by_ip[hit.ip] = hit

    if is_cancelled():
        raise TransferCancelledError('LAN scan canceled.')

    # Stage 2a: Probe FTP/RPI (and PS5 DPI :9090 ONLY on confirmed PS5 hosts) on DDP-discovered hosts
    def _run_probe(ip: str, is_ps5: bool):
        if tcp_prober is not None:
            try:
                res = tcp_prober(ip, cancel_event=cancel_event, check_ps5_dpi=is_ps5)
            except TypeError:
                res = tcp_prober(ip, cancel_event=cancel_event)
        else:
            res = probe_console_services(ip, cancel_event=cancel_event, check_ps5_dpi=is_ps5)
        if len(res) == 4:
            return res[0], bool(res[1]), str(res[2] or ''), bool(res[3]) and is_ps5
        return res[0], bool(res[1]), str(res[2] or ''), False

    if by_ip:
        if progress_cb:
            progress_cb(2, 3, f'Probing FTP/RPI services on {len(by_ip)} discovered console(s)...')
        with ThreadPoolExecutor(max_workers=min(16, len(by_ip))) as pool:
            futs = {
                pool.submit(_run_probe, ip, by_ip[ip].console_type == 'PS5'): ip
                for ip in by_ip
            }
            for fut in as_completed(futs):
                ip = futs[fut]
                try:
                    ftp_ports, rpi_open, banner, dpi_open = fut.result()
                except Exception:
                    continue
                entry = by_ip[ip]
                entry.ftp_ports = sorted(set(ftp_ports), key=lambda p: (0 if p == DEFAULT_FTP_PORT else 1, p))
                entry.rpi_available = bool(rpi_open)
                entry.ps5_dpi_available = bool(dpi_open) and entry.console_type == 'PS5'
                entry.ftp_banner = banner or entry.ftp_banner
                if entry.has_active_service:
                    entry.source = 'ddp+tcp'

    if is_cancelled():
        raise TransferCancelledError('LAN scan canceled.')

    has_service_via_ddp = any(c.has_active_service for c in by_ip.values())
    if subnet_fallback and (not by_ip or not has_service_via_ddp):
        net = ipaddress.ip_network(f'{parsed_local}/24', strict=False)
        sweep_ips = [
            str(host) for host in net.hosts()
            if str(host) != str(parsed_local) and str(host) not in by_ip
        ]
        if log_cb:
            log_cb(f'[LAN] Sweeping {len(sweep_ips)} hosts on {net} for FTP (:2121/:1337) & RPI (:12800)...')
        if progress_cb:
            progress_cb(2, 3, f'Scanning local subnet {net} for FTP/RPI...')

        workers = max(1, min(int(max_workers), len(sweep_ips) or 1))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_run_probe, ip, False): ip for ip in sweep_ips}
            for fut in as_completed(futs):
                if is_cancelled():
                    break
                ip = futs[fut]
                try:
                    ftp_ports, rpi_open, banner, _dpi = fut.result()
                except Exception:
                    continue
                if ftp_ports or rpi_open:
                    sorted_ftp = sorted(set(ftp_ports), key=lambda p: (0 if p == DEFAULT_FTP_PORT else 1, p))
                    by_ip[ip] = DiscoveredConsole(
                        ip=ip,
                        console_type=_infer_console_type_from_banner(banner, sorted_ftp),
                        host_name='',
                        power_state='Awake',
                        ftp_ports=sorted_ftp,
                        rpi_available=bool(rpi_open),
                        ps5_dpi_available=False,
                        ftp_banner=banner or '',
                        source='tcp',
                    )

    if is_cancelled():
        raise TransferCancelledError('LAN scan canceled.')

    results = _sort_discovered_consoles(list(by_ip.values()))
    if progress_cb:
        progress_cb(3, 3, f'LAN scan finished ({len(results)} console(s) found).')
    return results
