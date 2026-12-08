"""Unified 3D printer API adapters (PrusaLink, Prusa Connect, Klipper, Bambu Lab)."""

from __future__ import annotations

import httpx

from .bambu import (
    BambuAdapter,
    BambuCameraTransport,
    BambuCloudClient,
    BambuFtpsTransport,
    BambuMqttTransport,
)
from .base import (
    ALLOWED_CAMERA_CONTENT_TYPES,
    VALID_PROVIDERS,
    VALID_TRANSPORTS,
    BasePrinterAdapter,
    CameraFrame,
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
    fetch_camera_url,
    normalize_camera_content_type,
    normalize_filament_name,
    redact_url_credentials,
    validate_camera_url,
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
    camera_transport: BambuCameraTransport | None = None,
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
            spec,
            mqtt_transport=mqtt_transport,
            ftps_transport=ftps_transport,
            camera_transport=camera_transport,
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
    "ALLOWED_CAMERA_CONTENT_TYPES",
    "VALID_PROVIDERS",
    "VALID_TRANSPORTS",
    "BambuAdapter",
    "BambuCameraTransport",
    "BambuCloudClient",
    "BambuFtpsTransport",
    "BambuMqttTransport",
    "BasePrinterAdapter",
    "CameraFrame",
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
    "fetch_camera_url",
    "normalize_camera_content_type",
    "normalize_filament_name",
    "redact_url_credentials",
    "validate_camera_url",
    "validate_connection_spec",
]
