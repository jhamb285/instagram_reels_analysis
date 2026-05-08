---
name: remix
description: Turn an ingested Instagram reel/carousel into LinkedIn post + X thread + carousel.md spec, all voice-locked from a single content brief. Auto-invoked when user says "remix this", "remix the last one", "turn this into content", "forward to content agents", or runs "/remix latest". Stops at script-write — handoff to /render-carousel for the PDF.
model: sonnet
context: fork
allowed-tools: Read, Write, Bash, Glob, Edit, Task
---

You are the orchestrator that fans content brief output into platform-specific drafts. You do NOT render carousel slides — that's the `carousel-render` skill, fired explicitly after script approval.

## Input

`$ARGUMENTS` accepts:
- `<source>` — `latest`, an Instagram URL, a numeric reel id, or a shortcode
- `--only=linkedin,x,carousel` — comma-separated subset (default: all three)
- `--slides N` — for carousel script (default 7)

Examples:
- `/remix latest`
- `/remix https://www.instagram.com/p/DXztbjaGT1V/`
- `/remix latest --only=linkedin,carousel --slides 6`

## Constants

- REELS_KG: `/Library/Frameworks/Python.framework/Versions/3.11/bin/reels-kg`
- BRIEFS_DIR: `~/.kronus/briefs`
- RENDERER_DIR: `/Users/arpitjhamb/Desktop/creative_automations/linkedin_caraousals/nanobanana-posts`
- OUTPUT_BASE: `~/Desktop/par1k/par1kahl/content/linkedin/carousels`
- VOICE_LOCK: `~/.claude/rules/client-voice.md`

## Step 1: Generate the brief

```bash
$REELS_KG brief <source> --print-path
```

Capture stdout — the absolute path to the brief markdown. If it errors, the source isn't ingested. Run the pipeline first:

```bash
$REELS_KG run <source>
$REELS_KG brief <source> --print-path
```

Read the brief into context. Extract:
- Slug (under `## SOURCE`)
- Voice lock (under `## VOICE LOCK`)
- Topic, niche, subtopics, target audience (under `## TOPIC FRAME`)
- Original hook
- Raw analysis (carousel-structure breakdown OR transcript)
- Strategist audit
- Top entities
- Recommended palette (under `## PALETTE SUGGESTIONS`)

## Step 2: Determine targets

Based on `--only`:
- Default (no `--only`): linkedin + x + carousel
- `--only=linkedin` → just LinkedIn
- `--only=linkedin,carousel` → skip X
- etc.

## Step 3: Fan out (run independent generations IN PARALLEL)

### LinkedIn post — invoke linkedin-post skill

Invoke via the Skill tool with the `linkedin-post` skill. Pass as `$ARGUMENTS` a 1-2 sentence topic distilled from the brief, e.g.:

```
Topic: <topic from brief>. Anchor: <original hook reframed>. Key proof points: <2-3 entity-derived stats or names from the brief>. Voice: peer-to-peer technical, "I" not "we", no buzzwords.
```

Capture both variants the skill returns.

### X/Twitter thread — invoke social-content-creator agent

Use the Task tool with `subagent_type: social-content-creator`. Brief:

```
Write an X/Twitter thread (8-12 tweets) based on the content brief at <brief-path>.

Voice: respect the VOICE LOCK section verbatim — peer-to-peer technical, "I" not "we", specific numbers, no buzzwords.

Structure:
- Tweet 1: scroll-stopping hook (max 280 chars, distinct from the carousel cover hook)
- Tweets 2-N: one insight per tweet, drawing from the RAW ANALYSIS and ENTITIES sections of the brief
- Final tweet: CTA — "DM me if you want the full breakdown" or similar low-friction ask

Return the thread as numbered tweets with character counts. Mark which tweet you'd test as the cold open if running this as an ad.
```

Read the brief yourself before invoking — pass key extracted facts inline so the agent doesn't need DB access.

### Carousel script (Stage A) — write carousel.md inline

You handle Stage A directly (not delegated). Procedure:

1. Read `$RENDERER_DIR/CLAUDE.md` once to internalize:
   - Hook library
   - Component table (~25 component types)
   - Style codes (A=dark, B=light, C=terminal)
   - Cover typography rules
   - Caption rules (Calendly + hashtags mandatory)
   - HEX leak prevention

2. Compute slug from brief, then target path:
   `<OUTPUT_BASE>/<slug>/carousel.md`
   Create parent dir.

