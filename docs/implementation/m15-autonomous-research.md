# M15 - Autonomous Research and Source Discovery

## Scope

M15 lets Noyra autonomously identify an information gap in an active non-human goal, choose a
search method, inspect the returned candidates, and optionally switch method for one bounded
follow-up round. Operator-provided search APIs are capabilities only. They do not create goals,
queries, priorities, or instructions.

The supported configured resources are Brave Search, Bing Web Search, Tavily, and Serper. If no
search API is configured, the planner is shown only the model and browser fallback methods. The
browser method uses a lightweight public Bing RSS search surface, so it requires neither an API key
nor an extra model call. It discovers candidate links only and does not claim that a returned page
was fetched.

## Runtime Flow

1. Select active goals whose origin is not `human_proposal`.
2. Build a private context from goal state, recent non-interaction events, known sources, recent
   search hashes, and the metadata of active search resources.
3. Ask the remote model to choose `api`, `model`, `browser`, or `wait`.
4. Validate the selected goal, evidence IDs, provider ID, and duplicate-query boundary locally.
5. Execute a bounded search round. Configured API and browser searches use the action ledger and
   hourly limits; model discovery uses the model ledger and daily research-call limit. An empty or
   unavailable API/model route can try the lightweight search surface once per run, retaining both
   attempts and their outcomes. An unknown action is never automatically reissued.
6. When another round is allowed, ask the model whether the first result set is sufficient and
   permit a switch to a different available method.
7. Register distinct canonical HTTPS URLs as candidates with initial trust `0.35`, reusing an
   existing source identity and respecting operator blocks. Search does not require any existing
   active source. Model-suggested URLs and search snippets remain unverified candidates.
8. Trial-read candidates using the existing public reading capability. Trial permission is explicit:
   the ordinary reader and observation API still require active sources. A trial needs an active,
   subject-owned autonomous goal, rechecks authorization and the runtime lease before dispatch and
   evidence commit, and records the actual page as an observation before settling its action.
9. After successful reads, Noyra may follow useful sources, hold one-off evidence, abandon a
   candidate, or select a bounded set of links actually present in the pages. Following is an
   evidence-backed source revision; reading alone never enables ongoing polling. A subject can
   also stop following a source it previously chose; operator-controlled revisions take precedence.
10. Read selected links at most one level deep, sharing the same per-run read budget with search
    candidates. No JavaScript browser, topic whitelist, default domain whitelist, or per-page human
    approval is added. Optional host-scoped operator grants still apply to every request.
11. Append an immutable research record containing method choices, discovery counts, read
    attempts, observation/action receipts and attention decisions. New runs use
    `noyra-research-reading/v1`; accepted source IDs require clean actual-read receipts. Both
    research integrity checks and project acceptance validate those links. Historical records keep
    their original discovery-only contract and are not rewritten or presented as fetched evidence.
    Raw queries remain private and are represented durably by hashes.

## Configuration Panel

Authenticated operators can use the `配置` tab or these endpoints:

- `GET /api/config/search-providers`
- `POST /api/config/search-providers`
- `POST /api/config/search-providers/{config_id}/revoke`

Responses never include API keys or secret-file references. Keys are stored under
`NOYRA_DATA_DIR/secrets/search` as restricted files; SQLite stores only a reference and fingerprint.
Replacing a label revokes the previous configuration in the same database transaction. Revocation
removes secret access while retaining the immutable resource history.

## Safety and Recovery

- Only absolute public HTTPS URLs are accepted. Trial reads use the same DNS pinning, public
  address validation, redirect rejection, media/response limits, and injection classification as
  regular reads. Extracted links are candidates and receive the same checks when actually read.
- Injection-signaled pages can be recorded as untrusted observations, but cannot be promoted,
  supply continuation links, or count as accepted research evidence. Model attention choices may
  name only the sources and links in the supplied actual reads.
- At most `NOYRA_MAX_RESEARCH_READS_PER_RUN` requests are admitted for trial reading. Capability
  rate limits, project action envelopes, the existing research daily model-call limit, and the
  gateway's token/cost budgets remain in effect. Reading assessment uses bounded local excerpts;
  identical extracts are labeled as duplicates rather than independent corroboration.
