# behavior_change: pdb 9837410c226f

- dependency: mysql:mysql-connector-java 5.1.49 -> 8.0.28
- records: 1 (gpt-4o-mini/baseline_buggy_line)
- error type: EXCEPTION_CLASSIFICATION: wrong exception type thrown
- Replaces the check with exception.getCause() instanceof CommunicationsException: any SQLException caused by a connection failure is reported as a timeout. Adds an unused java.util.concurrent.TimeUnit import. Changed lines not covered by any test.

## Example
- situation: A SQLException whose cause is a connection failure, e.g. new SQLException("Batch failed", CommunicationsException("Communications link failure")) passed to handleException(e, "query"). (A direct CommunicationsException is still classified correctly.) Whether pdb's own call paths produce such wrapping was not verified.
- pre version: DatabaseEngineException (generic error); same with the developer fix on 8.0.28
- repair: DatabaseEngineTimeoutException ("query [timeout]")
- evidence: probe: pdb_probe/results.txt (pre 5.1.49, developer fix and every repair on 8.0.28, 6 inputs)
