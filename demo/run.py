"""Try the integration in a throwaway Home Assistant, with pretend Voice PEs.

    python demo/run.py [folder]     then open http://127.0.0.1:8199

Uses the packages in requirements_test.txt. It can't reach real devices: every
connection to a local address other than this computer is refused.
"""

import ipaddress
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

from fake_voice_pe import DEVICES

HERE = Path(__file__).parent
PORT = 8199


def refuse_local_network(event: str, args: tuple) -> None:
    """Stop anything in this process from talking to the home network."""
    if event not in ("socket.connect", "socket.sendto") or not isinstance(
        args[1], tuple
    ):
        return
    try:
        address = ipaddress.ip_address(args[1][0].split("%")[0])
    except ValueError:
        return
    if not address.is_loopback and (not address.is_global or address.is_multicast):
        raise PermissionError(f"The demo doesn't talk to {address}")


def pretend_internet(real):
    """Serve files that aren't published yet from this folder."""
    files = {
        path.name: path
        for folder in (
            HERE.parent / "tests" / "fixtures",
            HERE.parent / "firmware/dist",
        )
        for path in folder.glob("*")
    }

    async def fetch(session, url, *args):
        name = url.rpartition("/")[2]
        if "domdomegg/" in url and name in files:
            return files[name].read_bytes()
        return await real(session, url, *args)

    return fetch


def write_config(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "custom_components").mkdir(exist_ok=True)
    link = folder / "custom_components" / "wake_word_library"
    if not link.exists():
        link.symlink_to(HERE.parent / "custom_components" / "wake_word_library")
    (folder / "configuration.yaml").write_text(
        f"""
homeassistant:
  name: Demo
  internal_url: http://127.0.0.1:{PORT}
  auth_providers:
    - type: trusted_networks
      trusted_networks: [127.0.0.1]
      allow_bypass_login: true
    - type: homeassistant
http:
frontend:
config:
logger:
  default: warning
"""
    )
    storage = folder / ".storage"
    storage.mkdir(exist_ok=True)
    http = {
        "server_port": PORT, "server_host": ["127.0.0.1"],
        "ssl_peer_certificate_remote": False, "cors_allowed_origins": [],
        "login_attempts_threshold": -1, "ip_ban_enabled": True,
        "ssl_profile": "intermediate_v6", "use_x_frame_options": True,
        "created_at": "2026-12-23T00:00:00+00:00", "error": None,
        "error_message": None,
    }  # fmt: skip
    data = {"stable": http, "pending": None, "yaml_migration_done": True}
    _store(storage, "http", 3, data, minor=2)
    done = ["user", "core_config", "analytics", "integration"]
    _store(storage, "onboarding", 4, {"done": done})
    owner = "0" * 32
    _store(
        storage,
        "auth",
        1,
        {
            "users": [
                {"id": owner, "group_ids": ["system-admin"], "is_owner": True,
                 "is_active": True, "name": "Demo", "system_generated": False,
                 "local_only": False}
            ],
            "groups": [{"id": "system-admin", "name": "Administrators"}],
            "credentials": [], "refresh_tokens": [],
        },
    )  # fmt: skip
    entries = [
        _entry(
            f"esphome{number}",
            device.title,
            {"host": device.host, "port": device.api_port, "password": "",
             "noise_psk": "", "device_name": device.name},
            device.mac.lower(),
        )
        for number, device in enumerate(DEVICES)
    ]  # fmt: skip
    _store(storage, "core.config_entries", 1, {"entries": entries})


def _store(storage: Path, key: str, version: int, data: dict, minor: int = 1) -> None:
    path = storage / key
    if not path.exists():
        path.write_text(json.dumps(
            {"version": version, "minor_version": minor, "key": key, "data": data}))  # fmt: skip


def _entry(entry_id: str, title: str, data: dict, unique_id: str) -> dict:
    return {
        "entry_id": entry_id.ljust(26, "0"), "version": 1, "domain": "esphome",
        "title": title, "data": data, "options": {}, "source": "user",
        "unique_id": unique_id, "disabled_by": None,
        "pref_disable_new_entities": False, "pref_disable_polling": False,
    }  # fmt: skip


def main() -> None:
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp())
    write_config(folder)
    sys.addaudithook(refuse_local_network)
    device = subprocess.Popen([sys.executable, HERE / "fake_voice_pe.py"])
    try:
        import homeassistant.__main__ as hass_main
        from homeassistant.components import bluetooth, zeroconf

        async def yes(*_args) -> bool:
            return True

        from custom_components.wake_word_library import config_flow, firmware, source

        real_send = config_flow.send_firmware
        ports = {device.host: device.ota_port for device in DEVICES}

        async def send(host, data, progress) -> None:
            await real_send(host, data, progress, ports[host])

        sys.argv = ["hass", "--config", str(folder), "--skip-pip"]
        from zeroconf import DNSCache, Zeroconf
        from zeroconf.asyncio import AsyncZeroconf

        # Finds nothing, so real devices on the network never show up
        mdns = MagicMock(spec=AsyncZeroconf)
        mdns.zeroconf = MagicMock(spec=Zeroconf, cache=DNSCache(), done=False)
        with (
            patch.object(bluetooth, "async_setup", yes),
            patch.object(config_flow, "send_firmware", send),
            patch.object(source, "fetch", pretend_internet(source.fetch)),
            patch.object(firmware, "fetch", pretend_internet(firmware.fetch)),
            patch.object(bluetooth, "async_remove_scanner"),
            patch.object(
                zeroconf, "async_get_instance", AsyncMock(return_value=mdns.zeroconf)
            ),
            patch.object(
                zeroconf, "async_get_async_instance", AsyncMock(return_value=mdns)
            ),
        ):
            sys.exit(hass_main.main())
    finally:
        device.terminate()


if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parent))
    main()