- Empty or failed reads never become accepted evidence. Unchanged content updates the poll
  heartbeat without a new observation, reading assessment, or productive research result. Failed
  checks cool down; backward clock movement keeps the cooldown closed.
- Restart recovery uses action-linked observations and model ledger results. A terminal trial does
  not send another request; an interrupted trial remains unresolved/unknown rather than retrying.
- API and browser search responses are streamed under a 64 KB header-field limit, a 2 MB identity-
  encoded body limit, a total deadline, disabled redirects, and bounded connection pools. Malformed
  JSON is treated as a failed audited action.
- API and browser search actions are idempotent. Successful replays restore stored normalized
  results without repeating the network request.
- Interrupted executing actions are quarantined by the existing action-ledger recovery path.
- Planner identity belongs to the independent research lane or one exact project phase, not to
  the budget date. Existing dated keys remain readable. Unknown/executing calls and unresolved
  explicit-retry fences keep that lane waiting across day, context, resource and restart changes;
  another lane advancing the global run counter does not release them.
- A successful planner call that was not committed after a process failure is reused before the
  new-call quota check, instead of spending another model call. A matching prepared request keeps
  its old logical identity; changed request context or routing cannot be escaped by generating a
  new key. Routed prepared retries retain the existing explicit authorization requirement.
- Known-failed or locally rejected planning can create another identity after the configured
  research interval. No new identity is admitted once that purpose has two physical planning-call
  rows for the budget day; one gateway invocation can still use its existing bounded failover.
  Daily research and gateway cost/token limits still apply. Rejection receipts are idempotent;
  unknown outcomes are never converted to known failures by this scheduling policy.
- Context construction measures the final JSON character count. It removes optional history,
  compacts long goal/provider text and, when needed, reduces ranked candidates while retaining a
  real goal and evidence. The resource directory is bounded to 16 entries. Only IDs present in the
  final JSON are accepted as goal, provider and evidence candidates; bound project research keeps
  its own goal. Saved goal/provider text and the configured budget are not rewritten.
- Provider uses, provider revisions, and research runs are append-only. Unique planner-call and
  action-use indexes prevent duplicate durable commits.
- Human messages and human-proposed goals are excluded from research planning context.

## Limits

The operator controls frequency and resource ceilings through:

- `NOYRA_RESEARCH_INTERVAL_SECONDS`
- `NOYRA_MAX_RESEARCH_MODEL_CALLS_PER_DAY`
- `NOYRA_MAX_RESEARCH_CONTEXT_CHARS`
- `NOYRA_MAX_SEARCH_ROUNDS_PER_RUN`
- `NOYRA_MAX_SEARCH_RESULTS_PER_ROUND`
- `NOYRA_MAX_DISCOVERED_SOURCES_PER_RUN`
- `NOYRA_MAX_BROWSER_SEARCHES_PER_HOUR`
- `NOYRA_MAX_RESEARCH_READS_PER_RUN` (default 4, including chosen page links)

Exhausted model budget contributes directly to fatigue. Search API usage is additionally bounded by
the hourly limit saved with each configured resource.

## Audit

Windows:

```powershell
./scripts/audit-autonomous-research.ps1
```

Ubuntu:

```bash
./scripts/audit-autonomous-research.sh
```

## From private questions to research candidates

Discovery is local. It considers the latest reflective or reframing episode of each open
parent agenda (at most 32 seeds from up to 64 current open parents), plus still-current parked
origins. It also checks a separately bounded set of current accepted-topic reviews, so a burst
of unrelated recent episodes cannot bury those roots. An episode that already created a goal
or came from a follow-up cannot seed another follow-up. The question must share at
least two terms with **both** of two analyzed observations from different hosts and with
different content hashes. Retrieval folds width and case, discards common question frames,
keeps short technical terms and dotted versions, and uses adjacent pairs for Han and kana.
These features cannot merge questions or change their persistent fingerprints. Unread leads
are ranked by title overlap, then overall overlap and specificity, with stable ties.

