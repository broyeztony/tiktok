# tiktok

The local harness that replays the video delivery pipeline (player → proxylegacy / Stream Router →
edge → middle → origin) to check the token securization before it reaches production.

## Matrix

**Axis**:
One degree of freedom of a request through the pipeline, with a fixed, ordered list of discrete values.
_Avoid_: column, dimension, parameter

**Value**:
One of the discrete values of an Axis, identified by its index in that Axis's list.
_Avoid_: level, modality, option

**Combination**:
A fixed-size vector of integers, one Value index per Axis, that fully determines one simulated request.
_Avoid_: scenario, case, row

**Base**:
The deployed state a Combination runs against: an environment snapshot plus the revisions of one rollout stage (e.g. prod + #290 live only).
_Avoid_: target, campaign, profile

**Don't-care**:
The Value of an Axis that the request never reaches because an earlier hop already answered; written `*`.
_Avoid_: N/A, skipped

**Invariant**:
A rule the token securization must always respect, stated from intent rather than from the code.
_Avoid_: check, assertion

**Verdict**:
The outcome of one Combination: compliant, violation (naming the broken Invariant and whether a legitimate request was refused or an illegitimate one served), or accepted bypass.
_Avoid_: result, status

**Accepted bypass**:
A Combination served without SID through an incident path the team accepts (Stream Router hard fallback, DNS failover).
_Avoid_: exception, waiver

## Existing terms

**Scenario**:
A YAML file of steps (start, request, assert, inspect) replayed in the Tracer.
_Avoid_: combination

**Case**:
A unittest of the harness suite declared with `@case(token, fault, validator)`.
_Avoid_: scenario, combination
