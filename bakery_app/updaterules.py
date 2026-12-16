"""
<summary>The rules behind the updater: versions, GitHub's answer, checksums and trusted addresses.</summary>
<remarks>
Text in and answers out, with no network and no files, so all of it is tested without
either. <see cref="bakery_app.updater"/> does the fetching and installing and asks these rules at
every step. Anything from the network is treated as untrusted: a release only counts when
its page and files sit under the project's own GitHub address, so a changed answer cannot
point the updater at a file elsewhere. The checksum file comes from the same release as the
package, so a matching sum proves the file arrived whole, not who made it. The trust is in
HTTPS and in the release belonging to the project's repository; releases are not signed.
</remarks>
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from PyQt6.QtCore import QUrl

TRUSTED_PREFIX = "https://github.com/Sigma-Group-CI/Bakery"
"""<summary>Where the project's releases live; every file the updater takes is under this.</summary>"""
FEED_URL = "https://api.github.com/repos/Sigma-Group-CI/Bakery/releases/latest"
"""<summary>GitHub's address for the latest published release, as JSON.</summary>"""
SUMS_NAME = "SHA256SUMS"
"""<summary>The name of the checksum file each release carries.</summary>"""
PACKAGE_DIR = "/usr/lib/bakery/bakery_app"
"""<summary>Where the .deb puts this package, which is how a packaged copy knows itself.</summary>"""
GITHUB_HOSTS = {"github.com", "api.github.com", "objects.githubusercontent.com",
                "release-assets.githubusercontent.com"}
"""<summary>The only hosts a download may be redirected to; GitHub serves its files from these.</summary>"""

Version = tuple[int, int, int]


def parse_version(text: str) -> Version | None:
    """
    <summary>Read a version of exactly three parts, such as "1.0.3" or the tag "v1.0.3".</summary>
    <param name="text">The text. Spaces round it and one leading "v" or "V" are ignored.</param>
    <returns>The three numbers, or None for anything else: a suffix such as "-rc1", a missing
    part, a part over five digits, or "dev", which a copy without a VERSION file shows.</returns>
    """
    m = re.fullmatch(r"[vV]?([0-9]{1,5})\.([0-9]{1,5})\.([0-9]{1,5})", text.strip())
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def version_text(version: Version) -> str:
    """<summary>A version as plain text, such as "1.0.3".</summary>"""
    return "%d.%d.%d" % version


def should_offer(current: str, latest: str, skipped: str = "") -> bool:
    """
    <summary>Whether a release should be offered to the user.</summary>
    <param name="current">The running version.</param>
    <param name="latest">The latest release's version or tag.</param>
    <param name="skipped">A version the user chose "Not this version" for, or empty.</param>
    <returns>True when latest is newer than current and is not the skipped one. A release
    newer than the skipped one is offered again.</returns>
    """
    now, new = parse_version(current), parse_version(latest)
    return now is not None and new is not None and new > now and new != parse_version(skipped)


def deb_name(version: Version) -> str:
    """<summary>The .deb's file name for a version, as tools/build-deb.sh writes it.</summary>"""
    return f"bakery_{version_text(version)}_all.deb"


def is_under(url: QUrl, prefix: str) -> bool:
    """
    <summary>Whether an address sits under a trusted one.</summary>
    <param name="url">The address to check.</param>
    <param name="prefix">The trusted address, without a trailing slash.</param>
    <returns>True only for the prefix, a slash and something more, with no user name, query,
    fragment or ".." part. "…/Bakery-other/…" is not under "…/Bakery".</returns>
    """
    if not url.isValid() or url.userInfo() or url.hasQuery() or url.hasFragment():
        return False
    text = url.toString(QUrl.ComponentFormattingOption.FullyEncoded)
    if not text.startswith(prefix + "/") or len(text) == len(prefix) + 1:
        return False
    return ".." not in url.path(QUrl.ComponentFormattingOption.FullyDecoded).split("/")


def redirect_allowed(to: QUrl, trust: str) -> bool:
    """
    <summary>Whether a download may follow a redirect.</summary>
    <param name="to">Where the server sent it.</param>
    <param name="trust">The trusted address in use.</param>
    <returns>True for HTTPS on one of <see cref="GITHUB_HOSTS"/> at the standard port, or for
    exactly the trusted address's scheme, host and port, which is how the tests' own server redirects.</returns>
    """
    if not to.isValid() or to.userInfo():
        return False
    if to.scheme() == "https" and to.host() in GITHUB_HOSTS and to.port(443) == 443:
        return True
    t = QUrl(trust)
    return bool(t.host()) and (to.scheme(), to.host(), to.port()) == (t.scheme(), t.host(), t.port())


@dataclass
class Release:
    """
    <summary>The latest release, as far as the updater needs it.</summary>
    <remarks><c>files</c> holds only the files whose address was trusted, by name.</remarks>
    """
    version: Version
    page: QUrl
    files: dict[str, QUrl] = field(default_factory=dict)

    def installable(self) -> bool:
        """<summary>Whether the release offers both this version's .deb and its checksum file.</summary>"""
        return deb_name(self.version) in self.files and SUMS_NAME in self.files


def parse_release(body: bytes, prefix: str = TRUSTED_PREFIX) -> Release | None:
    """
    <summary>Read GitHub's answer about the latest release.</summary>
    <param name="body">The JSON as received.</param>
    <param name="prefix">The trusted address.</param>
    <returns>The release, or None when the answer is not JSON of the expected shape, is a
    draft or pre-release, has a tag that is not a version, or has its page somewhere
    untrusted. Files at untrusted addresses are left out.</returns>
    """
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    version = parse_version(str(data.get("tag_name", "")))
    page = QUrl(str(data.get("html_url", "")), QUrl.ParsingMode.StrictMode)
    if version is None or not is_under(page, prefix + "/releases"):
        return None
    release = Release(version, page)
    assets = data.get("assets")
    for asset in assets if isinstance(assets, list) else []:
        if not isinstance(asset, dict):
            continue
        name, address = asset.get("name"), asset.get("browser_download_url")
        if not isinstance(name, str) or not isinstance(address, str):
            continue
        url = QUrl(address, QUrl.ParsingMode.StrictMode)
        if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._+-]*", name) and is_under(url, prefix + "/releases/download"):
            release.files[name] = url
    return release


def parse_sums(body: bytes) -> dict[str, str]:
    """
    <summary>Read a SHA256SUMS file, as sha256sum writes it.</summary>
    <param name="body">The file's contents.</param>
    <returns>Each file name with its sum in lower case hex. Lines of any other shape are skipped.</returns>
    """
    sums = {}
    for line in body.decode("utf-8", "replace").splitlines():
        m = re.fullmatch(r"([0-9A-Fa-f]{64}) [ *](.+)", line)
        if m:
            sums[m[2]] = m[1].lower()
    return sums
