"""Each pinned program's vendor, asked for its newest stable release
(docs/adr/0022-latest-stable.md): one reader per pin, each with the vendor's
own checksum, signature or commit, every value checked against what its pin
may hold (pins.WRITES) before anyone writes it.

tools/pins moves the repository's pins with these; the server's nightly
moves its own local pins with the same (nullbill/localpins.py).

Needs network access, git, gpg and gpgv.
"""

import base64
import contextvars
import datetime
import gzip
import hashlib
import json
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from nullbill import pins
from nullbill.home import REPO_ROOT

ROOT = REPO_ROOT

FORGEJO_SIGNED_BY = "EB114F5E6C0DC2BCDD183550A4B61A2DC5923710"
KEYSERVER = "https://keys.openpgp.org/vks/v1/by-fingerprint/{}"
FORGEJO = "https://codeberg.org/api/v1/repos/forgejo/forgejo/releases?limit=50&draft=false&pre-release=false"
RUNNER = "https://code.forgejo.org/api/v1/repos/forgejo/runner/releases?limit=50&draft=false&pre-release=false"
# Each apt repository's dists folder, its key, and where the role that adds
# the repository pins the key's SHA-256: the index is read only through the
# InRelease file that key signs.
GRAFANA = (
    "https://apt.grafana.com/dists/stable/",
    "https://apt.grafana.com/gpg.key",
    "monitoring",
    "monitoring_grafana_repo_signer_sha256",
)
SMALLSTEP = (
    "https://packages.smallstep.com/stable/debian/dists/debs/",
    "https://packages.smallstep.com/keys/apt/repo-signing-key.gpg",
    "step_ca",
    "step_ca_repo_signer_sha256",
)
TAILSCALE = (
    "https://pkgs.tailscale.com/stable/debian/dists/trixie/",
    "https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg",
    "vpn",
    "vpn_repo_signer_sha256",
)
JELLYFIN = (
    "https://repo.jellyfin.org/debian/dists/trixie/",
    "https://repo.jellyfin.org/jellyfin_team.gpg.key",
    "jellyfin",
    "jellyfin_repo_signer_sha256",
)
QBITTORRENT = "https://github.com/qbittorrent/qBittorrent.git"
LLAMA = "https://github.com/ggml-org/llama.cpp.git"
PYPI = "https://pypi.org/pypi/litellm/json"
NPM = "https://registry.npmjs.org/@anthropic-ai/claude-code-linux-x64"
MOJANG = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
TERRARIA = "https://terraria.org/api/get/dedicated-servers-names"
TERRARIA_FILE = "https://terraria.org/api/download/pc-dedicated-server/{}"
PAPER = "https://fill.papermc.io/v3/projects/paper/versions/{}/builds"
FABRIC_LOADERS = "https://meta.fabricmc.net/v2/versions/loader/{}"
FABRIC_SERVER = "https://meta.fabricmc.net/v2/versions/loader/{}/{}/server/json"
FACTORIO = "https://factorio.com/api/latest-releases"
FACTORIO_SUMS = "https://factorio.com/download/sha256sums/"
FACTORIO_FILE = "https://factorio.com/get-download/{}/headless/linux64"
# Proxmox serves its templates over plain HTTP only (its HTTPS answers with
# another name's certificate); the index is signed by Proxmox's release key,
# in the keyring the pbs role pins by the SHA-256 Proxmox publishes.
PROXMOX = "http://download.proxmox.com/images/"
PROXMOX_KEYRING = ("https://enterprise.proxmox.com/debian/proxmox-archive-keyring-trixie.gpg", "pbs", "pbs_signer_sha256")
# Debian signs no SHA512SUMS of these builds (there is no SHA512SUMS.sign
# beside them): the sums are read over HTTPS from cloud.debian.org alone.
DEBIAN = "https://cloud.debian.org/images/cloud/trixie/"
FEDORA = "https://dl.fedoraproject.org/pub/fedora/linux/releases/"

