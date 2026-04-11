from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from dabstream2hackrf.session import (
    ETI_FRAME_BYTES,
    ETI_SYNC0,
    ETI_SYNC1,
    SessionConfig,
    StreamSession,
    _aligned_eti_send_size,
    build_dabmod_config,
    dab_block_to_frequency_hz,
    describe_source,
    _extract_eti_from_eti2zmq_payload,
    _extract_eti_from_zmq_frames,
    _is_valid_eti_stream,
    format_frequency_mhz,
    parse_source_uri,
)
from dabstream2hackrf.toolchain import ToolInfo, Toolchain


def make_test_toolchain() -> Toolchain:
    return Toolchain(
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

    def test_build_dabmod_config_targets_local_tcp_output(self) -> None:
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

    def test_build_dabmod_config_supports_direct_edi_input(self) -> None:
        config_text = build_dabmod_config(
            transport="edi",
            source="udp://@239.255.0.1:9000",
            gain_mode="var",
            digital_gain=1.0,
            sample_rate=4096000,
            fifo_path="/tmp/ofdm.fifo",
            edi_max_delay_ms=500,
        )
        self.assertIn("transport=edi", config_text)
        self.assertIn("source=udp://@239.255.0.1:9000", config_text)
        self.assertIn("edi_max_delay=500", config_text)


class Eti2ZmqDecodingTests(unittest.TestCase):
    def test_extract_eti_from_packed_payload(self) -> None:
        frames = [ETI_SYNC0 + bytes([index]) * (ETI_FRAME_BYTES - 4) for index in range(4)]
        payload = struct.pack("<I4h", 1, *(len(frame) for frame in frames)) + b"".join(frames)

        self.assertEqual(
            _extract_eti_from_eti2zmq_payload(payload),
            b"".join(frames),
        )

    def test_extract_eti_from_invalid_payload_returns_none(self) -> None:
        self.assertIsNone(_extract_eti_from_eti2zmq_payload(b"raw-eti"))

    def test_extract_eti_from_zmq_frames_decodes_packed_frame_and_drops_invalid_frames(self) -> None:
        frames = [ETI_SYNC0 + bytes([index]) * (ETI_FRAME_BYTES - 4) for index in range(4)]
        packed = struct.pack("<I4h", 1, *(len(frame) for frame in frames)) + b"".join(frames)
        combined, decoded, dropped, alignment = _extract_eti_from_zmq_frames(
            [packed, b"tail"]
        )

        self.assertEqual(combined, b"".join(frames))
        self.assertTrue(decoded)
        self.assertTrue(dropped)
        self.assertEqual(alignment, ETI_FRAME_BYTES)

    def test_extract_eti_from_zmq_frames_accepts_short_eti2zmq_frames(self) -> None:
        short_frame_bytes = 2384
        frames = [
            sync + bytes([index]) * (short_frame_bytes - 4)
            for index, sync in enumerate((ETI_SYNC0, ETI_SYNC1, ETI_SYNC0, ETI_SYNC1))
        ]
        packed = struct.pack("<I4h", 1, *(len(frame) for frame in frames)) + b"".join(frames)

        combined, decoded, dropped, alignment = _extract_eti_from_zmq_frames([packed])
        padded_frames = [
            frame + b"\x55" * (ETI_FRAME_BYTES - len(frame))
            for frame in frames
        ]

        self.assertEqual(combined, b"".join(padded_frames))
        self.assertTrue(decoded)
        self.assertFalse(dropped)
        self.assertEqual(alignment, ETI_FRAME_BYTES)

    def test_valid_eti_stream_requires_sync_words_and_frame_alignment(self) -> None:
        valid_frame = ETI_SYNC0 + b"x" * (ETI_FRAME_BYTES - 4)
        self.assertTrue(_is_valid_eti_stream(valid_frame * 2))
        self.assertFalse(_is_valid_eti_stream(b"broken"))


class StabilizedOutputTests(unittest.TestCase):
    def test_aligned_eti_send_size_waits_for_full_frame(self) -> None:
        self.assertEqual(
            _aligned_eti_send_size(ETI_FRAME_BYTES * 2, ETI_FRAME_BYTES - 1, 16384),
            0,
        )

    def test_aligned_eti_send_size_limits_to_full_frames(self) -> None:
        self.assertEqual(
            _aligned_eti_send_size(ETI_FRAME_BYTES * 4, ETI_FRAME_BYTES * 3 + 100, 16384),
            ETI_FRAME_BYTES * 2,
        )

    def test_aligned_eti_send_size_supports_shorter_frame_alignment(self) -> None:
        self.assertEqual(
            _aligned_eti_send_size(2384 * 4, 2384 * 3 + 10, 16384, 2384),
            2384 * 3,
        )


class EdiInputSourceTests(unittest.TestCase):
    def test_edi_tcp_input_source_uses_native_tcp_uri(self) -> None:
        session = StreamSession(
            SessionConfig(source_mode="edi", source_uri="tcp://edi.example.net:8101"),
            logger=lambda _message: None,
            toolchain=make_test_toolchain(),
        )
        self.assertEqual(session._edi_input_source(), "tcp://edi.example.net:8101")

    def test_edi_udp_multicast_input_source_uses_native_udp_uri(self) -> None:
        session = StreamSession(
            SessionConfig(source_mode="edi", source_uri="udp://239.255.0.1:9000"),
            logger=lambda _message: None,
            toolchain=make_test_toolchain(),
        )
        self.assertEqual(session._edi_input_source(), "udp://@239.255.0.1:9000")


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
