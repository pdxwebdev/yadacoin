# Post-Quantum Merge Orchestrator Design

Status: proposed / implementation aid  
Audience: an automated or human orchestrator integrating `feat/post-quantum-hybrid` into a feature branch  
Scope: repository integration, conflict resolution, validation, and hand-off only

This document is the operating procedure for merging the post-quantum (PQ) work into another YadaCoin feature branch. It is not an authorization to enable PQ consensus rules on any live network. Activation is a separate, explicit release decision.

## 1. Purpose

The PQ implementation in `/home/t/yadacoin-pq` is intentionally isolated from the original checkout. It adds ML-DSA-65 hybrid authentication and staged consensus hooks while leaving activation disabled. The orchestrator must preserve that property while integrating the branch into a newer feature branch.

The orchestrator must answer these questions before merging:

1. Which exact target ref contains the PQ changes?
2. Which source commits and uncommitted files are part of PQ work?
3. Which parts of the target evolved after the PQ branch diverged?
4. How will conflicts be resolved without silently dropping PQ security checks?
5. Which tests prove the merged result is equivalent or safer than both inputs?
6. How can the integration be rolled back without losing unrelated work?

## 2. Current known state

At the time this design was written:

* PQ worktree: `/home/t/yadacoin-pq`
* PQ branch: `feat/post-quantum-hybrid`
* PQ branch base: `130239c1` (`v13.1.1`)
* `master` at inspection time: `c172634b`
* `master` contained four commits not present in the PQ worktree:
  * `181a87ce` — KEL mempool entry validation
  * `e6a7514c` — pool share rejection / restart-loop fix
  * `7d98dbd7` — `v13.1.2`
  * `c172634b` — KEL release-gap test coverage
* PQ changes were uncommitted in the worktree.

The orchestrator must re-read the live repository state instead of trusting this snapshot.

### Files changed by the PQ implementation

Current PQ patch includes:

| File | Purpose |
|---|---|
| `docs/post_quantum.md` | PQ design, activation gates, threat model, limitations |
| `docs/index.md` | Documentation index link |
| `yadacoin/core/pqcrypto.py` | ML-DSA-65 primitives and hybrid envelope |
| `yadacoin/core/transaction.py` | PQ commitments, fork gates, commitment lookup, hybrid verification |
| `yadacoin/core/block.py` | Block signature/PQ commitment validation and fixed-width header key commitment for rx/yada miners |
| `yadacoin/core/branchannouncement.py` | Branch PQ commitment serialization/validation |
| `yadacoin/core/identityannouncement.py` | Identity PQ commitment, uniqueness, migration rules |
| `yadacoin/core/chain.py` | PQ fork constants and ordering validation |
| `yadacoin/core/keyrotation.py` | Node/branch ML-DSA derivation, signing, KEL enrollment |
| `yadacoin/core/miningpool.py` | PQ-aware block candidate signing path |
| `yadacoin/core/miningpoolpayout.py` | PQ-aware payout/reanchor signing path |
| `yadacoin/core/transactionutils.py` | PQ migration commitments for KEL re-anchor transactions |
| `yadacoin/core/mongo.py` | PQ commitment indexes |
| `yadacoin/tcpsocket/node.py` | P2P ratchet verification and commitment anchoring |
| `tests/unittests/core/test_pqcrypto.py` | PQ unit/integration coverage |

Do not assume this list is exhaustive. Recompute it from `git status` and `git diff`.

## 3. Non-goals and hard prohibitions

The orchestrator must not:

* enable `PQ_COMMITMENT_FORK` or `PQ_SIGNATURE_FORK`;
* choose activation heights;
* announce network readiness;
* force-push, rebase shared branches, or rewrite published history;
* delete, discard, or overwrite unrelated work;
* touch the dirty primary checkout `/home/t/yadacoin` except to create temporary worktrees/branches if explicitly authorized;
* mix unrelated operator/plugin changes into the PQ merge;
* weaken PQ commitment checks to make conflicting branches pass;
* silently skip failing tests;
* commit credentials, private keys, mnemonics, `.env`, or local config;
* merge directly to `master` without explicit user instruction.

