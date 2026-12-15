import com.feedzai.commons.sql.abstraction.engine.impl.mysql.MySqlQueryExceptionHandler;
import java.sql.SQLException;
public class Harness {
  static String run(MySqlQueryExceptionHandler h, Exception e) {
    try { h.handleException(e, "query"); return "no exception"; } catch (Exception x) { return x.getClass().getSimpleName(); }
  }
  public static void main(String[] a) throws Exception {
    MySqlQueryExceptionHandler h = new MySqlQueryExceptionHandler();
    SQLException link = new com.mysql.cj.jdbc.exceptions.CommunicationsException("Communications link failure", new java.net.ConnectException("Connection refused"));
    System.out.println("A_link_failure=" + run(h, link));
    System.out.println("B_wrapped_link_failure=" + run(h, new SQLException("Batch failed", link)));
    System.out.println("C_query_timeout=" + run(h, new com.mysql.cj.jdbc.exceptions.MySQLTimeoutException("Statement cancelled due to timeout or client request")));
    System.out.println("D_deadlock_40001=" + run(h, new SQLException("Deadlock found", "40001")));
    System.out.println("E_duplicate_1062=" + run(h, new SQLException("Duplicate entry", "23000", 1062)));
    System.out.println("F_generic=" + run(h, new SQLException("Syntax error", "42000", 1064)));
  }
}