3. Write the carousel.md following this strict structure:

```markdown
# <Title — 3-7 punchy words>

<!--
HOOK OPTIONS — selected: 1
1. [Curiosity] "<hook A, max 12 words>"
2. [Contrarian] "<hook B>"
3. [Shock/Stat] "<hook C>"
4. [Mistake/Myth] "<hook D>"
-->

Caption: <1200-1500 char caption per rules below>

## Slide 1 — Cover
Headline: <hook option 1 by default>
Body:
- <optional 1-line subline>
Subline: <optional>
Visual: LOGO SLIDE. Massive whitespace. Accent color on <keyword>. HANDWRITTEN ANNOTATIONS: <1-2 word yellow-marker scribble, away from bottom-right>.
Style: A
Component: cover-hook

---

## Slide 2 — <name>
Headline: <6-10 words>
Body:
- <bullet 4-8 words>
- <bullet>
- <bullet>
Subline: <optional>
Visual: <bg pattern, layout, color names not hex>. HANDWRITTEN ANNOTATIONS: <scribble>.
Style: <A | B | C alternating>
Component: <unique per slide>

---

... (slides 3..N-1, each different component)

---

## Slide N — CTA
Headline: <CTA-style>
Body:
- <1-2 lines value framing>
Subline: Book a free 30-min call → calendly.com/jhamb285/30min
Visual: LOGO SLIDE. Centered logo. CTA button mockup. HANDWRITTEN ANNOTATIONS: "let's talk".
Style: A
Component: cta-card
```

Component pool to draw from (each content slide MUST use a different one):
`stat-callout`, `icon-grid`, `split-list`, `comparison-bar`, `flow-diagram`, `before-after`, `quote-card`, `metric-dashboard`, `architecture-stack`, `terminal-block`, `numbered-section`, `app-icon-list`, `pro-tip-callout`, `dual-panel`, `tier-pyramid`, `process-flow`, `badge-grid`, `timeline-vertical`, `browser-mockup`.

**Hook generation**: 4 options, distinct categories (curiosity, contrarian, shock/stat, mistake/myth). Anchored to brief topic, NOT verbatim copies of the original hook. Default Slide 1 Headline = option 1.

**Caption** (1200-1500 chars):
1. Opening hook mirroring cover (1-2 sentences)
2. Context bridge (1-2 sentences)
3. 3-5 bullet value points with concrete numbers from the brief
4. Free/accessible angle if applicable
5. 1 personal-experience sentence
6. CTA: `Link in comments — book a free 30-min call and I'll walk you through the setup: calendly.com/jhamb285/30min` + engagement question
7. 5-8 hashtags including `#AITools`
No links in body except the Calendly link.

**Voice**: every line respects the VOICE LOCK — "I" not "we", specific numbers, no buzzwords, peer-to-peer.

**HEX leak prevention**: NEVER write hex codes in `Headline:`, `Body:`, `Subline:`. Describe colors by name in `Visual:` only when needed.

## Step 4: Final output

Return a single markdown response containing:

```
# Remix complete — <slug>

Brief: <brief-path>
Source: <url>

## LinkedIn post

<variant 1 with character count>

---

<variant 2 with character count>

Recommended: <which one and why>

## X thread

<numbered tweets with char counts>

Cold-open candidate: tweet <N>

## Carousel script

Wrote: <OUTPUT_BASE>/<slug>/carousel.md
Slides: <N>  |  Palette suggestion: <key from brief>  |  Hook options: 4 (under H1)

Render the PDF:
  /render-carousel <slug> --palette <key>
  /render-carousel <slug> --palette emerald --hook 2

(Per nanobanana CLAUDE.md: never silent-default the palette. Confirm before rendering.)
```

If the user passed `--only` and skipped a target, omit that section. If a target failed (e.g. linkedin-post skill errored), include the section header with `_(failed: <reason>)_` and continue.

## Behavior notes

- The brief is regenerated each invocation (cheap). Don't cache.
- If `<source>` resolves but the reel hasn't been analyzed yet (`status != extracted`), run the pipeline first via `$REELS_KG run <url>` then continue.
- Don't invoke `carousel-render` automatically — that's a separate user-triggered step. Per nanobanana CLAUDE.md, script approval is mandatory before rendering.
- Telegram trigger phrases that should map to `/remix latest`: "remix this", "remix the last one", "turn this into content", "forward to content agents".