CATALOG = "src/nullbill/data/catalog.yaml"
# One edit: the file, the key in it, the new value.
Edit = tuple[str, str, object]


# A vendor that is busy (429, 5xx) or does not answer is asked again after
# these pauses: one refused request once kept a pin where it was for a day.
RETRY_S = (5, 20, 60)
BUSY = (429, 500, 502, 503, 504)

# What is pinned now, while `offered` asks: a reader stops as soon as the
# vendor names the same version (`moved`), before it downloads the file.
PINNED: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar("PINNED", default=None)


class Same(Exception):
    """The vendor's newest version is the pinned one."""


def moved(name: str, version: object) -> None:
    if (PINNED.get() or {}).get(name) == str(version):
        raise Same(name)


def get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "nullbill-pins"})
    for pause in (*RETRY_S, None):
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code not in BUSY or pause is None:
                raise
        except OSError:
            if pause is None:
                raise
        time.sleep(pause)
    raise AssertionError("unreachable")


def sha256(url: str) -> str:
    return hashlib.sha256(get(url)).hexdigest()


def newest(versions: list[str]) -> str:
    return max(versions, key=pins.numbers)


def defaults(role: str) -> str:
    return f"ansible/roles/{role}/defaults/main.yml"


def plain(what: str, value: object, pattern: str = pins.VERSION) -> str:
    """A vendor's answer that goes into an address or a file, refused unless
    it looks like what it should be."""
    if not isinstance(value, str) or not re.fullmatch(pattern, value) or ".." in value:
        raise SystemExit(f"{what}: the vendor answered {str(value)[:80]!r}")
    return value


def _last_line(said: bytes) -> str:
    lines = said.decode(errors="replace").strip().splitlines()
    return lines[-1].strip()[:200] if lines else ""


def verified(keys: bytes, data: bytes, signature: bytes | None = None) -> tuple[bytes, list[str]]:
    """What a valid signature by one of these keys covers, and the primary
    keys that made one: data with its detached signature, or clear-signed
    data alone (an apt InRelease)."""
    with tempfile.TemporaryDirectory() as home:
        ring = f"{home}/trusted.kbx"
        # Public keys need no gpg-agent, which the controller does not have:
        # without --no-autostart gpg reads the keys and then fails over it.
        done = subprocess.run(
            ["gpg", "--homedir", home, "--batch", "--quiet", "--no-autostart", "--no-default-keyring", "--keyring", ring, "--import"],
            input=keys,
            check=False,
            capture_output=True,
        )
        if done.returncode != 0:
            raise SystemExit(f"gpg could not read the pinned key: {_last_line(done.stderr) or f'exit {done.returncode}'}")
        (Path(home) / "data").write_bytes(data)
        files = [f"{home}/data"]
        if signature is not None:
            (Path(home) / "data.sig").write_bytes(signature)
            files = [f"{home}/data.sig", f"{home}/data"]
        done = subprocess.run(
            ["gpgv", "--homedir", home, "--keyring", ring, "--status-fd", "1", "--output", f"{home}/out", *files],
            capture_output=True,
            check=False,
        )
        out = (Path(home) / "out").read_bytes() if (Path(home) / "out").exists() else b""
    # VALIDSIG ends with the primary key's fingerprint; a subkey signs.
    found = re.findall(rb"^\[GNUPG:\] VALIDSIG .* ([0-9A-F]{40})$", done.stdout, re.M)
    if done.returncode != 0 or not found:
        raise SystemExit(f"no valid signature by the pinned key: {_last_line(done.stderr) or f'gpgv ended with {done.returncode}'}")
    return (data if signature is not None else out), [f.decode() for f in found]


