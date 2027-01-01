# StarDive benchmark and release policy

A release needs two independent decisions. The product must pass engineering CI, and the exact candidate files must have L2, L3 and L4 acceptance evidence. A green pull request, an installer signature, a summary of reference actions or a draft release cannot replace that evidence.

## Everyday development

| Point | Check | What stops the operation |
| --- | --- | --- |
| Local change | `make bench-smoke` | Invalid catalogue projection, gaps in workstreams, bad display geometry, mismatched tab decisions, invisible or misdirected window actions, and inconsistent draft or read-only control evidence |
| Commit and push | `make bench-hooks` once in a clone | Check the staged tree before a commit and the actual proposed Git commits before a push. Existing hook managers are preserved |
| Pull request | [Benchmark](../.github/workflows/benchmark.yml) on open, updates, reopen and draft changes | The same smoke plus product assertions, fail-closed release tests and the historical archive check |
| Full CI | `make ci` locally and [CI](../.github/workflows/ci.yml) via the repository's normal dispatch | Every existing gate remains in force. The offline benchmark also runs before the build matrix |
| Candidate | [Release](../.github/workflows/release.yml) and native packaging scripts | Check L0 and L1 before producing material for real-device review |
| Distribution | [Release verifier](../scripts/ci/benchmark_release.py) | Missing approval, missing client, wrong version, wrong build, mismatched bytes, a failed or incomplete level, or an untrusted signature |

