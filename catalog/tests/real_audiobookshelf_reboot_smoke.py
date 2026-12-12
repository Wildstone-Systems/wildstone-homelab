#!/usr/bin/env python3
"""Actual disposable-VM reboot qualification for Audiobookshelf."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

IMAGE_URL = "https://cloud-images.ubuntu.com/minimal/releases/noble/release-20261203/ubuntu-24.04-minimal-cloudimg-amd64.img"
IMAGE_SHA256 = "104057a8e744fa36b713544e6b8e73dc7af2ecbfd4fc24914b518b708906041d"
APPLICATION_IMAGE = "ghcr.io/advplyr/audiobookshelf@sha256:9bea16b9d1808a117b8a0420182d63961a1792ca4bf07c75114e42106a17a495"
DOCKER_PACKAGES = (
    "docker.io=29.1.3-0ubuntu3~24.04.2",
    "containerd=2.2.1-0ubuntu1~24.04.4",
    "runc=1.3.4-0ubuntu1~24.04.1",
    "docker-compose-v2=2.40.3+ds1-0ubuntu1~24.04.1",
)
PROJECT_SOURCE = Path(__file__).resolve().parents[1] / "bundled/projects/audiobookshelf/compose.yaml"
MAX_OUTPUT = 1024 * 1024
SAFE_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}


class RebootError(RuntimeError):
    pass


class RootLease:
    def __init__(self, path: Path, parent_fd: int, root_fd: int, parent_identity: tuple[int, int], root_identity: tuple[int, int]):
        self.path = path
        self.parent_fd = parent_fd
        self.root_fd = root_fd
        self.parent_identity = parent_identity
        self.root_identity = root_identity
        self.children: dict[str, tuple[int, int]] = {}

    @classmethod
    def open(cls, path: Path) -> "RootLease":
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        parent_fd = os.open(path.parent, flags)
        try:
            root_fd = os.open(path.name, flags, dir_fd=parent_fd)
        except BaseException:
            os.close(parent_fd)
            raise
        parent = os.fstat(parent_fd); root = os.fstat(root_fd)
        if stat.S_IMODE(root.st_mode) != 0o700 or root.st_uid != os.getuid():
            os.close(root_fd); os.close(parent_fd)
            raise RebootError("qualification root refused")
        return cls(path, parent_fd, root_fd, (parent.st_dev, parent.st_ino), (root.st_dev, root.st_ino))

    def remember(self, name: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in self.children:
            raise RebootError("qualification artifact refused")
        info = os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RebootError("qualification artifact refused")
        self.children[name] = (info.st_dev, info.st_ino)

    @contextlib.contextmanager
    def track_creations(self, *names: str):
        if not names:
            raise RebootError("qualification artifact refused")
        for name in names:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in self.children:
                raise RebootError("qualification artifact refused")
            try:
                os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise RebootError("qualification artifact refused")
        try:
            yield
        finally:
            for name in names:
                if name in self.children:
                    continue
                try:
                    self.remember(name)
                except FileNotFoundError:
                    pass

    def remove(self, allowed_names: set[str]) -> None:
        try:
            parent = os.stat(self.path.parent, follow_symlinks=False)
            root = os.stat(self.path.name, dir_fd=self.parent_fd, follow_symlinks=False)
            names = set(os.listdir(self.root_fd))
            if ((parent.st_dev, parent.st_ino) != self.parent_identity or (root.st_dev, root.st_ino) != self.root_identity
                    or not names.issubset(allowed_names) or names != set(self.children)):
                raise RebootError("qualification cleanup refused")
            for name in names:
                info = os.stat(name, dir_fd=self.root_fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_dev, info.st_ino) != self.children[name]:
                    raise RebootError("qualification cleanup refused")
            for name in names:
                os.unlink(name, dir_fd=self.root_fd)
            os.rmdir(self.path.name, dir_fd=self.parent_fd)
        finally:
            os.close(self.root_fd)
            os.close(self.parent_fd)


def _retire_group(process: subprocess.Popen[bytes]) -> None:
    """Retire the exact session process group, including descendants."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)


