# Additional Representative Case Studies

Case Study A is presented in Appendix A of the revised manuscript.
Case Studies B, C and D are given here. The descriptions of these case studies have been refined to clarify the verification outcomes and the corresponding analysis capabilities of InvSol.

The verdicts for Case Studies B, C and D can be reproduced from the
repository root, after installing InvSol, with:

```bash
python case_studies/check_cases.py
```

This command gives the properties below directly to the Static Code
Auditor, without fuzzing. The full pipeline can be run on a contract
with, for example:

```bash
python run_invsol_pipeline.py case_studies/case_study_D/CaseDRarePathPayout.sol
```

| Case | Contract | Property | Verdict |
| --- | --- | --- | --- |
| B | `CaseBPrefixSum` | `total <= balanceBefore` | refuted |
| B | `CaseBPrefixSum` | `total <= sum(shares)` | verified |
| B | `CaseBPrefixSumGuarded` | `total <= balanceBefore` | verified |
| C | `CaseCStateConsistency` | `balance >= old(balance)` | verified |
| C | `CaseCStateConsistency` | `balance == old(balance) + amount` | verified |
| D | `CaseDRarePathPayout` | `total <= bal0` | verified |
| D | `CaseDRarePathPayout` | `total <= sum(share)` | refuted |

## Case Study A: Detecting Duplicate Processing via Loop-Scoped Uniqueness Invariants

[Solidity contract](case_study_A/CaseADuplicatePayout.sol)

InvSol refutes the uniqueness invariant of the payout loop, since the
same recipient may appear twice in the input.

## Case Study B: Checking Over-Distribution with a Prefix-Sum Loop Invariant

[Contract without the check](case_study_B/CaseBPrefixSum.sol) |
[Contract with the check](case_study_B/CaseBPrefixSumGuarded.sol)

The contract sends tokens to a list of payees. The property of interest
is that the amount sent so far does not exceed the token balance
recorded before the loop:

```
total <= balanceBefore
```

At the start of iteration `i`, `total` is the sum of `shares[0]` to
`shares[i-1]`, so this is a bound on a prefix sum.

InvSol refutes this property for the first contract, because the loop
never compares `total` with `balanceBefore`. The following input shows
why the property can fail. Suppose the contract holds 1,000,000 tokens
and is itself listed as a payee, with `payees = [this, this]` and
`shares = [1000000, 1000000]`. Both transfers succeed, since a transfer
to itself leaves its balance unchanged, and `total` becomes 2,000,000.
This input was constructed by hand and is not part of the InvSol output.
InvSol verifies the weaker property `total <= sum(shares)`.

The second contract adds `require(total <= balanceBefore)` before each
transfer, and also requires both arrays to have the same length. InvSol
then verifies `total <= balanceBefore`.

## Case Study C: Pre-deployment Inference of a State Consistency Invariant

[Solidity contract](case_study_C/CaseCStateConsistency.sol)

The function `update` adds a positive amount to the state variable
`balance`. InvSol verifies the contract invariant

```
balance >= old(balance)
```

and the stronger postcondition `balance == old(balance) + amount` of
`update`. Both hold because Solidity 0.8 reverts on overflow. No
transaction history is needed.

## Case Study D: Verifying a Loop Behind a Rarely Satisfied Condition

[Solidity contract](case_study_D/CaseDRarePathPayout.sol)

The payout loop runs only after `setActive` is called with a `salt`
whose hash satisfies a condition that holds for about one value in
10,000. Random testing is therefore unlikely to reach the loop.

The loop invariant

```
total <= bal0
```

can still be verified without any execution trace, because the Static
Code Auditor works on the source code. The check `require(total <= bal0)`
in the loop body preserves the bound in every iteration. At the start of
iteration `i`, `total` is the sum of `share[payees[j]]` for `j < i`.

InvSol refutes `total <= sum(share)`. The function `addPayee` accepts
the same address more than once, and the share of that address is then
counted more than once.

The full pipeline also reports two violated properties of this contract,
both caused by `addPayee`:

- the entries of `payees` are not always distinct;
- the length of `payees` has no upper limit, so `distribute` may become
  too expensive to execute.
