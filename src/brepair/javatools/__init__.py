"""Run the JavaParser change-fact extractor (javatools/ jar) in a native JDK container."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from brepair.env.docker_env import DockerEnv

ROOT = Path(__file__).resolve().parents[3]
JAR = ROOT / "javatools" / "target" / "javatools.jar"
IMAGE = "maven:3.9-eclipse-temurin-17"  # native arm64/amd64, used only for javatools


def build() -> Path:
    subprocess.run(["docker", "run", "--rm", "-v", f"{ROOT / 'javatools'}:/src", "-v", "brepair-m2:/root/.m2",
                    "-w", "/src", IMAGE, "mvn", "-q", "-B", "package", "-DskipTests"], check=True)
    return JAR


def change_facts(env: DockerEnv, files: dict[str, tuple[str | None, str | None]]) -> list[dict]:
    """files: rel path -> (before text, after text). Returns per-file method facts."""
    return _run(env, files, [])


def test_facts(env: DockerEnv, files: dict[str, tuple[str | None, str | None]]) -> list[dict]:
    """Test-strength facts per test file (test methods, disabling annotations, assertions; A29)."""
    return _run(env, files, ["--tests"])


def _run(env: DockerEnv, files: dict[str, tuple[str | None, str | None]], mode: list[str]) -> list[dict]:
    if not files:
        return []
    if not JAR.exists():
        build()
    with tempfile.TemporaryDirectory(prefix="brepair-jt-") as tmp:
        t = Path(tmp)
        (t / "files.txt").write_text("\n".join(files) + "\n")
        for rel, (before, after) in files.items():
            for side, text in (("before", before), ("after", after)):
                if text is not None:
                    p = t / side / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(text)
        shutil.copy(JAR, t / "javatools.jar")
        env.client.containers.run(IMAGE, ["java", "-jar", "/data/javatools.jar", *mode, "/data", "/data/out.json"],
                                  volumes={str(t): {"bind": "/data", "mode": "rw"}}, remove=True,
                                  network_mode="none")
        return json.loads((t / "out.json").read_text())