def run(argv: tuple[str, ...] | list[str], *, timeout: float = 120, allowed: tuple[int, ...] = (0,)) -> bytes:
    if type(argv) not in (tuple, list) or not argv or any(type(item) is not str or "\0" in item for item in argv):
        raise RebootError("subprocess request refused")
    process = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=SAFE_ENV, close_fds=True, start_new_session=True, bufsize=0)
    selector = selectors.DefaultSelector(); output = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout; failure = None
    try:
        assert process.stdout is not None and process.stderr is not None
        for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
            os.set_blocking(stream.fileno(), False); selector.register(stream, selectors.EVENT_READ, name)
        while selector.get_map() or process.poll() is None:
            if time.monotonic() >= deadline:
                failure = "bounded subprocess timed out"; break
            for key, _mask in selector.select(0.05):
                try: chunk = os.read(key.fd, 65536)
                except BlockingIOError: continue
                if not chunk:
                    selector.unregister(key.fileobj); key.fileobj.close(); continue
                if sum(map(len, output.values())) + len(chunk) > MAX_OUTPUT:
                    failure = "bounded subprocess output exceeded"; break
                output[key.data].extend(chunk)
            if failure: break
        if failure is None and process.poll() is None:
            process.wait(timeout=max(0.01, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        failure = "bounded subprocess timed out"
    except BaseException:
        _retire_group(process)
        raise
    finally:
        selector.close()
        for stream in (process.stdout, process.stderr):
            if stream is not None and not stream.closed: stream.close()
    _retire_group(process)
    if failure:
        raise RebootError(failure)
    if process.returncode not in allowed:
        raise RebootError("bounded subprocess failed [REDACTED]")
    return bytes(output["stdout"])


def stop_qemu(process: subprocess.Popen[bytes]) -> None:
    _retire_group(process)


def acquire_image(cache: Path, url: str = IMAGE_URL, digest: str = IMAGE_SHA256) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not url.startswith("https://"):
        raise RebootError("image request refused")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(cache, 0o700)
    destination = cache / (digest + ".img")
    if destination.exists() or destination.is_symlink():
        info = destination.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RebootError("image checksum refused")
        checksum = hashlib.sha256()
        with destination.open("rb") as existing:
            for chunk in iter(lambda: existing.read(1024 * 1024), b""):
                checksum.update(chunk)
        if checksum.hexdigest() != digest:
            raise RebootError("image checksum refused")
        return destination
    partial = cache / (digest + ".partial-" + secrets.token_hex(6))
    try:
        checksum = hashlib.sha256()
        total = 0
        with urllib.request.urlopen(url, timeout=60) as source, partial.open("xb") as output:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > 2 * 1024 ** 3:
                    raise RebootError("image size refused")
                checksum.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if checksum.hexdigest() != digest:
            raise RebootError("image checksum refused")
        os.chmod(partial, 0o600)
        os.replace(partial, destination)
        return destination
    finally:
        if partial.exists():
            partial.unlink()


def qemu_command(overlay: Path, seed: Path, ssh_port: int) -> tuple[str, ...]:
    if type(ssh_port) is not int or not 1024 <= ssh_port <= 65535:
        raise RebootError("QEMU request refused")
    return (
        "qemu-system-x86_64", "-name", "wildstone-abs-reboot", "-machine", "accel=tcg,usb=off",
        "-cpu", "max", "-smp", "2", "-m", "2048", "-nodefaults", "-display", "none",
        "-serial", "none", "-monitor", "none", "-no-user-config", "-drive",
        f"file={overlay},if=virtio,format=qcow2,cache=none,snapshot=off", "-drive",
        f"file={seed},if=virtio,format=raw,media=cdrom,readonly=on", "-device", "virtio-net-pci,netdev=net0",
        "-netdev", f"user,id=net0,ipv6=off,hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
    )


def validate_boot_transition(before: str, after: str) -> tuple[str, str]:
    pattern = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    if not pattern.fullmatch(before) or not pattern.fullmatch(after):
        raise RebootError("boot identity refused")
    if before == after:
        raise RebootError("boot identity did not change")
    return before, after


def reserve_port() -> int:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    return port


def qemu_owns_port(process: subprocess.Popen[bytes], port: int) -> bool:
    if process.poll() is not None:
        return False
    inodes = set()
    try:
        for descriptor in (Path("/proc") / str(process.pid) / "fd").iterdir():
            target = os.readlink(descriptor)
            match = re.fullmatch(r"socket:\[([0-9]+)\]", target)
            if match:
                inodes.add(match.group(1))
        expected = f"0100007F:{port:04X}"
        for row in Path("/proc/net/tcp").read_text(encoding="ascii").splitlines()[1:]:
            fields = row.split()
            if len(fields) >= 10 and fields[1] == expected and fields[3] == "0A" and fields[9] in inodes:
                return True
    except (OSError, ValueError):
        return False
    return False


def pin_guest_host_key(root: Path, process: subprocess.Popen[bytes], port: int, *, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not qemu_owns_port(process, port):
            if process.poll() is not None:
                raise RebootError("QEMU exited before SSH host-key pinning")
            time.sleep(1); continue
        try:
            value = run(("ssh-keyscan", "-T", "5", "-p", str(port), "-t", "ed25519", "127.0.0.1"), timeout=10).decode("ascii", "strict")
            rows = [row for row in value.splitlines() if not row.startswith("#")]
            if len(rows) == 1 and re.fullmatch(r"\[127\.0\.0\.1\]:[0-9]+ ssh-ed25519 [A-Za-z0-9+/]+={0,3}", rows[0]):
                (root / "known_hosts").write_text(rows[0] + "\n", encoding="ascii")
                return
        except RebootError:
            pass
        time.sleep(2)
    raise RebootError("guest SSH host-key pinning timed out")


def ssh_base(key: Path, port: int) -> tuple[str, ...]:
    known_hosts = key.parent / "known_hosts"
    return ("ssh", "-i", str(key), "-p", str(port), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known_hosts), "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=5", "wildstone@127.0.0.1")


def wait_ssh(key: Path, port: int, *, timeout: float, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RebootError("QEMU exited before guest readiness")
        try:
            run((*ssh_base(key, port), "true"), timeout=10)
            return
        except RebootError:
            time.sleep(2)
    raise RebootError("guest SSH readiness timed out")


def scp(source: Path, destination: str, key: Path, port: int) -> None:
    known_hosts = key.parent / "known_hosts"
    run(("scp", "-q", "-i", str(key), "-P", str(port), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
         "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known_hosts), str(source),
         f"wildstone@127.0.0.1:{destination}"), timeout=180)


def cloud_config(public_key: str) -> str:
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+={0,3}", public_key):
        raise RebootError("SSH public key refused")
    packages = " ".join("'" + item + "'" for item in DOCKER_PACKAGES)

    return f"""#cloud-config
users:
  - name: wildstone
    uid: 1000
    groups: [sudo]
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    ssh_authorized_keys:
      - {public_key}
ssh_pwauth: false
disable_root: true
package_update: true
runcmd:
  - [bash, -ceu, "DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {packages}; systemctl enable --now docker; install -m 0600 /dev/null /var/lib/wildstone-ready"]
"""


GUEST_SCRIPT = r'''#!/usr/bin/env python3
import http.client,json,math,secrets,sys,time
from pathlib import Path
PORT=18080
CRED=Path('/var/lib/wildstone/qualification.json')
STAGE=Path('/var/lib/wildstone/api-stage')
def mark(value): STAGE.write_text(value)
def req(method,path,payload=None,token=None,allowed=(200,201),raw=False):
 c=http.client.HTTPConnection('127.0.0.1',PORT,timeout=10); body=None; headers={}
 if payload is not None: body=json.dumps(payload,separators=(',',':')); headers['Content-Type']='application/json'
 if token: headers['Authorization']='Bearer '+token
 c.request(method,path,body=body,headers=headers); r=c.getresponse(); data=r.read(1048577); status=r.status; c.close()
 if status not in allowed or len(data)>1048576: raise RuntimeError('api refused')
 if raw: return {}
 if not data or data==b'OK': return {}
 try: return json.loads(data)
 except json.JSONDecodeError:
  if method in ('POST','PATCH'): return {}
  raise
def ready():
 mark('ready')
 end=time.monotonic()+240
 while time.monotonic()<end:
  try:
   req('GET','/healthcheck',allowed=(200,)); s=req('GET','/status');
   if s.get('serverVersion')=='2.38.0': return s
  except Exception: pass
  time.sleep(2)
 raise RuntimeError('readiness refused')
def login(c):
 mark('login')
 d=req('POST','/login',{'username':c['username'],'password':c['password']}); t=d.get('user',{}).get('token')
 if type(t) is not str or not t: raise RuntimeError('login refused')
 return t
def observe(c,create):
 ready(); t=login(c); mark('libraries'); libs=req('GET','/api/libraries',token=t).get('libraries')
 if create:
  if libs!=[]: raise RuntimeError('fresh libraries refused')
  mark('library-create'); lib=req('POST','/api/libraries',{'name':'Qualification Audiobooks','folders':[{'fullPath':'/audiobooks'}],'icon':'audiobookshelf','mediaType':'book','provider':'audible','settings':{'disableWatcher':True,'autoScanCronExpression':None}},t)
  req('POST','/api/libraries/'+lib['id']+'/scan',token=t,allowed=(200,201))
 else:
  if type(libs) is not list or len(libs)!=1: raise RuntimeError('library refused')
  lib=libs[0]
 mark('scan'); end=time.monotonic()+120; item=None
 while time.monotonic()<end:
  d=req('GET','/api/libraries/'+lib['id']+'/items?limit=10',token=t); items=d.get('results') or d.get('libraryItems')
  if type(items) is list and len(items)==1: item=items[0]; break
  time.sleep(2)
 if type(item) is not dict: raise RuntimeError('item refused')
 duration=float(item.get('media',{}).get('duration') or item.get('duration') or 2.0)
 if create:
  mark('playback'); play=req('POST','/api/items/'+item['id']+'/play',{'deviceInfo':{'clientName':'Wildstone qualification','clientVersion':'1'},'supportedMimeTypes':['audio/mpeg','audio/mp4']},t)
  tracks=play.get('audioTracks');
  if type(tracks) is not list or not tracks: raise RuntimeError('playback refused')
  req('GET',tracks[0]['contentUrl'],token=t,allowed=(200,206),raw=True)
  req('PATCH','/api/me/progress/'+item['id'],{'duration':duration,'progress':0.5,'currentTime':duration/2,'isFinished':False},t,allowed=(200,201))
 mark('progress'); p=req('GET','/api/me/progress/'+item['id'],token=t).get('progress')
 if type(p) not in (int,float) or not math.isfinite(p) or abs(p-.5)>.02: raise RuntimeError('progress refused')
 mark('users'); users=req('GET','/api/users',token=t).get('users')
 if type(users) is not list or len(users)!=1: raise RuntimeError('users refused')
 result={'users':1,'libraries':1,'items':1,'progress':p,'library_id':lib['id'],'item_id':item['id']}
 if not create and (result['library_id']!=c['library_id'] or result['item_id']!=c['item_id']): raise RuntimeError('identity refused')
 return result
mode=sys.argv[1]
if mode=='seed':
 mark('initialization')
 s=ready()
 if s.get('isInit') is not False: raise RuntimeError('initialization refused')
 c={'username':'qualification-root','password':secrets.token_urlsafe(32)}
 req('POST','/init',{'newRoot':c},allowed=(200,201)); result=observe(c,True); c.update(result); CRED.write_text(json.dumps(c,separators=(',',':'))); CRED.chmod(0o600)
elif mode=='verify':
 mark('verify-load')
 c=json.loads(CRED.read_text()); result=observe(c,False)
else: raise RuntimeError('mode refused')
print(json.dumps(result,sort_keys=True,separators=(',',':')))
'''


def require_prerequisites() -> None:
    required = ("qemu-system-x86_64", "qemu-img", "cloud-localds", "ssh", "scp", "ssh-keygen", "ffmpeg")
    if any(shutil.which(name) is None for name in required):
        raise RebootError("software-QEMU prerequisite refused")


def execute() -> dict:
    require_prerequisites()
    cache = Path.home() / ".cache/wildstone/qualification-assets"
    base = acquire_image(cache)
    token = "wildstone-abs-reboot-" + secrets.token_hex(8)
    scratch = Path(os.environ.get("TMPDIR", str(Path.home() / ".cache")))
    root = Path(tempfile.mkdtemp(prefix=token + "-", dir=scratch))
    os.chmod(root, 0o700)
    lease = RootLease.open(root)
    process = None
    stage = "image preparation"
    try:
        key = root / "id_ed25519"
        with lease.track_creations("id_ed25519", "id_ed25519.pub"):
            run(("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)), timeout=30)
        public_key = " ".join(key.with_suffix(".pub").read_text(encoding="ascii").split()[:2])
        with lease.track_creations("user-data", "meta-data"):
            (root / "user-data").write_text(cloud_config(public_key), encoding="utf-8")
            (root / "meta-data").write_text(f"instance-id: {token}\nlocal-hostname: wildstone-reboot\n", encoding="ascii")
        with lease.track_creations("seed.iso"):
            run(("cloud-localds", str(root / "seed.iso"), str(root / "user-data"), str(root / "meta-data")), timeout=30)
        with lease.track_creations("overlay.qcow2"):
            run(("qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(base), str(root / "overlay.qcow2"), "16G"), timeout=30)
        port = reserve_port()
        with lease.track_creations("known_hosts"):
            (root / "known_hosts").write_text("", encoding="ascii")
            os.chmod(root / "known_hosts", 0o600)
        process = subprocess.Popen(qemu_command(root / "overlay.qcow2", root / "seed.iso", port), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=SAFE_ENV,
                                   close_fds=True, start_new_session=True)
        stage = "guest boot"
        pin_guest_host_key(root, process, port, timeout=600)
        wait_ssh(key, port, timeout=600, process=process)
        stage = "guest provisioning"
        run((*ssh_base(key, port), "cloud-init status --wait >/dev/null && test -f /var/lib/wildstone-ready && systemctl is-active --quiet docker"), timeout=900)

        fixture = root / "fixture.mp3"
        with lease.track_creations("fixture.mp3"):
            run(("ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                 "-metadata", "title=Qualification Book", "-metadata", "artist=Wildstone Fixture", "-codec:a", "libmp3lame", "-b:a", "32k", str(fixture)), timeout=30)
        override = root / "override.yaml"
        envfile = root / "runtime.env"
        guest_script = root / "guest.py"
        with lease.track_creations("override.yaml", "runtime.env", "guest.py"):
            override.write_text("services:\n  audiobookshelf:\n    ports:\n      - '127.0.0.1:18080:80'\n", encoding="utf-8")
            envfile.write_text("CONFIG_PATH=/var/lib/wildstone/config\nMETADATA_PATH=/var/lib/wildstone/metadata\nAUDIOBOOKS_PATH=/var/lib/wildstone/audiobooks\nPODCASTS_PATH=/var/lib/wildstone/podcasts\n", encoding="utf-8")
            guest_script.write_text(GUEST_SCRIPT, encoding="utf-8"); os.chmod(guest_script, 0o700)
        for source in (PROJECT_SOURCE, override, envfile, fixture, guest_script):
            scp(source, "/home/wildstone/" + source.name, key, port)
        setup = (
            "set -eu; sudo install -d -m 0700 -o wildstone -g wildstone /var/lib/wildstone/docker-config; "
            "printf '{}\\n' | sudo tee /var/lib/wildstone/docker-config/config.json >/dev/null; "
            "sudo install -d -m 0750 -o 1000 -g 1000 /var/lib/wildstone/{config,metadata,audiobooks,podcasts}; "
            "sudo install -d -m 0750 -o 1000 -g 1000 '/var/lib/wildstone/audiobooks/Qualification Book'; "
            "sudo install -m 0640 -o 1000 -g 1000 /home/wildstone/fixture.mp3 '/var/lib/wildstone/audiobooks/Qualification Book/fixture.mp3'; "
            "sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock network create wildstone-routing >/dev/null; "
            "sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock compose -p audiobookshelf --env-file /home/wildstone/runtime.env -f /home/wildstone/compose.yaml -f /home/wildstone/override.yaml up -d"
        )
        stage = "Compose startup"
        run((*ssh_base(key, port), setup), timeout=600)
        stage = "API seed"
        try:
            seeded = json.loads(run((*ssh_base(key, port), "sudo python3 /home/wildstone/guest.py seed"), timeout=360))
        except RebootError as error:
            observed_stage = run((*ssh_base(key, port), "sudo cat /var/lib/wildstone/api-stage"), timeout=20).decode("ascii", "strict").strip()
            if observed_stage not in {"initialization", "ready", "login", "libraries", "library-create", "scan", "playback", "progress", "users"}:
                observed_stage = "unknown"
            raise RebootError("API seed " + observed_stage + " refused") from error
        before = run((*ssh_base(key, port), "cat /proc/sys/kernel/random/boot_id"), timeout=20).decode("ascii").strip()
        stage = "guest reboot"
        run((*ssh_base(key, port), "sudo systemctl reboot"), timeout=30, allowed=(0, 255))
        time.sleep(5)
        wait_ssh(key, port, timeout=600, process=process)
        after = run((*ssh_base(key, port), "cat /proc/sys/kernel/random/boot_id"), timeout=20).decode("ascii").strip()
        validate_boot_transition(before, after)
        verify_cmd = (
            "set -eu; i=0; until systemctl is-active --quiet docker && "
            "test \"$(sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock inspect -f '{{.State.Running}}' audiobookshelf-audiobookshelf-1 2>/dev/null)\" = true; "
            "do i=$((i+1)); test \"$i\" -lt 90; sleep 2; done; "
            "sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock inspect -f '{{.State.Running}} {{.HostConfig.RestartPolicy.Name}}' audiobookshelf-audiobookshelf-1 | grep -qx 'true unless-stopped'; "
            f"test \"$(sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock inspect -f '{{{{.Config.Image}}}}' audiobookshelf-audiobookshelf-1)\" = '{APPLICATION_IMAGE}'; "
            f"sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock image inspect -f '{{{{json .RepoDigests}}}}' '{APPLICATION_IMAGE}' | grep -Fq '\"{APPLICATION_IMAGE}\"'; "
            "test -z \"$(sudo docker --config /var/lib/wildstone/docker-config --host unix:///var/run/docker.sock ps -a --format '{{.Names}} {{.Image}}' | grep -i arcane || true)\"; "
            "sudo python3 /home/wildstone/guest.py verify"
        )
        stage = "post-reboot verification"
        restored = json.loads(run((*ssh_base(key, port), verify_cmd), timeout=360))
        if restored != seeded:
            raise RebootError("reboot state evidence refused")
        return {"result": "pass", "image": APPLICATION_IMAGE, "guest_boot_id_before": before,
                "guest_boot_id_after": after, "docker_auto_start": True, "compose_restart": "unless-stopped",
                "state": {key: restored[key] for key in ("users", "libraries", "items", "progress")},
                "arcane_started": False, "virtualization": "qemu-tcg", "cleanup": "pending"}
    except RebootError as error:
        if str(error).startswith("API seed "):
            raise
        raise RebootError(stage + " failed") from error
    finally:
        if process is not None:
            stop_qemu(process)
        lease.remove({"id_ed25519", "id_ed25519.pub", "known_hosts", "user-data", "meta-data", "seed.iso", "overlay.qcow2", "fixture.mp3",
                      "override.yaml", "runtime.env", "guest.py"})


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        return 2
    try:
        evidence = execute(); evidence["cleanup"] = "owned QEMU process group/overlay/seed/temp root absent"
        print(json.dumps(evidence, sort_keys=True, separators=(",", ":")))
        return 0
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        diagnostic = str(error) if isinstance(error, RebootError) else "operation failed"
        print(json.dumps({"result": "failed", "error": diagnostic + " [REDACTED]"}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
