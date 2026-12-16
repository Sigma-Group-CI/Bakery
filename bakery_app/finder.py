"""
<summary>
Find SQL Servers to connect to: containers running a SQL Server image on
this machine, instances that answer the SQL Server Browser on the local
network, and anything listening on the default port on this machine.
</summary>
<remarks>
Three sources because no single one sees everything. SQL Server on Linux,
and so every Docker image, does not run the Browser service, so a
container only shows up through docker ps. A Windows server only shows up
through the Browser broadcast on UDP 1434, and only when that service is
running and the network passes broadcasts. The TCP probe of 127.0.0.1:1433
catches a local server that is neither. Nothing here logs in: a found
server is a host and port, and the connection dialog takes it from there.
The parsers are pure so the tests can feed them recorded output.
</remarks>
"""
from __future__ import annotations

import socket
import subprocess
import time
from dataclasses import dataclass

from . import docker

BROWSER_PORT = 1434
DEFAULT_PORT = 1433
# CLNT_BCAST_EX from MC-SQLR: ask every Browser that hears it to list its instances.
BROWSER_REQUEST = b"\x02"
# SVR_RESP: one byte type, then a little endian length, then the text.
BROWSER_RESPONSE = 0x05


@dataclass
class FoundServer:
    """
    <summary>One server the finder saw, enough to fill in a new connection.</summary>
    <remarks>source is "docker", "browser" or "local". container is set only for a Docker find, and instance only when the Browser named one other than the default.</remarks>
    """
    source: str
    host: str
    port: int
    name: str = ""
    instance: str = ""
    version: str = ""
    container: str = ""

    def key(self) -> tuple[str, int]:
        """<summary>Host and port, which is what makes two finds the same server.</summary>"""
        return (self.host, self.port)

    def label(self) -> str:
        """<summary>A name for a new connection made from this find.</summary>"""
        if self.container:
            return f"Docker {self.container}"
        base = self.name or self.host
        return f"{base}\\{self.instance}" if self.instance and self.instance.upper() != "MSSQLSERVER" else base


def parse_browser_response(data: bytes, host: str) -> list[FoundServer]:
    """
    <summary>Turn one SQL Server Browser reply into a find per instance that offers TCP.</summary>
    <param name="data">The datagram as received, header included.</param>
    <param name="host">The address it came from, which is the address to connect to.</param>
    <returns>One FoundServer per instance with a tcp port; an instance on named pipes only is left out, since pymssql cannot use it.</returns>
    <remarks>Each instance is a run of key;value; pairs ended by an empty field, so ";;" separates instances.</remarks>
    """
    if len(data) < 3 or data[0] != BROWSER_RESPONSE:
        return []
    text = data[3:].decode("latin-1", errors="replace")
    found: list[FoundServer] = []
    for chunk in text.split(";;"):
        parts = chunk.strip(";").split(";")
        if len(parts) < 2:
            continue
        info = {parts[i].lower(): parts[i + 1] for i in range(0, len(parts) - 1, 2)}
        port = info.get("tcp", "")
        if not port.isdigit():
            continue
        found.append(FoundServer("browser", host, int(port), name=info.get("servername", ""),
                                 instance=info.get("instancename", ""), version=info.get("version", "")))
    return found


def parse_docker_ps(output: str) -> list[FoundServer]:
    """
    <summary>Pick the SQL Server containers out of docker ps output and the host port each publishes 1433 on.</summary>
    <param name="output">Lines of name, image and ports separated by tabs, as the format in docker_servers asks for.</param>
    <returns>One find per container whose image names mssql or sqlserver and which publishes the server port; host is 127.0.0.1 for a port bound to every address.</returns>
    """
    found: list[FoundServer] = []
    for line in output.splitlines():
        cols = line.split("\t")
        if len(cols) < 3:
            continue
        name, image, ports = cols[0].strip(), cols[1].strip().lower(), cols[2]
        if "mssql" not in image and "sqlserver" not in image and "sql-server" not in image:
            continue
        seen: set[tuple[str, int]] = set()
        for mapping in ports.split(","):
            mapping = mapping.strip()
            if "->" not in mapping or not mapping.endswith(f"{DEFAULT_PORT}/tcp"):
                continue
            outside = mapping.split("->")[0]
            addr, _, port = outside.rpartition(":")
            if not port.isdigit():
                continue
            addr = addr.strip("[]")
            host = "127.0.0.1" if addr in ("", "0.0.0.0", "::") else addr
            if (host, int(port)) in seen:
                continue
            seen.add((host, int(port)))
            found.append(FoundServer("docker", host, int(port), name=name, version=cols[1].strip(), container=name))
    return found


def docker_servers(runner=subprocess.run) -> tuple[list[FoundServer], str]:
    """
    <summary>SQL Server containers running on this machine.</summary>
    <returns>The finds, and a note when docker could not be asked (empty when it could).</returns>
    """
    if not docker.available():
        return [], "docker is not on the PATH."
    res = docker.run(["ps", "--format", "{{.Names}}\t{{.Image}}\t{{.Ports}}"], runner=runner, timeout=30)
    if not res.ok:
        return [], res.output
    return parse_docker_ps(res.output), ""


def browser_servers(timeout: float = 2.0, targets: tuple[str, ...] = ("<broadcast>", "127.0.0.1")) -> tuple[list[FoundServer], str]:
    """
    <summary>Ask every SQL Server Browser on the local network for its instances.</summary>
    <param name="timeout">How long to keep listening for replies, in seconds.</param>
    <param name="targets">Where the request goes; the broadcast address reaches this subnet only, since routers do not pass it.</param>
    <returns>The finds, and a note when the socket could not be used.</returns>
    """
    found: list[FoundServer] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError as exc:
        return [], f"Could not open a UDP socket: {exc}"
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sent = 0
        for target in targets:
            try:
                sock.sendto(BROWSER_REQUEST, (target, BROWSER_PORT))
                sent += 1
            except OSError:
                continue
        if not sent:
            return [], "The Browser request could not be sent on this network."
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            sock.settimeout(left)
            try:
                data, (addr, _port) = sock.recvfrom(65535)
            except socket.timeout:
                break
            except OSError:
                continue
            found.extend(parse_browser_response(data, addr))
    finally:
        sock.close()
    return found, ""


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """<summary>Whether something accepts a TCP connection on host and port; nothing is sent.</summary>"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def merge(*groups: list[FoundServer]) -> list[FoundServer]:
    """
    <summary>One list with each host and port once, earlier groups winning.</summary>
    <remarks>Pass Docker first so a container keeps its name when the TCP probe also sees its port.</remarks>
    """
    out: dict[tuple[str, int], FoundServer] = {}
    for group in groups:
        for f in group:
            out.setdefault(f.key(), f)
    return list(out.values())


def find_all(timeout: float = 2.0, runner=subprocess.run) -> tuple[list[FoundServer], list[str]]:
    """
    <summary>Run every source and combine the results; meant for a worker thread, since the Browser wait blocks.</summary>
    <returns>The merged finds and any notes from sources that could not run.</returns>
    """
    notes: list[str] = []
    containers, note = docker_servers(runner)
    if note:
        notes.append(f"Docker: {note}")
    network, note = browser_servers(timeout)
    if note:
        notes.append(f"Browser: {note}")
    local = [FoundServer("local", "127.0.0.1", DEFAULT_PORT)] if port_open("127.0.0.1", DEFAULT_PORT) else []
    return merge(containers, network, local), notes
