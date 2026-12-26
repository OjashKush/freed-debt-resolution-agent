# FREED take-home assessment

## Step 1 — Clarifying questions and proposed assumptions

### Questions, in priority order

1. **How should identity be verified across channels, and what information can each channel disclose?** A mistaken match could expose a customer's financial details.
2. **Which debts should count toward a settlement estimate, and over what period should savings be illustrated?**
3. **What should happen when neither program fits, or when income sources conflict?**
4. **What information should go to a counsellor, who owns the next response, and how should urgent cases be acknowledged outside working hours?**
5. **When do close-together messages form one turn, and which channel should receive the response?**

### Proposed assumptions

- A preverified fixture maps each channel and sender pair to a customer. Names and message text never establish identity. Unknown senders receive a neutral verification request with no account history. Channel-specific disclosure rules limit what a reply can reveal.
- Settlement estimates include only unsecured loans at least 90 days overdue and illustrate savings over a configurable 12-month period, excluding fees. Consolidation uses all outstanding balances in the current report. These choices live in a versioned policy used by deterministic tools.
- A known eligibility gap returns `no_fit` without a plan quote and offers counsellor review. Ask once for a missing fact that could change the decision; pause for human review when conflicting facts could change it. Group ordinary messages received within five seconds on the same customer and channel; a channel change starts a new turn, and urgent messages bypass the wait.

### Requirement to challenge

Escalating a request for a guarantee should not imply that a counsellor can promise a settlement. The lender decides. The system should explicitly decline to guarantee an outcome, offer counsellor clarification about options and uncertainty, and include that boundary in the handoff summary.

## Prototype progress: Steps 2–4

- `fixtures/scenarios.json` records six required scenarios and five additional cases with expectations written independently of runtime behavior. These are planned assertions, not executed results.
- `app/contracts.py` defines typed channel, loan, report, profile, estimate, plan, case, and event records.
- `app/simulator.py` provides a SQLite-backed inbound simulator for SMS, WhatsApp, email, and web chat, with preverified fictional identities, duplicate-event suppression, channel-preserving simulated replies, and tables for customers, events, plans, cases, traces, and outbox.
- `app/tools.py` implements the assessment eligibility rules, settlement ranges, and a 48-month consolidation EMI estimate using `Decimal` arithmetic. All figures and identities are synthetic.

Run the simulator from the repository root:

```sh
python3 -m app.cli --seed
python3 -m app.cli --channel sms --sender +91-90000-00001 --event-id demo-001 --body "Can you help me?"
```

## Prototype progress: orchestration and safeguards

`app/router.py` now runs intake, urgent-risk routing, identity checks, profile decisions, plan creation or reuse, human handoff, reply validation, and outbox writing. It groups adjacent same-sender/channel messages within five seconds and serializes work per resolved customer inside one process. `app/agents.py` has a deterministic intake fallback and channel-aware messenger. `app/guardrails.py` checks settlement disclosures, promise wording, and sensitive amounts on SMS and WhatsApp. These components are deliberately inspectable; no live LLM is configured in this prototype.

Example Neha cross-channel flow:

```sh
python3 -m app.cli --db .local/demo.sqlite3 --seed
python3 -m app.cli --db .local/demo.sqlite3 --channel sms --sender +91-90000-00004 --event-id neha-sms-1 --body "Can you check my current loans?"
python3 -m app.cli --db .local/demo.sqlite3 --channel email --sender neha@example.test --event-id neha-email-1 --timestamp 2026-12-26T00:00:00+00:00 --subject "Monthly income" --body "My monthly take-home income is ₹62,000."
```

## Step 3 written answers

### 1. Monday prompt change and Thursday incident

Pause affected recommendations and queued follow-ups, roll back the prompt, preserve logs and snapshots, and name an incident owner. Query the full deployment window by prompt version. Recompute each affected route from its original credit and income snapshot with an independently maintained rules implementation; treat the estimate of about 40 cases as a lead, not a verified count. Reconcile internal misroutes, queued messages, delivered guidance, and customers who acted. Invalidate stale plans, assign counsellors by urgency, send corrected explanations where needed, and track each case to closure. Add a pre-send invariant that blocks consolidation whenever any loan is overdue, then gate prompt changes with fixed and historical evaluations, shadow traffic, canary release, and alerts on policy disagreements. Keep source snapshots in the audit so a deterministic rule cannot conceal incorrect input data.

### 2. Measuring misroutes with few labels