def pinned_key(url: str, role: str, key: str) -> bytes:
    """A key file, refused unless it is the one the role pins by SHA-256."""
    data, want = get(url), pins.value((ROOT / defaults(role)).read_text(), defaults(role), key)
    if hashlib.sha256(data).hexdigest() != want:
        raise SystemExit(f"{url} is not the key {defaults(role)} pins as {key}")
    return data


def signed(url: str, fingerprint: str) -> str:
    """The SHA-256 of a download whose detached signature (url + .asc) is
    by this key."""
    data = get(url)
    try:
        _, by = verified(get(KEYSERVER.format(fingerprint)), data, get(url + ".asc"))
    except SystemExit:
        by = []
    if fingerprint not in by:
        raise SystemExit(f"{url}: no valid signature by {fingerprint}")
    return hashlib.sha256(data).hexdigest()


def forgejo_release(listing: str, key: str, name: str, role: str, file: str) -> list[Edit]:
    tags = [r["tag_name"] for r in json.loads(get(listing)) if re.fullmatch(r"v\d+\.\d+\.\d+", r["tag_name"]) and not r["prerelease"]]
    version = newest(tags).removeprefix("v")
    moved({"ci_runner": "forgejo-runner"}.get(key, key), version)
    url = f"{listing.split('/api/v1/repos/')[0]}/{name}/releases/download/v{version}/{file}-{version}-linux-amd64"
    return [(defaults(role), f"{key}_version", version), (defaults(role), f"{key}_sha256", signed(url, FORGEJO_SIGNED_BY))]


def forgejo() -> list[Edit]:
    return forgejo_release(FORGEJO, "forgejo", "forgejo/forgejo", "forgejo", "forgejo")


def forgejo_runner() -> list[Edit]:
    return forgejo_release(RUNNER, "ci_runner", "forgejo/runner", "ci_runner", "forgejo-runner")


def stanzas(text: str) -> list[dict[str, str]]:
    return [
        dict(line.split(": ", 1) for line in stanza.splitlines() if ": " in line and not line.startswith(" "))
        for stanza in text.split("\n\n")
    ]


def packages(repository: tuple[str, str, str, str]) -> list[dict[str, str]]:
    """An apt repository's amd64 Packages index of main, one dict per
    package, as the InRelease that the role's pinned key signs names it."""
    dists, key_url, role, key = repository
    release, _ = verified(pinned_key(key_url, role, key), get(dists + "InRelease"))
    sums = re.search(r"^SHA256:\n((?:[ \t].*\n?)+)", release.decode(), re.M)
    listed = {}
    for line in (sums[1] if sums else "").splitlines():
        digest, size, name = line.split()
        listed[name] = (digest, int(size))
    for name, unpack in (("main/binary-amd64/Packages", bytes), ("main/binary-amd64/Packages.gz", gzip.decompress)):
        if name in listed:
            data = get(dists + name)
            if (hashlib.sha256(data).hexdigest(), len(data)) != listed[name]:
                raise SystemExit(f"{dists}{name} is not the index the signed InRelease names")
            return stanzas(unpack(data).decode())
    raise SystemExit(f"{dists}InRelease names no main/binary-amd64/Packages")


def apt_newest(index: list[dict[str, str]], package: str, like: str = pins.VERSION) -> str:
    found = [p["Version"] for p in index if p.get("Package") == package and re.fullmatch(like, p.get("Version", ""))]
    if not found:
        raise SystemExit(f"no {package} in the repository's index")
    return plain(package, newest(found))


def grafana() -> list[Edit]:
    return [(defaults("monitoring"), "monitoring_grafana_version", apt_newest(packages(GRAFANA), "grafana", r"[\d.]+"))]


def loki() -> list[Edit]:
    return [(defaults("monitoring"), "monitoring_loki_version", apt_newest(packages(GRAFANA), "loki", r"[\d.]+"))]


