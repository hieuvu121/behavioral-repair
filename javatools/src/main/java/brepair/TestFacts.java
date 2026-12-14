package brepair;

import com.github.javaparser.JavaParser;
import com.github.javaparser.ParseResult;
import com.github.javaparser.ParserConfiguration;
import com.github.javaparser.ast.CompilationUnit;
import com.github.javaparser.ast.Node;
import com.github.javaparser.ast.NodeList;
import com.github.javaparser.ast.body.CallableDeclaration;
import com.github.javaparser.ast.body.ClassOrInterfaceDeclaration;
import com.github.javaparser.ast.body.MethodDeclaration;
import com.github.javaparser.ast.body.TypeDeclaration;
import com.github.javaparser.ast.comments.Comment;
import com.github.javaparser.ast.expr.AnnotationExpr;
import com.github.javaparser.ast.expr.Expression;
import com.github.javaparser.ast.expr.MethodCallExpr;
import com.github.javaparser.ast.stmt.AssertStmt;
import com.github.javaparser.ast.stmt.CatchClause;
import com.github.javaparser.ast.stmt.ThrowStmt;
import com.github.javaparser.ast.stmt.TryStmt;
import com.github.javaparser.ast.type.ClassOrInterfaceType;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Optional;
import java.util.Set;
import java.util.regex.Pattern;

/**
 * Test-strength facts for test files (TEST_ADAPTED vs TEST_WEAKENED, A29).
 *
 * Usage: java -jar javatools.jar --tests <input-dir> <output.json> (same input layout as ChangeFacts).
 * Per callable: whether it is a test, its test-annotation text, disabling annotations, and its assertions
 * (kind + text + whether a broad catch without rethrow/fail swallows them). The comparison is done in Python.
 */
public final class TestFacts {

    static final Set<String> TEST_ANNOTATIONS = Set.of(
            "Test", "ParameterizedTest", "RepeatedTest", "TestFactory", "TestTemplate", "Property", "Theory");
    static final Pattern ASSERT_ROOT = Pattern.compile(
            "^(assert\\w*|fail\\w*|verify\\w*|expect\\w*|then|thenThrownBy|thenCode|thenExceptionOfType)$");
    static final Pattern FLUENT_ROOT = Pattern.compile("^(assertThat\\w*|then\\w*|expect\\w*|assertThatThrownBy)$");
    static final Set<String> BROAD_CATCH = Set.of(
            "Throwable", "Exception", "Error", "AssertionError", "AssertionFailedError", "RuntimeException",
            "java.lang.Throwable", "java.lang.Exception", "java.lang.Error", "java.lang.AssertionError");

    private final JavaParser parser = new JavaParser(new ParserConfiguration()
            .setLanguageLevel(ParserConfiguration.LanguageLevel.JAVA_17));

    static void run(Path in, Path out) throws Exception {
        TestFacts tf = new TestFacts();
        ChangeFacts.Json.Arr result = new ChangeFacts.Json.Arr();
        for (String f : Files.readAllLines(in.resolve("files.txt"), StandardCharsets.UTF_8)) {
            if (f.isBlank()) continue;
            ChangeFacts.Json.Obj o = new ChangeFacts.Json.Obj();
            o.put("path", f);
            o.put("before", tf.side(read(in.resolve("before").resolve(f))));
            o.put("after", tf.side(read(in.resolve("after").resolve(f))));
            result.add(o);
        }
        Files.writeString(out, result.toString(), StandardCharsets.UTF_8);
    }

    private static String read(Path p) throws Exception {
        return Files.exists(p) ? Files.readString(p, StandardCharsets.UTF_8) : null;
    }

    private Object side(String src) {
        if (src == null) return null;
        ChangeFacts.Json.Obj o = new ChangeFacts.Json.Obj();
        ParseResult<CompilationUnit> r = parser.parse(src);
        List<String> problems = new ArrayList<>();
        if (!r.isSuccessful()) r.getProblems().forEach(p -> problems.add(p.getVerboseMessage()));
        o.put("parse_problems", ChangeFacts.Json.Arr.of(problems));
        ChangeFacts.Json.Arr disabledTypes = new ChangeFacts.Json.Arr();
        ChangeFacts.Json.Arr callables = new ChangeFacts.Json.Arr();
        Optional<CompilationUnit> cu = r.getResult();
        if (cu.isPresent() && problems.isEmpty()) {
            for (TypeDeclaration<?> t : cu.get().findAll(TypeDeclaration.class)) {
                String dis = disabling(t.getAnnotations());
                if (dis != null) disabledTypes.add(owner(t) + " @" + dis);
            }
            for (CallableDeclaration<?> d : cu.get().findAll(CallableDeclaration.class)) callables.add(callable(d));
        }
        o.put("disabled_types", disabledTypes);
        o.put("callables", callables);
        return o;
    }

    private static String disabling(NodeList<AnnotationExpr> anns) {
        for (AnnotationExpr a : anns) {
            String n = a.getName().getIdentifier();
            if (n.startsWith("Disabled") || n.equals("Ignore") || n.startsWith("EnabledIf") || n.startsWith("EnabledOn"))
                return a.toString();
        }
        return null;
    }