Use all unique Profiler decisions in a fixed period as the denominator. Report missing evidence and abstentions separately. Recompute expected routes from point-in-time report and income snapshots using independently maintained rules, then flag disagreements, counsellor overrides, and shifts near decision thresholds. Draw a random audit sample from both flagged and unflagged decisions, oversampling high-risk groups. Have counsellors adjudicate against original evidence and weight observed error rates by each group’s actual traffic share. Report uncertainty, route-specific errors, missing evidence, and the resolution-to-consolidation rate. Model disagreement is a review signal; true error remains unknown without independent audits.

### 3. Sharing context across FREED

Use a stable customer ID with verified channel aliases. Persist timestamped events and a typed snapshot of sourced facts, consent, plans, and case ownership. Each fact should carry its source, effective time, recorded time, verification status, and version; preserve corrections as new events and distinguish a changed salary from conflicting values for the same period. At scale, move from SQLite to transactional storage with version checks, idempotent ingestion, per-customer ordering, and an outbox. Give agents, counsellors, and voice narrow permission-aware views. Re-read identity, safety, and active ownership before sensitive actions. Minimize raw transcript retention, redact account details, expire temporary payloads, and propagate deletion through snapshots, indexes, and caches.

## Demo and current limits

The four-minute-forty-second walkthrough should show the router and single outbound writer, Neha’s SMS-to-email state, Rahul’s estimate and guarantee handoff, Sana’s batched intents and urgent interruption, then Karan’s no-fit and Vikram’s plan reuse. `make evaluate` writes the actual replay evidence to `results/latest.json` and `results/latest.md` using the project virtual environment. The JSON fixture contains predeclared expectations; these result files contain the measured deterministic replay.

The prototype uses SQLite and in-process locks, so it is for a single-process assessment demo. Live Intake and Messenger use OpenAI structured outputs; orchestration, eligibility, calculations, and final guardrails stay deterministic. A local urgent-language rule runs before any model call; it is intentionally small and can miss paraphrases, so production needs stronger safety review and human monitoring. At 10,000 conversations per day, move to transactional shared storage, per-customer ordered workers, idempotent jobs and an outbox; size for peak traffic and model latency. Voice would need streaming, interruption handling, and cancellation of stale speech before reusing the five-second text batching policy.

## Agent Playground and Observability Dashboard

Launch the dashboard:

```sh
make dashboard
```

The Make target creates a project-local `.venv`, installs the dashboard and OpenAI SDK dependencies there, and launches the app without modifying Homebrew’s Python. The Playground writes to `.local/streamlit-playground.sqlite3`; chat and scenario replay call the same `Router` and `Simulator` as the evaluator. Choose **Live OpenAI** or **Offline replay (fixtures)** in the sidebar. The dashboard shows model calls, prompt versions, tokens, latency, retries, fallback use, and deterministic guardrail validations in the trace. Offline replay is clearly labelled and makes no OpenAI calls.

### API keys

For live mode, keep your API key in a local `.env` file at the repository root:

```sh
cp .env.example .env
```

Set `OPENAI_API_KEY` and optionally `OPENAI_MODEL` (default: `gpt-4o-mini`). You can also configure `AGENT_MODE=live` or `offline_replay`, `OPENAI_MAX_ATTEMPTS` (1–3, default 2), and the `INTAKE_PROMPT_VERSION` / `MESSENGER_PROMPT_VERSION` trace labels. `.env` is ignored by Git; never commit your key. Live mode is the default and shows a configuration error when the key is missing; it never silently switches to offline mode. Evaluations explicitly use offline replay so they are repeatable and do not require an API key. To replay interactively without a key, choose offline replay in the dashboard or set `AGENT_MODE=offline_replay`.

Install dependencies and run the dashboard:

```sh
make dashboard
```

CLI turns use live mode by default and support `--mode offline_replay` for an explicit fixture replay. `make evaluate` always runs labelled offline replay.

### Deploy on Streamlit Community Cloud

The project is ready to deploy from `OjashKush/freed-debt-resolution-agent`, branch `master`, entrypoint `dashboard.py`. In Streamlit Community Cloud, create an app from that GitHub repository and paste `AGENT_MODE = "offline_replay"` into its **Advanced settings → Secrets** before deploying. The app will start in explicitly labelled offline replay mode and will not need an OpenAI key. Since the source repository is private, Community Cloud keeps the app private by default; grant viewers access in app sharing settings if needed. The demo uses local SQLite storage, so treat its customer memory as ephemeral on hosted restarts.
