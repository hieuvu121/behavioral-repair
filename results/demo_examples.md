# Demo examples: Byam repairs that compile but change behavior

Generated 2026-12-16 from the result files of the behavioral-repair framework. All code blocks are copied from those files.

**Evidence tags:** **[measured]** = we ran or computed it; **[Byam data]** = taken from Byam's published records/logs (Reyes et al., EMSE 2026), not reproduced by us; **[inferred]** = reasoning from code or bytecode, not run.

## 1. pdb: wrong exception classification (tests pass)

- **Project / sample:** feedzai/pdb, BUMP sample `0305beafdecb0b28f7c94264ed20cdc4e41ff067` (https://github.com/feedzai/pdb/pull/342)
- **Library update:** `mysql:mysql-connector-java` **5.1.49 → 8.0.28** (the class `com.mysql.jdbc.exceptions.MySQLTimeoutException` moved to `com.mysql.cj.jdbc.exceptions`)
- **Repair 2628c8255bb0:** Byam, model `gpt-4o-mini`, prompt `baseline_cot` (1 record)
- **Repair 9837410c226f:** Byam, model `gpt-4o-mini`, prompt `baseline_buggy_line` (1 record)
- Both compile and pass all 291 tests in our environment; tests cover **0** of the changed lines (MySQL tests need a database) **[measured]**.

### Pre-update code that maps driver exceptions
`src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java` (lines 17–48):
```java
package com.feedzai.commons.sql.abstraction.engine.impl.mysql;

import com.feedzai.commons.sql.abstraction.engine.handler.QueryExceptionHandler;

import com.mysql.jdbc.exceptions.MySQLTimeoutException;

import java.sql.SQLException;

/**
 * A specific implementation of {@link QueryExceptionHandler} for MySQL engine.
 *
 * @author José Fidalgo (jose.fidalgo@feedzai.com)
 * @since 2.5.1
 */
public class MySqlQueryExceptionHandler extends QueryExceptionHandler {

    /**
     * The MySQL error code that indicates a unique constraint violation.
     */
    private static final int UNIQUE_CONSTRAINT_VIOLATION_ERROR_CODE = 1062;

    @Override
    public boolean isTimeoutException(final SQLException exception) {
        return exception instanceof MySQLTimeoutException || super.isTimeoutException(exception);
    }

    @Override
    public boolean isUniqueConstraintViolationException(final SQLException exception) {
        return UNIQUE_CONSTRAINT_VIOLATION_ERROR_CODE == exception.getErrorCode()
                || super.isUniqueConstraintViolationException(exception);
    }
}
```
`src/main/java/com/feedzai/commons/sql/abstraction/engine/handler/QueryExceptionHandler.java` (lines 50–52 and 90–109):
```java
    public boolean isTimeoutException(final SQLException exception) {
        return exception instanceof SQLTimeoutException;
    }

    // ...

    public DatabaseEngineException handleException(final Exception exception,
                                                   final String message) throws DatabaseEngineException {
        if (exception instanceof SQLException) {
            final SQLException sqlException = (SQLException) exception;
            if (isTimeoutException(sqlException)) {
                throw new DatabaseEngineTimeoutException(message + " [timeout]", sqlException);
            }

            if (isRetryableException(sqlException)) {
                throw new DatabaseEngineRetryableException(message + " [retryable]", sqlException);
            }

            if (isUniqueConstraintViolationException(sqlException)) {
                throw new DatabaseEngineUniqueConstraintViolationException(message + " [unique_constraint_violation]", sqlException);
            }
        }

        throw new DatabaseEngineException(message, exception);
    }
}
```
Class hierarchy in the new driver, from `javap` on `mysql-connector-java-8.0.28.jar` **[measured]**:
```text
public class com.mysql.cj.jdbc.exceptions.MySQLTimeoutException extends java.sql.SQLTimeoutException
public class com.mysql.cj.jdbc.exceptions.CommunicationsException extends java.sql.SQLRecoverableException
```

### Developer fix
```diff
diff --git a/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java b/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
index 54de393..102bb22 100644
--- a/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
+++ b/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
@@ -18,7 +18,7 @@ package com.feedzai.commons.sql.abstraction.engine.impl.mysql;
 
 import com.feedzai.commons.sql.abstraction.engine.handler.QueryExceptionHandler;
 
-import com.mysql.jdbc.exceptions.MySQLTimeoutException;
+import com.mysql.cj.jdbc.exceptions.MySQLTimeoutException;
 
 import java.sql.SQLException;
```

### Repair 2628c8255bb0 (wrong)
```diff
diff --git a/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java b/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
index 54de393..2b0e713 100644
--- a/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
+++ b/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
@@ -18,9 +18,8 @@ package com.feedzai.commons.sql.abstraction.engine.impl.mysql;
 
 import com.feedzai.commons.sql.abstraction.engine.handler.QueryExceptionHandler;
 
-import com.mysql.jdbc.exceptions.MySQLTimeoutException;
-
 import java.sql.SQLException;
+import com.mysql.cj.jdbc.exceptions.CommunicationsException; // Updated import
 
 /**
  * A specific implementation of {@link QueryExceptionHandler} for MySQL engine.
@@ -37,7 +36,7 @@ public class MySqlQueryExceptionHandler extends QueryExceptionHandler {
 
     @Override
     public boolean isTimeoutException(final SQLException exception) {
-        return exception instanceof MySQLTimeoutException || super.isTimeoutException(exception);
+        return exception instanceof CommunicationsException || super.isTimeoutException(exception); // Updated exception type
     }
 
     @Override
```

### Repair 9837410c226f (wrong)
```diff
diff --git a/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java b/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
index 54de393..88f76e3 100644
--- a/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
+++ b/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
@@ -18,9 +18,8 @@ package com.feedzai.commons.sql.abstraction.engine.impl.mysql;
 
 import com.feedzai.commons.sql.abstraction.engine.handler.QueryExceptionHandler;
 
-import com.mysql.jdbc.exceptions.MySQLTimeoutException;
-
 import java.sql.SQLException;
+import java.util.concurrent.TimeUnit;
 
 /**
  * A specific implementation of {@link QueryExceptionHandler} for MySQL engine.
@@ -37,7 +36,8 @@ public class MySqlQueryExceptionHandler extends QueryExceptionHandler {
 
     @Override
     public boolean isTimeoutException(final SQLException exception) {
-        return exception instanceof MySQLTimeoutException || super.isTimeoutException(exception);
+        return exception.getCause() instanceof com.mysql.cj.jdbc.exceptions.CommunicationsException
+                || super.isTimeoutException(exception);
     }
 
     @Override
```

### Probe results [measured]
Each version of the handler was compiled against the real driver jar (pre version: 5.1.49; developer fix and repairs: 8.0.28) and `handleException(e, "query")` was called with the same 6 exceptions. Cells show the pdb exception thrown. Harness and script: `results/rq1-byam-batch1/rq1_behavior_changes/pdb_probe/`.

| Input | Pre version (5.1.49) | Developer fix (8.0.28) | Repair 2628c825 | Repair 9837410c |
|---|---|---|---|---|
| Connection refused / dropped (`CommunicationsException`) | DatabaseEngineException | DatabaseEngineException | **DatabaseEngineTimeoutException** | DatabaseEngineException |
| `new SQLException("Batch failed", <CommunicationsException>)` | DatabaseEngineException | DatabaseEngineException | DatabaseEngineException | **DatabaseEngineTimeoutException** |
| Query timeout (`MySQLTimeoutException`) | DatabaseEngineTimeoutException | DatabaseEngineTimeoutException | DatabaseEngineTimeoutException | DatabaseEngineTimeoutException |
| Deadlock, SQLState 40001 | DatabaseEngineRetryableException | DatabaseEngineRetryableException | DatabaseEngineRetryableException | DatabaseEngineRetryableException |
| Duplicate key, error code 1062 | DatabaseEngineUniqueConstraintViolationException | DatabaseEngineUniqueConstraintViolationException | DatabaseEngineUniqueConstraintViolationException | DatabaseEngineUniqueConstraintViolationException |
| Syntax error, SQLState 42000 | DatabaseEngineException | DatabaseEngineException | DatabaseEngineException | DatabaseEngineException |

The other 14 pdb repairs give the same result as the developer fix on all 6 inputs: **True** [measured]. Six inputs are not a proof of equivalence.

**What changes:** with 2628c825, a lost database connection is reported as a query timeout (`DatabaseEngineTimeoutException`, message `query [timeout]`) instead of a generic `DatabaseEngineException`; 9837410c does the same when the connection failure is the cause of another `SQLException`. Whether pdb's own call paths produce that wrapping was not checked [inferred].

## 2. logback repair 84cb01ef

- **Sample:** `07fad972bb884e9fa6143b4f870d08305811607d` (pay-adminusers)
- **Library update:** `ch.qos.logback:logback-classic` **1.2.11 → 1.4.1**, i.e. the **1.4.1** sample
- **Byam model / prompt:** `o3-mini-2025-01-31` / `baseline_api_diff_cot_buggy`
- Paper outcome `TEST_FAILURE`; ours `test_fail` with 8 failing tests; test edits classed `adapted` (A29) [measured]

## 3. license-maven-plugin: what the building request holds

- **Sample:** `28be199c825d419957bc753a9519e8e9ecc6a08e` (https://github.com/mathieucarbou/license-maven-plugin/pull/277)
- **Library update:** `org.apache.maven.shared:maven-dependency-tree` **2.2 → 3.1.0** (`buildDependencyGraph(MavenProject, …)` was replaced by `buildDependencyGraph(ProjectBuildingRequest, …)`)
- **Repair 42cb5c1d3a1d:** `gemini-2.0-flash-001/baseline_buggy_line`; **repair ba5886897c9b:** `o3-mini-2025-01-31/baseline_buggy_line`
- Both pass all 340 tests; tests cover **0** of the 3 changed lines [measured].

### Where the request comes from
`LicenseCheckMojo.java` (line 86), the only caller:
```java
      final LicenseMap licenseMap = new MavenProjectLicenses(session, project, dependencyGraphBuilder, projectBuilder, dependencyScopes, getLog());
```
`dependencies/MavenProjectLicenses.java` (lines 89–103, 228–234):
```java
  public MavenProjectLicenses(final MavenSession session, MavenProject project, final DependencyGraphBuilder graph,
                              final ProjectBuilder projectBuilder, final List<String> scopes, final Log log) {
    this(Collections.singleton(project), graph, projectBuilder, getBuildingRequestWithDefaults(session),
        new CumulativeScopeArtifactFilter(scopes), log);
  }

  private static ProjectBuildingRequest getBuildingRequestWithDefaults(final MavenSession session) {
    ProjectBuildingRequest request;
    if (session == null) {
      request = new DefaultProjectBuildingRequest();
    } else {
      request = session.getProjectBuildingRequest();
    }
    return request;
  }

  // ...

  private ProjectBuildingRequest getBuildingRequest() {
    return buildingRequest;
  }

  protected void setBuildingRequest(final ProjectBuildingRequest buildingRequest) {
    this.buildingRequest = Optional.ofNullable(buildingRequest).orElse(new DefaultProjectBuildingRequest());
  }
```
`dependencies/MavenProjectLicenses.java` (lines 150–167), the changed method before the update:
```java
   */
  private Set<Artifact> getDependencies() {
    final Set<Artifact> artifacts = new HashSet<Artifact>();
    final Set<DependencyNode> dependencies = new HashSet<DependencyNode>();

    // build the set of maven dependencies for each module in the reactor (might
    // only be the single one) and all its transitives
    getLog().debug(String.format("Building dependency graphs for %d projects", getProjects().size()));
    getProjects().parallelStream().forEach(project -> {
      try {
        dependencies.addAll(getGraph().buildDependencyGraph(project, getFilter()).getChildren());
      } catch (DependencyGraphBuilderException ex) {
        getLog().warn(
            String.format("Could not get children from project %s, it's dependencies will not be checked!",
                project.getId()));
      }
    });
```

### Findings
1. **Which project the request holds.** `getBuildingRequest()` returns `session.getProjectBuildingRequest()`. In maven-core 3.9.14 the only call that sets a project on a `ProjectBuildingRequest` is inside the copy constructor of `DefaultProjectBuildingRequest`; `MavenSession.getProjectBuildingRequest()` returns the execution request's building request with only the repository session set [measured: bytecode search of maven-core-3.9.14.jar]. So the request most likely holds **no project (null)** when the mojo runs [inferred; other Maven versions not checked].
2. **What maven-dependency-tree 3.1.0 does with it.** `Maven31DependencyGraphBuilder.buildDependencyGraph(ProjectBuildingRequest, ArtifactFilter)` reads `buildingRequest.getProject()`, passes it to `DependencyResolutionRequest.setMavenProject(...)` and later calls `project.getArtifact()` [measured: bytecode]. With a null project this would throw a `NullPointerException`, which the plugin's `catch (DependencyGraphBuilderException ex)` does not catch [inferred, not run]. If so, the **developer fix fails at runtime when `dependencyEnforce` is on**, while both repairs set the project and avoid it.
3. **Same graph for every module?** Through the mojo, `getProjects()` is `Collections.singleton(project)`: one module per plugin execution, so the question does not arise there [measured: code]. Only a caller of the first constructor with several projects would get the same request, and therefore the same project (or null), for every module with the developer fix [inferred].
4. **Race probe for 42cb5c1d: not done.** 42cb5c1d mutates the shared request inside `parallelStream()`, but with the mojo's single project no race can happen; a race needs several projects passed to the first constructor [inferred]. Both repairs therefore look correct for the plugin's real use, and possibly more correct than the developer fix. Labels stay `needs_review`.

### Developer fix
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
### Repair 42cb5c1d3a1d
```diff
diff --git a/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java b/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
index f6851ed..e223d4e 100755
--- a/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
+++ b/license-maven-plugin/src/main/java/com/mycila/maven/plugin/license/dependencies/MavenProjectLicenses.java
@@ -157,7 +157,9 @@ public class MavenProjectLicenses implements LicenseMap, LicenseMessage {
     getLog().debug(String.format("Building dependency graphs for %d projects", getProjects().size()));
     getProjects().parallelStream().forEach(project -> {
       try {
-        dependencies.addAll(getGraph().buildDependencyGraph(project, getFilter()).getChildren());
+        ProjectBuildingRequest buildingRequest = getBuildingRequest();
+        buildingRequest.setProject(project);
+        dependencies.addAll(getGraph().buildDependencyGraph(buildingRequest, getFilter()).getChildren());
       } catch (DependencyGraphBuilderException ex) {
         getLog().warn(
             String.format("Could not get children from project %s, it's dependencies will not be checked!",
```
### Repair ba5886897c9b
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

## 4. Replacement for the logback case

### Candidates

| # | Case | One line | Tests |
|---|---|---|---|
| a | guice `979d6237`, struts2-core 2.3.37 → 2.5.30; repairs 1421a67e (gpt-4o-mini / baseline_buggy_line) and b29085f1 (qwen2.5-32b / baseline_buggy_line) | Test-only repairs comment out the Struts filter `bind(...)`/`filter(...)` setup in `Struts2FactoryTest`, so the test no longer checks that the Struts 2.5 filter can be bound by Guice; A29 missed it (no assertion removed) | pass [measured] |
| b | **jclouds `b2edf635`, snakeyaml 1.32 → 2.0** | 3 Byam repairs drop the YAML root type `Config.class` (and in one case the type descriptions); 15 other repairs of the same sample keep it and pass | 15 of 31 `byon` tests fail [Byam data] |
| c | billy `f6659d75`, snakeyaml 2.0 → 2.1 | 21 Byam repairs fail tests, 8 of the same sample pass; cause not yet analysed | fail [Byam data] |

**Best: (b) jclouds.** No batch-1 case outside pdb and license-maven-plugin changes production behavior while passing the tests; (a) passes but changes only test code, so there is no production input/output difference to show. (b) is a clean case of the failure coming from the repair's own logic: the dependency update is the same for all 18 repairs, and 15 of them pass.

### jclouds in detail

- **Library update:** `org.yaml:snakeyaml` **1.32 → 2.0** (major); BUMP sample `b2edf635da83fd076262a41751c6f773c17f3b76` (https://github.com/apache/jclouds/pull/169). With snakeyaml 2.0 the one-argument `Constructor` takes a `LoaderOptions`, so `new Constructor(Config.class)` no longer compiles: breaking-build errors `83: incompatible types: java.lang.Class<...Config> cannot be converted to org.yaml.snakeyaml.LoaderOptions` and the same at `YamlNode.java:114` [Byam data]. The type-keeping replacement is `Constructor(Class, LoaderOptions)`. No developer fix in BUMP.
- **Wrong repair:** Byam, `gpt-4o-mini` / `baseline_buggy_line_api_diff`. **Correct repair shown:** `deepseek-deepseek-chat` / `baseline` (same change as 5 other model/prompt combinations).

**Original code** (`apis/byon/src/main/java/org/jclouds/byon/functions/NodesFromYamlStream.java`, lines 76–100):
```java
   public static class Config {
      public List<YamlNode> nodes;
   }

   @Override
   public LoadingCache<String, Node> apply(ByteSource source) {

      Constructor constructor = new Constructor(Config.class);

      TypeDescription nodeDesc = new TypeDescription(YamlNode.class);
      nodeDesc.putListPropertyType("tags", String.class);
      constructor.addTypeDescription(nodeDesc);

      TypeDescription configDesc = new TypeDescription(Config.class);
      configDesc.putListPropertyType("nodes", YamlNode.class);
      constructor.addTypeDescription(configDesc);
      Yaml yaml = new Yaml(constructor);
      Config config;
      InputStream in = null;
      try {
         in = source.openStream();
         config = (Config) yaml.load(in);
      } catch (IOException ioe) {
         throw propagate(ioe);
      } finally {
```
(`apis/byon/src/main/java/org/jclouds/byon/domain/YamlNode.java`, lines 108–116):
```java
      public YamlNode apply(ByteSource byteSource) {
         if (byteSource == null)
            return null;
         InputStream in = null;
         try {
            in = byteSource.openStream();
            return (YamlNode) new Yaml(new Constructor(YamlNode.class)).load(in);
         } catch (IOException ioe) {
            throw Throwables.propagate(ioe);
```
**Wrong repair** (unified diff of Byam's `original/` vs `updated/` files):
```diff
--- a/apis/byon/src/main/java/org/jclouds/byon/functions/NodesFromYamlStream.java
+++ b/apis/byon/src/main/java/org/jclouds/byon/functions/NodesFromYamlStream.java
@@ -1,19 +1,3 @@
-/*
- * Licensed to the Apache Software Foundation (ASF) under one or more
- * contributor license agreements.  See the NOTICE file distributed with
- * this work for additional information regarding copyright ownership.
- * The ASF licenses this file to You under the Apache License, Version 2.0
- * (the "License"); you may not use this file except in compliance with
- * the License.  You may obtain a copy of the License at
- *
- *     http://www.apache.org/licenses/LICENSE-2.0
- *
- * Unless required by applicable law or agreed to in writing, software
- * distributed under the License is distributed on an "AS IS" BASIS,
- * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
- * See the License for the specific language governing permissions and
- * limitations under the License.
- */
 package org.jclouds.byon.functions;
 
 import static com.google.common.base.Preconditions.checkState;
@@ -29,9 +13,9 @@
 
 import org.jclouds.byon.Node;
 import org.jclouds.byon.domain.YamlNode;
-import org.yaml.snakeyaml.TypeDescription;
 import org.yaml.snakeyaml.Yaml;
 import org.yaml.snakeyaml.constructor.Constructor;
+import org.yaml.snakeyaml.LoaderOptions;
 
 import com.google.common.base.Function;
 import com.google.common.base.Functions;
@@ -42,37 +26,9 @@
 import com.google.common.collect.Maps;
 import com.google.common.io.ByteSource;
 
-/**
- * Parses the following syntax.
- * 
- * <pre>
- * nodes:
- *     - id: cluster-1:
- *       name: cluster-1
- *       description: xyz
- *       hostname: cluster-1.mydomain.com
- *       location_id: virginia
- *       os_arch: x86
- *       os_family: linux
- *       os_description: redhat
- *       os_version: 5.3
- *       group: hadoop
- *       tags:
- *           - vanilla
- *       username: kelvin
- *       credential: password_or_rsa
- *         or
- *       credential_url: password_or_rsa_file ex. resource:///id_rsa will get the classpath /id_rsa; file://path/to/id_rsa
- *       sudo_password: password
- * </pre>
- */
 @Singleton
 public class NodesFromYamlStream implements Function<ByteSource, LoadingCache<String, Node>> {
 
-   /**
-    * Type-safe config class for YAML
-    * 
-    */
    public static class Config {
       public List<YamlNode> nodes;
    }
@@ -80,15 +36,9 @@
    @Override
    public LoadingCache<String, Node> apply(ByteSource source) {
 
-      Constructor constructor = new Constructor(Config.class);
+      LoaderOptions loaderOptions = new LoaderOptions();
+      Constructor constructor = new Constructor(loaderOptions);
 
-      TypeDescription nodeDesc = new TypeDescription(YamlNode.class);
-      nodeDesc.putListPropertyType("tags", String.class);
-      constructor.addTypeDescription(nodeDesc);
-
-      TypeDescription configDesc = new TypeDescription(Config.class);
-      configDesc.putListPropertyType("nodes", YamlNode.class);
-      constructor.addTypeDescription(configDesc);
       Yaml yaml = new Yaml(constructor);
       Config config;
       InputStream in = null;
@@ -114,4 +64,4 @@
          cache.getUnchecked(node);
       return cache;
    }
-}
+}
\ No newline at end of file
--- a/apis/byon/src/main/java/org/jclouds/byon/domain/YamlNode.java
+++ b/apis/byon/src/main/java/org/jclouds/byon/domain/YamlNode.java
@@ -1,19 +1,3 @@
-/*
- * Licensed to the Apache Software Foundation (ASF) under one or more
- * contributor license agreements.  See the NOTICE file distributed with
- * this work for additional information regarding copyright ownership.
- * The ASF licenses this file to You under the Apache License, Version 2.0
- * (the "License"); you may not use this file except in compliance with
- * the License.  You may obtain a copy of the License at
- *
- *     http://www.apache.org/licenses/LICENSE-2.0
- *
- * Unless required by applicable law or agreed to in writing, software
- * distributed under the License is distributed on an "AS IS" BASIS,
- * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
- * See the License for the specific language governing permissions and
- * limitations under the License.
- */
 package org.jclouds.byon.domain;
 
 import java.io.IOException;
@@ -38,33 +22,6 @@
 import com.google.common.collect.ImmutableMap.Builder;
 import com.google.common.io.ByteSource;
 
-/**
- * Serializes to the following
- * 
- * <pre>
- *       id: cluster-1
- *       name: cluster-1
- *       description: xyz
- *       hostname: cluster-1.mydomain.com
- *       location_id: virginia
- *       os_arch: x86
- *       os_family: linux
- *       os_description: redhat
- *       os_version: 5.3
- *       os_64bit: 5.3
- *       login_port: 2022
- *       group: hadoop
- *       tags:
- *           - vanilla
- *       metadata:
- *           key1: val1
- *       username: kelvin
- *       credential: password_or_rsa
- *         or
- *       credential_url: password_or_rsa_file ex. resource:///id_rsa will get the classpath /id_rsa; file://path/to/id_rsa
- *       sudo_password: password
- * </pre>
- */
 public class YamlNode {
    public String id;
    public String name;
@@ -86,7 +43,6 @@
    public String sudo_password;
 
    public static final Function<YamlNode, Node> toNode = new Function<YamlNode, Node>() {
-      @Override
       public Node apply(YamlNode arg0) {
          if (arg0 == null)
             return null;
@@ -104,14 +60,13 @@
    }
 
    public static final Function<ByteSource, YamlNode> byteSourceToYamlNode = new Function<ByteSource, YamlNode>() {
-      @Override
       public YamlNode apply(ByteSource byteSource) {
          if (byteSource == null)
             return null;
          InputStream in = null;
          try {
             in = byteSource.openStream();
-            return (YamlNode) new Yaml(new Constructor(YamlNode.class)).load(in);
+            return (YamlNode) new Yaml().load(in);
          } catch (IOException ioe) {
             throw Throwables.propagate(ioe);
          } finally {
@@ -125,7 +80,6 @@
    }
 
    public static final Function<YamlNode, ByteSource> yamlNodeToByteSource = new Function<YamlNode, ByteSource>() {
-      @Override
       public ByteSource apply(YamlNode in) {
          if (in == null)
             return null;
@@ -181,7 +135,6 @@
    }
 
    public static final Function<Node, YamlNode> nodeToYamlNode = new Function<Node, YamlNode>() {
-      @Override
       public YamlNode apply(Node arg0) {
          if (arg0 == null)
             return null;
@@ -208,4 +161,4 @@
       }
    };
 
-}
+}
\ No newline at end of file
```
**What it should have done** (correct repair, same source):
```diff
--- a/apis/byon/src/main/java/org/jclouds/byon/functions/NodesFromYamlStream.java
+++ b/apis/byon/src/main/java/org/jclouds/byon/functions/NodesFromYamlStream.java
@@ -32,6 +32,7 @@
 import org.yaml.snakeyaml.TypeDescription;
 import org.yaml.snakeyaml.Yaml;
 import org.yaml.snakeyaml.constructor.Constructor;
+import org.yaml.snakeyaml.LoaderOptions;
 
 import com.google.common.base.Function;
 import com.google.common.base.Functions;
@@ -80,7 +81,8 @@
    @Override
    public LoadingCache<String, Node> apply(ByteSource source) {
 
-      Constructor constructor = new Constructor(Config.class);
+      LoaderOptions loaderOptions = new LoaderOptions();
+      Constructor constructor = new Constructor(Config.class, loaderOptions);
 
       TypeDescription nodeDesc = new TypeDescription(YamlNode.class);
       nodeDesc.putListPropertyType("tags", String.class);
@@ -114,4 +116,4 @@
          cache.getUnchecked(node);
       return cache;
    }
-}
+}
\ No newline at end of file
--- a/apis/byon/src/main/java/org/jclouds/byon/domain/YamlNode.java
+++ b/apis/byon/src/main/java/org/jclouds/byon/domain/YamlNode.java
@@ -27,6 +27,7 @@
 import org.yaml.snakeyaml.DumperOptions;
 import org.yaml.snakeyaml.Yaml;
 import org.yaml.snakeyaml.constructor.Constructor;
+import org.yaml.snakeyaml.LoaderOptions;
 
 import com.google.common.base.Charsets;
 import com.google.common.base.Function;
@@ -111,7 +112,8 @@
          InputStream in = null;
          try {
             in = byteSource.openStream();
-            return (YamlNode) new Yaml(new Constructor(YamlNode.class)).load(in);
+            LoaderOptions loaderOptions = new LoaderOptions();
+            return (YamlNode) new Yaml(new Constructor(YamlNode.class, loaderOptions)).load(in);
          } catch (IOException ioe) {
             throw Throwables.propagate(ioe);
          } finally {
@@ -208,4 +210,4 @@
       }
    };
 
-}
+}
\ No newline at end of file
```
**Behavior difference.** Input: a BYON nodes file in the format documented in the class Javadoc (`NodesFromYamlStream.java`, lines 45–68, verbatim):
```java
/**
 * Parses the following syntax.
 * 
 * <pre>
 * nodes:
 *     - id: cluster-1:
 *       name: cluster-1
 *       description: xyz
 *       hostname: cluster-1.mydomain.com
 *       location_id: virginia
 *       os_arch: x86
 *       os_family: linux
 *       os_description: redhat
 *       os_version: 5.3
 *       group: hadoop
 *       tags:
 *           - vanilla
 *       username: kelvin
 *       credential: password_or_rsa
 *         or
 *       credential_url: password_or_rsa_file ex. resource:///id_rsa will get the classpath /id_rsa; file://path/to/id_rsa
 *       sudo_password: password
 * </pre>
 */
```
- Old (and correct repair): parsed into `Config` with a `List<YamlNode>`; `apply` returns a cache of the nodes. (15 Byam repairs with this approach report BUILD_SUCCESS [Byam data].)
- Wrong repair: `new Constructor(loaderOptions)` has no root type, so snakeyaml builds a `LinkedHashMap`; the unchanged cast `(Config) yaml.load(in)` then throws `ClassCastException`, and `YamlNode.fromYaml` (`(YamlNode) new Yaml().load(in)`) fails the same way [inferred]. Without the type descriptions, `tags` and `nodes` would also not be typed [inferred].
- Byam's log for this repair: `byon` module, `Tests run: 31, Failures: 15`, including `NodesFromYamlTest.testNodesParse`, `testNodesParseLocation`, `testNodesParseWhenCredentialInUrl`, `NodesParsedFromSupplierTest.testMustParseSomething`, three `BYONComputeServiceTest` tests and the `YamlNodeStoreModuleTest` tests [Byam data].

**Why the tests caught it:** the `byon` tests parse YAML fixtures through exactly the changed methods, so the changed lines run. That is the contrast with pdb and license-maven-plugin, where the changed lines are never executed by any test [inferred from the test names; coverage not measured for jclouds].

**Our reproduction: running** (pre version, wrong repair, correct repair and unrepaired build of the `byon` module, offline in the BUMP images). Until it finishes, every jclouds test result above is [Byam data].

