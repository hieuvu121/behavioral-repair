#!/bin/bash
# Reproduce the jclouds/byon test results: pre version, breaking + wrong repair, breaking + correct repair.
set -u
SID=b2edf635da83fd076262a41751c6f773c17f3b76
R=external/bacardi/results
OUT=$OUT; mkdir -p $OUT
WRONG=$R/results_baseline_buggy_line_api_diff/gpt-4o-mini/$SID/patches/patch1/updated
RIGHT=$R/results_baseline/deepseek-deepseek-chat/$SID/patches/patch1/updated
: # images already pulled
run() { name=$1; tag=$2; src=${3:-}
  c=$(docker create --platform linux/amd64 --network none --entrypoint sleep ghcr.io/chains-project/breaking-updates:$SID-$tag 7200)
  docker start $c >/dev/null
  if [ -n "$src" ]; then
    docker cp $src/YamlNode.java $c:/jclouds/apis/byon/src/main/java/org/jclouds/byon/domain/YamlNode.java
    docker cp $src/NodesFromYamlStream.java $c:/jclouds/apis/byon/src/main/java/org/jclouds/byon/functions/NodesFromYamlStream.java
  fi
  docker exec $c sh -c 'cd /jclouds && mvn -o -B test -pl apis/byon -am -Dtest="org.jclouds.byon.**" -Dsurefire.failIfNoSpecifiedTests=false -DfailIfNoTests=false 2>&1' > $OUT/$name.log
  docker exec $c sh -c 'cd /jclouds/apis/byon && grep -l "<failure\|<error" target/surefire-reports/*.xml; grep -h -A3 "<failure\|<error" target/surefire-reports/*.xml | head -60' > $OUT/$name.failures 2>&1
  docker exec $c sh -c 'cat /jclouds/apis/byon/src/main/java/org/jclouds/byon/functions/NodesFromYamlStream.java' > $OUT/$name.NodesFromYamlStream.java
  docker exec $c sh -c 'cat /jclouds/apis/byon/src/test/java/org/jclouds/byon/functions/NodesFromYamlTest.java; ls /jclouds/apis/byon/src/test/resources' > $OUT/$name.test.txt
  docker rm -f $c >/dev/null
  echo "$name: $(grep -E 'Tests run:|BUILD' $OUT/$name.log | tail -2 | tr '\n' ' ')"
}
run pre pre
run wrong breaking $WRONG
run correct breaking $RIGHT
run breaking_unrepaired breaking
