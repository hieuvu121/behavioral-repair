# needs_review: license-maven-plugin 42cb5c1d3a1d

- dependency: org.apache.maven.shared:maven-dependency-tree 2.2 -> 3.1.0
- records: 1 (gemini-2.0-flash-001/baseline_buggy_line)
- error type: possible STATE_SIDE_EFFECT
- Calls getBuildingRequest().setProject(project) on the shared ProjectBuildingRequest field before building the graph; the developer fix passes getBuildingRequest() unchanged. Builds the graph for the given project (like the pre code), but mutates shared state that getLicensesFromArtifact also uses. Changed lines not covered by tests.