Alongside the recent window (64 readings), a subject-local descending scan revisits up to
8 parents, 4 parked topics, 2 review candidates and 16 older hot readings per refresh.
Cursor updates share the agenda transaction; previews never advance it. This gives old
items another opportunity, not a guarantee that every pair will be compared. At most four
cold observations are sampled per scoring pass; a separate bounded reader checks local
archived evidence during review. Archive reads verify the subject, segment and observation
and never attempt cloud restoration in these matching paths. Only short prefixes live in
the per-pass cache. Unavailable or invalid bodies do not qualify as clean evidence. Host diversity
is not publisher independence, and lexical overlap is not an assessment of truth.

The highest overlap pair gives one private agenda item per refresh, with at most three open
or cooling follow-ups. Its revision records the parent thought, two event IDs and content
hashes, not a copy of the pages. An unresolved agenda remains limited to three comparisons. After the third, a deferred
question can receive a fresh agenda identity after a 30-day quiet period, but only when two
newly fetched matches with previously unused hashes are available. Prior source hashes remain
excluded across the bounded topic history. Abandoned questions
stay closed. Withdrawal stops new calls without discarding unsettled responses.

The ordinary thought worker may decline, ask for a falsifying observation or propose a candidate.
A proposal must cite a marked event, retain both eligible leads at commit, and pass the existing
motivation and daily budget checks. A normalized title and description matching a live self-goal
cannot create another one. This is not semantic deduplication. Only ordinary goal governance can
activate the candidate. Discovery does not issue a query, give a tool permission or add a budget.

After consecutive evaluated non-project searches for the actual goal, its private agenda can
ask whether candidate links need verification or a failed method should change. These hints do
not alter progress or confidence. Suggested but unselected goals do not inherit the outcomes.

## Hypothesis review and private notebook

An inquiry can use its existing thought call to compare two or three rival explanations.
Each pinned event must have an active single-observation claim (at most 320 characters).
The latest eligible revision per event is offered as an untrusted interpretation. If either is
missing, unavailable locally or cannot fit with both anchors, ordinary reflection remains available.
The model may abstain. A comparison must cite both events, identify their exact claim revisions,
state a potential falsifier, and classify each claim as support, counter, unrelated or uncertain.
Changing a statement under an existing slot or using a superseded revision rejects the comparison.

Local rules, not model-supplied scores, determine each hypothesis's qualitative state. Two
supporting positions may yield provisional support. Mixed support and counterevidence mark a
contest. Counterevidence weakens the hypothesis; two counter positions may withdraw it. Matching
hosts, content hashes, normalized claim text or DOI signals within or across reviews prevent
counting the pair as fresh independent support or grounds for a new withdrawal. DOI matching
covers the URL and first 4,096 body characters only. These heuristics can miss shared publishers
and treat a common reference as overlap; absence of a match is not proof of independence.

`IntrinsicThought.inquiry_notebook(agenda_id)` returns private, chronological comparisons for
one subject. Each is bound to the committed model call and proposal. A pair can be assessed
once; reopening with fresh material retains the earlier alternatives. History replays recorded
states without looking up today's claim text. A withdrawal here applies to the working hypothesis,
not to the underlying observations, world claims or long-term beliefs. This path does not add
model calls, publish results or grant any new authority.

## Acquisition and outcome windows

For unbound research, the first eight observations establish a baseline. If at least 75% of
the last 64 observations come from one host, subsequent planning rotates between counterexamples,
primary sources and adjacent fields. When concentration falls, corrective prompts stop but new
multi-read runs still spread candidates across hosts before filling a second slot at a host.
The planner identity pins ordering across restarts. Long unread queues reserve eight places at
each end and rotate the middle sixteen by committed non-project research round. This orders
candidates only; it does not activate a goal, authorize a fetch or increase the reading budget.

The operator view separates three samples. They overlap and must not be added together:

- Last eight linked research decisions: share of non-wait rounds with clean reading receipts,
  host concentration and exact repeated bodies. The token quotient divides all fully attributed
  research tokens by distinct analyzed clean bodies, not by searches or by accepted goals. It is
  omitted without a denominator or complete usage and reading receipts.