The merge target must be a feature branch. The orchestrator may prepare a merge request, but must not merge it to `master` unless separately authorized.

## 4. Definitions

* **Source worktree**: `/home/t/yadacoin-pq`
* **Source branch**: `feat/post-quantum-hybrid`
* **Target ref**: the feature branch supplied by the user, e.g. `feat/some-feature`
* **Integration branch**: temporary branch created from target for the merge, e.g. `integration/pq-into-<target>`
* **Source snapshot**: an immutable commit, tag, or binary patch representing the PQ work before reconciliation
* **Semantic merge**: resolving conflicts by preserving both sides' intended behavior, not by mechanically choosing `ours` or `theirs`
* **PQ commitment**: an on-chain or announcement-bound ML-DSA-65 public key used to authenticate later signatures
* **Commitment fork**: height at which PQ-carrying transaction formats become valid
* **Signature fork**: later height at which KEL/node signatures must be PQ-bound

## 5. Preconditions

Before starting, the orchestrator must verify all of the following.

### 5.1 Explicit inputs

Required:

* target branch/ref;
* whether the PQ changes may be committed on the PQ branch;
* whether temporary integration branches/worktrees may be created;
* expected test environment or CI profile;
* whether a PR should be opened after local validation.

Optional but useful:

* target base commit (`<target>@<sha>`);
* approved exception list for known failing tests;
* required reviewers;
* fork heights if the target branch already includes a PQ activation proposal (currently expected to be unset).

If the target is unspecified, stop and ask. Do not guess.

### 5.2 Repository state checks

From the source worktree:

```sh
git status --short
git diff --check
git diff --stat
git ls-files -m -o --exclude-standard
```

Expected PQ-only changes at the time of writing:

```text
M  docs/index.md
M  yadacoin/core/block.py
M  yadacoin/core/branchannouncement.py
M  yadacoin/core/chain.py
M  yadacoin/core/identityannouncement.py
M  yadacoin/core/keyrotation.py
M  yadacoin/core/miningpool.py
M  yadacoin/core/miningpoolpayout.py
M  yadacoin/core/mongo.py
M  yadacoin/core/transaction.py
M  yadacoin/core/transactionutils.py
M  yadacoin/tcpsocket/node.py
?? docs/post_quantum.md
?? docs/post_quantum_merge_orchestrator.md
?? tests/unittests/core/test_pqcrypto.py
?? yadacoin/core/pqcrypto.py
```

Any file outside the approved PQ scope is a stop condition until classified.

### 5.3 Baseline and ancestry

Compute the actual divergence instead of assuming it:

```sh
git fetch --all --prune
git merge-base <target-ref> HEAD
git rev-list --left-right --count <target-ref>...HEAD
git log --oneline --left-right --boundary <target-ref>...HEAD
```

Record:

* source base;
* target tip;
* number of commits behind/ahead;
* whether source has uncommitted changes;
* target's changes touching PQ files.

For the current repository, PQ is behind newer KEL fixes on `master`. Those fixes are safety-relevant and must not be dropped.

## 6. Merge strategy

### 6.1 Preferred strategy: source commit, then merge target into PQ branch

Prefer a merge commit over a rebase when branches have already been shared or tagged. This preserves provenance and avoids rewriting public history.

1. In the PQ worktree, create a checkpoint commit containing only PQ files, after explicit approval:

   ```sh
   cd /home/t/yadacoin-pq
   git switch feat/post-quantum-hybrid
   git status --short
   git add docs/post_quantum.md docs/post_quantum_merge_orchestrator.md \
     docs/index.md yadacoin/core/pqcrypto.py \
     tests/unittests/core/test_pqcrypto.py \
     yadacoin/core/block.py yadacoin/core/branchannouncement.py \
     yadacoin/core/chain.py yadacoin/core/identityannouncement.py \
     yadacoin/core/keyrotation.py yadacoin/core/miningpool.py \
     yadacoin/core/miningpoolpayout.py yadacoin/core/mongo.py \
     yadacoin/core/transaction.py yadacoin/core/transactionutils.py \
     yadacoin/tcpsocket/node.py
   git diff --cached --check
   git commit -m "feat: add staged ML-DSA-65 hybrid authentication"
   git tag pq-merge-source-before-rebase-$(date +%Y%m%d%H%M%S)
   ```

   Do not create this commit without user authorization.

