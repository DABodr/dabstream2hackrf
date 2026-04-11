from __future__ import annotations

import errno
import ipaddress
import os
import select
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO, Callable, Optional

from .toolchain import Toolchain, ToolchainError


APP_NAME = "dabstream2hackrf"
DEFAULT_RECONNECT_DELAY = 3.0
CHUNK_SIZE = 16 * 1024
ZMTP_GREETING_PREFIX = b"\xff\x00\x00\x00\x00\x00\x00\x00\x01\x7f"
DEFAULT_OUTPUT_PROFILE = "normal"
DEFAULT_STABILIZED_RATE_BPS = 288_000
MIN_STABILIZED_RATE_BPS = 192_000
MAX_STABILIZED_RATE_BPS = 384_000
STABILIZED_PREBUFFER_SECONDS = 3.0
STABILIZED_LOW_WATERMARK_SECONDS = 1.0
DEFAULT_SOURCE_IDLE_TIMEOUT = 8.0
DEFAULT_INITIAL_SOURCE_IDLE_TIMEOUT = 15.0
HTTP_IO_TIMEOUT_SECONDS = 5.0
DEFAULT_RELAY_CLIENT_TIMEOUT = 5.0
DEFAULT_EDI_MAX_DELAY_MS = 240
STABILIZED_EDI_MAX_DELAY_MS = 500

DAB_BLOCK_FREQUENCIES = {
    "5A": 174_928_000,
    "5B": 176_640_000,
    "5C": 178_352_000,
    "5D": 180_064_000,
    "6A": 181_936_000,
    "6B": 183_648_000,
    "6C": 185_360_000,
    "6D": 187_072_000,
    "7A": 188_928_000,
    "7B": 190_640_000,
    "7C": 192_352_000,
    "7D": 194_064_000,
    "8A": 195_936_000,
    "8B": 197_648_000,
    "8C": 199_360_000,
    "8D": 201_072_000,
    "9A": 202_928_000,
    "9B": 204_640_000,
    "9C": 206_352_000,
    "9D": 208_064_000,
    "10A": 209_936_000,
    "10B": 211_648_000,
    "10C": 213_360_000,
    "10D": 215_072_000,
    "11A": 216_928_000,
    "11B": 218_640_000,
    "11C": 220_352_000,
    "11D": 222_064_000,
    "12A": 223_936_000,
    "12B": 225_648_000,
    "12C": 227_360_000,
    "12D": 229_072_000,
    "13A": 230_784_000,
    "13B": 232_496_000,
    "13C": 234_208_000,
    "13D": 235_776_000,
    "13E": 237_488_000,
    "13F": 239_200_000,
}

GAIN_MODES = {"fix", "max", "var"}

LogCallback = Callable[[str], None]


class ConfigurationError(ValueError):
    """Raised when the source or TX configuration is invalid."""


@dataclass(frozen=True)
class SourceSpec:
    mode: str
    scheme: str
    host: Optional[str] = None
    port: Optional[int] = None
    url: Optional[str] = None


@dataclass(frozen=True)
class SessionConfig:
    source_mode: str
    source_uri: str
    output_profile: str = DEFAULT_OUTPUT_PROFILE
    dab_block: str = "7A"
    tx_gain: int = 47
    sample_rate: int = 4_096_000
    digital_gain: float = 1.0
    gain_mode: str = "var"


@dataclass(frozen=True)
class SessionStats:
    state: str = "Stopped"
    client_count: int = 0
    bytes_from_source: int = 0
    last_error: str = ""
    recognized_source_type: str = ""
    last_data_at: float = 0.0
    tx_frequency_hz: int = 0
    modulator_running: bool = False
    hackrf_running: bool = False


def list_dab_blocks() -> list[str]:
    return list(DAB_BLOCK_FREQUENCIES.keys())


def dab_block_to_frequency_hz(block: str) -> int:
    cleaned = block.strip().upper()
    try:
        return DAB_BLOCK_FREQUENCIES[cleaned]
    except KeyError as exc:
        raise ConfigurationError(f"Unknown DAB block: {block}") from exc


def format_frequency_mhz(freq_hz: int) -> str:
    return f"{freq_hz / 1_000_000:.3f} MHz"


def describe_source(mode: str, uri: str) -> str:
    spec = parse_source_uri(mode, uri)
    if spec.mode == "auto" and spec.scheme == "tcp":
        return "TCP stream (auto-detect)"
    if spec.mode == "eti" and spec.scheme == "zmq+tcp":
        return "ETI ZeroMQ"
    if spec.mode == "edi" and spec.scheme == "udp":
        return "EDI UDP"
    if spec.mode == "edi" and spec.scheme == "tcp":
        return "EDI TCP"
    if spec.mode == "eti" and spec.scheme == "http":
        return "ETI HTTP"
    if spec.mode == "eti" and spec.scheme == "https":
        return "ETI HTTPS"
    return "ETI"


def parse_source_uri(mode: str, uri: str) -> SourceSpec:
    mode = mode.strip().lower()
    cleaned_uri = uri.strip()
    if not cleaned_uri:
        raise ConfigurationError("The stream address is empty.")
    if mode not in {"auto", "eti", "edi"}:
        raise ConfigurationError(f"Unknown source mode: {mode}")

    if "://" not in cleaned_uri:
        default_scheme = _guess_default_scheme(mode, cleaned_uri)
        cleaned_uri = f"{default_scheme}://{cleaned_uri}"

    try:
        parsed = urllib.parse.urlparse(cleaned_uri)
    except ValueError as exc:
        raise ConfigurationError(f"Invalid address: {uri}") from exc
    scheme = parsed.scheme.lower()

    if mode == "auto":
        if scheme == "udp":
            host, port = _parse_host_port(parsed, cleaned_uri)
            return SourceSpec(mode="edi", scheme=scheme, host=host, port=port)
        if scheme in {"http", "https"}:
            return SourceSpec(mode="eti", scheme=scheme, url=cleaned_uri)
        if scheme in {"zmq", "zmq+tcp"}:
            host, port = _parse_host_port(parsed, cleaned_uri)
            return SourceSpec(mode="eti", scheme="zmq+tcp", host=host, port=port)
        if scheme == "tcp":
            host, port = _parse_host_port(parsed, cleaned_uri)
            return SourceSpec(mode="auto", scheme=scheme, host=host, port=port)
        raise ConfigurationError(
            "An auto source must use tcp://host:port, zmq+tcp://host:port, udp://host:port or http(s)://..."
        )

    if mode == "eti":
        if scheme in {"tcp", "zmq", "zmq+tcp"}:
            host, port = _parse_host_port(parsed, cleaned_uri)
            normalized_scheme = "zmq+tcp" if scheme in {"zmq", "zmq+tcp"} else scheme
            return SourceSpec(mode=mode, scheme=normalized_scheme, host=host, port=port)
        if scheme in {"http", "https"}:
            return SourceSpec(mode=mode, scheme=scheme, url=cleaned_uri)
        raise ConfigurationError(
            "An ETI source must use tcp://host:port, zmq+tcp://host:port or http(s)://..."
        )

    if scheme not in {"udp", "tcp"}:
        raise ConfigurationError("An EDI source must use udp://host:port or tcp://host:port")
    host, port = _parse_host_port(parsed, cleaned_uri)
    return SourceSpec(mode=mode, scheme=scheme, host=host, port=port)


