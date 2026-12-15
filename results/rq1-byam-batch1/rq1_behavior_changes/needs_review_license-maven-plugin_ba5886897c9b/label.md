# needs_review: license-maven-plugin ba5886897c9b

- dependency: org.apache.maven.shared:maven-dependency-tree 2.2 -> 3.1.0
- records: 1 (o3-mini-2025-01-31/baseline_buggy_line)
- error type: differs from developer fix
- Copies the request (new DefaultProjectBuildingRequest(getBuildingRequest())) and sets the project on the copy; no shared-state change. Builds the graph for the given project like the pre code did, whereas the developer fix uses whatever project the shared request holds. Changed lines not covered by tests.
