package brepair;

import com.github.javaparser.JavaParser;
import com.github.javaparser.ParseResult;
import com.github.javaparser.ParserConfiguration;
import com.github.javaparser.ast.CompilationUnit;
import com.github.javaparser.ast.ImportDeclaration;
import com.github.javaparser.ast.Node;
import com.github.javaparser.ast.body.CallableDeclaration;
import com.github.javaparser.ast.body.ConstructorDeclaration;
import com.github.javaparser.ast.body.MethodDeclaration;
import com.github.javaparser.ast.body.Parameter;
import com.github.javaparser.ast.body.TypeDeclaration;
import com.github.javaparser.ast.comments.Comment;
import com.github.javaparser.ast.expr.AssignExpr;
import com.github.javaparser.ast.expr.MethodCallExpr;
import com.github.javaparser.ast.expr.NullLiteralExpr;
import com.github.javaparser.ast.expr.ObjectCreationExpr;
import com.github.javaparser.ast.stmt.CatchClause;
import com.github.javaparser.ast.stmt.ReturnStmt;
import com.github.javaparser.ast.stmt.Statement;
import com.github.javaparser.ast.stmt.ThrowStmt;
import com.github.javaparser.ast.stmt.TryStmt;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;

/**
 * Method-level change facts between two versions of Java files.
 *
 * Usage: java -jar javatools.jar <input-dir> <output.json>  (or --tests <input-dir> <output.json>, see TestFacts)
 * input-dir contains files.txt (one relative path per line) and before/<path>, after/<path>
 * (a missing side means the file was added or deleted).
 */
public final class ChangeFacts {

    private static final Set<String> LOG_METHODS = Set.of(
            "trace", "debug", "info", "warn", "warning", "error", "fatal", "log", "println", "print", "printf",
            "printStackTrace");

    private final JavaParser parser;

    private ChangeFacts() {
        ParserConfiguration cfg = new ParserConfiguration()
                .setLanguageLevel(ParserConfiguration.LanguageLevel.JAVA_17)
                .setAttributeComments(true);
        this.parser = new JavaParser(cfg);
    }

    public static void main(String[] args) throws Exception {
        if (args.length == 3 && args[0].equals("--tests")) {
            TestFacts.run(Path.of(args[1]), Path.of(args[2]));
            return;
        }
        Path in = Path.of(args[0]);
        Path out = Path.of(args[1]);
        ChangeFacts cf = new ChangeFacts();
        List<String> files = Files.readAllLines(in.resolve("files.txt"), StandardCharsets.UTF_8);
        Json.Arr result = new Json.Arr();
        for (String f : files) {
            if (f.isBlank()) continue;
            result.add(cf.fileFacts(f, read(in.resolve("before").resolve(f)), read(in.resolve("after").resolve(f))));
        }
        Files.writeString(out, result.toString(), StandardCharsets.UTF_8);
    }

    private static String read(Path p) throws Exception {
        return Files.exists(p) ? Files.readString(p, StandardCharsets.UTF_8) : null;
    }

    private Optional<CompilationUnit> parse(String src, List<String> problems, String side) {
        if (src == null) return Optional.empty();
        ParseResult<CompilationUnit> r = parser.parse(src);
        if (!r.isSuccessful()) r.getProblems().forEach(p -> problems.add(side + ": " + p.getVerboseMessage()));
        return r.getResult();
    }

    private Json.Obj fileFacts(String path, String before, String after) {
        Json.Obj o = new Json.Obj();
        o.put("path", path);
        o.put("status", before == null ? "added" : after == null ? "deleted" : "modified");
        List<String> problems = new ArrayList<>();
        Optional<CompilationUnit> b = parse(before, problems, "before");
        Optional<CompilationUnit> a = parse(after, problems, "after");
        o.put("parse_problems", Json.Arr.of(problems));

        Set<String> ib = imports(b), ia = imports(a);
        o.put("imports_added", Json.Arr.of(minus(ia, ib)));
        o.put("imports_removed", Json.Arr.of(minus(ib, ia)));

        Map<String, CallableDeclaration<?>> mb = callables(b), ma = callables(a);
        Set<String> keys = new LinkedHashSet<>(mb.keySet());
        keys.addAll(ma.keySet());
        Json.Arr methods = new Json.Arr();
        for (String k : keys) {
            CallableDeclaration<?> x = mb.get(k), y = ma.get(k);
            String nb = x == null ? null : normalized(x), na = y == null ? null : normalized(y);
            String status = x == null ? "added" : y == null ? "removed" : nb.equals(na) ? "unchanged" : "modified";
            Json.Obj m = new Json.Obj();
            m.put("key", k);
            m.put("status", status);
            if (!status.equals("unchanged")) {
                m.put("before", x == null ? null : facts(x));
                m.put("after", y == null ? null : facts(y));
            }
            methods.add(m);
        }
        o.put("methods", methods);
        return o;
    }

    private static Set<String> imports(Optional<CompilationUnit> cu) {
        Set<String> s = new LinkedHashSet<>();
        cu.ifPresent(c -> c.getImports().forEach(i -> s.add(importText(i))));
        return s;
    }

    private static String importText(ImportDeclaration i) {
        return (i.isStatic() ? "static " : "") + i.getNameAsString() + (i.isAsterisk() ? ".*" : "");
    }

    private static List<String> minus(Set<String> a, Set<String> b) {
        List<String> r = new ArrayList<>();
        for (String x : a) if (!b.contains(x)) r.add(x);
        return r;
    }

    private static Map<String, CallableDeclaration<?>> callables(Optional<CompilationUnit> cu) {
        Map<String, CallableDeclaration<?>> m = new LinkedHashMap<>();
        cu.ifPresent(c -> {
            for (CallableDeclaration<?> d : c.findAll(CallableDeclaration.class)) {
                m.put(key(d), d);
            }
        });
        return m;
    }

