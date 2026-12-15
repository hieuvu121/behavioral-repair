# behavior_change: pdb 2628c8255bb0

- dependency: mysql:mysql-connector-java 5.1.49 -> 8.0.28
- records: 1 (gpt-4o-mini/baseline_cot)
- error type: EXCEPTION_CLASSIFICATION: wrong exception type thrown
- Replaces MySQLTimeoutException with CommunicationsException in isTimeoutException. CommunicationsException is a connection failure (java.sql.SQLRecoverableException, SQLState 08S01), not a timeout, so lost connections are reported as query timeouts. Changed lines not covered by any test (MySQL tests need a database).

## Example
- situation: MySQL server unreachable or connection dropped during a query: driver throws CommunicationsException ("Communications link failure", cause ConnectException "Connection refused"); pdb calls handleException(e, "query").
- pre version: DatabaseEngineException (generic error); same with the developer fix on 8.0.28
- repair: DatabaseEngineTimeoutException ("query [timeout]"): a dead connection is reported as a slow query
- evidence: probe: pdb_probe/results.txt (pre 5.1.49, developer fix and every repair on 8.0.28, 6 inputs)
