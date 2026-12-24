import os
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from sentinel.app import secrets as secrets_module
from sentinel.app.secrets import (
    SecretBundle,
    load_environment_files,
)
from sentinel.alertmanager_auth import AlertmanagerAuthenticator
from sentinel.config import load_config_from_env


def test_environment_files_load_in_precedence_order(tmp_path: Path) -> None:
    environment = tmp_path / "app.env"
    secrets = tmp_path / "secrets.env"
    environment.write_text("MODULE_ADDRESS=runtime\nTOKEN=runtime\n")
    secrets.write_text(
        'SECRET_VERSION=7\nTOKEN="secret$token"\nWEB3_SOCKET_PROVIDERS="wss://rpc"\n'
    )

    with patch.dict(
        os.environ,
        {
            "ENV_FILE_PATH": str(environment),
            "SECRETS_FILE_PATH": str(secrets),
        },
        clear=True,
    ):
        bundle = load_environment_files()

        assert bundle == SecretBundle(secrets, 7)
        assert os.environ["MODULE_ADDRESS"] == "runtime"
        assert os.environ["TOKEN"] == "secret$token"
        assert os.environ["WEB3_SOCKET_PROVIDERS"] == "wss://rpc"
        assert os.environ["SECRET_VERSION"] == "7"


def test_environment_files_preserve_process_env_for_non_secrets(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime.env"
    runtime.write_text("MODULE_ADDRESS=runtime\n")

    with patch.dict(
        os.environ,
        {
            "ENV_FILE_PATH": str(runtime),
            "MODULE_ADDRESS": "process",
        },
        clear=True,
    ):
        bundle = load_environment_files()

        assert bundle is None
        assert os.environ["MODULE_ADDRESS"] == "process"


def test_environment_file_paths_can_be_configured(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime.env"
    secrets = tmp_path / "secrets.env"
    runtime.write_text("MODULE_ADDRESS=runtime\n")
    secrets.write_text("TOKEN=secret\nSECRET_VERSION=3\n")

    with patch.dict(
        os.environ,
        {
            "ENV_FILE_PATH": str(runtime),
            "SECRETS_FILE_PATH": str(secrets),
        },
        clear=True,
    ):
        bundle = load_environment_files()

        assert bundle == SecretBundle(secrets, 3)
        assert os.environ["MODULE_ADDRESS"] == "runtime"
        assert os.environ["TOKEN"] == "secret"


def test_secret_bundle_requires_version(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets.env"
    secrets.write_text("TOKEN=secret\n")

    with (
        patch.dict(
            os.environ,
            {"SECRETS_FILE_PATH": str(secrets)},
            clear=True,
        ),
        pytest.raises(RuntimeError, match="SECRET_VERSION is missing"),
    ):
        load_environment_files()


def test_configured_environment_file_must_exist(tmp_path: Path) -> None:
    with (
        patch.dict(
            os.environ,
            {"SECRETS_FILE_PATH": str(tmp_path / "missing")},
            clear=True,
        ),
        pytest.raises(RuntimeError, match="SECRETS_FILE_PATH does not point"),
    ):
        load_environment_files()


def test_named_publisher_keys_are_loaded_from_secret_bundle_on_restart(tmp_path: Path) -> None:
    environment = tmp_path / "app.env"
    bundle_path = tmp_path / "secrets.env"
    environment.write_text("MODULE_ADDRESS=0x1234\nWEB3_SOCKET_PROVIDERS=wss://rpc.example\n")
    old_key, new_key = "a" * 43, "b" * 43

    def write_bundle(version, keys):
        registry = json.dumps({"evm": keys})
        bundle_path.write_text(
            f"SECRET_VERSION={version}\nALERTMANAGER_WEBHOOK_SOURCES='{registry}'\n"
        )

    write_bundle(1, [old_key])
    with patch.dict(
        os.environ,
        {"ENV_FILE_PATH": str(environment), "SECRETS_FILE_PATH": str(bundle_path)},
        clear=True,
    ):
        first_bundle = load_environment_files()
        first = load_config_from_env()
        assert first_bundle == SecretBundle(bundle_path, 1)
        assert (
            AlertmanagerAuthenticator(first.alertmanager_webhook_sources).authenticate(
                f"Bearer {old_key}"
            )
            == "evm"
        )

        write_bundle(2, [new_key])
        # Updating a mounted file does not mutate the already loaded process configuration.
        assert first.alertmanager_webhook_sources[0].keys == (old_key,)
        restarted_bundle = load_environment_files()
        restarted = load_config_from_env()
        assert restarted_bundle == SecretBundle(bundle_path, 2)
        authenticator = AlertmanagerAuthenticator(restarted.alertmanager_webhook_sources)
        assert authenticator.authenticate(f"Bearer {old_key}") is None
        assert authenticator.authenticate(f"Bearer {new_key}") == "evm"


def test_bundle_replaced_during_startup_keeps_the_older_version(tmp_path: Path, monkeypatch):
    bundle_path = tmp_path / "secrets.env"
    bundle_path.write_text("SECRET_VERSION=1\nTOKEN=old\n")
    replaced = False

    def replace_after(read):
        def wrapper(*args, **kwargs):
            nonlocal replaced
            result = read(*args, **kwargs)
            if args[0] == bundle_path and not replaced:
                replaced = True
                bundle_path.write_text("SECRET_VERSION=2\nTOKEN=new\n")
            return result

        return wrapper

    # Whichever read comes first, the file changes right after it.
    monkeypatch.setattr(secrets_module, "load_dotenv", replace_after(secrets_module.load_dotenv))
    monkeypatch.setattr(
        secrets_module, "dotenv_values", replace_after(secrets_module.dotenv_values)
    )
    with patch.dict(os.environ, {"SECRETS_FILE_PATH": str(bundle_path)}, clear=True):
        bundle = load_environment_files()

    # The rotation job restarts only when the file has another version than the loaded bundle.
    assert bundle == SecretBundle(bundle_path, 1)