def step_ca() -> list[Edit]:
    index = packages(SMALLSTEP)
    ca, cli = apt_newest(index, "step-ca"), apt_newest(index, "step-cli")
    # The operator and every guest with a certificate install the same step-cli.
    return [
        (defaults("step_ca"), "step_ca_version", ca),
        (defaults("step_ca"), "step_cli_version", cli),
        (defaults("operator"), "step_cli_version", cli),
        (defaults("tls_cert"), "tls_cert_step_cli_version", cli),
    ]


def tailscale() -> list[Edit]:
    return [(defaults("vpn"), "vpn_tailscale_version", apt_newest(packages(TAILSCALE), "tailscale"))]


def jellyfin() -> list[Edit]:
    return [(defaults("jellyfin"), "jellyfin_version", apt_newest(packages(JELLYFIN), "jellyfin-server", r"[\d.]+\+deb13"))]


def jellyfin_ffmpeg() -> list[Edit]:
    index = packages(JELLYFIN)
    version = apt_newest(index, "jellyfin", r"[\d.]+\+deb13")
    # Jellyfin's own package names the ffmpeg it runs with (jellyfin-ffmpeg8).
    package = next(
        re.search(r"\bjellyfin-ffmpeg\d+\b", p["Depends"])[0]
        for p in index
        if (p.get("Package"), p.get("Version")) == ("jellyfin", version)
    )
    return [
        (defaults("jellyfin"), "jellyfin_ffmpeg_package", package),
        (defaults("jellyfin"), "jellyfin_ffmpeg_version", apt_newest(index, package, r".*-trixie")),
    ]


def tags(repository: str, pattern: str) -> dict[str, str]:
    """A git repository's tags that match, each with the commit it names."""
    out = subprocess.run(["git", "ls-remote", "--tags", repository], capture_output=True, text=True, check=True, timeout=300).stdout
    found: dict[str, str] = {}
    for line in out.splitlines():
        commit, ref = line.split("\t")
        tag = ref.removeprefix("refs/tags/")
        # An annotated tag's own line comes first, its commit's (^{}) after.
        if re.fullmatch(pattern, tag.removesuffix("^{}")):
            found[tag.removesuffix("^{}")] = commit
    return found


def qbittorrent() -> list[Edit]:
    found = tags(QBITTORRENT, r"release-\d+\.\d+\.\d+")
    tag = newest(list(found))
    return [
        (defaults("qbittorrent"), "qbittorrent_version", tag.removeprefix("release-")),
        (defaults("qbittorrent"), "qbittorrent_commit", found[tag]),
    ]


def llama() -> list[Edit]:
    found = tags(LLAMA, r"b\d+")
    tag = newest(list(found))
    return [(defaults("inference"), "inference_llama_tag", tag), (defaults("inference"), "inference_llama_commit", found[tag])]


def litellm() -> list[Edit]:
    version = json.loads(get(PYPI))["info"]["version"]
    if not isinstance(version, str) or not re.fullmatch(r"[\d.]+", version):
        raise SystemExit(f"litellm: PyPI's newest is {version}, not a stable release")
    return [(defaults("model_gateway"), "model_gateway_version", version)]


def agent_cli() -> list[Edit]:
    package = json.loads(get(NPM))
    version = plain("agent-cli", package["dist-tags"]["stable"])
    moved("agent-cli", version)
    algorithm, digest = package["versions"][version]["dist"]["integrity"].split("-", 1)
    if algorithm != "sha512":
        raise SystemExit(f"agent-cli: npm gives {algorithm}, not sha512")
    url = f"{NPM}/-/claude-code-linux-x64-{version}.tgz"
    ours = hashlib.sha512(get(url)).hexdigest()
    if ours != base64.b64decode(digest).hex():
        raise SystemExit(f"agent-cli: {url} is not what npm's integrity names")
    return [(defaults("operator"), "operator_claude_code_version", version), (defaults("operator"), "operator_claude_code_sha512", ours)]


