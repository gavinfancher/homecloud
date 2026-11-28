"""The small ISOs that make installs hands-off.

Proxmox's API can't upload cloud-init snippets, but it can upload ISOs. So homecloud builds
the install answers itself, packs them into a tiny ISO, and uploads that like any other ISO:

- Ubuntu: a NoCloud seed (label `cidata`) with user-data and meta-data. Every Ubuntu cloud
  image reads it on first boot.
- Windows: `autounattend.xml` at the root of a disc (Windows Setup searches every drive for it),
  and `homecloud-setup.ps1`, which it runs at first logon: the base config every Windows VM gets.

Both are deleted from Proxmox once the VM is up: the Windows one holds the admin password.
"""

import io
import uuid
from xml.sax.saxutils import escape

import pycdlib
import yaml

from app import config


def seed_iso_name(vmid: int) -> str:
    return f"homecloud-{vmid}-seed.iso"


def _iso(files: dict[str, str], label: str) -> bytes:
    """An ISO9660 disc holding *files*, with Joliet and Rock Ridge so the real names survive."""
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3, rock_ridge="1.09", vol_ident=label)
    for name, content in files.items():
        data = content.encode()
        short = "/" + name.replace("-", "").replace(".", "").upper()[:8] + ".;1"
        iso.add_fp(io.BytesIO(data), len(data), short, rr_name=name, joliet_path=f"/{name}")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


# ---------- Ubuntu ----------

def ubuntu_user_data(hostname: str) -> str:
    doc = {
        "hostname": hostname,
        "users": [{
            "name": "ubuntu",
            "groups": ["sudo"],
            "shell": "/bin/bash",
            "sudo": "ALL=(ALL) NOPASSWD:ALL",
            "lock_passwd": True,
            "ssh_authorized_keys": config.SSH_KEYS,
        }],
        "ssh_pwauth": False,
        "package_update": True,
        # The guest agent is how homecloud (and Proxmox) see the VM's IP and know it's up.
        "packages": ["qemu-guest-agent"],
        "runcmd": [["systemctl", "enable", "--now", "qemu-guest-agent"]],
    }
    return "#cloud-config\n" + yaml.safe_dump(doc, sort_keys=False, width=4096)


# DHCP on the NIC, IPv4 only: no DHCPv6, no router advertisements (the Apple TV sends them), no
# link-local. The MAC as the DHCP client ID, so DHCP reservations match. Same as the other Linux
# machines' /etc/netplan/60-ipv4-only.yaml.
NETWORK_CONFIG = {
    "version": 2,
    "ethernets": {
        "lan": {
            "match": {"name": "en*"},
            "dhcp4": True,
            "dhcp-identifier": "mac",
            "dhcp6": False,
            "accept-ra": False,
            "link-local": [],
        },
    },
}


def ubuntu_seed(hostname: str) -> bytes:
    meta = yaml.safe_dump({"instance-id": f"homecloud-{uuid.uuid4().hex}", "local-hostname": hostname})
    return _iso({"user-data": ubuntu_user_data(hostname), "meta-data": meta,
                 "network-config": yaml.safe_dump(NETWORK_CONFIG, sort_keys=False)}, "cidata")


# ---------- Windows ----------

TIMEZONE = "Central Standard Time"

# Win32-OpenSSH, Microsoft's build, pinned and checked by hash.
OPENSSH_MSI_URL = ("https://github.com/PowerShell/Win32-OpenSSH/releases/download/10.4.0.0p1-Preview/"
                   "OpenSSH-Win64-v10.4.0.0.msi")
OPENSSH_MSI_SHA256 = "788D8643464A01EB63640A2FD746F9ED23D106B5A901A35F88DC8CD40E446AC9"