def validate_output_profile(profile: str) -> str:
    cleaned_profile = profile.strip().lower()
    if cleaned_profile not in {"normal", "stabilized"}:
        raise ConfigurationError(f"Unknown output profile: {profile}")
    return cleaned_profile


def validate_tx_settings(
    dab_block: str,
    tx_gain: int,
    sample_rate: int,
    digital_gain: float,
    gain_mode: str,
) -> tuple[str, int, int, float, str]:
    cleaned_block = dab_block.strip().upper()
    dab_block_to_frequency_hz(cleaned_block)

    cleaned_tx_gain = int(tx_gain)
    if cleaned_tx_gain < 0 or cleaned_tx_gain > 47:
        raise ConfigurationError("HackRF TX gain must be between 0 and 47 dB.")

    cleaned_sample_rate = int(sample_rate)
    if cleaned_sample_rate <= 0:
        raise ConfigurationError("HackRF sample rate must be greater than 0.")

    cleaned_digital_gain = float(digital_gain)
    if cleaned_digital_gain <= 0:
        raise ConfigurationError("Digital gain must be greater than 0.")

    cleaned_gain_mode = gain_mode.strip().lower()
    if cleaned_gain_mode not in GAIN_MODES:
        raise ConfigurationError(
            f"Unknown gain mode: {gain_mode}. Use one of {', '.join(sorted(GAIN_MODES))}."
        )

    return (
        cleaned_block,
        cleaned_tx_gain,
        cleaned_sample_rate,
        cleaned_digital_gain,
        cleaned_gain_mode,
    )


def allocate_local_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _parse_host_port(parsed: urllib.parse.ParseResult, original_uri: str) -> tuple[str, int]:
    if not parsed.hostname or parsed.port is None:
        raise ConfigurationError(f"Invalid address: {original_uri}")
    return parsed.hostname, parsed.port


def _format_host_for_uri(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _build_tcp_source_uri(host: str, port: int) -> str:
    return f"tcp://{_format_host_for_uri(host)}:{port}"


def _guess_edi_scheme(uri: str) -> str:
    host_part = uri.rsplit(":", 1)[0].strip("[]")
    try:
        ip = ipaddress.ip_address(host_part)
    except ValueError:
        return "tcp"
    return "udp" if ip.is_multicast else "tcp"


def _guess_default_scheme(mode: str, uri: str) -> str:
    if mode == "eti":
        return "tcp"
    if mode == "edi":
        return _guess_edi_scheme(uri)
    return _guess_edi_scheme(uri)


def _edi_log_confirms_stream(message: str) -> bool:
    return any(
        pattern in message
        for pattern in (
            "Initialise next pseq",
            "EDI AF Packet initial sequence number",
            "AF Packet initial sequence number",
            "EDI-AF:",
        )
    )


def _looks_like_edi_af_packet(chunk: bytes) -> bool:
    return len(chunk) >= 2 and chunk[:2] == b"AF"


def _looks_like_zmtp_greeting(chunk: bytes) -> bool:
    return len(chunk) >= len(ZMTP_GREETING_PREFIX) and chunk.startswith(ZMTP_GREETING_PREFIX)


def _require_zmq_module():
    try:
        import zmq
    except ModuleNotFoundError as exc:
        raise ConfigurationError(
            "ETI ZeroMQ input support requires python3-zmq (pyzmq)."
        ) from exc
    return zmq


class RelayServer:
    def __init__(
        self,
        host: str,
        port: int,
        logger: LogCallback,
        *,
        client_name: str = "client",
    ):
        self.host = host
        self.port = port
        self.logger = logger
        self.client_name = client_name
        self._server_socket: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._clients: list[socket.socket] = []
        self._lock = threading.Lock()
        self._running = threading.Event()

    def start(self) -> None:
        if self._running.is_set():
            return
        self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_socket.bind((self.host, self.port))
        self._server_socket.listen(4)
        self._server_socket.settimeout(1.0)
        self.port = self._server_socket.getsockname()[1]
        self._running.set()
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="relay-accept",
            daemon=True,
        )
        self._accept_thread.start()
        self.logger(f"Local ETI relay listening on {self.host}:{self.port}")

    def stop(self) -> None:
        self._running.clear()
        if self._server_socket is not None:
            try:
                self._server_socket.close()
            except OSError:
                pass
            self._server_socket = None
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=1.5)
            self._accept_thread = None
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            try:
                client.close()
            except OSError:
                pass

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def broadcast(self, chunk: bytes) -> None:
        stale_clients: list[socket.socket] = []
        with self._lock:
            for client in self._clients:
                try:
                    client.sendall(chunk)
                except OSError:
                    stale_clients.append(client)
            for stale in stale_clients:
                try:
                    stale.close()
                except OSError:
                    pass
                if stale in self._clients:
                    self._clients.remove(stale)
        for _client in stale_clients:
            self.logger(f"{self.client_name} disconnected")

    def _accept_loop(self) -> None:
        while self._running.is_set():
            try:
                assert self._server_socket is not None
                client, address = self._server_socket.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                self._clients.append(client)
            self.logger(
                f"{self.client_name} connected from {address[0]}:{address[1]}"
            )