def minecraft() -> list[Edit]:
    listing = json.loads(get(MOJANG))
    release = plain("minecraft", listing["latest"]["release"])
    moved("minecraft", release)
    version = json.loads(get(next(v["url"] for v in listing["versions"] if v["id"] == release)))
    server = version["downloads"]["server"]
    data = get(plain("minecraft", server["url"], pins.WRITES[CATALOG]["games.minecraft.url"]))
    if hashlib.sha1(data).hexdigest() != server["sha1"]:
        raise SystemExit(f"minecraft: {server['url']} is not the file Mojang's SHA-1 names")
    return [
        (CATALOG, "games.minecraft.version", release),
        (CATALOG, "games.minecraft.url", server["url"]),
        (CATALOG, "games.minecraft.sha256", hashlib.sha256(data).hexdigest()),
        (CATALOG, "games.minecraft.java", version["javaVersion"]["majorVersion"]),
    ]


def minecraft_version(edits: list[Edit], now: dict[str, str]) -> str:
    """The Minecraft version Paper and Fabric must be for: the one this run
    moves to, else the pinned one."""
    new = next((value for _, key, value in edits if key == "games.minecraft.version"), None)
    return str(new or now["minecraft"])


def paper(version: str) -> list[Edit]:
    plain("paper", version)
    stable = [b for b in json.loads(get(PAPER.format(version))) if b.get("channel") == "STABLE"]
    if not stable:
        raise SystemExit(f"paper: no stable build for Minecraft {version} yet")
    build = max(stable, key=lambda b: b["id"])
    moved("paper", build["id"])
    file = build["downloads"]["server:default"]
    plain("paper", file["url"], pins.WRITES[CATALOG]["games.minecraft.servers.paper.url"])
    if sha256(file["url"]) != file["checksums"]["sha256"]:
        raise SystemExit(f"paper: {file['url']} is not the file PaperMC's SHA-256 names")
    at = "games.minecraft.servers.paper"
    return [(CATALOG, f"{at}.version", version), (CATALOG, f"{at}.build", build["id"]), (CATALOG, f"{at}.url", file["url"])] + [
        (CATALOG, f"{at}.sha256", file["checksums"]["sha256"])
    ]


def fabric(version: str) -> list[Edit]:
    plain("fabric", version)
    stable = [
        plain("fabric", entry["loader"]["version"])
        for entry in json.loads(get(FABRIC_LOADERS.format(version)))
        if entry["loader"].get("stable")
    ]
    if not stable:
        raise SystemExit(f"fabric: no stable loader for Minecraft {version} yet")
    moved("fabric", stable[0])
    libraries = []
    for library in json.loads(get(FABRIC_SERVER.format(version, stable[0])))["libraries"]:
        group, name, release = (plain("fabric", part, r"[A-Za-z0-9._+-]+") for part in library["name"].split(":"))
        file = f"{name}-{release}.jar"
        # Fabric's meta names the Maven; only Fabric's own and Maven Central are taken.
        maven = str(library["url"]).rstrip("/") + "/"
        if maven not in pins.FABRIC_MAVEN:
            raise SystemExit(f"fabric: {name} is from {maven[:80]}, not Fabric's Maven or Maven Central")
        url = f"{maven}{group.replace('.', '/')}/{name}/{release}/{file}"
        listed = get(url + ".sha256").decode().split()[0]
        if sha256(url) != listed:
            raise SystemExit(f"fabric: {url} is not the file Fabric's Maven names")
        libraries.append({"file": file, "url": url, "sha256": listed})
    at = "games.minecraft.servers.fabric"
    return [(CATALOG, f"{at}.version", version), (CATALOG, f"{at}.loader", stable[0]), (CATALOG, f"{at}.libraries", libraries)]


