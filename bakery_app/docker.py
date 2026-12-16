"""
<summary>
The small amount of Docker the app needs: copy a backup file into a
container and make sure the server inside can read it. Nothing else about
the container is managed here; starting and stopping it is the user's
business.
</summary>
<remarks>
Every call shells out to the docker command line rather than the API,
because the CLI is what the user already has working and it honours
whatever context or socket they have set up. A user who is in the docker
group but whose desktop session started before they were added gets
"permission denied" on the socket; that is common enough that copy_in
retries through sg(1) in that one case, which switches the group for a
single command without a logout. The retry is only attempted when the user
is listed in the docker group, so it cannot be used to reach a socket the
user is not entitled to.
</remarks>
"""
from __future__ import annotations

import grp
import os
import pwd
import shlex
import shutil
import subprocess
from dataclasses import dataclass

DOCKER = "docker"
TIMEOUT = 600
# Where a backup goes when the configured folder is read only inside the container. It sits on the server's own
# data volume, which the server can always write and read.
FALLBACK_DIR = "/var/opt/mssql/bakery-restore"


@dataclass
class CommandResult:
    """<summary>Exit code and captured text of one docker call.</summary>"""
    ok: bool
    output: str


def available() -> bool:
    """<summary>Whether a docker command line is on the PATH at all.</summary>"""
    return shutil.which(DOCKER) is not None


def in_docker_group() -> bool:
    """<summary>Whether the current user is a member of the docker group on disk, whatever this session's groups say.</summary>"""
    try:
        members = grp.getgrnam("docker").gr_mem
        return pwd.getpwuid(os.getuid()).pw_name in members
    except (KeyError, OSError):
        return False


def _permission_denied(output: str) -> bool:
    """<summary>Whether docker's complaint is about the socket, not the command.</summary>"""
    return "permission denied" in output.lower() and "docker.sock" in output.lower()


def run(args: list[str], runner=subprocess.run, timeout: int = TIMEOUT) -> CommandResult:
    """
    <summary>Run one docker command, retrying through sg docker when the socket refuses this session.</summary>
    <param name="args">Arguments after "docker".</param>
    <param name="runner">subprocess.run or a stand in, for the tests.</param>
    <returns>ok and the combined stdout and stderr, stripped.</returns>
    <remarks>The sg retry passes the command through shlex.join so a path with a space survives the extra shell.</remarks>
    """
    cmd = [DOCKER, *args]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return CommandResult(False, "docker is not installed or not on the PATH.")
    except subprocess.TimeoutExpired:
        return CommandResult(False, f"docker did not finish within {timeout} seconds.")
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode == 0:
        return CommandResult(True, output)
    if _permission_denied(output) and in_docker_group() and shutil.which("sg"):
        try:
            proc = runner(["sg", "docker", "-c", shlex.join(cmd)], capture_output=True, text=True, timeout=timeout)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            return CommandResult(False, f"{output}\n(retry through sg failed: {exc})")
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        if proc.returncode == 0:
            return CommandResult(True, output)
        return CommandResult(False, output)
    if _permission_denied(output):
        output += ("\nThis user cannot reach the Docker socket. Add yourself to the docker group "
                   "(sudo usermod -aG docker $USER) and log out and back in.")
    return CommandResult(False, output)


def container_running(container: str, runner=subprocess.run) -> CommandResult:
    """<summary>ok when the named container exists and is running; the output is its state or docker's error.</summary>"""
    res = run(["inspect", "-f", "{{.State.Status}}", container], runner=runner, timeout=30)
    if not res.ok:
        return res
    state = res.output.strip()
    return CommandResult(state == "running", state)


def copy_in(container: str, local_path: str, backup_dir: str, runner=subprocess.run) -> CommandResult:
    """
    <summary>Copy a local file into the container's backup folder and make it readable by the server.</summary>
    <returns>ok and, on success, the path of the file inside the container.</returns>
    <remarks>
    The folder is created first because the stock image does not have one.
    After the copy the file is chowned to the mssql user as root, since
    docker cp keeps the host uid and the server runs as uid 10001 inside the
    image, which otherwise fails the restore with "Operating system error 5".
    A chown failure is not fatal: a world readable file restores fine, so the
    chmod is tried instead and the copy still counts.
    A common compose file mounts a host folder of backups at the configured
    folder read only. docker cp into it then fails with "read-only file
    system", so the copy is retried once into FALLBACK_DIR, and the path
    returned says where the file really went.
    </remarks>
    """
    name = os.path.basename(local_path)
    if not name or not os.path.isfile(local_path):
        return CommandResult(False, f"Not a file: {local_path}")
    dest_dir = backup_dir.rstrip("/") or "/var/opt/mssql/backups"
    res = _copy_to(container, local_path, dest_dir, name, runner)
    if not res.ok and "read-only file system" in res.output.lower() and dest_dir != FALLBACK_DIR:
        res = _copy_to(container, local_path, FALLBACK_DIR, name, runner)
    return res


def _copy_to(container: str, local_path: str, dest_dir: str, name: str, runner) -> CommandResult:
    """
    <summary>Create one folder in the container, copy the file into it and hand it to the mssql user.</summary>
    <returns>ok with the path inside the container, or the step that failed and docker's words.</returns>
    """
    dest = f"{dest_dir}/{name}"
    res = run(["exec", "-u", "0", container, "mkdir", "-p", dest_dir], runner=runner, timeout=60)
    if not res.ok:
        return CommandResult(False, f"Could not create {dest_dir} in {container}: {res.output}")
    res = run(["cp", local_path, f"{container}:{dest}"], runner=runner)
    if not res.ok:
        return CommandResult(False, f"docker cp failed: {res.output}")
    fix = run(["exec", "-u", "0", container, "chown", "mssql:root", dest], runner=runner, timeout=60)
    if not fix.ok:
        fix = run(["exec", "-u", "0", container, "chmod", "a+r", dest], runner=runner, timeout=60)
    return CommandResult(True, dest)
