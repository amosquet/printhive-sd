import subprocess

import httpx
import pytest

from backend.printers.base import (
    PrinterUnavailableError,
    capture_rtsp_snapshot,
    fetch_http_snapshot,
)


def test_rtsp_error_does_not_echo_camera_credentials(monkeypatch):
    url = "rtsps://test:dummy-secret@camera.test/live"
    monkeypatch.setattr("shutil.which", lambda _: "/mock/ffmpeg")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, b"", f"Failed opening {url}".encode()
        ),
    )
    with pytest.raises(PrinterUnavailableError) as exc_info:
        capture_rtsp_snapshot(url)
    message = str(exc_info.value)
    assert message.startswith("Failed to capture RTSP camera frame:")
    assert "dummy-secret" not in message
    assert "rtsps://test:***@camera.test/live" in message


def test_http_camera_error_does_not_echo_camera_credentials():
    url = "https://test:dummy-secret@camera.test/live"

    def fail(request):
        raise httpx.ConnectError(f"Could not open {url}", request=request)

    with pytest.raises(PrinterUnavailableError, match=r"^Camera endpoint unreachable\.$"):
        fetch_http_snapshot(url, transport=httpx.MockTransport(fail))


def test_normalize_camera_content_type_rejects_svg_and_active_types():
    from backend.printers.base import normalize_camera_content_type

    with pytest.raises(PrinterUnavailableError):
        normalize_camera_content_type("image/svg+xml")
    with pytest.raises(PrinterUnavailableError):
        normalize_camera_content_type("text/html")
    assert normalize_camera_content_type("IMAGE/JPEG; charset=binary") == "image/jpeg"
    assert normalize_camera_content_type(None) == "image/jpeg"


def test_fetch_http_snapshot_rejects_svg_content_type():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
            headers={"content-type": "image/svg+xml"},
        )

    with pytest.raises(PrinterUnavailableError, match="Unexpected camera content-type"):
        fetch_http_snapshot("http://cam.local/snap", transport=httpx.MockTransport(handler))
