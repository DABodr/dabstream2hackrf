from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from dabstream2hackrf.session import (
    SessionConfig,
    StreamSession,
    build_dabmod_config,
    dab_block_to_frequency_hz,
    describe_source,
    format_frequency_mhz,
    parse_source_uri,
)
from dabstream2hackrf.toolchain import ToolInfo, Toolchain


def make_test_toolchain() -> Toolchain:
    return Toolchain(
        edi2eti=ToolInfo(
            name="edi2eti",
            path="/bin/true",
            available=True,
            source="test",
        ),
        odr_edi2edi=ToolInfo(
            name="odr-edi2edi",
            path="/bin/true",
            available=True,
            source="test",
        ),
        odr_dabmod=ToolInfo(
            name="odr-dabmod",
            path="/bin/true",
            available=True,
            source="test",
        ),
        hackrf_transfer=ToolInfo(
            name="hackrf_transfer",
            path="/bin/true",
            available=True,
            source="test",
        ),
    )


class FakeProcess:
    def __init__(self) -> None:
        self.stdout = io.BytesIO()
        self.stderr = io.BytesIO()
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


class DummyThread:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def start(self) -> None:
        pass

    def join(self, timeout: float | None = None) -> None:
        pass


class FakeRelay:
    def __init__(self, counts: list[int]) -> None:
        self._counts = list(counts)
        self.port = 18081

    def client_count(self) -> int:
        if len(self._counts) > 1:
            return self._counts.pop(0)
        return self._counts[0]


class FakeTxChain:
    def __init__(self, running_values: list[bool]) -> None:
        self._running_values = list(running_values)

    def is_running(self) -> bool:
        if len(self._running_values) > 1:
            return self._running_values.pop(0)
        return self._running_values[0]


class ParseSourceUriTests(unittest.TestCase):
    def test_parse_eti_without_scheme_defaults_to_tcp(self) -> None:
        spec = parse_source_uri("eti", "example.com:9000")
        self.assertEqual(spec.mode, "eti")
        self.assertEqual(spec.scheme, "tcp")
        self.assertEqual(spec.host, "example.com")
        self.assertEqual(spec.port, 9000)

    def test_parse_auto_hostname_without_scheme_defaults_to_auto_tcp(self) -> None:
        spec = parse_source_uri("auto", "edi-source.example.net:8101")
        self.assertEqual(spec.mode, "auto")
        self.assertEqual(spec.scheme, "tcp")
        self.assertEqual(spec.host, "edi-source.example.net")
        self.assertEqual(spec.port, 8101)

    def test_parse_edi_without_scheme_defaults_to_udp(self) -> None:
        spec = parse_source_uri("edi", "239.255.0.1:9000")
        self.assertEqual(spec.mode, "edi")
        self.assertEqual(spec.scheme, "udp")
        self.assertEqual(spec.host, "239.255.0.1")
        self.assertEqual(spec.port, 9000)

    def test_parse_eti_zmq_source(self) -> None:
        spec = parse_source_uri("eti", "zmq+tcp://127.0.0.1:18081")
        self.assertEqual(spec.mode, "eti")
        self.assertEqual(spec.scheme, "zmq+tcp")
        self.assertEqual(spec.host, "127.0.0.1")
        self.assertEqual(spec.port, 18081)

    def test_describe_source_distinguishes_edi_and_eti(self) -> None:
        self.assertEqual(describe_source("edi", "239.255.0.1:9000"), "EDI UDP")
        self.assertEqual(describe_source("edi", "edi-source.example.net:8101"), "EDI TCP")
        self.assertEqual(describe_source("eti", "tcp://provider.example:18081"), "ETI")
        self.assertEqual(
            describe_source("eti", "zmq+tcp://provider.example:18081"),
            "ETI ZeroMQ",
        )
        self.assertEqual(
            describe_source("auto", "edi-source.example.net:8101"),
            "TCP stream (auto-detect)",
        )