    private static String key(CallableDeclaration<?> d) {
        StringBuilder owner = new StringBuilder();
        Node n = d.getParentNode().orElse(null);
        while (n != null) {
            if (n instanceof TypeDeclaration<?> t) owner.insert(0, owner.length() == 0 ? t.getNameAsString() : t.getNameAsString() + "$");
            n = n.getParentNode().orElse(null);
        }
        List<String> ps = new ArrayList<>();
        for (Parameter p : d.getParameters()) ps.add(p.getType().asString() + (p.isVarArgs() ? "..." : ""));
        String name = d instanceof ConstructorDeclaration ? "<init>" : d.getNameAsString();
        return owner + "#" + name + "(" + String.join(",", ps) + ")";
    }

    private static String normalized(CallableDeclaration<?> d) {
        CallableDeclaration<?> c = d.clone();
        for (Comment cm : c.getAllContainedComments()) cm.remove();
        c.getComment().ifPresent(Comment::remove);
        return c.toString();
    }

    private static Json.Obj facts(CallableDeclaration<?> d) {
        Json.Obj f = new Json.Obj();
        f.put("signature", d.getDeclarationAsString(true, true, true));
        f.put("line_start", d.getBegin().map(p -> p.line).orElse(-1));
        f.put("line_end", d.getEnd().map(p -> p.line).orElse(-1));
        f.put("statements", d.findAll(Statement.class).size());
        Json.Arr calls = new Json.Arr(), logs = new Json.Arr();
        for (MethodCallExpr mc : d.findAll(MethodCallExpr.class)) {
            String scope = mc.getScope().map(Node::toString).orElse("");
            String txt = (scope.isEmpty() ? "" : scope + ".") + mc.getNameAsString();
            calls.add(txt);
            String sl = scope.toLowerCase();
            if (LOG_METHODS.contains(mc.getNameAsString())
                    && (sl.contains("log") || sl.contains("system.out") || sl.contains("system.err") || mc.getNameAsString().equals("printStackTrace"))) {
                logs.add(txt);
            }
        }
        f.put("calls", calls);
        f.put("log_calls", logs);
        Json.Arr news = new Json.Arr();
        d.findAll(ObjectCreationExpr.class).forEach(o -> news.add(o.getType().asString()));
        f.put("object_creations", news);
        Json.Arr catches = new Json.Arr();
        int emptyCatches = 0;
        for (CatchClause cc : d.findAll(CatchClause.class)) {
            catches.add(cc.getParameter().getType().asString());
            if (cc.getBody().getStatements().isEmpty()) emptyCatches++;
        }
        f.put("catch_types", catches);
        f.put("empty_catches", emptyCatches);
        f.put("try_blocks", d.findAll(TryStmt.class).size());
        Json.Arr throwsStmts = new Json.Arr();
        d.findAll(ThrowStmt.class).forEach(t -> throwsStmts.add(t.getExpression().toString()));
        f.put("throw_exprs", throwsStmts);
        Json.Arr declared = new Json.Arr();
        d.getThrownExceptions().forEach(t -> declared.add(t.asString()));
        f.put("declared_throws", declared);
        Json.Arr returns = new Json.Arr();
        d.findAll(ReturnStmt.class).forEach(r -> returns.add(r.getExpression().map(Node::toString).orElse("")));
        f.put("returns", returns);
        f.put("null_literals", d.findAll(NullLiteralExpr.class).size());
        Json.Arr assigns = new Json.Arr();
        d.findAll(AssignExpr.class).forEach(x -> assigns.add(x.getTarget().toString()));
        f.put("assign_targets", assigns);
        if (d instanceof MethodDeclaration md) f.put("return_type", md.getType().asString());
        return f;
    }

    /** Minimal JSON writer (no external dependency). */
    static final class Json {
        static String quote(String s) {
            if (s == null) return "null";
            StringBuilder b = new StringBuilder("\"");
            for (char c : s.toCharArray()) {
                switch (c) {
                    case '"' -> b.append("\\\"");
                    case '\\' -> b.append("\\\\");
                    case '\n' -> b.append("\\n");
                    case '\r' -> b.append("\\r");
                    case '\t' -> b.append("\\t");
                    default -> {
                        if (c < 0x20) b.append(String.format("\\u%04x", (int) c));
                        else b.append(c);
                    }
                }
            }
            return b.append('"').toString();
        }

        static String val(Object v) {
            if (v == null) return "null";
            if (v instanceof String s) return quote(s);
            if (v instanceof Number || v instanceof Boolean) return v.toString();
            return v.toString();
        }

        static final class Obj {
            private final Map<String, Object> m = new LinkedHashMap<>();
            void put(String k, Object v) { m.put(k, v); }
            @Override public String toString() {
                StringBuilder b = new StringBuilder("{");
                boolean first = true;
                for (Map.Entry<String, Object> e : m.entrySet()) {
                    if (!first) b.append(',');
                    first = false;
                    b.append(quote(e.getKey())).append(':').append(val(e.getValue()));
                }
                return b.append('}').toString();
            }
        }

        static final class Arr {
            private final List<Object> l = new ArrayList<>();
            void add(Object v) { l.add(v); }
            static Arr of(Iterable<String> it) { Arr a = new Arr(); it.forEach(a::add); return a; }
            @Override public String toString() {
                StringBuilder b = new StringBuilder("[");
                for (int i = 0; i < l.size(); i++) {
                    if (i > 0) b.append(',');
                    b.append(val(l.get(i)));
                }
                return b.append(']').toString();
            }
        }
    }
}
