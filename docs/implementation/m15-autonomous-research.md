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
parent agenda (at most eight seeds from 32 recent episodes). An episode that already created
a goal or came from a follow-up cannot seed another follow-up. The question must share at
least two terms with **both** of two analyzed observations from different hosts and with
different content hashes. The window contains up to 64 eligible observations. Matching uses
short title and local text prefixes; archived bodies are not opened for scoring. Host diversity
is not publisher independence, and lexical overlap is not an assessment of truth.

The highest overlap pair gives one private agenda item per refresh, with at most three open
or cooling follow-ups. Its revision records the parent thought, two event IDs and content
hashes, not a copy of the pages. A resolved question can return at most twice while its seed
is eligible, and only with two newly fetched, previously unused matches. Abandoned questions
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
missing, archived or cannot fit with both anchors, ordinary reflection remains available.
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

## Fourth stage: autonomous research topic formation

The fourth-stage topic layer is a durable candidate notebook between private questions and goals.
It is intentionally not another goal table. A topic has a stable normalized-question fingerprint,
its own lifecycle, maturity dimensions and append-only revisions. Agenda, observation, hypothesis,
thought and candidate-goal links retain provenance without copying private page bodies.

A topic starts at `gathering` when a private follow-up question becomes eligible. It can mature to
`candidate` only after evidence and hypothesis links are recorded. The readiness gate requires at
least two linked sources, two hypotheses, minimum testability, and expected information gain no
lower than resource cost. The score orders candidates; it never activates a goal. Existing goal
governance, capability grants, research budgets and daily limits remain the only activation and
execution boundaries. Candidate goals are linked back to the topic after a thought commit, and
later governance can accept, defer, pause, evolve, complete or withdraw the topic explicitly.

The persisted lifecycle is:

```text
discovered -> gathering -> candidate -> proposed -> accepted/active
                         \-> deferred/evolving -> paused/completed/withdrawn
```

Terminal topics cannot silently reopen. A later investigation must create a new evidence epoch or
an explicitly governed evolution. Text normalization removes whitespace and terminal punctuation
for duplicate detection, but does not claim semantic equivalence. Different wording remains a
different candidate until the evidence and hypothesis links converge. Revision and link tables are
append-only and protected by database triggers; every current row has a state hash and its revision
count is checked during integrity verification.

The topic system does not perform a model call, search, web read, permission grant, public post or
belief update while registering a question. Its transaction-local agenda integration is bounded
and idempotent. A malformed or missing topic row fails closed rather than creating a goal. This
keeps topic formation autonomous while preserving the separation `topic maturity != goal activation`.

## Verification boundary

The B1 regression suite uses a fixed synthetic web world to exercise no-API search, cross-domain
reading, explicit source following, one-level limits, forged choices, capability revocation, blocked
sources, private DNS, injection, empty/unchanged content, restart recovery, project evidence and
runtime exports. It does not register external accounts or claim that live search availability,
production deployment, or long-running internet exploration has been verified. Search providers
and ordinary websites can still be unavailable or reject automated requests.
