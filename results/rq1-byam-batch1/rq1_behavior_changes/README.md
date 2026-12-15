# RQ1 batch 1: repairs that compile and pass the tests, by behavior label

Labels for all 18 main-code Byam repairs that pass (17 in `rq1_candidates.csv`, plus 0a874974 from `rq1_flaky.csv`)
are in `../rq1_behavior_labels.csv`. `labeled_by` = Claude; `confirmed_by` is for the researcher's review.

One folder per `behavior_change` / `needs_review` repair: `repair.patch` (Byam), `dev_fix.patch` (BUMP developer fix),
`view.md` (our analysis page), `label.md` (label, justification, example).

`pdb_probe/`: the pdb handler compiled in each version and run on the same 6 exceptions (link failure, wrapped link
failure, query timeout, deadlock 40001, duplicate key 1062, syntax error): pre code on Connector/J 5.1.49, developer fix
and every repair on 8.0.28. `results.txt` holds the thrown pdb exception per input. Probes test 6 inputs only;
"equivalent" means same result on these inputs plus the code argument in the CSV, not a proof.

The license-maven-plugin repairs were judged from the code only (no runtime probe).