# The base config every Windows VM gets, on top of what autounattend.xml does (Administrator
# password, RDP on). Run once at first logon. Its log is C:\Windows\Temp\homecloud-setup.log.
SETUP_PS1 = r"""Start-Transcript C:\Windows\Temp\homecloud-setup.log

# Answer ping, from anywhere, on every profile. (The built-in rule only covers the Private and
# Public profiles and the local subnet, so a domain-joined machine never answered the Mac.)
if (-not (Get-NetFirewallRule -Name Ping-In -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -Name Ping-In -DisplayName 'Ping (ICMPv4 echo)' -Direction Inbound -Protocol ICMPv4 `
    -IcmpType 8 -Action Allow -Profile Any | Out-Null
}

# IPv4 only: the LAN is 10.0.4.0/24 and nothing uses IPv6.
Disable-NetAdapterBinding -Name * -ComponentID ms_tcpip6

# No sound, ever. The VMs have no sound card; this stops RDP playing Windows' sounds too.
Stop-Service Audiosrv, AudioEndpointBuilder -Force
Set-Service Audiosrv -StartupType Disabled
Set-Service AudioEndpointBuilder -StartupType Disabled

# Progress bars make downloads crawl in Windows PowerShell.
$ProgressPreference = 'SilentlyContinue'

# OpenSSH Server, signed in to as Administrator with the same keys as the Ubuntu VMs, landing in
# PowerShell. Server 2025 ships it. Windows 11 gets Microsoft's MSI from GitHub, which takes
# seconds; the optional feature (Add-WindowsCapability) goes through Windows Update, which on a
# fresh install can take half an hour.
if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
  $msi = "$env:TEMP\openssh.msi"
  Invoke-WebRequest -UseBasicParsing -Uri '{openssh_url}' -OutFile $msi
  if ((Get-FileHash $msi -Algorithm SHA256).Hash -eq '{openssh_sha256}') {
    Start-Process msiexec.exe -Wait -ArgumentList '/i', $msi, '/qn'
  } else {
    Write-Warning 'The OpenSSH MSI does not match its checksum; not installing it'
  }
}
Set-Service sshd -StartupType Automatic
Start-Service sshd
$keys = "$env:ProgramData\ssh\administrators_authorized_keys"
Set-Content -Path $keys -Encoding ascii -Value @({keys})
icacls $keys /inheritance:r /grant 'Administrators:F' /grant 'SYSTEM:F'
if (-not (Test-Path HKLM:\SOFTWARE\OpenSSH)) { New-Item -Path HKLM:\SOFTWARE\OpenSSH | Out-Null }
New-ItemProperty -Path HKLM:\SOFTWARE\OpenSSH -Name DefaultShell -PropertyType String -Force `
  -Value "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
if (-not (Get-NetFirewallRule -Name OpenSSH-Server-In-TCP -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -Name OpenSSH-Server-In-TCP -DisplayName 'OpenSSH SSH Server (sshd)' `
    -Direction Inbound -Protocol TCP -LocalPort 22 -Action Allow
}
# Server 2025's own rule only covers the Private profile; domain-joined and fresh machines are on
# Domain or Public.
Set-NetFirewallRule -Name OpenSSH-Server-In-TCP -Enabled True -Profile Any

# Last, the VirtIO guest tools (the virtio-serial driver and the QEMU guest agent), from whatever
# letter their disc got. When the agent answers, homecloud knows setup is done.
$d = Get-PSDrive -PSProvider FileSystem | Where-Object { Test-Path ($_.Root + 'virtio-win-guest-tools.exe') } |
  Select-Object -First 1
if ($d) { Start-Process -Wait ($d.Root + 'virtio-win-guest-tools.exe') -ArgumentList '/install','/passive','/norestart' }

Stop-Transcript
"""

# Finds the answer disc, whatever letter it got, and runs the setup script from it.
_RUN_SETUP = (
    "powershell -NoProfile -ExecutionPolicy Bypass -Command \""
    "$d = Get-PSDrive -PSProvider FileSystem | Where-Object { Test-Path ($_.Root + 'homecloud-setup.ps1') } "
    "| Select-Object -First 1; if ($d) { & ($d.Root + 'homecloud-setup.ps1') }\""
)


def setup_ps1() -> str:
    keys = ", ".join("'" + k.replace("'", "''") + "'" for k in config.SSH_KEYS)
    return (SETUP_PS1.replace("{keys}", keys).replace("{openssh_url}", OPENSSH_MSI_URL)
            .replace("{openssh_sha256}", OPENSSH_MSI_SHA256))

