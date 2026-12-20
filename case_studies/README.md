# Additional Representative Case Studies

These examples supplement Appendix A of the InvSol manuscript.
Case Study A is retained in the revised manuscript, while
Case Studies B, C, and D are provided here.

## Case Study A: Detecting Duplicate Processing via Loop-Scoped Uniqueness Invariants

[Solidity contract](case_study_A/CaseADuplicatePayout.sol)

This example illustrates how InvSol identifies potential
duplicate payments by checking a loop-scoped uniqueness
invariant.

## Case Study B: Preventing Over-Distribution via Prefix-Sum Loop Invariants

[Solidity contract](case_study_B/CaseBPrefixSum.sol)

Originally presented in Appendix A, Listing 2.

This example concerns a token distribution contract in which
tokens are transferred to recipients through a loop. An
important safety requirement is that the cumulative amount
distributed must not exceed the available token balance.

The target loop invariant is:

```
sum(shares[j], 0 <= j < i) <= balanceBefore
```

This property captures the cumulative amount distributed
during the completed iterations of the loop. It requires
reasoning about the relationship between successive iterations
and cannot be adequately captured by a function-level
postcondition alone.

The submitted appendix describes how InvSol combines
execution traces and structural loop analysis to synthesize
prefix-based invariants. Such properties are particularly
important for detecting potential over-distribution errors
in payment-related smart contracts.

## Case Study C: Pre-deployment Detection of State Consistency Violations

[Solidity contract](case_study_C/CaseCStateConsistency.sol)

Originally presented in Appendix A, Listing 3.

This example illustrates invariant inference for a contract
without historical transaction data. The update function
increases a persistent state variable, balance, after
checking that the supplied amount is positive.

The intended state consistency property is:

```
balance >= old(balance)
```

The property states that the balance must not decrease
following a successful execution of the update function.

This case demonstrates the relevance of automated invariant
inference during pre-deployment analysis, particularly when
historical transaction traces are unavailable.

## Case Study D: Coverage Gaps Create Trivial SMT-Valid Invariants Without Refinement

[Solidity contract](case_study_D/CaseDRarePathPayout.sol)

Originally presented in Appendix A, Listing 4.

This example illustrates the importance of combining dynamic
exploration with formal verification and iterative refinement.
The payout loop is accessible only after satisfying a rare
activation condition.

When initial fuzzing does not sufficiently exercise this
condition, the resulting execution traces may contain
few or no loop iterations. Consequently, invariant inference
may produce weak properties such as:

```
total >= 0
i >= 0
```

Although formally valid, these properties provide limited
information regarding the intended payment safety requirement.

The more informative target loop invariant is:

```
sum(share[payees[j]], 0 <= j < i) <= bal0
```

The submitted appendix discusses how counterexample-guided
iterative refinement can improve execution coverage and
facilitate the inference of more informative invariants.

Together, these examples illustrate the importance of
structural analysis, guided fuzzing, iterative refinement,
and formal verification in invariant synthesis.

The contracts are taken from the existing InvSol test
fixtures. These descriptions are based on the originally
submitted Appendix A; no new execution results are reported here.