def terraria() -> list[Edit]:
    name = json.loads(get(TERRARIA))[0]
    digits = re.fullmatch(r"terraria-server-(\d+)\.zip", name)
    if not digits:
        raise SystemExit(f"terraria: unexpected file name {name}")
    moved("terraria", ".".join(digits[1]))
    url = TERRARIA_FILE.format(name)
    # Re-Logic publishes no checksum: the pin is the download's own.
    return [
        (CATALOG, "games.terraria.version", ".".join(digits[1])),
        (CATALOG, "games.terraria.url", url),
        (CATALOG, "games.terraria.sha256", sha256(url)),
    ]


def factorio() -> list[Edit]:
    version = plain("factorio", json.loads(get(FACTORIO))["stable"]["headless"])
    moved("factorio", version)
    url = FACTORIO_FILE.format(version)
    listed = re.search(rf"^([0-9a-f]{{64}})\s+factorio-headless_linux_{re.escape(version)}\.tar\.xz$", get(FACTORIO_SUMS).decode(), re.M)
    if not listed or listed[1] != sha256(url):
        raise SystemExit(f"factorio: {url} is not the file factorio.com's SHA-256 names")
    return [
        (CATALOG, "games.factorio.version", version),
        (CATALOG, "games.factorio.url", url),
        (CATALOG, "games.factorio.sha256", listed[1]),
    ]


def debian_template() -> list[Edit]:
    index = PROXMOX + "aplinfo-pve-9.dat"
    # pveam checks the same signature before it trusts the index.
    listing, _ = verified(pinned_key(*PROXMOX_KEYRING), get(index), get(index + ".asc"))
    found = {}
    for fields in stanzas(listing.decode()):
        if fields.get("Package") == "debian-13-standard" and fields.get("Architecture") == "amd64":
            found[plain("debian-template", fields.get("Version"))] = fields
    if not found:
        raise SystemExit("debian-template: the signed index lists no debian-13-standard")
    fields = found[newest(list(found))]
    location = plain("debian-template", fields.get("Location"), r"system/[A-Za-z0-9._+-]+\.tar\.(zst|xz|gz)")
    return [(CATALOG, "images.debian-lxc.url", PROXMOX + location), (CATALOG, "images.debian-lxc.sha512", fields.get("sha512sum"))]


def debian_cloud() -> list[Edit]:
    builds = re.findall(r'href="(\d{8}-\d+)/"', get(DEBIAN).decode())
    build = newest(builds)
    file = f"debian-13-genericcloud-amd64-{build}.qcow2"
    listed = re.search(rf"^([0-9a-f]{{128}})\s+{re.escape(file)}$", get(f"{DEBIAN}{build}/SHA512SUMS").decode(), re.M)
    if not listed:
        raise SystemExit(f"debian-cloud: {build} lists no {file}")
    return [(CATALOG, "images.debian-cloud.url", f"{DEBIAN}{build}/{file}"), (CATALOG, "images.debian-cloud.sha512", listed[1])]


def fedora_cloud() -> list[Edit]:
    """Fedora's newest release with a cloud image, for a desktop made from
    now on (one that exists keeps its own). Fedora signs the CHECKSUM with
    each release's own key, which comes from the same site: HTTPS alone, as
    for Debian's cloud images."""
    releases = sorted({int(n) for n in re.findall(r'href="(\d+)/"', get(FEDORA).decode())}, reverse=True)
    for release in releases[:3]:
        folder = f"{FEDORA}{release}/Cloud/x86_64/images/"
        try:
            listing = get(folder).decode()
        except urllib.error.HTTPError:
            continue  # a release whose cloud images are not out yet
        sums = re.findall(rf'href="(Fedora-Cloud-{release}-[0-9.]+-x86_64-CHECKSUM)"', listing)
        if not sums:
            continue
        text = get(folder + newest(sums)).decode()
        found = re.search(rf"^SHA256 \((Fedora-Cloud-Base-Generic-{release}-[0-9.]+\.x86_64\.qcow2)\) = ([0-9a-f]{{64}})$", text, re.M)
        if not found:
            raise SystemExit(f"fedora-cloud: {release}'s CHECKSUM lists no generic cloud image")
        return [
            (CATALOG, "images.fedora-cloud.url", folder + found[1]),
            (CATALOG, "images.fedora-cloud.sha256", found[2]),
            (CATALOG, "images.fedora-cloud.release", str(release)),
        ]
    raise SystemExit("fedora-cloud: no release lists a cloud image")