2. Create a temporary integration branch from the target:

   ```sh
   TARGET_REF=<target-branch>
   INTEGRATION=integration/pq-into-${TARGET_REF//\//-}
   git worktree add ../yadacoin-pq-integration -b "$INTEGRATION" "$TARGET_REF"
   ```

3. Merge the PQ checkpoint:

   ```sh
   git -C ../yadacoin-pq-integration merge --no-ff feat/post-quantum-hybrid
   ```

4. Resolve conflicts deliberately. Do not use a blanket `--ours` or `--theirs`.

5. Run validation in the integration worktree.

6. If validation passes, update the target branch using the repository's normal review process. Do not push or merge to protected branches without authorization.

### 6.2 Alternative: patch transport

Use this only when committing the PQ branch is not authorized:

```sh
cd /home/t/yadacoin-pq
git add -N docs/post_quantum.md docs/post_quantum_merge_orchestrator.md \
  yadacoin/core/pqcrypto.py tests/unittests/core/test_pqcrypto.py
git diff --binary -- . > /tmp/yadacoin-pq.patch
git worktree add ../yadacoin-pq-integration -b integration/pq-<target> <target-ref>
git -C ../yadacoin-pq-integration apply --3way /tmp/yadacoin-pq.patch
```

This is less reproducible than a commit/tag because it loses commit identity and requires recreating the patch for every retry.

### 6.3 Rebase policy

Rebase is acceptable only if:

* the PQ branch has not been published/shared, or the user explicitly authorizes rewriting it;
* all PQ changes are committed;
* a backup tag exists;
* the rebase is performed on a copy, not directly on the only checkout with uncommitted work.

Prefer merging target into the integration branch instead of rebasing shared history.

## 7. Conflict-resolution rules

### 7.1 General procedure

For each conflicted file:

1. Read both sides fully around the conflict.
2. Identify which side changed behavior and why.
3. Preserve security invariants from both sides.
4. Add or update tests covering the combined behavior.
5. Run focused tests before moving to the next conflict.
6. Record any non-obvious decision in the integration commit or PR description.

Never resolve by blindly choosing one side when both changed consensus, KEL, signing, or database paths.

### 7.2 High-risk conflict areas

#### `yadacoin/core/chain.py`

Preserve:

* `PQ_COMMITMENT_FORK < PQ_SIGNATURE_FORK` validation;
* placeholders being disabled unless activation is explicitly approved;
* existing fork ordering checks;
* any fork-height logic added by the target.

Do not invent deployment heights. If both sides modify fork constants, stop and ask for the activation schedule.

#### `yadacoin/core/transaction.py`

Merge invariants:

* `pq_public_key` participates in the v7 transaction hash preimage only when set;
* unknown or legacy transactions keep their existing hashes;
* transaction validation rejects PQ-bearing transactions before `PQ_COMMITMENT_FORK`;
* a KEL transaction requires a commitment at `PQ_SIGNATURE_FORK`;
* a KEL identity may have only one committed ML-DSA key;
* conflicting commitments are fatal, not warnings;
* ordinary wallet transactions remain out of PQ scope;
* target-branch KEL-mempool fixes must remain intact.

Pay special attention to any target changes that add transaction types, relationship fields, or validation flags. They may need PQ commitment handling too.

#### `yadacoin/core/block.py`

Preserve:

* pre-fork rejection of hybrid block/transaction signatures;
* post-fork requirement for hybrid block signatures;
* block validation of every KEL transaction's PQ commitment;
* target branch's mining/block validation fixes;
* the fixed-width mining header contract: the v8 ML-DSA block public key
  stays in the block body and the header carries a 33-byte commitment so the
  282-byte header, nonce offset 147 and XMRig `kMaxBlobSize` (408) stay
  compatible (see `docs/quadruple_implementation_plan.md` §2.12).

