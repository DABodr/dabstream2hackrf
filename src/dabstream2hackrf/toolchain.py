from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = Path(__file__).resolve().parent

TOOL_ENV_VARS = {
    "edi2eti": "DABSTREAM_EDI2ETI",
    "odr-edi2edi": "DABSTREAM_ODR_EDI2EDI",
    "odr-dabmod": "DABSTREAM_ODR_DABMOD",
    "hackrf_transfer": "DABSTREAM_HACKRF_TRANSFER",
}


def _bundled_dirs() -> list[Path]:
    return [
        PROJECT_ROOT / "tools" / "bin",
        PACKAGE_ROOT / "_tools" / "bin",
    ]


@dataclass(frozen=True)
class ToolOverrideConfig:
    edi2eti_path: str = ""
    odr_edi2edi_path: str = ""
    odr_dabmod_path: str = ""
    hackrf_transfer_path: str = ""

    def override_for(self, tool_name: str) -> str:
        if tool_name == "edi2eti":
            return self.edi2eti_path
        if tool_name == "odr-edi2edi":
            return self.odr_edi2edi_path
        if tool_name == "odr-dabmod":
            return self.odr_dabmod_path
        if tool_name == "hackrf_transfer":
            return self.hackrf_transfer_path
        raise KeyError(tool_name)


@dataclass(frozen=True)
class ToolInfo:
    name: str
    path: str = ""
    available: bool = False
    source: str = "missing"
    detail: str = ""

    @property
    def display_status(self) -> str:
        if self.available:
            return f"{self.source}: {self.path}"
        return self.detail or "not found"


class ToolchainError(RuntimeError):
    """Raised when a required external tool cannot be resolved."""


@dataclass(frozen=True)
class Toolchain:
    edi2eti: ToolInfo
    odr_edi2edi: ToolInfo
    odr_dabmod: ToolInfo
    hackrf_transfer: ToolInfo

    @classmethod
    def discover(cls, overrides: ToolOverrideConfig | None = None) -> "Toolchain":
        overrides = overrides or ToolOverrideConfig()
        return cls(
            edi2eti=_resolve_tool("edi2eti", overrides.override_for("edi2eti")),
            odr_edi2edi=_resolve_tool(
                "odr-edi2edi",
                overrides.override_for("odr-edi2edi"),
            ),
            odr_dabmod=_resolve_tool(
                "odr-dabmod",
                overrides.override_for("odr-dabmod"),
            ),
            hackrf_transfer=_resolve_tool(
                "hackrf_transfer",
                overrides.override_for("hackrf_transfer"),
            ),
        )

    def info_for(self, tool_name: str) -> ToolInfo:
        if tool_name == "edi2eti":
            return self.edi2eti
        if tool_name == "odr-edi2edi":
            return self.odr_edi2edi
        if tool_name == "odr-dabmod":
            return self.odr_dabmod
        if tool_name == "hackrf_transfer":
            return self.hackrf_transfer
        raise KeyError(tool_name)

    def command(self, tool_name: str) -> str:
        return self.require(tool_name).path

    def require(self, tool_name: str) -> ToolInfo:
        info = self.info_for(tool_name)
        if info.available:
            return info
        raise ToolchainError(
            f"Required tool not found: {tool_name}. {info.display_status}"
        )


def _resolve_tool(tool_name: str, override_path: str) -> ToolInfo:
    cleaned_override = override_path.strip()
    if cleaned_override:
        expanded = os.path.expanduser(cleaned_override)
        return _tool_info_from_candidate(
            tool_name,
            expanded,
            source="override",
            missing_detail="configured path not found or not executable",
        )

    env_var = TOOL_ENV_VARS[tool_name]
    env_override = os.environ.get(env_var, "").strip()
    if env_override:
        expanded = os.path.expanduser(env_override)
        return _tool_info_from_candidate(
            tool_name,
            expanded,
            source=f"env:{env_var}",
            missing_detail=f"path from {env_var} not found or not executable",
        )

    for bundled_dir in _bundled_dirs():
        candidate = bundled_dir / tool_name
        if _is_executable_file(candidate):
            return ToolInfo(
                name=tool_name,
                path=str(candidate),
                available=True,
                source="bundle",
                detail="bundled with the application",
            )

    path_candidate = shutil.which(tool_name)
    if path_candidate:
        return ToolInfo(
            name=tool_name,
            path=path_candidate,
            available=True,
            source="system",
            detail="found in PATH",
        )

    bundle_list = ", ".join(str(path) for path in _bundled_dirs())
    return ToolInfo(
        name=tool_name,
        available=False,
        source="missing",
        detail=f"not found in PATH or bundled tool directories ({bundle_list})",
    )


def _tool_info_from_candidate(
    tool_name: str,
    candidate: str,
    source: str,
    missing_detail: str,
) -> ToolInfo:
    path = Path(candidate)
    if _is_executable_file(path):
        return ToolInfo(
            name=tool_name,
            path=str(path),
            available=True,
            source=source,
            detail="explicitly configured path",
        )
    return ToolInfo(
        name=tool_name,
        path=str(path),
        available=False,
        source=source,
        detail=missing_detail,
    )


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)