SOURCES = {
    "forgejo": forgejo,
    "forgejo-runner": forgejo_runner,
    "grafana": grafana,
    "loki": loki,
    "step-ca": step_ca,
    "tailscale": tailscale,
    "jellyfin": jellyfin,
    "jellyfin-ffmpeg": jellyfin_ffmpeg,
    "qbittorrent": qbittorrent,
    "litellm": litellm,
    "llama.cpp": llama,
    "agent-cli": agent_cli,
    "minecraft": minecraft,
    "terraria": terraria,
    "factorio": factorio,
    "debian-template": debian_template,
    "debian-cloud": debian_cloud,
    "fedora-cloud": fedora_cloud,
}
# After minecraft, for the version it moved to.
FOLLOW_MINECRAFT = {"paper": paper, "fabric": fabric}


def monday() -> bool:
    return datetime.date.today().weekday() == 0


def offered(
    names: list[str], weekly: bool, unread: dict[str, str], now: dict[str, str], waits: dict[str, str] | None = None
) -> dict[str, list[Edit]]:
    """Per pin whose vendor offers another version than `now` holds, the
    edits that move it there. A weekly pin is looked at only when asked; a
    pin that could not be read goes into `unread` with why, one that waits
    for another vendor into `waits`."""
    table = pins.table()
    out: dict[str, list[Edit]] = {}
    waits = {} if waits is None else waits

    def ask(name: str, version: str | None = None) -> None:
        """One vendor's answer into out or unread. version: the Minecraft
        that Paper or Fabric must be for."""
        pin = table[name]
        # Paper and Fabric for another Minecraft move whatever they number.
        pinned = PINNED.set(now if version in (None, now.get("minecraft")) else {})
        try:
            edits = SOURCES[name]() if version is None else FOLLOW_MINECRAFT[name](version)
            # Every value as tools/pins may write it there (pins.WRITES), or none of the pin's.
            for file, key, value in edits:
                pins.check(file, key, value)
        except Same:
            return
        except (Exception, SystemExit) as error:  # one vendor's bad day leaves the other pins moving
            unread[name] = str(error) if isinstance(error, SystemExit) else f"{type(error).__name__}: {error}"
            return
        finally:
            PINNED.reset(pinned)
        new = next(str(value) for file, key, value in edits if (file, key) == (pin["file"], pin["key"]))
        if new == now[name] and version in (None, now.get("minecraft")):
            return
        # A vendor that withdrew a release offers an older one: nothing goes back.
        if version is None and pins.numbers(new) < pins.numbers(now[name]):
            unread[name] = f"offers {new}, older than the pinned {now[name]}"
            return
        out[name] = edits

    follow = [n for n in FOLLOW_MINECRAFT if n in names]
    for name in names:
        if name not in follow and not table[name].get("by_hand") and (weekly or not table[name].get("weekly")):
            ask(name)
    stays = str(now.get("minecraft"))
    version = minecraft_version(out.get("minecraft", []), now) if follow else stays
    for name in follow:
        ask(name, version)
    # A new Minecraft moves only with a Paper and a Fabric for it: the three
    # are one server's pins, and a test holds them to one Minecraft. Until
    # then Paper and Fabric move for the Minecraft that stays.
    late = [n for n in follow if n in unread]
    if "minecraft" in out and late:
        waits["minecraft"] = f"{version} waits for {' and '.join(late)} ({'; '.join(unread[n] for n in late)})"
        for name in ("minecraft", *follow):
            out.pop(name, None)
            unread.pop(name, None)
        for name in follow:
            ask(name, stays)
    return out
