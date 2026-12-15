# pdb — 0305beafde
`mysql:mysql-connector-java` 5.1.49 → 8.0.28 (major)

- **Outcome:** plausible  (iterations: None, tests: 291, flaky: False, invalid rules: none)
- **Methods with compile errors (breaking):** MySqlQueryExceptionHandler#isTimeoutException(SQLException)

## Agent rationale per iteration
1. imported from Byam (Reyes et al., EMSE 2026, doi:10.1007/s10664-026-10835-1): 1 record(s) (baseline_buggy_line/gpt-4o-mini)

## Repair vs pre/breaking (client code)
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

## Developer fix
file overlap: ['src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java']; added-lines Jaccard 0.0; removed-lines Jaccard 0.5; identical: False
- matches developer fix at method level: **False** (flags: extra_methods, different_imports)
- same methods: none
- missing in repair: none
- extra in repair: src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java::MySqlQueryExceptionHandler#isTimeoutException(SQLException)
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

## Heuristic pre-labels (to confirm)
- **RETURN_VALUE_CHANGE** `MySqlQueryExceptionHandler#isTimeoutException(SQLException)` — returns ['exception instanceof MySQLTimeoutException || super.isTimeoutException(exception)'] -> ['exception.getCause() instanceof com.mysql.cj.jdbc.exceptions.CommunicationsException || super.isTimeoutException(exception)']
