# How the AFIA Product Finder runs in production

Two loops keep the data right: workers that collect evidence all day, and agents that maintain the system when something changes.

```mermaid
flowchart TD
    S[Scheduler] --> Q[(Job queue)]
    Q --> C[Collectors<br/>recalls, catalogs, certificates]
    C --> I{{Exact barcode,<br/>ISBN or NDC?}}
    I -->|no| RV[Human review]
    I -->|yes| E[(Evidence ledger)]
    E --> R[Label reader]
    R --> V{{Text on the page and<br/>barcode matches?}}
    V -->|no| RV
    V -->|yes| E
    E --> A[Concern scanner and<br/>four-school assessor]
    E --> G[Gap researcher]
    G -->|try the next source| Q
    A --> O[Scanner, reports,<br/>MCP server]
    RV --> E
```

## Step by step

| Step | Starts when | Who | Produces | Gate to pass |
|---|---|---|---|---|
| 1. Schedule | Every few minutes to monthly, by source | Scheduler | One job per item | No duplicate of a job already waiting |
| 2. Collect | A job is free | Collectors | The raw record, kept as received | Within the source's rate limit |
| 3. Identify | A record arrives | Identity check | A match to one exact product | Exact barcode, ISBN, NDC or PLU |
| 4. Read | A label or page is found | Label reader | Ingredients or materials | Text appears word for word, and the barcode matches |
| 5. Assess | A label changes | Concern scanner, four-school assessor | Concerns with reasons | Every reason points to its evidence |
| 6. Fill gaps | Every 15 minutes | Gap researcher | A new try at another source | Stays open until there is evidence |
| 7. Serve | A shopper scans | Read-only views and MCP server | Evidence and what is unknown | No ruling, ever |

## When something goes wrong

| What happens | Response |
|---|---|
| A source is down | It waits longer after each try. Other sources carry on. |
| A job keeps failing | It is set aside with the reason, and shows up in `status`. |
| A worker stops | The job is released and resumes from its last checkpoint. |
| Two sources disagree | Both are kept and flagged. Nothing is overwritten. |
| The AI budget for the day is used up | AI jobs wait. Everything else continues. |
| The rules pick up the wrong text | A [known weak spot](../evals/README.md): wrong text that is on the page can pass. The accuracy tests track it. |

## What only a person can do

- Review unclear records and label photos.
- Approve the four-school reference, as a scholar.
- Merge a change, and update the server. A merge alone does not touch the running collectors.
- Start the paid Claude accuracy run.

## Run it

```bash
python -m afia_ingest migrate && python -m afia_ingest run --concurrency 6
python -m afia_ingest status      # what the operations watcher reads
```

For maintenance: open the repo in Claude Code and ask for an agent by name, for example *"Use operations-watcher."*

```mermaid
flowchart TD
    W[Operations watcher<br/>finds a problem] --> B[Source builder]
    N[New source] --> B
    B --> T{{Tests}}
    T -->|fail| B
    T -->|pass| P{{Label reading<br/>changed?}}
    P -->|yes| V[Eval runner<br/>before and after]
    P -->|no| U[Evidence auditor]
    V --> U
    U -->|problem| B
    U -->|clean| O{{Owner merges}}
    O --> D[Owner updates<br/>the server]
    D --> W
```