- Up to 32 linked decisions: a longer comparison of the same acquisition counts. A missing
  historical receipt prevents a rate calculation. This is a count window, not a calendar month.
- Last eight follow-up questions by creation order: count questions producing candidate goals,
  comparison rounds with counterevidence, source overlap, changes from the preceding comparison
  and new withdrawals. Only aggregates leave the notebook. These are not truth or success rates.

The month fixture advances a local research clock through 31 daily decisions, reopening the
store between decisions. It exercises an initially concentrated feed of repeated material,
multiple domains, a failed read and later syndication. It uses synthetic pages, controlled
model replies and explicit observation marking. Separate tests exercise real governance,
question formation and comparison recovery. None simulates a month of live provider uptime.

## Fourth stage: autonomous research topics

A private question is not a goal. The topic store records the origin thought, agenda,
reviewed observations, exact claim revisions, hypothesis slots within a thought, and any
candidate goal. It does not publish text, request more model calls, authorize tools, or
write a belief. The existing thought transaction commits the review, links, episode and
candidate together. The normal motive, capability, duplicate-goal and budget checks remain
in force. Goal governance, not the topic score, decides activation.

### Identity and scope

* Look up the normalized ordered question within the subject first. For up to 128 recent
  neighbors, a small set of English and Chinese question frames can also match. For example,
  `Why do tidal gauges drift?` and `What is the reason that tidal gauges drift?` can share
  a topic. A new alias is retired with a directed merge edge. Existing reviews, ownership
  and approvals are never pooled. Negations, measurements and word order remain significant.
* Otherwise term overlap can create up to three related edges (Jaccard at least 0.5 with
  two common terms), never a merge. This is a conservative language heuristic, not general
  semantic inference. A missed paraphrase is preferable to merging opposing claims.
* Two or three explicit, distinct questions can form an `evolving` parent and separate
  children. Lists and conjunctions are not split. Each child needs its own matching pair
  before it gets an agenda. Its idle clock starts at admission. One refresh admits at most
  one inquiry, and there are at most three open or cooling inquiry agendas.

### Review and scheduling

The initial similarity score discounts nearby topics. On comparison the review uses actual
claim origins, not a model-supplied count. Shared origins count as one source; repeated
origins and shared origins prevent fresh credit. Only support and counter classifications
are informative. Conflict means both support and counter for the same hypothesis. Gain
weights the informative fraction by 70% and the fraction of changed hypothesis states by
30%. Relative effort includes metered input and output tokens (reservations if missing)
and a retry penalty. It is not a currency estimate or a replacement for the budget ledger.

A candidate needs maturity at least 0.58, two independent observations, two or three
competing hypotheses, testability at least 0.35 and gain at least as large as effort.
Withdrawing all hypotheses defers a topic. Only a fresh qualifying comparison can create
a goal proposal. The topic becomes `proposed`; later agenda refreshes mirror activation,
pause/reconsideration, achievement and abandonment as `active`, `paused`, `completed` and
`withdrawn`. A terminal topic cannot be silently reactivated.

Idle open inquiries and resolved candidates without a fresh pair are deferred after seven
days. Do not retire an unsettled model round. Once deferred, wait at least 48 hours and
require two newer, analyzed, eligible readings with distinct hosts and unused content hashes.
A timer alone never causes a new call. A new evidence epoch clears old eligibility before
review; each agenda has at most three epochs. Discovery checks a bounded window of recent
thoughts, previously linked still-current origins, recent observations and rotating older material.
Superseded or closed parent agendas cannot re-seed an inquiry. A withdrawn source cannot
qualify through a stale cached review.

### Storage and verification

Schema 132 adds topic rows, append-only revisions and links. Schema 133 adds append-only
subject-scoped lineage. The developer runtime export is **private** and includes these
records. Do not publish it. Topic questions do not enter aggregate public metrics. Take an
encrypted pre-upgrade backup and restore the matching image for rollback. The tests cover
migration interruption, cross-subject exports, duplicate frames, separate subquestions,
rollback, a synthetic sixty-day evidence schedule and three rounds of contested hypotheses.
These simulations do not measure real-world research quality or live provider availability.