Do not allow a block to be accepted solely because it was mined by a trusted peer.
Do not embed the full 1952-byte ML-DSA key in the block header; doing so grows
the stratum blob to 4,120 bytes and breaks `rx/yada` XMRig miners.

#### `yadacoin/core/keyrotation.py`

This is the highest-risk file. Target-branch KEL reliability fixes must survive the PQ changes. Verify that:

* latest-tip derivation still handles mempool and missing historical keys correctly;
* branch announcement safety checks from the target branch are retained;
* PQ fallback never silently downgrades to secp256k1 after PQ mode is active;
* branch-specific ML-DSA keys are not replaced by the node's global key;
* no private seed material or ML-DSA private keys are logged;
* startup failure behavior is explicit when PQ is mandatory but unsupported.

#### `yadacoin/tcpsocket/node.py`

Preserve:

* authenticated relay behavior from either side;
* target-branch peer eligibility and KEL validation fixes;
* PQ transcript checks against commitments rather than self-selected keys;
* rejection of mixed hybrid/legacy ratchet chains when PQ is required;
* no trust of an ML-DSA key merely because it appears in a signature envelope.

Do not reintroduce direct `verify_signature()` calls where the code path requires PQ-aware verification and the fork requires it.

#### `yadacoin/core/identityannouncement.py` and `branchannouncement.py`

Preserve:

* PQ public key validation (`1952` bytes, lowercase hex normalization);
* signed hash coverage of PQ fields;
* one PQ commitment per KEL identity;
* migration only before signature activation;
* deterministic serialization compatibility for legacy records without PQ fields;
* target-branch uniqueness and `exists_public_key` semantics.

#### `yadacoin/core/mongo.py`

Preserve indexes from both revisions. PQ indexes must remain sparse and must not create duplicate-key behavior for ordinary transactions.

#### `tests/unittests/core/test_keyrotation.py` and other KEL tests

Do not delete target-branch tests to make the merge pass. If expected call counts or signatures change, update the test to assert the new contract explicitly.

## 8. Required validation

All commands run from the integration worktree unless noted.

### 8.1 Whitespace and imports

```sh
git diff --check
python -m py_compile \
  yadacoin/core/pqcrypto.py \
  yadacoin/core/transaction.py \
  yadacoin/core/block.py \
  yadacoin/core/keyrotation.py \
  yadacoin/core/transactionutils.py \
  yadacoin/tcpsocket/node.py
```

### 8.2 Targeted PQ and KEL suite

Using the repository's prepared virtualenv (do not create a second inconsistent environment unless necessary):

```sh
PYTHONPATH=/path/to/repo/venv.bak/src/pyrx \
/path/to/repo/venv.bak/bin/python -m pytest \
  tests/unittests/core/test_pqcrypto.py \
  tests/unittests/core/test_transaction.py \
  tests/unittests/core/test_block.py \
  tests/unittests/core/test_identityannouncement.py \
  tests/unittests/core/test_keyeventlog.py \
  tests/unittests/core/test_keyrotation.py \
  tests/unittests/socket/test_kel_auth.py \
  -q
```

The known local invocation in this workspace uses `/home/t/yadacoin/venv.bak/src/pyrx` and `/home/t/yadacoin/venv.bak/bin/python`.

Record exact pass/fail counts. Do not substitute `skip` for a required test.

### 8.3 Broader regression

After targeted tests pass:

```sh
/path/to/venv/bin/python -m pytest tests/unittests -q
```

Known caveat at time of writing: `tests/unittests/core/test_consensus_branches.py::TestInsertBlock::test_insert_block_at_content_takedown_fork_calls_apply` appeared to hang in a full-suite run. Before blaming the merge:

1. run the test on the unmodified target branch;
2. run it alone;
3. run with a timeout, e.g. `timeout 180s`;
4. record whether it times out pre-merge and post-merge;
5. if it only fails after merge, bisect the PQ commits.

Do not mark the full suite as green until this is resolved or explicitly waived by the user/CI policy.

### 8.4 Security-specific assertions

The integration must demonstrate:

* `PQ_COMMITMENT_FORK < PQ_SIGNATURE_FORK`;
* both constants remain unset/disabled unless activation was explicitly approved;
* a hybrid signature with an attacker-generated ML-DSA key is rejected when a commitment exists;
* conflicting commitments for the same inception are rejected;
* a top-level PQ enrollment after signature activation is rejected;
* P2P authentication rejects mixed hybrid/legacy ratchet chains when PQ is required;
* legacy KEL signatures still verify before the PQ signature fork;
* hybrid KEL/block signatures are rejected before the commitment fork;
* ordinary wallet transactions are not unexpectedly required to be PQ.

### 8.5 CI considerations

CI must install the same crypto backend as local validation. Minimum checks:

* Python compile/import;
* targeted PQ/KEL suite;
* full unit suite or a documented equivalent;
* lint/format checks already used by the repository;
* no untracked generated files.

If CI cannot import `pyrx`, fail the job rather than silently skipping all tests.

## 9. Commit and PR plan

A clean PR should contain:

1. a single coherent PQ commit or a small sequence:
   * `feat: add PQ primitives and hybrid envelope`;
   * `feat: commit ML-DSA keys through KEL`;
   * `feat: gate PQ activation by fork`;
   * `test: cover PQ commitments and P2P auth`;
2. generated/static wallet or UI artifacts only if the target branch requires them;
3. no unrelated formatting-only rewrites;
4. no activation of PQ forks.

Suggested PR title:

> feat: add staged ML-DSA-65 hybrid authentication for KEL and peer auth

PR description must state:

* this is cryptographic infrastructure, not mainnet activation;
* ordinary wallets are not yet PQ-secured;
* migration and fork activation are separate follow-ups;
* `YADACOIN_PQ_ENROLL=1` is only for the coordinated pre-fork migration window;
* known limitations and test results.

## 10. Handoff and rollback

Before modification, create a safety tag in the temporary integration branch:

```sh
git tag pre-pq-integration-$(date +%Y%m%d-%H%M%S)
```

If validation fails:

1. preserve conflict hunks and logs under a temporary directory outside the repository;
2. reset only the temporary integration branch to the target ref, or abandon it;
3. never use `git reset --hard` in the user's original checkout;
4. leave source worktree unchanged unless explicitly authorized.

If the merged PR later fails production validation, revert the merge commit or the individual PQ commits. Because activation gates are disabled by default, revert should not affect network consensus before activation.

## 11. Stop conditions

Stop and ask the user before proceeding if any of the following occurs:

* target branch contains incompatible open PQ work;
* activation heights are already set or proposed;
* tests unrelated to PQ fail on both branches;
* a conflict cannot be resolved while preserving both sides' consensus behavior;
* the target branch changes KEL transaction format or fork numbering;
* target branch changes P2P authentication transcript semantics;
* a secret or private key appears in the diff;
* the requested action would push to or merge into a protected branch;
* the test suite hangs and cannot be attributed to a known preexisting issue.

## 12. Acceptance checklist

The orchestrator may report "merge complete" only when all are true:

- [ ] Source snapshot and target refs recorded.
- [ ] No unrelated files included.
- [ ] Source PQ changes committed or intentionally applied as a reviewed patch.
- [ ] Integration branch created from target and contains the PQ changes.
- [ ] Conflicts resolved and documented.
- [ ] `git diff --check` clean.
- [ ] PQ/KEL targeted suite green.
- [ ] Broader suite result recorded, including any preexisting failures/hangs.
- [ ] PQ activation heights remain disabled/default.
- [ ] No unintended consensus or network behavior changes.
- [ ] Mining header/XMRig compatibility checked (282-byte header, nonce offset
  147, blob `< 408` bytes, stratum share round-trip).
- [ ] PR or final handoff includes migration limitations and activation prerequisites.
- [ ] User has not been asked to approve actions outside the requested merge scope.

## 13. Recommended final response format

The orchestrator should return:

1. source commit/patch identifier;
2. target branch and integration branch;
3. list of conflicts resolved and how;
4. tests run and results;
5. files changed;
6. remaining risks/TODOs;
7. explicit statement that PQ activation remains disabled.
