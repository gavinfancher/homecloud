import io

import pycdlib
import yaml

from app import media


def read_iso(data: bytes) -> dict[str, str]:
    iso = pycdlib.PyCdlib()
    iso.open_fp(io.BytesIO(data))
    files = {}
    for name in ("user-data", "meta-data", "network-config", "autounattend.xml", "homecloud-setup.ps1"):
        out = io.BytesIO()
        try:
            iso.get_file_from_iso_fp(out, joliet_path=f"/{name}")
        except pycdlib.pycdlibexception.PyCdlibInvalidInput:
            continue
        files[name] = out.getvalue().decode()
    return files


def test_ubuntu_seed():
    files = read_iso(media.ubuntu_seed("web1"))
    assert files["user-data"].startswith("#cloud-config\n")
    user_data = yaml.safe_load(files["user-data"])
    assert user_data["hostname"] == "web1"
    assert user_data["users"][0]["ssh_authorized_keys"] == ["ssh-ed25519 AAAAtest test@laptop"]
    assert "qemu-guest-agent" in user_data["packages"]
    assert yaml.safe_load(files["meta-data"])["local-hostname"] == "web1"
    # IPv4 only, with the MAC as DHCP client ID.
    lan = yaml.safe_load(files["network-config"])["ethernets"]["lan"]
    assert (lan["dhcp4"], lan["dhcp6"], lan["accept-ra"], lan["link-local"], lan["dhcp-identifier"]) == (
        True, False, False, [], "mac")


def test_windows_answer_is_valid_xml_with_escaped_password():
    import xml.etree.ElementTree as ET

    files = read_iso(media.windows_answer("ad-client", 2))
    root = ET.fromstring(files["autounattend.xml"])
    ns = {"u": "urn:schemas-microsoft-com:unattend"}
    assert root.find(".//u:ComputerName", ns).text == "AD-CLIENT"
    assert root.find(".//u:TimeZone", ns).text == "Central Standard Time"
    assert root.find(".//u:MetaData/u:Value", ns).text == "2"  # the template's edition
    assert "homecloud-setup.ps1" in root.find(".//u:FirstLogonCommands//u:CommandLine", ns).text
    # Region and keyboard are answered for first boot too, or Windows 11 stops and asks.
    oobe = root.find("u:settings[@pass='oobeSystem']", ns)
    intl = oobe.find("u:component[@name='Microsoft-Windows-International-Core']", ns)
    assert intl.find("u:UserLocale", ns).text == "en-US" and intl.find("u:InputLocale", ns).text == "en-US"
    values = [v.text for v in root.findall(".//u:AdministratorPassword/u:Value", ns)]
    assert values == ["Pa<ss>&word1!"]  # escaped in the file, intact once parsed


def test_windows_setup_script():
    ps1 = read_iso(media.windows_answer("ws01", 1))["homecloud-setup.ps1"]
    assert "-Value @('ssh-ed25519 AAAAtest test@laptop')" in ps1  # the same keys as Ubuntu
    assert media.OPENSSH_MSI_URL in ps1 and media.OPENSSH_MSI_SHA256 in ps1 and "{" + "openssh" not in ps1
    assert "Add-WindowsCapability -Online" not in ps1  # Windows Update: far too slow on a fresh install
    for part in ("Ping-In", "-Profile Any", "-Name OpenSSH-Server-In-TCP -Enabled True -Profile Any", "ms_tcpip6", "Set-Service Audiosrv -StartupType Disabled", "msiexec", "administrators_authorized_keys", "DefaultShell",
                 "virtio-win-guest-tools.exe"):
        assert part in ps1
    # The guest tools go last: the agent answering is how homecloud knows setup is done.
    assert ps1.index("virtio-win-guest-tools.exe") > ps1.index("DefaultShell")


def test_setup_script_quotes_keys(monkeypatch):
    from app import config

    monkeypatch.setattr(config, "SSH_KEYS", ["ssh-ed25519 AAAA it's-me"])
    assert "'ssh-ed25519 AAAA it''s-me'" in media.setup_ps1()
