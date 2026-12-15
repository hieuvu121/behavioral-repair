run_variant() { name=$1; jar=$2:<maven-lib>/guava-33.5.0-jre.jar; hdir=$3; patchf=$4
  d=$PROBE/v/$name; rm -rf $d; mkdir -p $d/ov/$(dirname src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java) $d/out
  cp results/rq1-byam-batch1/0305beafdecb0b28f7c94264ed20cdc4e41ff067/workspace/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java $d/ov/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java
  if [ -n "$patchf" ]; then (cd $d/ov && patch -s -p1 < $patchf) || { echo "$name PATCHFAIL"; return; }; fi
  javac -nowarn -d $d/out -cp $jar -sourcepath $d/ov/src/main/java:results/rq1-byam-batch1/0305beafdecb0b28f7c94264ed20cdc4e41ff067/workspace/src/main/java $d/ov/src/main/java/com/feedzai/commons/sql/abstraction/engine/impl/mysql/MySqlQueryExceptionHandler.java $hdir/Harness.java > $d/javac.log 2>&1 || { echo "$name COMPILEFAIL"; grep error $d/javac.log | head -3; return; }
  echo "$name $(java -cp $d/out:$jar Harness 2>&1 | tr '\n' ' ')"; }
run_variant pre results/rq1-byam-batch1/0305beafdecb0b28f7c94264ed20cdc4e41ff067/libs/old/mysql-connector-java-5.1.49.jar $PROBE/h5 ""
run_variant devfix results/rq1-byam-batch1/0305beafdecb0b28f7c94264ed20cdc4e41ff067/libs/new/mysql-connector-java-8.0.28.jar $PROBE/h8 external/bump/fixes/0305beafdecb0b28f7c94264ed20cdc4e41ff067.patch
for p in results/rq1-byam-batch1/0305beafdecb0b28f7c94264ed20cdc4e41ff067/imports/*/; do run_variant $(basename $p) results/rq1-byam-batch1/0305beafdecb0b28f7c94264ed20cdc4e41ff067/libs/new/mysql-connector-java-8.0.28.jar $PROBE/h8 $p/repair.patch; done
