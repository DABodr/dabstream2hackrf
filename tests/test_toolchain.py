from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from dabstream2hackrf.toolchain import ToolOverrideConfig, Toolchain


class ToolchainTests(unittest.TestCase):
    def test_override_path_has_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool_path = Path(tmpdir) / "odr-dabmod"
            tool_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            tool_path.chmod(0o755)

            toolchain = Toolchain.discover(
                ToolOverrideConfig(odr_dabmod_path=str(tool_path))
            )

            self.assertTrue(toolchain.odr_dabmod.available)
            self.assertEqual(toolchain.odr_dabmod.path, str(tool_path))
            self.assertEqual(toolchain.odr_dabmod.source, "override")

    def test_env_override_is_used_when_no_explicit_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool_path = Path(tmpdir) / "hackrf_transfer"
            tool_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            tool_path.chmod(0o755)

            with patch.dict(
                os.environ,
                {"DABSTREAM_HACKRF_TRANSFER": str(tool_path)},
                clear=False,
            ):
                toolchain = Toolchain.discover()

            self.assertTrue(toolchain.hackrf_transfer.available)
            self.assertEqual(toolchain.hackrf_transfer.path, str(tool_path))
            self.assertEqual(
                toolchain.hackrf_transfer.source,
                "env:DABSTREAM_HACKRF_TRANSFER",
            )

    def test_new_hackrf_tools_support_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dabmod_path = Path(tmpdir) / "odr-dabmod"
            hackrf_path = Path(tmpdir) / "hackrf_transfer"
            for path in (dabmod_path, hackrf_path):
                path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                path.chmod(0o755)

            toolchain = Toolchain.discover(
                ToolOverrideConfig(
                    odr_dabmod_path=str(dabmod_path),
                    hackrf_transfer_path=str(hackrf_path),
                )
            )

            self.assertTrue(toolchain.odr_dabmod.available)
            self.assertTrue(toolchain.hackrf_transfer.available)
            self.assertEqual(toolchain.odr_dabmod.path, str(dabmod_path))
            self.assertEqual(toolchain.hackrf_transfer.path, str(hackrf_path))


if __name__ == "__main__":
    unittest.main()
