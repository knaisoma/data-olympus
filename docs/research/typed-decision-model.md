# Research: a typed decision model for rule applicability (Laya local, Jev hosted)

Issue #383, which also carries the design of #288. This is a recommendation.
It is built from a measured baseline of today's classifier and from reasoning
about the deployment shape. **No model was run.** Every Laya or Jev figure
below is a vendor figure or arithmetic, not our measurement.

## Recommendation

**Revisit, local only, and do not adopt now.** Reject Jev for the enforcement
path.

1. Do the cheap, model-free work first. The baseline below shows the
   governed-intent gap is in paraphrased wording, and a larger keyword, path
   and command floor, or an optional embedding-similarity signal that reuses
   the existing `embeddings` extra, may close part of it with no new
   dependency. Measure that before a 421M-parameter model.
2. Run Laya only as an offline experiment (a script in `benchmarks/`, never in
   the server), on a labelled set that is larger and independently labelled.
   Adopt only if the bar in "Adoption bar" is met.
3. Reject hosted Jev for the enforcement path. It sends request text to a
   third party, adds a network call and a vendor outage to every governed
   action, and breaks the rule in `AGENTS.md` that nothing calls an external
   API at query time. A privacy-reviewed, off-by-default hosted option could be
   reconsidered only for offline labelling, never at query time.

## Decision points

