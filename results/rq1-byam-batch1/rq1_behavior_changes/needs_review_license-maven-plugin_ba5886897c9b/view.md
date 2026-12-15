# license-maven-plugin — 28be199c82
`org.apache.maven.shared:maven-dependency-tree` 2.2 → 3.1.0 (major)

- **Outcome:** plausible  (iterations: None, tests: 340, flaky: False, invalid rules: none)
- **Methods with compile errors (breaking):** MavenProjectLicenses#getDependencies()

## Agent rationale per iteration
1. imported from Byam (Reyes et al., EMSE 2026, doi:10.1007/s10664-026-10835-1): 1 record(s) (baseline_buggy_line/o3-mini-2025-01-31)

## Repair vs pre/breaking (client code)
```diff
diff --git a/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java b/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
index f6851ed..8e1e40c 100755
--- a/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
+++ b/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
@@ -157,7 +157,9 @@ public class MavenProjectLicenses implements LicenseMap, LicenseMessage {
     getLog().debug(String.format("Building dependency graphs for %d projects", getProjects().size()));
     getProjects().parallelStream().forEach(project -> {
       try {
-        dependencies.addAll(getGraph().buildDependencyGraph(project, getFilter()).getChildren());
+        DefaultProjectBuildingRequest request = new DefaultProjectBuildingRequest(getBuildingRequest());
+        request.setProject(project);
+        dependencies.addAll(getGraph().buildDependencyGraph(request, getFilter()).getChildren());
       } catch (DependencyGraphBuilderException ex) {
         getLog().warn(
             String.format("Could not get children from project %s, it's dependencies will not be checked!",
```

## Developer fix
file overlap: ['license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java']; added-lines Jaccard 0.0; removed-lines Jaccard 1.0; identical: False
- matches developer fix at method level: **False** (flags: different_api_replacement)
- same methods: license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java::MavenProjectLicenses#getDependencies()
- missing in repair: none
- extra in repair: none
- API change in `license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java::MavenProjectLicenses#getDependencies()`: repair +['getBuildingRequest', 'setProject'] -[]; dev fix +['getBuildingRequest'] -[] (same: False)
```diff
diff --git a/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java b/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
index f6851ed..1cccad1 100755
--- a/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
+++ b/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
@@ -157,7 +157,7 @@ public class MavenProjectLicenses implements LicenseMap, LicenseMessage {
     getLog().debug(String.format("Building dependency graphs for %d projects", getProjects().size()));
     getProjects().parallelStream().forEach(project -> {
       try {
-        dependencies.addAll(getGraph().buildDependencyGraph(project, getFilter()).getChildren());
+        dependencies.addAll(getGraph().buildDependencyGraph(getBuildingRequest(), getFilter()).getChildren());
       } catch (DependencyGraphBuilderException ex) {
         getLog().warn(
             String.format("Could not get children from project %s, it's dependencies will not be checked!",
```

## Heuristic pre-labels (to confirm)
- none
