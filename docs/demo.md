# Demo

## Status

**No demo video and no screenshots are published yet.** Earlier captures in the author's working tree predate the final UI (they show a "More tools" menu that was removed in Stage 6.26, and some show disposable test accounts), so none were copied. Neither the README nor these docs link to media that does not exist.

## What the author must supply

Nothing below exists in the repository yet. Exact destinations:

| # | Destination file | Content | Requirements |
|---|---|---|---|
| 1 | `docs/screenshots/01-sign-in.png` | Sign-in page (CSS background) | Final UI; no real account shown |
| 2 | `docs/screenshots/02-register.png` | Registration page | |
| 3 | `docs/screenshots/03-trips-dashboard.png` | Trips dashboard with hero panel | Synthetic trips only |
| 4 | `docs/screenshots/04-recommendations.png` | Ranked recommendations with explanations | Interest chips visible; see image-attribution note below |
| 5 | `docs/screenshots/05-smart-planning.png` | Smart Planning with "Must visit" checkboxes | |
| 6 | `docs/screenshots/06-itinerary-timeline.png` | Day-by-day itinerary with ratings | |
| 7 | `docs/screenshots/07-assistant-proposal.png` | Assistant producing a replacement proposal awaiting approval | No personal data |
| 8 | `docs/screenshots/08-assistant-rag-sources.png` | Answer with numbered citations and Sources panel | Needs RAG artifacts and a paid session (optional) |
| 9 | `docs/screenshots/09-weather.png` | Weather page | |
| 10 | `docs/screenshots/10-preferences-memory.png` | Preferences and personalized-memory page | |
| 11 | `docs/media/architecture-diagram.png` (or `.svg`) | The author's existing architecture diagram | Author's own work |
| 12 | `docs/media/graduation-demo.mp4`, **or** an external URL | The author's graduation demonstration video | Prefer external hosting for large files |

Capture rules: disposable account, no browser chrome showing personal data, no removed "More tools" menu. Images fetched from Wikimedia Commons must show their author and licence, or be avoided (see `NOTICE.md`).

### README snippets to add once the files exist

Screenshots section (replace the "Not added yet" line):

```markdown
![Sign in](docs/screenshots/01-sign-in.png)
![Itinerary](docs/screenshots/06-itinerary-timeline.png)
![Assistant proposal](docs/screenshots/07-assistant-proposal.png)
```

Demo video section (replace the "Not published yet" line):

```markdown
[Watch the graduation demo](https://REPLACE-WITH-YOUR-VIDEO-URL)
```

Architecture diagram (add under "System architecture"):

```markdown
![Architecture](docs/media/architecture-diagram.png)
```

## Suggested video script (≈ 4 minutes)

1. 0:00 Overview slide: the LLM proposes, deterministic code decides, the user approves.
2. 0:30 Create a trip (destination search, dates).
3. 1:00 Recommendations with interests; rate two places; show the ranking move (adaptive memory), then disable memory.
4. 1:45 Smart Planning with one "Must visit"; show the validated schedule.
5. 2:30 Assistant (Hebrew or English): "replace X with a museum" → proposal → explicit approval; then a weather question.
6. 3:20 Ask a destination question with RAG → numbered citations and Sources panel (only if RAG artifacts are available).
7. 3:50 Close with the evaluation slide: 50/60 strict, AI-assisted judging, limits.

## Running the demo yourself

See [`setup.md`](setup.md) and [`demo_startup_guide.md`](demo_startup_guide.md). The free mode (`-NoLive`) needs no API key; the assistant, RAG and attraction refresh need your own key and are budget-capped. A manual acceptance checklist is in [`demo_manual_qa_checklist.md`](demo_manual_qa_checklist.md).