class StabilizedOutputBuffer:
    def __init__(
        self,
        target: RelayServer,
        logger: LogCallback,
        state_callback: Callable[[str], None],
        *,
        default_rate_bps: int = DEFAULT_STABILIZED_RATE_BPS,
        prebuffer_seconds: float = STABILIZED_PREBUFFER_SECONDS,
        low_watermark_seconds: float = STABILIZED_LOW_WATERMARK_SECONDS,
        minimum_prebuffer_bytes: int = 32 * 1024,
        minimum_low_watermark_bytes: int = 8 * 1024,
    ):
        self.target = target
        self.logger = logger
        self.state_callback = state_callback
        self.default_rate_bps = default_rate_bps
        self.prebuffer_seconds = prebuffer_seconds
        self.low_watermark_seconds = low_watermark_seconds
        self.minimum_prebuffer_bytes = minimum_prebuffer_bytes
        self.minimum_low_watermark_bytes = minimum_low_watermark_bytes
        self._condition = threading.Condition()
        self._buffer = bytearray()
        self._sender_thread: Optional[threading.Thread] = None
        self._running = False
        self._sending = False
        self._bytes_in = 0
        self._bytes_out = 0
        self._first_input_at: Optional[float] = None
        self._last_input_at: Optional[float] = None
        self._send_started_at: Optional[float] = None
        self._buffering_logged = False
        self._active_logged = False

    def start(self) -> None:
        with self._condition:
            if self._running:
                return
            self._running = True
            self._buffer.clear()
            self._sending = False
            self._bytes_in = 0
            self._bytes_out = 0
            self._first_input_at = None
            self._last_input_at = None
            self._send_started_at = None
            self._buffering_logged = False
            self._active_logged = False
            self._sender_thread = threading.Thread(
                target=self._sender_loop,
                name="stabilized-output",
                daemon=True,
            )
            self._sender_thread.start()
        self.logger(
            "Stabilized TX feed enabled with a 3.0 s prebuffer and smoother ETI pacing."
        )

    def stop(self) -> None:
        sender_thread = None
        with self._condition:
            self._running = False
            self._buffer.clear()
            self._sending = False
            self._bytes_out = 0
            self._send_started_at = None
            self._condition.notify_all()
            sender_thread = self._sender_thread
            self._sender_thread = None
        if sender_thread is not None:
            sender_thread.join(timeout=1.5)

    def broadcast(self, chunk: bytes) -> None:
        now = time.monotonic()
        with self._condition:
            if not self._running:
                raise RuntimeError("The stabilized output buffer is not running.")
            self._buffer.extend(chunk)
            self._bytes_in += len(chunk)
            if self._first_input_at is None:
                self._first_input_at = now
            self._last_input_at = now
            self._condition.notify()

    def _sender_loop(self) -> None:
        while True:
            with self._condition:
                while self._running and not self._buffer:
                    self._condition.wait(timeout=0.1)
                if not self._running:
                    return

                rate_bps = self._estimated_rate_bps()
                prebuffer_bytes = max(
                    self.minimum_prebuffer_bytes,
                    int(rate_bps * self.prebuffer_seconds),
                )
                low_watermark_bytes = max(
                    self.minimum_low_watermark_bytes,
                    int(rate_bps * self.low_watermark_seconds),
                )

                if not self._sending:
                    if len(self._buffer) < prebuffer_bytes:
                        if not self._buffering_logged:
                            self._buffering_logged = True
                            self._active_logged = False
                            self.state_callback("Stabilized TX prebuffering")
                            self.logger(
                                "Stabilized TX feed is prebuffering before forwarding ETI."
                            )
                        self._condition.wait(timeout=0.05)
                        continue
                    self._sending = True
                    self._bytes_out = 0
                    self._send_started_at = time.monotonic()
                    if not self._active_logged:
                        self._active_logged = True
                        self._buffering_logged = False
                        self.state_callback("Stabilized TX active")
                        self.logger("Stabilized TX feed is now forwarding ETI.")

                if len(self._buffer) < low_watermark_bytes:
                    self._sending = False
                    self._bytes_out = 0
                    self._send_started_at = None
                    if not self._buffering_logged:
                        self._buffering_logged = True
                        self._active_logged = False
                        self.state_callback("Stabilized TX rebuffering")
                        self.logger(
                            "Stabilized TX buffer dropped too low, rebuilding reserve."
                        )
                    continue

                assert self._send_started_at is not None
                allowed_bytes = int(
                    (time.monotonic() - self._send_started_at) * rate_bps
                ) - self._bytes_out
                if allowed_bytes <= 0:
                    self._condition.wait(timeout=0.01)
                    continue

                send_size = min(len(self._buffer), allowed_bytes, CHUNK_SIZE)
                if send_size <= 0:
                    continue
                chunk = bytes(self._buffer[:send_size])
                del self._buffer[:send_size]
                self._bytes_out += send_size

            self.target.broadcast(chunk)

    def _estimated_rate_bps(self) -> int:
        if (
            self._first_input_at is None
            or self._last_input_at is None
            or self._last_input_at - self._first_input_at < 1.0
        ):
            return self.default_rate_bps
        observed_rate = int(
            self._bytes_in / max(self._last_input_at - self._first_input_at, 1.0)
        )
        return max(
            MIN_STABILIZED_RATE_BPS,
            min(MAX_STABILIZED_RATE_BPS, observed_rate),
        )


