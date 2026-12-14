## Breaking dependency update

- Project: `{project}` (Maven, Java {java_version})
- Updated dependency: `{group_id}:{artifact_id}` {previous_version} → {new_version} ({update_type} update)
- Library jars available for inspection: OLD = {old_jars}; NEW = {new_jars}

## Compilation errors after the update

{compile_errors}

{api_diff}
## Project layout (top levels)

{layout}

Start by inspecting the failing code and the relevant library API, then call `submit_patch`.
