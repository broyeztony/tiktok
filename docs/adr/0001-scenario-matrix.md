---
status: accepted
---

# A Combination is a vector of frozen Value indices, judged by an Oracle written from intent

To validate the token securization before production, `tiktok matrix` runs many Combinations of the
pipeline's degrees of freedom through the Tracer instead of hand-picked cases. A Combination is a
fixed-size vector of integers, one Value index per Axis (e.g. `0.0.0.0.3.0.0.0.0.0.1`). Each Axis's
Value list is append-only: an index is never reordered or removed, so a vector pasted in a PR or a
ticket replays the same request months later. Its Verdict comes from an Oracle written from what the
system **must** do, not from what the code does: one rule per line, each carrying its mathematical
formula (`mode ∈ {strict} ∧ srtoken invalide → 498`) next to its Python predicate, and every Verdict
cites the rule that produced it. An Oracle derived from the code would only replay its bugs; a
divergence between intent and code shows up as a violation that the team marks accepted or to fix.

## Considered Options

- **Hand-written scenarios** (the existing YAML Scenarios and `@case` tests): precise, but they only
  cover what someone thought of; they stay, for walkthroughs and regression of single behaviours.
- **Named rows** instead of vectors: readable, but a name does not tell which Axis changed between two
  rows, and `diff` between two Bases needs vectors that differ on one coordinate.
- **Oracle from the code** (expected = what the current code returns): zero review effort, but it can
  never find a bug.

## Consequences

- Adding a Value to an Axis appends an index; removing one is forbidden (mark it obsolete instead).
- A Combination whose Value does not exist for its Base (no material, no such service) gets the
  Verdict *not applicable*, never a failure.
- The DNS failover (Route 53 secondary → CloudFront edge, Stream Router bypassed) is an **accepted
  bypass** (team decision 2026-11-04, option B): the edge function will let through requests whose
  `Host` is `sr-*`, `legacy-sr-*` or `proxylegacy-sr-*`; until it does, those Combinations come out as
  violations (legitimate viewers refused).