| Point | Verdict |
|---|---|
| Governed-intent (`IntentClassifier`) | Candidate. Shadow mode first, keyword, path and command signals stay as a floor (a model can add a governed result, never remove one). |
| Candidate applicability (#288) | Candidate after deterministic filtering. Score the returned hits only. |
| `kb_search` abstention gate | Secondary, as #288 says. Not studied here. |
| Consult gate clearance, exact id and tag match, validity, in-force, supersession, tier precedence | Stay deterministic. A probability never clears the gate. |

## Baseline: how often today's classifier misses a governed task

Set and method: `benchmarks/intent_baseline/labelled.yaml`, run with
`uv run python -m benchmarks.intent_baseline.run`, calling
`IntentClassifier.classify` with default settings. 52 cases written by the
engineer on this issue. The label rule is in the file header. It is **one
author, not drawn from real traffic, not independently labelled, and not
split**. The paraphrase cases were written to avoid the keyword list, so
the paraphrase miss rate is a property of how I built the set, not an
estimate of production traffic. Do not quote one overall number.

| Kind | Governed | Missed | Ordinary | False positives |
|---|---|---|---|---|
| literal (uses known vocabulary) | 10 | 0 | 0 | 0 |
| paraphrase (no listed keyword) | 15 | 15 | 0 | 0 |
| negation or topic mention | 0 | 0 | 5 | 4 |
| ordinary | 0 | 0 | 10 | 0 |
| file or command action | 8 | 2 | 4 | 0 |
| all | 33 | 17 (51.5%, 95% CI 35% to 68%) | 19 | 4 (21%, 95% CI 8% to 43%) |

What this supports:

- The classifier does what its keywords say and nothing beyond them. Wording
  with none of the 20 keywords is never classified, which is the gap the issue
  describes. How common that wording is in real use is **not known**.
- Governed-looking words in an ordinary task (for example "fix the typo in the
  comment that mentions the auth module") raise a false positive. A model could
  help here, but this is the lower-cost error.
- Two of eight actions missed: a Helm values file and a CI workflow file, which
  the path globs do not cover. That is a floor gap a glob addition fixes
  without a model.

What it cannot support: any claim about enforcement safety or production miss
rate, or any comparison with a model, since none was run.

## Candidate applicability baseline (#288)

Not produced. It needs a representative query set with human applicability
judgements over retrieved hits, which this repository does not hold. The
existing `benchmarks/governance_queries.yaml` has gold document ids per query
but no per-hit applicability labels for the non-gold hits, so it can measure
recall of the governing document, not the irrelevant-rule share. Producing this
baseline is worth doing whatever is decided about the model.

## Can it run locally (arithmetic, not measurement)

- Weights for 421M parameters: about 1.7 GB FP32, 0.84 GB FP16, 0.42 GB INT8.
  The StatefulSet limit is 1Gi (`deploy/k8s/statefulset.yaml`) and the service
  already uses memory for the index. FP32 and FP16 do not fit. INT8 weights
  alone take about 40% of the limit before runtime and activations. A 322M
  multilingual checkpoint is smaller but unmeasured.
- The vendor latency (about 33 to 40 ms single question, 158.6 ms for ten, 771
  ms for fifty) is on a T4 GPU. CPU latency with 2 CPUs is unknown. Ten
  questions cost about four times one, so a screening pass at K=5 to 20 is
  not free even on a GPU.
- The upstream package reportedly needs torch even with its ONNX extra. That
  would end the small dependency surface `AGENTS.md` protects. A torch-free
  ONNX runtime path would need its own packaging and a parity check on
  accuracy and calibration. Not verified here.
- The specialist checkpoint is fine-tuned on its own benchmark's training
  split and its card calls its confidence uncalibrated. Headline accuracy is
  not a general result. Whether one general checkpoint transfers across
  organisations' vocabulary is **unknown** and likely needs a per-deployment
  check. This is a product-shape cost, since the service works on first run
  today.
- Licence: Apache 2.0 is claimed on the model card. The checkpoint, the
  ModernBERT base and the training data licence each still need to be
  confirmed before any use.

## Hosted versus local

| | Local Laya | Hosted Jev |
|---|---|---|
| Privacy | Request text stays in the pod | Request text, and possibly KB snippets, go to a third party |
| Availability | Own process, own failure | Vendor outage or timeout on every governed action |
| Cost | Memory, image size, cold start | Per-call price (not found), plus latency |
| Reproducibility | Pinned weights, though quantisation and runtime can change outputs | Vendor can change the model |
| Fit with repo rules | Same shape as `embeddings.py` | Breaks "no external API at query time" |

"Local only" is the outcome. No public Jev weights were found, which is weak
evidence rather than proof.

## Failure behaviour (required of any integration)

- A model may only add to the governed result. The floor (keywords, globs,
  commands) always applies, so a model failure leaves today's behaviour.
- On load failure or timeout, the deterministic path runs and the failure is
  logged and counted. A missing dependency or bad model path fails loudly at
  startup when the mode is enabled, as `embeddings.py` does.
- Silent false negatives are the dangerous error, so the threshold favours
  recall. The Laya card's warning that its boolean primitive can answer "no"
  with high confidence on positive input must be tested directly, with the
  neutral two-option encoding it suggests.
- Operators can no longer read a model decision off a rule list, so any
  model-driven consult demand must log the score and the model version.

## Integration sketch (only if the adoption bar is met)

- New extra `decision-model`, lazy imports, `KB_INTENT_MODEL` unset by
  default, nothing imported when unset, default path byte-for-byte unchanged.
- Implements the existing `IntentClassifier.classify` signature as a wrapper:
  result is governed if the floor says so or the model score is over a
  recall-favouring threshold, with the signal `model:<name>` in `signals`.
- Shadow mode first: score and log, do not change the gate.
- Gate clearance code (`uncovered_signals`) is untouched. A `model:` signal
  needs an explicit coverage rule decided in a separate issue.
- Candidate screening, if pursued, goes after the search call in
  `kb_consult_fn` and before `rules` and `rule_ids` are built, reports how many
  hits were dropped, and retains uncertain candidates.

## Adoption bar (kept from the issue, to be challenged)

At least 20% fewer irrelevant rules at matched recall (paired 95% CI excludes
zero), no regression in exact-match or lifecycle behaviour, no increase in the
missed-governed rate, warm CPU p95 overhead at most 100 ms within an explicit
memory budget, and a usable recall-favouring threshold after calibration (Brier
and expected calibration error on our own data).

## Labelled data

Used: the 52 hand-written cases above, nothing else.

Needed for a credible evaluation:

- Real or realistic agent prompts and file or command actions, with intent
  labels from at least two people who did not write the classifier, with
  agreement reported.
- Per-hit applicability judgements for retrieved candidates (#288), including
  tasks that touch several rules, negation, and adversarial wording.
- Separate training, calibration and test splits, split by project or topic.
- A permitted source. The server does not collect labelled pairs today. Audit
  events hold no query-to-decision labels. Telemetry (#32) is one source, an
  expert-labelled set or a contributed dataset are others.

## Findings that feed back into #288

- Screening only the returned hits (K up to 5 on consult) keeps cost
  independent of corpus size, but it cannot recover a governing document
  retrieval did not return. Reranking over the overfetched pool can, so
  compare them at the same context budget.
- The hit carries snippet, not `applies_when` or body, so the representation
  choice and the ~320 token state budget decide cost and information loss.
  Not measured here.
- Threshold the probability of applicability, retain uncertain hits, report
  dropped-but-governing rate and context saving together.
- The per-hit applicability baseline is still to be produced.
- Same extra, lazy import and default-off rules apply as for the intent model.

## Left for the product manager

Nothing in this repository can post to the issue tracker. The PM should link or
paste this document on #383 and on the closed #288, and decide whether to open
follow-up issues for: (1) path and keyword floor additions found by the
baseline (Helm values, CI workflow files), (2) the larger independently
labelled set, (3) an offline Laya experiment, (4) the #288 applicability
baseline.
