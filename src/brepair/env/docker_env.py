"""Docker runner for BUMP images: pull on demand (bounded local cache), keep-alive containers, exec with timeout."""

from __future__ import annotations

import io
import json
import os
import shlex
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import docker
from docker.errors import APIError, ImageNotFound, NotFound
from loguru import logger
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from brepair.config import EnvConfig
from brepair.store import now_iso, read_json, write_json

BUMP_REPO = "ghcr.io/chains-project/breaking-updates"


@dataclass
class ExecResult:
    exit_code: int
    output: str
    seconds: float
    timed_out: bool


def _client() -> docker.DockerClient:
    try:
        c = docker.from_env()
        c.ping()
        return c
    except Exception:
        sock = Path.home() / ".docker" / "run" / "docker.sock"  # Docker Desktop on macOS
        c = docker.DockerClient(base_url=f"unix://{sock}")
        c.ping()
        return c


class DockerEnv:
    def __init__(self, cfg: EnvConfig, cache_root: Path):
        self.cfg = cfg
        self.client = _client()
        self.registry_path = Path(cache_root) / "images.json"  # last-used times of BUMP images we pulled
        self.protected: set[str] = set()

    # ------------------------------------------------------------------ images
    def _registry(self) -> dict:
        return read_json(self.registry_path, {}) or {}

    def _touch(self, ref: str) -> None:
        reg = self._registry()
        reg[ref] = now_iso()
        write_json(self.registry_path, reg)

    def local_bump_images(self) -> list[str]:
        refs = []
        for img in self.client.images.list(name=BUMP_REPO):
            refs += [t for t in img.tags if t.startswith(BUMP_REPO)]
        return refs

    def _make_room(self, needed: int = 1) -> None:
        local = self.local_bump_images()
        excess = len(local) + needed - self.cfg.max_local_images
        if excess <= 0:
            return
        reg = self._registry()
        candidates = sorted((r for r in local if r not in self.protected), key=lambda r: reg.get(r, ""))
        for ref in candidates[:excess]:
            logger.info(f"image cap {self.cfg.max_local_images}: removing {ref}")
            self.remove_image(ref)

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=5, max=60),
           retry=retry_if_exception_type(APIError), reraise=True)
    def ensure_image(self, ref: str) -> dict:
        t0 = time.time()
        try:
            img = self.client.images.get(ref)
            pulled = False
        except ImageNotFound:
            self._make_room(1)
            repo, tag = ref.rsplit(":", 1)
            logger.info(f"pulling {ref}")
            img = self.client.images.pull(repo, tag=tag, platform=self.cfg.platform)
            pulled = True
        self._touch(ref)
        attrs = img.attrs
        return {
            "ref": ref, "id": img.id, "digest": (attrs.get("RepoDigests") or [None])[0],
            "architecture": attrs.get("Architecture"), "size_bytes": attrs.get("Size"),
            "workdir": attrs["Config"].get("WorkingDir"), "pulled": pulled, "pull_seconds": round(time.time() - t0, 1),
        }

    def remove_image(self, ref: str) -> None:
        try:
            self.client.images.remove(ref, force=True)
        except (ImageNotFound, NotFound):
            pass
        except APIError as e:  # in use by a running container etc.
            logger.warning(f"could not remove {ref}: {e}")
            return
        reg = self._registry()
        reg.pop(ref, None)
        write_json(self.registry_path, reg)

    # ------------------------------------------------------------------ containers
    def start(self, image: str, name: str | None = None):
        c = self.client.containers.run(
            image, command=["tail", "-f", "/dev/null"], detach=True, platform=self.cfg.platform,
            network_mode=self.cfg.network, nano_cpus=int(self.cfg.cpus * 1e9),
            mem_limit=f"{int(self.cfg.memory_gb * 1024)}m", name=name, labels={"brepair": "1"},
        )
        return c

    def stop(self, container) -> None:
        try:
            container.remove(force=True)
        except Exception as e:
            logger.warning(f"container remove failed: {e}")

    def exec(self, container, cmd: str, timeout_s: int, log_path: Path | None = None,
             workdir: str | None = None, env: dict | None = None) -> ExecResult:
        wrapped = f"timeout -s KILL {int(timeout_s)} sh -c {shlex.quote(cmd)}"
        t0 = time.time()
        code, out = container.exec_run(["sh", "-c", wrapped], workdir=workdir, environment=env)
        secs = time.time() - t0
        text = (out or b"").decode("utf-8", errors="replace")
        timed_out = code in (137, 143) and secs >= timeout_s - 2
        if log_path:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            header = f"$ {cmd}\n# exit={code} seconds={secs:.1f} timed_out={timed_out}\n"
            log_path.write_text(header + text)
        return ExecResult(code, text, secs, timed_out)

    # ------------------------------------------------------------------ files
    def export_dir(self, container, path: str, dest: Path) -> Path:
        """Copy a directory out of the container into dest/ (contents of `path` end up directly in dest)."""
        dest.mkdir(parents=True, exist_ok=True)
        stream, stat = container.get_archive(path)
        with tempfile.TemporaryFile() as tmp:
            for chunk in stream:
                tmp.write(chunk)
            tmp.seek(0)
            with tarfile.open(fileobj=tmp) as tar:
                top = stat["name"]
                members = []
                for m in tar.getmembers():
                    if m.name == top:
                        continue
                    if not m.name.startswith(top + "/"):
                        continue
                    m.name = m.name[len(top) + 1:]
                    members.append(m)
                tar.extractall(dest, members=members, filter="data")
        return dest

    def export_file(self, container, path: str, dest: Path) -> Path | None:
        try:
            stream, _ = container.get_archive(path)
        except NotFound:
            return None
        buf = io.BytesIO(b"".join(stream))
        with tarfile.open(fileobj=buf) as tar:
            m = tar.getmembers()[0]
            f = tar.extractfile(m)
            if f is None:
                return None
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(f.read())
        return dest

    def put_dir(self, container, src: Path, dest_path: str, exclude_dirs: tuple[str, ...] = (".git",)) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for root, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs if d not in exclude_dirs]
                for fn in files:
                    full = Path(root) / fn
                    tar.add(full, arcname=str(full.relative_to(src)), recursive=False)
        buf.seek(0)
        container.put_archive(dest_path, buf.getvalue())

    def put_file(self, container, data: bytes, dest_dir: str, name: str) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        container.put_archive(dest_dir, buf.getvalue())

    def reset_dir(self, container, path: str) -> None:
        self.exec(container, f"mkdir -p {shlex.quote(path)} && find {shlex.quote(path)} -mindepth 1 -maxdepth 1 -exec rm -rf {{}} +",
                  timeout_s=self.cfg.timeouts_s.get("tool", 120))

    def cleanup_containers(self) -> int:
        n = 0
        for c in self.client.containers.list(all=True, filters={"label": "brepair=1"}):
            self.stop(c)
            n += 1
        return n


def image_info_json(info: dict) -> str:
    return json.dumps(info, indent=2)