AUTOUNATTEND = """<?xml version="1.0" encoding="utf-8"?>
<!-- Windows 11 or Server 2025, unattended. Built by homecloud from backend/app/media.py. -->
<unattend xmlns="urn:schemas-microsoft-com:unattend" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
  <settings pass="windowsPE">
    <component name="Microsoft-Windows-International-Core-WinPE" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <SetupUILanguage><UILanguage>en-US</UILanguage></SetupUILanguage>
      <InputLocale>en-US</InputLocale>
      <SystemLocale>en-US</SystemLocale>
      <UILanguage>en-US</UILanguage>
      <UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <!-- UEFI, so GPT: EFI system partition, MSR, then C:. -->
      <DiskConfiguration>
        <Disk wcm:action="add">
          <DiskID>0</DiskID>
          <WillWipeDisk>true</WillWipeDisk>
          <CreatePartitions>
            <CreatePartition wcm:action="add"><Order>1</Order><Type>EFI</Type><Size>300</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>2</Order><Type>MSR</Type><Size>16</Size></CreatePartition>
            <CreatePartition wcm:action="add"><Order>3</Order><Type>Primary</Type><Extend>true</Extend></CreatePartition>
          </CreatePartitions>
          <ModifyPartitions>
            <ModifyPartition wcm:action="add"><Order>1</Order><PartitionID>1</PartitionID><Format>FAT32</Format><Label>System</Label></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>2</Order><PartitionID>2</PartitionID></ModifyPartition>
            <ModifyPartition wcm:action="add"><Order>3</Order><PartitionID>3</PartitionID><Format>NTFS</Format><Label>Windows</Label><Letter>C</Letter></ModifyPartition>
          </ModifyPartitions>
        </Disk>
      </DiskConfiguration>
      <ImageInstall>
        <OSImage>
          <InstallFrom>
            <MetaData wcm:action="add"><Key>/IMAGE/INDEX</Key><Value>{image_index}</Value></MetaData>
          </InstallFrom>
          <InstallTo><DiskID>0</DiskID><PartitionID>3</PartitionID></InstallTo>
        </OSImage>
      </ImageInstall>
      <UserData>
        <AcceptEula>true</AcceptEula>
        <FullName>homecloud</FullName>
        <Organization>homecloud</Organization>
      </UserData>
    </component>
  </settings>

  <settings pass="specialize">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <ComputerName>{computer_name}</ComputerName>
      <TimeZone>{timezone}</TimeZone>
    </component>
    <component name="Microsoft-Windows-Deployment" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <RunSynchronous>
        <!-- Client Windows ships with the built-in Administrator turned off. -->
        <RunSynchronousCommand wcm:action="add"><Order>1</Order><Path>net user Administrator /active:yes</Path></RunSynchronousCommand>
        <!-- No BitLocker device encryption: a lab VM has no use for a recovery key. -->
        <RunSynchronousCommand wcm:action="add"><Order>2</Order><Path>reg add HKLM\\SYSTEM\\CurrentControlSet\\Control\\BitLocker /v PreventDeviceEncryption /t REG_DWORD /d 1 /f</Path></RunSynchronousCommand>
      </RunSynchronous>
    </component>
    <component name="Microsoft-Windows-TerminalServices-LocalSessionManager" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <fDenyTSConnections>false</fDenyTSConnections>
    </component>
    <component name="Networking-MPSSVC-Svc" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <FirewallGroups>
        <FirewallGroup wcm:action="add" wcm:keyValue="RemoteDesktop">
          <Active>true</Active>
          <Group>Remote Desktop</Group>
          <Profile>all</Profile>
        </FirewallGroup>
      </FirewallGroups>
    </component>
  </settings>

  <settings pass="oobeSystem">
    <!-- Language and region again for first boot: without these, Windows 11 stops at "Is this
         the right country or region?" and then the keyboard page. -->
    <component name="Microsoft-Windows-International-Core" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <InputLocale>en-US</InputLocale>
      <SystemLocale>en-US</SystemLocale>
      <UILanguage>en-US</UILanguage>
      <UserLocale>en-US</UserLocale>
    </component>
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <UserAccounts>
        <AdministratorPassword><Value>{password}</Value><PlainText>true</PlainText></AdministratorPassword>
      </UserAccounts>
      <!-- Log on once by itself, so the first-logon commands below run. -->
      <AutoLogon>
        <Enabled>true</Enabled>
        <LogonCount>1</LogonCount>
        <Username>Administrator</Username>
        <Password><Value>{password}</Value><PlainText>true</PlainText></Password>
      </AutoLogon>
      <FirstLogonCommands>
        <SynchronousCommand wcm:action="add"><Order>1</Order><CommandLine>{run_setup}</CommandLine></SynchronousCommand>
        <!-- AutoLogon leaves the password in the registry; take it out. -->
        <SynchronousCommand wcm:action="add"><Order>2</Order><CommandLine>reg delete "HKLM\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon" /v DefaultPassword /f</CommandLine></SynchronousCommand>
        <SynchronousCommand wcm:action="add"><Order>3</Order><CommandLine>reg add "HKLM\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon" /v AutoAdminLogon /t REG_SZ /d 0 /f</CommandLine></SynchronousCommand>
        <!-- Don't leave Administrator signed in on the console. -->
        <SynchronousCommand wcm:action="add"><Order>4</Order><CommandLine>shutdown /l</CommandLine></SynchronousCommand>
      </FirstLogonCommands>
      <OOBE>
        <HideEULAPage>true</HideEULAPage>
        <HideOEMRegistrationScreen>true</HideOEMRegistrationScreen>
        <HideOnlineAccountScreens>true</HideOnlineAccountScreens>
        <HideLocalAccountScreen>true</HideLocalAccountScreen>
        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>
        <ProtectYourPC>3</ProtectYourPC>
      </OOBE>
    </component>
  </settings>
</unattend>
"""


def autounattend(computer_name: str, image_index: int) -> str:
    return AUTOUNATTEND.format(
        computer_name=escape(computer_name.upper()),
        timezone=escape(TIMEZONE),
        image_index=int(image_index),
        password=escape(config.WINDOWS_ADMIN_PASSWORD),
        run_setup=escape(_RUN_SETUP),
    )


def windows_answer(computer_name: str, image_index: int) -> bytes:
    return _iso({"autounattend.xml": autounattend(computer_name, image_index),
                 "homecloud-setup.ps1": setup_ps1()}, "UNATTEND")
