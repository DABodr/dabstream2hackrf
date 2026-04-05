from __future__ import annotations

import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from dabstream2hackrf.session import (
    build_dabmod_config,
    dab_block_to_frequency_hz,
    describe_source,
    format_frequency_mhz,
    parse_source_uri,
)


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


if __name__ == "__main__":
    unittest.main()