## Verification boundary

The B1 regression suite uses a fixed synthetic web world to exercise no-API search, cross-domain
reading, explicit source following, one-level limits, forged choices, capability revocation, blocked
sources, private DNS, injection, empty/unchanged content, restart recovery, project evidence and
runtime exports. It does not register external accounts or claim that live search availability,
production deployment, or long-running internet exploration has been verified. Search providers
and ordinary websites can still be unavailable or reject automated requests.


## Cross-stage Noyra research integration (2026-12-17)

The four early stages are connected by bounded, subject-scoped, read-only
projections; none of these summaries independently activates a goal, grants a
capability, creates a belief, or claims that a model result is true.

* Goal diagnostics count a bounded sample of current self-originated candidate
  revisions by source shape: validated world appraisal/affect chain, intrinsic
  thought event, ordinary direct events, and unresolved/invalid history. This is
  provenance classification, not proof of intrinsic motivation. Only the existing
  causal governance still decides eligibility.
* The operator wait diagnostic exposes a last-100-logical-call output window by
  cognition family. It distinguishes physical attempts, prepared/succeeded/failed/
  unknown states, invalid structured output, verified downstream effect, commit-only,
  rejection and unverified outcomes. Token-per-effect is withheld whenever usage is
  estimated/legacy/unknown, an attempt is unsettled, a call outcome is unknown, or
  an effect cannot be proved. Effect means a family-specific retained business
  receipt (for example analyzed observation with claim, accepted run with verified
  reading receipt, committed thought state/goal, sleep receipt, or completed local
  expression action); it is not external truth, publication delivery, or cognitive
  quality. This bounded retrospective baseline does not provide complete counters
  for unlogged preparation/selection stages and must not be treated as a live
  provider-quality benchmark.
* With at least eight analyzed observations and no dominant host, one optional
  serendipity lens is offered every eighth non-project research run. Wait-only runs
  do not advance the cadence. It asks for a useful unexpected connection without
  selecting a field or requiring a search; the ordinary goal, source, budget and
  reading gates remain authoritative. Concentrated reading retains the existing
  counterexample/primary/adjacent rotation. The scheduling identity preserves the
  lens across prepared-call restart recovery.
* A private topic dossier joins only verified topic/agenda/review/goal links. It
  reports bounded origin reflections (explicitly marked as model-reflected context,
  not evidence), current single-claim evidence, competing hypotheses and falsifiers,
  real plan/read receipts and observation status, known gaps, existing resource
  ceilings, pause/cooldown rules, and the deliberately modest milestone of a
  replayable current-evidence comparison. It never presents a reading as a research
  conclusion. No page body, prompt, provider response or cross-subject data is
  exported by this projection.
* A genuinely new follow-on question is eligible only from a current, replayable
  accepted topic review and two newer eligible readings. One directed lineage edge
  records parentage; follow-on agendas cannot recursively generate follow-ons.
  Existing three-comparison limits remain per agenda. After the third comparison,
  a new agenda identity can be considered only after 30 quiet days and two newer,
  distinct-host/content readings; prior hashes remain excluded. Abandoned agendas
  are not revived. A timer alone never schedules research.

These changes are code and synthetic-regression evidence only. Real first-instance
history, sustained cross-domain exploration, useful discovery frequency, production
model success rates, and research correctness still require separate, read-only
production observation and adequate real samples. No deployed instance is upgraded
by this work.

## Fifth stage: cross-validation, correction and growth

Schema 134 adds an append-only, per-observation evidence assessment attached to the exact
immutable world-claim revision. Each assessment records whether that observation supports,
counters or leaves the claim uncertain, whether the path is direct, indirect or unknown, and
whether freshness is current, stale or unknown, together with a bounded reason. A revision
may contain mixed evidence; causal links now preserve each item's own stance rather than
mapping the entire revision to one relation. The claim's overall status and confidence remain
a separate judgment and are never mechanically inferred from a row count.