class HackRfTxChain:
    def __init__(
        self,
        config: SessionConfig,
        relay_port: int,
        logger: LogCallback,
        toolchain: Toolchain,
        *,
        input_transport: str = "tcp",
        input_source: str | None = None,
        edi_max_delay_ms: int = DEFAULT_EDI_MAX_DELAY_MS,
    ):
        self.config = config
        self.relay_port = relay_port
        self.logger = logger
        self.toolchain = toolchain
        self.input_transport = input_transport
        self.input_source = input_source
        self.edi_max_delay_ms = edi_max_delay_ms
        self.frequency_hz = dab_block_to_frequency_hz(config.dab_block)
        self._tempdir: Optional[str] = None
        self._fifo_path: Optional[str] = None
        self._input_fifo_path: Optional[str] = None
        self._dabmod_ini_path: Optional[str] = None
        self._dabmod_process: Optional[subprocess.Popen[bytes]] = None
        self._hackrf_process: Optional[subprocess.Popen[bytes]] = None
        self._dabmod_log_thread: Optional[threading.Thread] = None
        self._hackrf_log_thread: Optional[threading.Thread] = None
        self._stopping = threading.Event()

    @property
    def input_fifo_path(self) -> str | None:
        return self._input_fifo_path

    def start(self) -> None:
        if self.is_running():
            return
        self._stopping.clear()
        self._tempdir = tempfile.mkdtemp(prefix="dabstream2hackrf-")
        self._fifo_path = os.path.join(self._tempdir, "ofdm.fifo")
        self._dabmod_ini_path = os.path.join(self._tempdir, "dabmod.ini")
        os.mkfifo(self._fifo_path)
        input_source = self.input_source or f"127.0.0.1:{self.relay_port}"
        if self.input_transport == "file":
            self._input_fifo_path = os.path.join(self._tempdir, "eti.fifo")
            os.mkfifo(self._input_fifo_path)
            input_source = self._input_fifo_path
        else:
            self._input_fifo_path = None
        Path(self._dabmod_ini_path).write_text(
            build_dabmod_config(
                transport=self.input_transport,
                source=input_source,
                gain_mode=self.config.gain_mode,
                digital_gain=self.config.digital_gain,
                sample_rate=self.config.sample_rate,
                fifo_path=self._fifo_path,
                edi_max_delay_ms=self.edi_max_delay_ms,
            ),
            encoding="utf-8",
        )

        dabmod_command = [
            self.toolchain.command("odr-dabmod"),
            self._dabmod_ini_path,
        ]
        hackrf_command = [
            self.toolchain.command("hackrf_transfer"),
            "-t",
            self._fifo_path,
            "-f",
            str(self.frequency_hz),
            "-x",
            str(self.config.tx_gain),
            "-a",
            "1",
            "-s",
            str(self.config.sample_rate),
            "-b",
            "1750000",
        ]

        self._dabmod_process = subprocess.Popen(
            dabmod_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        self._dabmod_log_thread = threading.Thread(
            target=self._capture_logs,
            args=(self._dabmod_process, "odr-dabmod"),
            name="odr-dabmod-log",
            daemon=True,
        )
        self._dabmod_log_thread.start()

        self._hackrf_process = subprocess.Popen(
            hackrf_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        self._hackrf_log_thread = threading.Thread(
            target=self._capture_logs,
            args=(self._hackrf_process, "hackrf_transfer"),
            name="hackrf-transfer-log",
            daemon=True,
        )
        self._hackrf_log_thread.start()

        time.sleep(0.2)
        if self._dabmod_process.poll() is not None:
            raise RuntimeError(
                f"odr-dabmod stopped with exit code {self._dabmod_process.returncode}"
            )
        if self._hackrf_process.poll() is not None:
            raise RuntimeError(
                f"hackrf_transfer stopped with exit code {self._hackrf_process.returncode}"
            )

        if self.input_transport == "file":
            assert self._input_fifo_path is not None
            self.logger(f"Started odr-dabmod on local ETI FIFO {self._input_fifo_path}")
        elif self.input_transport == "edi":
            self.logger(f"Started odr-dabmod on direct EDI source {input_source}")
        else:
            self.logger(
                f"Started odr-dabmod on local ETI TCP 127.0.0.1:{self.relay_port}"
            )
        self.logger(
            "Started hackrf_transfer on "
            f"{self.config.dab_block} ({format_frequency_mhz(self.frequency_hz)}) "
            f"with TX gain {self.config.tx_gain} dB"
        )

    def stop(self) -> None:
        self._stopping.set()
        self._terminate_process(self._hackrf_process)
        self._terminate_process(self._dabmod_process)
        self._hackrf_process = None
        self._dabmod_process = None
        if self._hackrf_log_thread is not None:
            self._hackrf_log_thread.join(timeout=1.0)
            self._hackrf_log_thread = None
        if self._dabmod_log_thread is not None:
            self._dabmod_log_thread.join(timeout=1.0)
            self._dabmod_log_thread = None
        for path in (self._fifo_path, self._input_fifo_path, self._dabmod_ini_path):
            if path is None:
                continue
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError:
                pass
        if self._tempdir is not None:
            try:
                os.rmdir(self._tempdir)
            except OSError:
                pass
        self._fifo_path = None
        self._input_fifo_path = None
        self._dabmod_ini_path = None
        self._tempdir = None

    def is_running(self) -> bool:
        return self.modulator_running() and self.hackrf_running()

    def modulator_running(self) -> bool:
        return self._dabmod_process is not None and self._dabmod_process.poll() is None

    def hackrf_running(self) -> bool:
        return self._hackrf_process is not None and self._hackrf_process.poll() is None

    def _capture_logs(
        self,
        process: subprocess.Popen[bytes],
        prefix: str,
    ) -> None:
        if process.stdout is None:
            return
        for raw_line in iter(process.stdout.readline, b""):
            if not raw_line:
                break
            message = raw_line.decode("utf-8", errors="replace").strip()
            if message:
                self.logger(f"{prefix}: {message}")
        if self._stopping.is_set():
            return
        if process.poll() is not None and process.returncode not in (None, 0):
            self.logger(f"{prefix} stopped with exit code {process.returncode}")

    def _terminate_process(self, process: Optional[subprocess.Popen[bytes]]) -> None:
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()


def build_dabmod_config(
    *,
    transport: str,
    source: str,
    gain_mode: str,
    digital_gain: float,
    sample_rate: int,
    fifo_path: str,
    edi_max_delay_ms: int = DEFAULT_EDI_MAX_DELAY_MS,
) -> str:
    input_section = (
        "[input]\n"
        f"transport={transport}\n"
        f"source={source}\n"
    )
    if transport == "edi":
        input_section += f"edi_max_delay={edi_max_delay_ms}\n"
    input_section += "\n"

    return input_section + (
        "[modulator]\n"
        f"gainmode={gain_mode}\n"
        "mode=1\n"
        "fixed_point=1\n"
        f"digital_gain={digital_gain}\n"
        f"rate={sample_rate}\n"
        "\n"
        "[firfilter]\n"
        "enabled=1\n"
        "\n"
        "[output]\n"
        "output=file\n"
        "\n"
        "[fileoutput]\n"
        "format=s8\n"
        f"filename={fifo_path}\n"
        "show_metadata=0\n"
    )


class StreamSession:
    def __init__(
        self,
        config: SessionConfig,
        logger: LogCallback,
        toolchain: Toolchain | None = None,
        reconnect_delay: float = DEFAULT_RECONNECT_DELAY,
        source_idle_timeout: float = DEFAULT_SOURCE_IDLE_TIMEOUT,
        initial_source_idle_timeout: float = DEFAULT_INITIAL_SOURCE_IDLE_TIMEOUT,
        relay_client_timeout: float = DEFAULT_RELAY_CLIENT_TIMEOUT,
    ):
        self.logger = logger
        self.reconnect_delay = reconnect_delay
        self.source_idle_timeout = source_idle_timeout
        self.initial_source_idle_timeout = initial_source_idle_timeout
        self.relay_client_timeout = relay_client_timeout

        output_profile = validate_output_profile(config.output_profile)
        (
            dab_block,
            tx_gain,
            sample_rate,
            digital_gain,
            gain_mode,
        ) = validate_tx_settings(
            config.dab_block,
            config.tx_gain,
            config.sample_rate,
            config.digital_gain,
            config.gain_mode,
        )
        self.config = replace(
            config,
            output_profile=output_profile,
            dab_block=dab_block,
            tx_gain=tx_gain,
            sample_rate=sample_rate,
            digital_gain=digital_gain,
            gain_mode=gain_mode,
        )
        self.source_spec = parse_source_uri(config.source_mode, config.source_uri)
        self.toolchain = toolchain or Toolchain.discover()
        try:
            self.toolchain.require("odr-dabmod")
            self.toolchain.require("hackrf_transfer")
            if self.source_spec.mode == "edi" and self.source_spec.scheme == "udp":
                self.toolchain.require("edi2eti")
        except ToolchainError as exc:
            raise ConfigurationError(str(exc)) from exc

        self.relay = RelayServer(
            "127.0.0.1",
            0,
            logger,
            client_name="odr-dabmod",
        )
        self.output_buffer = (
            StabilizedOutputBuffer(
                self.relay,
                logger,
                self._set_state,
            )
            if output_profile == "stabilized"
            else None
        )
        self.tx_chain: Optional[HackRfTxChain] = None
        self._source_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._stats = SessionStats(
            tx_frequency_hz=dab_block_to_frequency_hz(self.config.dab_block)
        )
        self._stats_lock = threading.Lock()
        self._resource_lock = threading.Lock()
        self._active_socket: Optional[socket.socket] = None
        self._active_zmq_socket = None
        self._active_response = None
        self._active_process: Optional[subprocess.Popen[bytes]] = None
        self._active_aux_process: Optional[subprocess.Popen[bytes]] = None
        self._source_attempt_started_at = 0.0

    @property
    def local_eti_endpoint(self) -> str:
        return f"tcp://127.0.0.1:{self.relay.port}"

    def start(self) -> None:
        if self._source_thread and self._source_thread.is_alive():
            return
        self._stop_event.clear()
        self._set_recognized_type("")
        self.relay.start()
        if self.source_spec.mode == "eti":
            self._ensure_tx_chain_running("tcp")
            if self.output_buffer is not None:
                self.output_buffer.start()
            self._set_state(
                "HackRF TX ready on "
                f"{self.config.dab_block} ({format_frequency_mhz(self._stats.tx_frequency_hz)})"
            )
        elif self.source_spec.mode == "edi" and self.source_spec.scheme == "tcp":
            self._ensure_tx_chain_running(
                "edi",
                input_source=self._edi_input_source(),
            )
            self._set_recognized_type("EDI TCP")
            self._note_source_activity()
            self._set_state(
                "HackRF TX ready on "
                f"{self.config.dab_block} ({format_frequency_mhz(self._stats.tx_frequency_hz)})"
            )
        elif self.source_spec.mode == "edi":
            self._ensure_tx_chain_running("file")
            self._set_state(
                "HackRF TX ready on "
                f"{self.config.dab_block} ({format_frequency_mhz(self._stats.tx_frequency_hz)})"
            )
        else:
            self._set_state("Waiting for source detection")
        self._source_thread = threading.Thread(
            target=self._source_loop,
            name="source-loop",
            daemon=True,
        )
        self._source_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._close_active_resources()
        if self.output_buffer is not None:
            self.output_buffer.stop()
        self._stop_tx_chain()
        self.relay.stop()
        if self._source_thread is not None:
            self._source_thread.join(timeout=2.0)
            self._source_thread = None
        self._set_recognized_type("")
        self._set_state("Stopped")

    def snapshot(self) -> SessionStats:
        with self._stats_lock:
            stats = replace(
                self._stats,
                client_count=self.relay.client_count(),
                modulator_running=self.tx_chain.modulator_running()
                if self.tx_chain is not None
                else False,
                hackrf_running=self.tx_chain.hackrf_running()
                if self.tx_chain is not None
                else False,
                tx_frequency_hz=dab_block_to_frequency_hz(self.config.dab_block),
            )
        return stats

    def _source_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._begin_source_attempt()
                if self.source_spec.mode == "auto":
                    self._run_auto_tcp_source()
                elif self.source_spec.mode == "eti":
                    if self.source_spec.scheme == "tcp":
                        self._run_eti_tcp_source()
                    elif self.source_spec.scheme == "zmq+tcp":
                        self._run_eti_zmq_source()
                    else:
                        self._run_eti_http_source()
                else:
                    if self.source_spec.scheme == "tcp":
                        self._run_edi_direct_source(
                            self._edi_input_source(),
                            recognized_type="EDI TCP",
                            display_source=f"{self.source_spec.host}:{self.source_spec.port}",
                        )
                    else:
                        self._run_edi_udp_converter(
                            self.source_spec.host,
                            self.source_spec.port,
                            recognized_type="EDI UDP",
                        )
            except ConfigurationError as exc:
                self._set_error(str(exc))
                self._set_state("Configuration error")
                self.logger(str(exc))
                self._stop_tx_chain()
                return
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                message = str(exc) or exc.__class__.__name__
                self._set_error(message)
                self._set_state(
                    f"Source error, retrying in {self.reconnect_delay:.0f}s"
                )
                self.logger(f"Source error: {message}")
                self._stop_tx_chain()
                self._stop_event.wait(self.reconnect_delay)

    def _ensure_tx_chain_running(
        self,
        input_transport: str,
        *,
        input_source: str | None = None,
    ) -> None:
        if (
            self.tx_chain is not None
            and self.tx_chain.is_running()
            and self.tx_chain.input_transport == input_transport
            and self.tx_chain.input_source == input_source
        ):
            if input_transport == "tcp":
                self._wait_for_relay_client()
            return
        self._stop_tx_chain()
        self.tx_chain = HackRfTxChain(
            self.config,
            self.relay.port,
            self.logger,
            self.toolchain,
            input_transport=input_transport,
            input_source=input_source,
            edi_max_delay_ms=(
                STABILIZED_EDI_MAX_DELAY_MS
                if self.config.output_profile == "stabilized"
                else DEFAULT_EDI_MAX_DELAY_MS
            ),
        )
        self.tx_chain.start()
        if input_transport == "tcp":
            self._wait_for_relay_client()

    def _edi_input_source(self) -> str:
        host = self.source_spec.host
        port = self.source_spec.port
        assert host is not None and port is not None
        return _build_tcp_source_uri(host, port)

    def _stop_tx_chain(self) -> None:
        if self.tx_chain is None:
            return
        self.tx_chain.stop()
        self.tx_chain = None

    def _wait_for_relay_client(self) -> None:
        if self.tx_chain is None:
            raise RuntimeError("The HackRF transmission chain is not available.")
        deadline = time.monotonic() + self.relay_client_timeout
        while self.relay.client_count() <= 0:
            if not self.tx_chain.is_running():
                raise RuntimeError("The HackRF transmission chain stopped.")
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "odr-dabmod did not connect to the local ETI relay."
                )
            time.sleep(0.05)

    def _begin_source_attempt(self) -> None:
        self._source_attempt_started_at = time.monotonic()

    def _note_source_activity(self) -> None:
        with self._stats_lock:
            self._stats = replace(
                self._stats,
                last_data_at=time.monotonic(),
                last_error="",
                client_count=self.relay.client_count(),
            )

    def _raise_if_source_stalled(self) -> None:
        self._raise_if_tx_chain_stopped()
        now = time.monotonic()
        with self._stats_lock:
            last_data_at = self._stats.last_data_at
        if last_data_at >= self._source_attempt_started_at > 0:
            idle_for = now - last_data_at
            timeout = self.source_idle_timeout
        else:
            idle_for = now - self._source_attempt_started_at
            timeout = self.initial_source_idle_timeout
        if idle_for >= timeout:
            raise ConnectionError(
                f"No data received for {idle_for:.0f}s, forcing source reconnect."
            )

    def _raise_if_tx_chain_stopped(self) -> None:
        if self.tx_chain is None or not self.tx_chain.is_running():
            raise RuntimeError("The HackRF transmission chain stopped.")

    def _run_eti_tcp_source(self) -> None:
        host = self.source_spec.host
        port = self.source_spec.port
        assert host is not None and port is not None
        self._ensure_tx_chain_running("tcp")
        if self.output_buffer is not None:
            self.output_buffer.start()
        self._set_state(f"Connecting ETI TCP to {host}:{port}")
        use_zmq = False
        with socket.create_connection((host, port), timeout=10.0) as sock:
            sock.settimeout(2.0)
            self._set_active_socket(sock)
            self.logger(f"ETI TCP source connected to {host}:{port}")
            try:
                first_chunk = self._recv_first_chunk(sock)
                if _looks_like_edi_af_packet(first_chunk):
                    raise ConnectionError(
                        "The TCP stream looks like EDI TCP. Use Auto or EDI mode."
                    )
                if _looks_like_zmtp_greeting(first_chunk):
                    use_zmq = True
                    self._set_recognized_type("ETI ZeroMQ")
                    self.logger(
                        f"TCP source recognized as an ETI ZeroMQ endpoint on {host}:{port}"
                    )
                    self._set_state(f"Switching to ETI ZeroMQ from {host}:{port}")
                    return
                self.logger(f"TCP source recognized as ETI on {host}:{port}")
                self._set_state(f"ETI stream active from {host}:{port}")
                self._set_recognized_type("ETI")
                self._broadcast(first_chunk)
                self._add_bytes(len(first_chunk))
                while not self._stop_event.is_set():
                    try:
                        chunk = sock.recv(CHUNK_SIZE)
                    except socket.timeout:
                        self._raise_if_source_stalled()
                        continue
                    if not chunk:
                        raise ConnectionError("The ETI source closed the connection.")
                    self._set_recognized_type("ETI")
                    self._broadcast(chunk)
                    self._add_bytes(len(chunk))
            finally:
                self._clear_active_socket(sock)
        if use_zmq:
            self._run_eti_zmq_source()

    def _run_auto_tcp_source(self) -> None:
        host = self.source_spec.host
        port = self.source_spec.port
        assert host is not None and port is not None
        self._set_state(f"Connecting TCP auto to {host}:{port}")
        recognized_as_edi = False
        recognized_as_zmq = False
        with socket.create_connection((host, port), timeout=10.0) as sock:
            sock.settimeout(2.0)
            self._set_active_socket(sock)
            self.logger(f"TCP source connected to {host}:{port} for detection")
            try:
                first_chunk = self._recv_first_chunk(sock)
                if _looks_like_edi_af_packet(first_chunk):
                    recognized_as_edi = True
                    self._set_recognized_type("EDI TCP")
                    self.logger(f"TCP source recognized as EDI TCP on {host}:{port}")
                elif _looks_like_zmtp_greeting(first_chunk):
                    recognized_as_zmq = True
                    self._set_recognized_type("ETI ZeroMQ")
                    self.logger(
                        f"TCP source recognized as an ETI ZeroMQ endpoint on {host}:{port}"
                    )
                else:
                    self._ensure_tx_chain_running("tcp")
                    if self.output_buffer is not None:
                        self.output_buffer.start()
                    self._set_recognized_type("ETI")
                    self.logger(f"TCP source recognized as ETI on {host}:{port}")
                    self._set_state(f"ETI stream active from {host}:{port}")
                    self._broadcast(first_chunk)
                    self._add_bytes(len(first_chunk))
                    while not self._stop_event.is_set():
                        try:
                            chunk = sock.recv(CHUNK_SIZE)
                        except socket.timeout:
                            self._raise_if_source_stalled()
                            continue
                        if not chunk:
                            raise ConnectionError("The ETI source closed the connection.")
                        self._set_recognized_type("ETI")
                        self._broadcast(chunk)
                        self._add_bytes(len(chunk))
                    return
            finally:
                self._clear_active_socket(sock)
        if recognized_as_zmq:
            self._run_eti_zmq_source()
            return
        if recognized_as_edi:
            self._run_edi_direct_source(
                _build_tcp_source_uri(host, port),
                recognized_type="EDI TCP",
                display_source=f"{host}:{port}",
            )
            return
        raise ConnectionError("The TCP stream type could not be determined.")

    def _run_eti_zmq_source(self) -> None:
        host = self.source_spec.host
        port = self.source_spec.port
        assert host is not None and port is not None
        self._ensure_tx_chain_running("tcp")
        if self.output_buffer is not None:
            self.output_buffer.start()
        zmq = _require_zmq_module()
        endpoint = f"tcp://{host}:{port}"
        self._set_state(f"Connecting ETI ZeroMQ to {host}:{port}")
        socket_in = zmq.Context.instance().socket(zmq.SUB)
        socket_in.setsockopt(zmq.SUBSCRIBE, b"")
        socket_in.setsockopt(zmq.LINGER, 0)
        socket_in.setsockopt(zmq.RCVTIMEO, 1000)
        self._set_active_zmq_socket(socket_in)
        warned_multipart = False
        try:
            socket_in.connect(endpoint)
            self.logger(f"Subscribed to ETI ZeroMQ source on zmq+tcp://{host}:{port}")
            self._set_state(f"ETI ZeroMQ stream active from {host}:{port}")
            while not self._stop_event.is_set():
                try:
                    frames = socket_in.recv_multipart()
                except zmq.Again:
                    self._raise_if_source_stalled()
                    continue
                except zmq.ZMQError as exc:
                    if self._stop_event.is_set():
                        break
                    raise ConnectionError(f"Unable to read from ZeroMQ: {exc}") from exc
                if not frames:
                    continue
                if len(frames) > 1 and not warned_multipart:
                    warned_multipart = True
                    self.logger(
                        f"ZeroMQ source delivers {len(frames)} frames per message; they will be concatenated."
                    )
                chunk = b"".join(frames)
                if not chunk:
                    continue
                self._set_recognized_type("ETI ZeroMQ")
                self._broadcast(chunk)
                self._add_bytes(len(chunk))
        finally:
            self._clear_active_zmq_socket(socket_in)
            try:
                socket_in.close()
            except Exception:
                pass

    def _run_eti_http_source(self) -> None:
        url = self.source_spec.url
        assert url is not None
        self._ensure_tx_chain_running("tcp")
        if self.output_buffer is not None:
            self.output_buffer.start()
        request = urllib.request.Request(
            url,
            headers={"User-Agent": APP_NAME},
        )
        self._set_state(f"Connecting ETI HTTP to {url}")
        try:
            with urllib.request.urlopen(request, timeout=HTTP_IO_TIMEOUT_SECONDS) as response:
                self._set_active_response(response)
                status = getattr(response, "status", "200")
                self.logger(f"ETI HTTP source opened ({status})")
                self._set_state(f"ETI stream active from {url}")
                try:
                    while not self._stop_event.is_set():
                        try:
                            chunk = response.read(CHUNK_SIZE)
                        except TimeoutError:
                            self._raise_if_source_stalled()
                            continue
                        except socket.timeout:
                            self._raise_if_source_stalled()
                            continue
                        if not chunk:
                            raise ConnectionError("The ETI HTTP source ended.")
                        self._set_recognized_type("ETI")
                        self._broadcast(chunk)
                        self._add_bytes(len(chunk))
                finally:
                    self._clear_active_response(response)
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Unable to reach the HTTP source: {exc}") from exc

    def _run_edi_udp_converter(
        self,
        host: str | None,
        port: int | None,
        *,
        recognized_type: str,
    ) -> None:
        assert host is not None and port is not None
        self._ensure_tx_chain_running("file")
        process = self._start_edi2eti_process(
            host,
            port,
            recognized_type=recognized_type,
        )
        self._pump_edi2eti_output(
            process,
            host=host,
            port=port,
            recognized_type=recognized_type,
        )

    def _run_edi_direct_source(
        self,
        source: str,
        *,
        recognized_type: str,
        display_source: str,
    ) -> None:
        self._ensure_tx_chain_running("edi", input_source=source)
        self._set_recognized_type(recognized_type)
        self._note_source_activity()
        self._set_state(f"{recognized_type} stream active via odr-dabmod from {display_source}")
        while not self._stop_event.is_set():
            self._raise_if_tx_chain_stopped()
            self._stop_event.wait(1.0)

    def _run_edi_tcp_bridge(self) -> None:
        remote_host = self.source_spec.host
        remote_port = self.source_spec.port
        assert remote_host is not None and remote_port is not None
        self._ensure_tx_chain_running("file")
        local_udp_port = allocate_local_udp_port()
        receiver_ready = threading.Event()
        edi2eti_process = self._start_edi2eti_process(
            "127.0.0.1",
            local_udp_port,
            recognized_type="EDI TCP",
            ready_event=receiver_ready,
        )
        if not receiver_ready.wait(timeout=1.0) and edi2eti_process.poll() is None:
            time.sleep(0.5)
        if edi2eti_process.poll() is not None:
            raise RuntimeError(
                f"edi2eti stopped with exit code {edi2eti_process.returncode}"
            )
        command = [
            self.toolchain.command("odr-edi2edi"),
            "-P",
            "-c",
            f"{remote_host}:{remote_port}",
            "-d",
            "127.0.0.1",
            "-p",
            str(local_udp_port),
        ]
        self._set_state(
            f"Connecting EDI TCP to {remote_host}:{remote_port}, then relaying to local UDP {local_udp_port}"
        )
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        self._set_active_aux_process(process)
        stdout_thread = threading.Thread(
            target=self._capture_process_logs,
            args=(process, "odr-edi2edi", "stdout", "EDI TCP"),
            name="odr-edi2edi-stdout",
            daemon=True,
        )
        stdout_thread.start()
        self.logger(
            f"Started odr-edi2edi to relay EDI TCP {remote_host}:{remote_port} to 127.0.0.1:{local_udp_port}"
        )
        try:
            if process.poll() is not None:
                raise RuntimeError(
                    f"odr-edi2edi stopped with exit code {process.returncode}"
                )
            self._pump_edi2eti_output(
                edi2eti_process,
                host="127.0.0.1",
                port=local_udp_port,
                recognized_type="EDI TCP",
            )
        finally:
            self._clear_active_aux_process(process)
            self._terminate_process(process)

    def _start_edi2eti_process(
        self,
        host: str,
        port: int,
        *,
        recognized_type: str,
        ready_event: threading.Event | None = None,
    ) -> subprocess.Popen[bytes]:
        command = [self.toolchain.command("edi2eti"), f"{host}:{port}"]
        self._set_state(f"Starting edi2eti for {host}:{port}")
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._set_active_process(process)
        stderr_thread = threading.Thread(
            target=self._capture_process_logs,
            args=(process, "edi2eti", "stderr", recognized_type),
            kwargs={
                "ready_event": ready_event,
                "ready_patterns": ("receiving from:",),
            },
            name="edi2eti-stderr",
            daemon=True,
        )
        stderr_thread.start()
        self.logger(f"Started edi2eti to receive {recognized_type} from {host}:{port}")
        return process

    def _pump_edi2eti_output(
        self,
        process: subprocess.Popen[bytes],
        *,
        host: str,
        port: int,
        recognized_type: str,
    ) -> None:
        self._set_state(f"{recognized_type} stream active via edi2eti from {host}:{port}")
        if self.tx_chain is None or self.tx_chain.input_fifo_path is None:
            raise RuntimeError("The local ETI FIFO is not available.")
        try:
            assert process.stdout is not None
            with open(self.tx_chain.input_fifo_path, "wb", buffering=0) as fifo:
                while not self._stop_event.is_set():
                    chunk = self._read_process_stdout_chunk(process, timeout=1.0)
                    if chunk:
                        self._set_recognized_type(recognized_type)
                        fifo.write(chunk)
                        self._add_bytes(len(chunk))
                        continue
                    if process.poll() is not None:
                        raise RuntimeError(
                            f"edi2eti stopped with exit code {process.returncode}"
                        )
                    self._raise_if_source_stalled()
        finally:
            self._clear_active_process(process)
            self._terminate_process(process)

    def _capture_process_logs(
        self,
        process: subprocess.Popen[bytes],
        prefix: str = "edi2eti",
        stream_name: str = "stderr",
        recognized_type: str = "",
        ready_event: threading.Event | None = None,
        ready_patterns: tuple[str, ...] = (),
    ) -> None:
        stream = process.stderr if stream_name == "stderr" else process.stdout
        if stream is None:
            if ready_event is not None:
                ready_event.set()
            return
        for raw_line in iter(stream.readline, b""):
            if not raw_line:
                break
            message = raw_line.decode("utf-8", errors="replace").strip()
            if message:
                if ready_event is not None and any(
                    pattern in message for pattern in ready_patterns
                ):
                    ready_event.set()
                if recognized_type and _edi_log_confirms_stream(message):
                    self._set_recognized_type(recognized_type)
                    self._note_source_activity()
                self.logger(f"{prefix}: {message}")
        if ready_event is not None:
            ready_event.set()

    def _broadcast(self, chunk: bytes) -> None:
        self._raise_if_tx_chain_stopped()
        if self.output_buffer is not None:
            self.output_buffer.broadcast(chunk)
            return
        self.relay.broadcast(chunk)

    def _set_state(self, state: str) -> None:
        with self._stats_lock:
            self._stats = replace(
                self._stats,
                state=state,
                client_count=self.relay.client_count(),
                modulator_running=self.tx_chain.modulator_running()
                if self.tx_chain is not None
                else False,
                hackrf_running=self.tx_chain.hackrf_running()
                if self.tx_chain is not None
                else False,
            )

    def _set_error(self, error: str) -> None:
        with self._stats_lock:
            self._stats = replace(
                self._stats,
                last_error=error,
                client_count=self.relay.client_count(),
                modulator_running=self.tx_chain.modulator_running()
                if self.tx_chain is not None
                else False,
                hackrf_running=self.tx_chain.hackrf_running()
                if self.tx_chain is not None
                else False,
            )

    def _add_bytes(self, count: int) -> None:
        with self._stats_lock:
            self._stats = replace(
                self._stats,
                bytes_from_source=self._stats.bytes_from_source + count,
                last_data_at=time.monotonic(),
                last_error="",
                client_count=self.relay.client_count(),
                modulator_running=self.tx_chain.modulator_running()
                if self.tx_chain is not None
                else False,
                hackrf_running=self.tx_chain.hackrf_running()
                if self.tx_chain is not None
                else False,
            )

    def _set_recognized_type(self, recognized_type: str) -> None:
        with self._stats_lock:
            self._stats = replace(
                self._stats,
                recognized_source_type=recognized_type,
                client_count=self.relay.client_count(),
                modulator_running=self.tx_chain.modulator_running()
                if self.tx_chain is not None
                else False,
                hackrf_running=self.tx_chain.hackrf_running()
                if self.tx_chain is not None
                else False,
            )

    def _set_active_socket(self, sock: socket.socket) -> None:
        with self._resource_lock:
            self._active_socket = sock

    def _clear_active_socket(self, sock: socket.socket) -> None:
        with self._resource_lock:
            if self._active_socket is sock:
                self._active_socket = None

    def _set_active_response(self, response) -> None:
        with self._resource_lock:
            self._active_response = response

    def _set_active_zmq_socket(self, socket_in) -> None:
        with self._resource_lock:
            self._active_zmq_socket = socket_in

    def _clear_active_response(self, response) -> None:
        with self._resource_lock:
            if self._active_response is response:
                self._active_response = None

    def _clear_active_zmq_socket(self, socket_in) -> None:
        with self._resource_lock:
            if self._active_zmq_socket is socket_in:
                self._active_zmq_socket = None

    def _set_active_process(self, process: subprocess.Popen[bytes]) -> None:
        with self._resource_lock:
            self._active_process = process

    def _clear_active_process(self, process: subprocess.Popen[bytes]) -> None:
        with self._resource_lock:
            if self._active_process is process:
                self._active_process = None

    def _set_active_aux_process(self, process: subprocess.Popen[bytes]) -> None:
        with self._resource_lock:
            self._active_aux_process = process

    def _clear_active_aux_process(self, process: subprocess.Popen[bytes]) -> None:
        with self._resource_lock:
            if self._active_aux_process is process:
                self._active_aux_process = None

    def _close_active_resources(self) -> None:
        with self._resource_lock:
            sock = self._active_socket
            zmq_socket = self._active_zmq_socket
            response = self._active_response
            process = self._active_process
            aux_process = self._active_aux_process
            self._active_socket = None
            self._active_zmq_socket = None
            self._active_response = None
            self._active_process = None
            self._active_aux_process = None
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if zmq_socket is not None:
            pass
        if process is not None:
            self._terminate_process(process)
        if aux_process is not None:
            self._terminate_process(aux_process)

    def _terminate_process(self, process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            process.kill()

    def _recv_first_chunk(self, sock: socket.socket) -> bytes:
        while not self._stop_event.is_set():
            try:
                chunk = sock.recv(CHUNK_SIZE)
            except socket.timeout:
                self._raise_if_source_stalled()
                continue
            if not chunk:
                raise ConnectionError("The TCP source closed the connection.")
            return chunk
        raise ConnectionError("Source read interrupted.")

    def _read_process_stdout_chunk(
        self,
        process: subprocess.Popen[bytes],
        *,
        timeout: float,
    ) -> bytes:
        assert process.stdout is not None
        ready, _writable, _errors = select.select([process.stdout], [], [], timeout)
        if not ready:
            return b""
        return process.stdout.read(CHUNK_SIZE)
