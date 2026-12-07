"""Unified 3D printer API adapters (PrusaLink, Prusa Connect, Klipper, Bambu Lab)."""

from __future__ import annotations

import httpx

from .bambu import BambuAdapter, BambuFtpsTransport, BambuMqttTransport
from .base import (
    VALID_PROVIDERS,
    VALID_TRANSPORTS,
    BasePrinterAdapter,
    NormalizedCommand,
    PrinterAdapter,
    PrinterAuthError,
    PrinterCommandError,
    PrinterConfigError,
    PrinterConnectionSpec,
    PrinterError,
    PrinterProvider,
    PrinterState,
    PrinterTransport,
    PrinterUnavailableError,
    Telemetry,
    UploadResult,
)
from .klipper import KlipperAdapter
from .prusa_connect import PrusaConnectAdapter
from .prusa_link import PrusaLinkAdapter


def build_adapter(
    spec: PrinterConnectionSpec,
    *,
    http_transport: httpx.BaseTransport | None = None,
    mqtt_transport: BambuMqttTransport | None = None,
    ftps_transport: BambuFtpsTransport | None = None,
) -> PrinterAdapter:
    """Instantiate the direct printer adapter for a ``PrinterConnectionSpec``."""
    if spec.provider == "prusa_link":
        return PrusaLinkAdapter.from_spec(spec, transport=http_transport)
    if spec.provider == "prusa_connect":
        return PrusaConnectAdapter.from_spec(spec, transport=http_transport)
    if spec.provider == "klipper":
        return KlipperAdapter.from_spec(spec, transport=http_transport)
    if spec.provider == "bambu":
        return BambuAdapter.from_spec(
            spec, mqtt_transport=mqtt_transport, ftps_transport=ftps_transport
        )
    raise PrinterConfigError(f"Unsupported printer provider: {spec.provider!r}")


def validate_connection_spec(spec: PrinterConnectionSpec) -> None:
    """Validate provider, transport, config, and credentials for a connection spec."""
    if spec.provider not in VALID_PROVIDERS:
        raise PrinterConfigError(f"Unsupported printer provider: {spec.provider!r}")
    if spec.transport not in VALID_TRANSPORTS:
        raise PrinterConfigError(f"Unsupported printer transport: {spec.transport!r}")
    adapter = build_adapter(spec)
    adapter.close()


__all__ = [
    "VALID_PROVIDERS",
    "VALID_TRANSPORTS",
    "BambuAdapter",
    "BambuFtpsTransport",
    "BambuMqttTransport",
    "BasePrinterAdapter",
    "KlipperAdapter",
    "NormalizedCommand",
    "PrinterAdapter",
    "PrinterAuthError",
    "PrinterCommandError",
    "PrinterConfigError",
    "PrinterConnectionSpec",
    "PrinterError",
    "PrinterProvider",
    "PrinterState",
    "PrinterTransport",
    "PrinterUnavailableError",
    "PrusaConnectAdapter",
    "PrusaLinkAdapter",
    "Telemetry",
    "UploadResult",
    "build_adapter",
    "validate_connection_spec",
]