class HackRfConfigTests(unittest.TestCase):
    def test_dab_block_frequency(self) -> None:
        self.assertEqual(dab_block_to_frequency_hz("7A"), 188_928_000)
        self.assertEqual(format_frequency_mhz(188_928_000), "188.928 MHz")

    def test_build_dabmod_config_targets_local_tcp_and_fifo(self) -> None:
        config_text = build_dabmod_config(
            transport="tcp",
            source="127.0.0.1:18081",
            gain_mode="var",
            digital_gain=1.0,
            sample_rate=4096000,
            fifo_path="/tmp/ofdm.fifo",
        )
        self.assertIn("transport=tcp", config_text)
        self.assertIn("source=127.0.0.1:18081", config_text)
        self.assertIn("gainmode=var", config_text)
        self.assertIn("digital_gain=1.0", config_text)
        self.assertIn("format=s8", config_text)
        self.assertIn("filename=/tmp/ofdm.fifo", config_text)

    def test_build_dabmod_config_supports_fifo_input(self) -> None:
        config_text = build_dabmod_config(
            transport="file",
            source="/tmp/input.eti.fifo",
            gain_mode="var",
            digital_gain=1.0,
            sample_rate=4096000,
            fifo_path="/tmp/ofdm.fifo",
        )
        self.assertIn("transport=file", config_text)
        self.assertIn("source=/tmp/input.eti.fifo", config_text)


class EdiTcpBridgeTests(unittest.TestCase):
    def test_edi_tcp_bridge_starts_local_receiver_before_sender(self) -> None:
        session = StreamSession(
            SessionConfig(source_mode="edi", source_uri="tcp://edi.example.net:8101"),
            logger=lambda _message: None,
            toolchain=make_test_toolchain(),
        )
        receiver_process = FakeProcess()
        sender_process = FakeProcess()
        steps: list[str] = []

        def fake_start_edi2eti(
            host: str,
            port: int,
            *,
            recognized_type: str,
            ready_event=None,
        ):
            self.assertEqual(host, "127.0.0.1")
            self.assertEqual(port, 40123)
            self.assertEqual(recognized_type, "EDI TCP")
            steps.append("receiver")
            if ready_event is not None:
                ready_event.set()
            return receiver_process

        def fake_popen(command, **_kwargs):
            self.assertEqual(command[0], "/bin/true")
            self.assertIn("edi.example.net:8101", command)
            self.assertIn("40123", command)
            steps.append("sender")
            return sender_process

        def fake_pump(process, *, host: str, port: int, recognized_type: str) -> None:
            self.assertIs(process, receiver_process)
            self.assertEqual(host, "127.0.0.1")
            self.assertEqual(port, 40123)
            self.assertEqual(recognized_type, "EDI TCP")
            steps.append("pump")

        session._start_edi2eti_process = MagicMock(side_effect=fake_start_edi2eti)
        session._pump_edi2eti_output = MagicMock(side_effect=fake_pump)
        session._ensure_tx_chain_running = MagicMock()

        with patch("dabstream2hackrf.session.allocate_local_udp_port", return_value=40123):
            with patch("dabstream2hackrf.session.subprocess.Popen", side_effect=fake_popen):
                with patch("dabstream2hackrf.session.threading.Thread", DummyThread):
                    session._run_edi_tcp_bridge()

        self.assertEqual(steps, ["receiver", "sender", "pump"])
        self.assertTrue(sender_process.terminated)


class RelayClientWaitTests(unittest.TestCase):
    def test_wait_for_relay_client_returns_when_modulator_connects(self) -> None:
        session = StreamSession(
            SessionConfig(source_mode="eti", source_uri="tcp://eti.example.net:12000"),
            logger=lambda _message: None,
            toolchain=make_test_toolchain(),
            relay_client_timeout=0.5,
        )
        session.relay = FakeRelay([0, 0, 1])
        session.tx_chain = FakeTxChain([True, True, True])

        with patch("dabstream2hackrf.session.time.sleep", lambda _seconds: None):
            session._wait_for_relay_client()

    def test_wait_for_relay_client_raises_after_timeout(self) -> None:
        session = StreamSession(
            SessionConfig(source_mode="eti", source_uri="tcp://eti.example.net:12000"),
            logger=lambda _message: None,
            toolchain=make_test_toolchain(),
            relay_client_timeout=0.2,
        )
        session.relay = FakeRelay([0, 0, 0, 0])
        session.tx_chain = FakeTxChain([True, True, True, True])
        monotonic_values = iter([0.0, 0.05, 0.10, 0.25])

        with patch("dabstream2hackrf.session.time.sleep", lambda _seconds: None):
            with patch(
                "dabstream2hackrf.session.time.monotonic",
                side_effect=lambda: next(monotonic_values),
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "odr-dabmod did not connect to the local ETI relay",
                ):
                    session._wait_for_relay_client()


if __name__ == "__main__":
    unittest.main()