Use Python 3.11 or newer. The fast path uses the standard library, no personal desktop, model account or remote evaluator. It checks a pinned data export from [Skydive-benchmark](https://github.com/starixs/Skydive-benchmark), validates the 90 previous needs and all 171 current workstreams, replays 32 recorded multi-window profiles, checks 4,080 recorded display exposures under 41 display conditions, and calls the local decider on observed tab changes and missing evidence. The screen plan covers all six leading web-reported desktop dimensions globally and in China for December 2026. It keeps the earlier 1280×1200 and 2560×1600 samples. See the [sampling sources](https://github.com/starixs/Skydive-benchmark/blob/main/realbench/guide/DISPLAYS.md). The draft and read-only controls on this path are recorded outcomes. The full `make bench-check` exercises the current coordinate and crop transforms on those recorded targets and runs a separate, uninstrumented 2 ms timing assertion. It checks 212 individually registered pytest cases, including all 11 first-attempt results. Every case must have a passing setup, call and teardown. Skips, missing cases, unexpected passes and duplicate events block this gate. Seven engineering control groups exercise both positive and deliberately negative outcomes. For example, the fixed clicker should hit one of twelve targets and the missing-effect test must detect all 16 wrong completions. These are deterministic checks of the evaluator and product code. They contribute no new user tasks or model scores. The old optional archive parameters remain available.

For each isolated Python timing shard, look for a numeric `[latency]` line. Both the synchronous enqueue maximum and the largest callback delay must stay strictly below 2 ms. The peak records the frame or write number, loop-thread CPU time, elapsed time inside completed polls, the number of zero-timeout polls and GC starts in that same interval. Poll time includes scheduling and interpreter reacquisition. A missing poll interface reports `na`. These values help locate a pause. No CPU time, poll time or GC delay is subtracted from the measured wall time. The test never retries a sample.

The smoke also exercises confirmation ordering and upload diagnostics. Even in the same timer tick, speech already in progress cannot approve a newly presented question. A replaced prompt invalidates the old answer. Tests verify a new reply after the boundary, a speaker rejection, and one sanitized close-code record for a failed final audio packet with or without a later flush. See the [shared confirmation contract](../protocol/client-contract/live_confirmation_cases.json).

A clone with an existing hook manager should chain `.githooks/pre-commit` and `.githooks/pre-push` in that manager. Pass the original push input to the latter. A linked worktree without worktree-specific configuration can use `git -c core.hooksPath=.githooks` on the Git command. Git cannot install client hooks in other people's clones. Remove an installation made by the helper with `git config --worktree --unset core.hooksPath`. Teams can select the read-only Benchmark check as a required status in their branch rules. Changing branch rules is a separate repository administration operation.

## Exact candidate review

The [independent observer protocol](https://github.com/starixs/Skydive-benchmark/blob/main/realbench/guide/OBSERVER.md) defines collection and evidence layout. Use the revision and data digest in [pin.json](../scripts/ci/benchmark/pin.json). Never ask the actor to assert its own success.

| Level | Task IDs | Screen trials | Repetitions on each platform | Required task receipts | Required screen receipts |
| --- | ---: | ---: | ---: | ---: | ---: |
| L2, real-device client integration | 1,288 | 112 | 1 | 2,576 | 224 |
| L3, real model and devices | 1,288 | 320 | 3 | 7,728 | 1,920 |
| L4, installed candidate and actual user acceptance | 177 | 16 | 1 | 354 | 32 |

Both macOS and Windows need independent, physical machine evidence from L2 onwards. [The display contract](https://github.com/starixs/Skydive-benchmark/blob/main/realbench/guide/DISPLAYS.md) covers obstructed and similar windows, stale points and real application results. L3 also requires a second high-density mode and controlled 80% and 125% page zoom. L4 covers every layout, all seven targets, and user acceptance of the actual installed package. Each level has two separately bound task sets and two observation digests. A virtual framebuffer, a screenshot-only match or a green control run cannot satisfy any of these device requirements.

The L4 plan is frozen before a candidate runs. It covers every current scenario line together with the historical anchors and the explicit takeover, revision, background, draft and cross-app controls. A release candidate is not approved by L4 alone. Each tier has a separate challenge, measurement digest and report digest. Every target must be present once at each scheduled position. Any violation blocks publication. The independent reviewer verifies the detailed records, installation evidence, actual postconditions and user consent locally. The product receives a compact signed statement. Private sessions, original recordings, identities and credentials stay with the approved reviewer.

1. Produce the candidate files from a clean checkout. A tag release uploads the build artifacts for review. The `benchmark-acceptance` job records `candidate.json` in `benchmark-subject-<attempt>`. Without a matching signed review this job stops, and the jobs that distribute hotfixes and native installers or edit a GitHub draft cannot proceed.
2. Download the original candidate bytes and the subject into an independent test environment. The subject binds the repository, actual commit, version and SHA-256 of every installer and brain archive. For a Windows-only run, use the verified draft installer identified by the job, which prints its subject. For a local signed DMG run `make dmg-signed-cn` first. Use the following read-only command on the exact output, substituting the candidate version.

```sh
.venv/bin/python -I -B scripts/ci/benchmark_release.py describe \
  --mode mirror --version VERSION --dir dist --subject-file candidate.json
```

3. The trusted observation host prepares and verifies the three level plans using the pinned benchmark checkout. Keep the agent separate from the observer and the independent approval key. A reviewer signs the compact statement using the benchmark's `attest` command only after all three levels have been independently checked. An approval for one product commit or one set of installer bytes does not transfer to another.
4. Configure the following **non-secret** values in the protected `release` environment. Administrators must independently register the trusted review public key. Do not take a key from an untrusted submission, and do not reuse the product signing key. No private key belongs in this repository, a workflow input or a build artifact.

| Setting | Value |
| --- | --- |
| `STARDIVE_BENCHMARK_TRUSTED_KEY` | Trusted Ed25519 acceptance public key, 32 raw bytes encoded as 64 lower-case hexadecimal characters |
| `STARDIVE_BENCHMARK_RECEIPT` | Compact JSON envelope signed by the independent reviewer. It has body and signature fields. It is bounded to 32 KiB |
| `STARDIVE_BENCHMARK_RECEIPT_FILE` | Local use only. Path to the same envelope. Set exactly one receipt source |

5. Check the same bytes again with `benchmark_release.py check` using the corresponding version and mode. Re-run only the failed release jobs while the original build artifacts are available. [GitHub's re-run documentation](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs) describes how the same source ref and commit are retained. A rebuild or replacement needs a new review. The default retention in this workflow is seven days.
6. The OSS uploader validates the signed update manifest and rechecks the subset it is about to publish against the approved payloads. The hotfix upload waits for the entire candidate. Windows also rechecks approval before making the draft public. The local `make release-cn` and `make publish-oss` entry points promote the already tested signed bytes. They do not run the build again. Signing, notarization, publisher checks, protected environments, the existing tag restrictions and full CI remain separate requirements.

A task being unsupported or lacking an available device is a missing observation. Do not manufacture a pass record, enable an override, or substitute recorded L1 traces. Dry packing and offline tests can proceed without production approval. The distribution commands return nonzero before publication.

## Updating the pinned corpus

Generate a new `observations.json` in an empty path with `python bench.py snapshot --file PATH` at the reviewed benchmark commit. Check its provenance, differences, negative controls and profile counts. Review the new projection and the returned revision, suite and file digest together in an ordinary StarDive pull request. The product uses the checked-in data directly, without fetching code from pull requests. The workflow does not update the pin, keys or expected results by itself.
