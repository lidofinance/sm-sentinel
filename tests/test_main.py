import os
import socket
import subprocess
import sys
from pathlib import Path

from sentinel.app.health import HealthState
from sentinel.app.logging import register_sensitive_values


def test_startup_failure_does_not_print_rpc_credentials(tmp_path: Path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # web3 rejects the scheme with an error that contains the complete URL.
    result = subprocess.run(
        [sys.executable, "-m", "sentinel.main"],
        cwd=Path(__file__).parents[1],
        env={
            "PATH": os.environ["PATH"],
            "TOKEN": "123456:telegram-token",
            "MODULE_ADDRESS": "0x0000000000000000000000000000000000000001",
            "WEB3_SOCKET_PROVIDERS": "https://rpc.example/v3/rpc-credential",
            "HEALTHCHECK_HOST": "127.0.0.1",
            "HEALTHCHECK_PORT": str(port),
            "FILESTORAGE_PATH": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 1
    assert "Sentinel stopped" in result.stderr
    assert "rpc-credential" not in result.stdout + result.stderr


def test_health_errors_do_not_expose_registered_secrets():
    register_sensitive_values("health-secret-value")
    health = HealthState()

    health.mark_warmup_failed(RuntimeError("warm-up with health-secret-value failed"))
    health.mark_fatal_error(RuntimeError("token health-secret-value was rejected"))

    snapshot = health.snapshot()
    assert "health-secret-value" not in f"{snapshot.warmup_error} {snapshot.fatal_error}"
    assert "was rejected" in (snapshot.fatal_error or "")