    private static String owner(Node n) {
        StringBuilder owner = new StringBuilder();
        Node p = n;
        while (p != null) {
            if (p instanceof TypeDeclaration<?> t)
                owner.insert(0, owner.length() == 0 ? t.getNameAsString() : t.getNameAsString() + "$");
            p = p.getParentNode().orElse(null);
        }
        return owner.toString();
    }

    private static boolean extendsTestCase(Node d) {
        Node p = d.getParentNode().orElse(null);
        while (p != null && !(p instanceof ClassOrInterfaceDeclaration)) p = p.getParentNode().orElse(null);
        if (p instanceof ClassOrInterfaceDeclaration c)
            for (ClassOrInterfaceType t : c.getExtendedTypes()) if (t.getNameAsString().endsWith("TestCase")) return true;
        return false;
    }

    private ChangeFacts.Json.Obj callable(CallableDeclaration<?> d) {
        ChangeFacts.Json.Obj m = new ChangeFacts.Json.Obj();
        String own = owner(d.getParentNode().orElse(d));
        m.put("key", own + "#" + d.getNameAsString());
        String testAnn = null;
        for (AnnotationExpr a : d.getAnnotations())
            if (TEST_ANNOTATIONS.contains(a.getName().getIdentifier())) testAnn = a.toString();
        boolean junit3 = d instanceof MethodDeclaration md && md.getNameAsString().startsWith("test")
                && md.getParameters().isEmpty() && md.isPublic() && md.getType().isVoidType() && extendsTestCase(d);
        m.put("is_test", testAnn != null || junit3);
        m.put("test_annotation", testAnn);
        m.put("disabled", disabling(d.getAnnotations()));
        ChangeFacts.Json.Arr asserts = new ChangeFacts.Json.Arr();
        int swallowedCatches = 0;
        for (CatchClause cc : d.findAll(CatchClause.class)) if (swallows(cc)) swallowedCatches++;
        for (MethodCallExpr mc : d.findAll(MethodCallExpr.class)) {
            Optional<Node> parent = mc.getParentNode();
            if (parent.isPresent() && parent.get() instanceof MethodCallExpr p
                    && p.getScope().map(s -> s == mc).orElse(false)) continue; // not the outermost call of its chain
            List<MethodCallExpr> chain = new ArrayList<>();
            Expression e = mc;
            while (e instanceof MethodCallExpr c) {
                chain.add(0, c);
                e = c.getScope().orElse(null);
            }
            int root = -1;
            for (int i = 0; i < chain.size(); i++)
                if (ASSERT_ROOT.matcher(chain.get(i).getNameAsString()).matches()) { root = i; break; }
            if (root < 0) continue;
            MethodCallExpr rc = chain.get(root);
            StringBuilder kind = new StringBuilder(rc.getNameAsString());
            if (FLUENT_ROOT.matcher(rc.getNameAsString()).matches()) {
                for (int i = root + 1; i < chain.size(); i++) kind.append('.').append(chain.get(i).getNameAsString());
                if (rc.getArguments().size() >= 2 && rc.getArguments().getLast().orElse(null) instanceof MethodCallExpr hm)
                    kind.append('/').append(hm.getNameAsString()); // Hamcrest matcher
            }
            asserts.add(assertion(kind.toString(), mc, mc));
        }
        for (AssertStmt as : d.findAll(AssertStmt.class)) asserts.add(assertion("assert", as, as));
        m.put("assertions", asserts);
        m.put("swallowing_catches", swallowedCatches);
        return m;
    }

    private static ChangeFacts.Json.Obj assertion(String kind, Node n, Node at) {
        ChangeFacts.Json.Obj a = new ChangeFacts.Json.Obj();
        a.put("kind", kind);
        Node c = n.clone();
        for (Comment cm : c.getAllContainedComments()) cm.remove();
        a.put("text", c.toString().replaceAll("\\s+", " "));
        a.put("swallowed", swallowed(at));
        return a;
    }

    /** A catch of a broad type whose body neither rethrows nor fails. */
    private static boolean swallows(CatchClause cc) {
        String type = cc.getParameter().getType().asString();
        boolean broad = false;
        for (String t : type.split("\\|")) if (BROAD_CATCH.contains(t.trim())) broad = true;
        if (!broad) return false;
        if (!cc.getBody().findAll(ThrowStmt.class).isEmpty()) return false;
        for (MethodCallExpr mc : cc.getBody().findAll(MethodCallExpr.class))
            if (ASSERT_ROOT.matcher(mc.getNameAsString()).matches()) return false;
        return true;
    }

    /** Inside the try block of a try statement that has a swallowing catch. */
    private static boolean swallowed(Node n) {
        Node child = n;
        Node p = n.getParentNode().orElse(null);
        while (p != null && !(p instanceof CallableDeclaration<?>)) {
            if (p instanceof TryStmt t && t.getTryBlock() == child)
                for (CatchClause cc : t.getCatchClauses()) if (swallows(cc)) return true;
            child = p;
            p = p.getParentNode().orElse(null);
        }
        return false;
    }
}