Existing revisions are not backfilled with invented epistemic labels. Their original
observation IDs remain readable and appear as `unclassified` with unknown basis/freshness.
The older create/revise API remains compatible; it records only the stance implied by its
existing contract, while leaving basis and freshness explicitly unknown. New callers can
supply a complete assessment set, and writes reject duplicates, missing observations, extra
observations or cross-subject evidence. Revision and assessment rows are append-only, bound
to the same subject and revision, and checked by startup integrity verification.

`WorldClaimStore.evidence_history()` exposes the chronological revision trail and the stated
reason for each change. `evidence_summary()` reports per-current-revision stale/unclassified
items, identical-content groups, and a conservative independent-origin count. Evidence from
the same host or with an identical body is grouped, including transitive overlap. This is a
heuristic, not proof of common authorship: mirrors on other hosts and subtler publisher
relationships may remain undetected. No claim is treated as independent merely because it
has a different URL. Freshness is not inferred from age; it is an explicit assessment, with
rejected observations also surfaced as unusable.

For equal relevance scores the question selector prefers a pair without obvious
reprint or dependency signals in the existing 600-character reading prefixes.
It does not turn missing metadata into a new eligibility requirement or discard
an otherwise eligible sole pair. At comparison time the longer local prefixes
also check institution attribution, shared original links, canonical hosts,
shared identifiers and near copies. Detected overlap prevents counting two
versions as independent support or using them alone to dispute an existing claim.
Historical comparison decisions replay their recorded signals. This does not
reclassify the world-claim ledger. See [report grades](m26-project-execution.md#document-screening-and-optional-report-grades)
for the stricter optional acceptance contract and its limits.

Private inquiry comparisons now receive each current claim's recorded stance, basis and
freshness, exclude explicitly stale evidence, and retain the existing requirement for two
current claim revisions. A bounded, one-hop sample of explicitly related topics can bring
prior claim revisions into model context. Those revisions are labeled as memory context, not
current evidence and not a substitute for either cited claim. Shared provenance across a
related topic sets the same conservative repeated-origin signal used to prevent false
independence. Their exact revision IDs are pinned in the replay record; if a related topic's
current claim set changes, the prior review is no longer presented as current.

This stage supplies durable correction and provenance primitives; it does not claim that the
model has autonomously resolved a real-world dispute, that a directness label is objectively
true, or that explicit `related` links provide general semantic retrieval. It adds no forced
counter-search, model call, goal transition, resource increase or belief write. Production
knowledge quality and live-instance historical outcomes still require separate operational
evidence.


## Report currency, reassessment rotation and recovery

A v1 snapshot keeps its complete content hash, including the search log. The live
private dossier shows current query and reading status. That log alone is context:
it cannot change the judgment, invalidate a receipt or create another version.
Every other substantive field, including the text, citations, source state, claim
revisions, interests and topic links, participates in currency checks. External
snapshots must match the live artifact exactly or match the verified, still-current
stored head exactly. Historical deliveries remain verifiable against their original
version; verification is not permission to reuse a superseded judgment. A return to
an earlier identical body after an intervening version records `restored_after`
(the previous head ID) in the new hash instead of reusing an old decision.

Starting at schema 140, ordinary goal governance scans at most 16 selected requests
and supplies at most four live items. It advances the subject-local position in the
same transaction as a new governance record. Tail trimming advances through the
retained prefix, or one candidate if all were trimmed. An entirely stale window
advances past the last checked request. Isolated reviews, previews, retries before
commit and failed transactions do not move the position. These optional items grant
no eligibility, actions, budget or permissions.

Agenda maintenance uses one savepoint per report, due decision or dependent
follow-up. A temporarily unavailable archive or a verified plan whose goal/query
binding disagrees rolls back that item only. `ResearchReportStore.maintenance_holds()`
returns up to 64 recent outstanding holds for that subject, including reason,
attempts and retry time, without raw exceptions or search text. Held topics are
excluded from automatic selection and review follow-ups. After two hours the
ordinary topic rotation can retry the full rebuild; only success clears the hold.
Automated refresh and selection use local archive reads only. Database failures,
invalid hashes, authentication failures and unexpected exceptions still stop the
transaction. On older schemas the new state is neither read nor written.
