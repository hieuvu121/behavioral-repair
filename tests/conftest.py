from __future__ import annotations

from pathlib import Path

import pytest

from brepair.dataset import DependencyUpdate

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def dep() -> DependencyUpdate:
    return DependencyUpdate(group_id="org.example", artifact_id="lib", previous_version="1.0", new_version="2.0",
                            update_type="major")


POM_BEFORE = """<?xml version="1.0"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>g</groupId><artifactId>a</artifactId><version>1</version>
  <properties><lib.version>2.0</lib.version></properties>
  <dependencies>
    <dependency><groupId>org.example</groupId><artifactId>lib</artifactId><version>${lib.version}</version></dependency>
    <dependency><groupId>junit</groupId><artifactId>junit</artifactId><version>4.13</version><scope>test</scope></dependency>
  </dependencies>
  <build><plugins>
    <plugin><groupId>org.apache.maven.plugins</groupId><artifactId>maven-surefire-plugin</artifactId><version>3.0.0</version></plugin>
  </plugins></build>
</project>
"""
