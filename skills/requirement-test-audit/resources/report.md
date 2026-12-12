# Requirement and test audit

## Inputs

- Module, SHA, audit time, source Issue / section / retrieval time and excerpt
- Test paths, selection rationale, exclusions, baseline status
- Scoring model, exact instructions, split manifest, attempts and response shape

## Score table

| ID | Source | Setup | Action | Expected | Fragment scores | Raw score or unmeasured reason | Band | Test and assertion | Decision |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |

## Blind run

Record trigger or skip reason, isolation, model, prompt, proposal digest, adaptations,
command, outcomes by ID, pending failures and cleanup status.

## A — specified behavior without matching evidence

| ID | Expected behavior | Generated case and result | Existing evidence checked | Reason and next check |
| --- | --- | --- | --- | --- |

## Reverse trace and B — behavior absent from selected requirements

| Family | Test and assertion | Observed behavior | Matching IDs or B candidate | Sources checked and next check |
| --- | --- | --- | --- | --- |

## Cost

| Stage | Seconds | Input tokens | Output tokens | Counter source or unavailable reason | Cost if known |
| --- | --- | --- | --- | --- | --- |

## Summary

Give denominators, measured and pending counts, A/B totals, scope limits,
contradictions and recommended checks. Explicitly distinguish zero findings,
unmeasured scores and stages not performed. Record filing approvals separately.
