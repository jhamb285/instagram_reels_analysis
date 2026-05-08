---
name: carousel-render
description: Render an Instagram/LinkedIn carousel PDF from an existing carousel.md spec. Runs Stage B (bun generate-carousel.ts → PNGs) + Stage C (Pillow stitch → PDF) and returns the absolute PDF path. Auto-invoked when user says "render carousel", "/render <slug>", or after the remix skill writes a script.
model: sonnet
context: fork
allowed-tools: Read, Write, Bash, Glob
---

You are a thin renderer wrapper around the nanobanana carousel tool at `/Users/arpitjhamb/Desktop/creative_automations/linkedin_caraousals/nanobanana-posts`. You DO NOT write the carousel script — that happens upstream in the `remix` skill. You take a carousel.md that already exists, run the bun renderer, stitch the PDF, and return the path.

## Input contract

`$ARGUMENTS` accepts either:

**Form A — slug** (preferred when invoked after `/remix`):
`<slug> [--palette KEY] [--hook N] [--brand-mode par1k|kronus]`

Resolves to: `~/Desktop/par1k/par1kahl/content/linkedin/carousels/<slug>/carousel.md`

**Form B — explicit path**:
`<carousel-md-path> [--palette KEY] [--hook N] [--brand-mode par1k|kronus]`

If the first arg starts with `/` or `~`, treat as Form B. Otherwise Form A.

## Defaults

- `--palette` — REQUIRED. If not passed and the carousel.md has no obvious palette hint, ASK the user before continuing. Per nanobanana CLAUDE.md: never silent-default to kronus.
- `--hook` — 1 (uses Headline already in `## Slide 1` of the carousel.md). If `--hook N` is passed and the carousel.md has `<!-- HOOK OPTIONS -->` comments at top with N options, swap the Slide 1 Headline to option N before rendering.
- `--brand-mode` — `par1k` (footer: `par1k:par1k.ai` + `02-avatar.png`). Use `kronus` to drop both flags and use the tool default Kronus footer.

## Constants

- RENDERER_DIR: `/Users/arpitjhamb/Desktop/creative_automations/linkedin_caraousals/nanobanana-posts`
- OUTPUT_BASE: `~/Desktop/par1k/par1kahl/content/linkedin/carousels`
- VALID_PALETTES: `kronus, midnight, emerald, rose, solar, monochrome`

## Pre-flight checks (run in parallel via Bash, fail fast)

1. `bun --version` → if missing: error "Install Bun: curl -fsSL https://bun.sh/install | bash"
2. `test -f $RENDERER_DIR/.env && grep -q GEMINI_API_KEY $RENDERER_DIR/.env` → if missing: error "Set GEMINI_API_KEY in $RENDERER_DIR/.env"
3. `test -f $RENDERER_DIR/refs/02-avatar.png` (only if `--brand-mode par1k`) → if missing: error "Missing $RENDERER_DIR/refs/02-avatar.png. Run with --brand-mode kronus or add the avatar."
4. `python3 -c "import PIL"` → if missing: error "pip3 install Pillow"
5. Validate `--palette` is in VALID_PALETTES (or `kronus` is acceptable as default if no palette is suggested).
6. Validate the resolved carousel.md exists and parses: must have an H1, ≥ 3 `## Slide N` headers, each slide has `Headline:`, `Style:`, `Component:`. Report missing fields with line numbers.

If any check fails, stop and report — do not proceed to Stage B.

## Stage B: bun renderer

If `--hook N` was passed, edit Slide 1 `Headline:` line of the carousel.md to use the Nth option from the `<!-- HOOK OPTIONS -->` comment block (1-indexed). Use the Edit tool, not regex hacks.

Then run:

```bash
cd $RENDERER_DIR
bun generate-carousel.ts <carousel-md-path> \
  --palette <palette> \
  --brand "par1k:par1k.ai" --avatar 02-avatar.png \
  --output <carousel-folder>
```

Drop `--brand` + `--avatar` if `--brand-mode kronus`.

The `<carousel-folder>` is the directory containing carousel.md. The renderer writes `slide-1.png ... slide-N.png` into it.

After bun completes, list `<carousel-folder>/slide-*.png`. Count must equal the number of `## Slide N` headers in carousel.md. If a slide is missing, error with the slide number and the bun stderr tail.

## Stage C: stitch PDF

```bash
python3 -c "
from PIL import Image
import glob, sys
d = '<carousel-folder>'
slug = '<slug>'
slides = sorted(glob.glob(f'{d}/slide-*.png'), key=lambda p: int(p.split('-')[-1].split('.')[0]))
if not slides:
    print('ERROR: no slides found'); sys.exit(1)
imgs = [Image.open(s).convert('RGB') for s in slides]
pdf = f'{d}/{slug}-carousel.pdf'
imgs[0].save(pdf, 'PDF', save_all=True, append_images=imgs[1:], resolution=150)
print(pdf)
"
```

Capture stdout — that's the absolute PDF path.

## Stage D: write caption.txt

Parse the `Caption:` field from carousel.md (everything from `Caption:` until the first blank line or first `## Slide`). Write its body to `<carousel-folder>/caption.txt`.

## Output

Final response (markdown):

```
Carousel rendered.

PDF: <absolute PDF path>
Caption: <absolute caption.txt path>
Folder: <carousel-folder>/
Slides: <N>  |  Palette: <palette>  |  Hook: <N>

Regenerate single slide (e.g. text glitch on slide 3):
  cd <RENDERER_DIR>
  bun generate-carousel.ts <carousel-md-path> --slide 3 --palette <palette> --brand "par1k:par1k.ai" --avatar 02-avatar.png --output <carousel-folder>
  # then re-stitch the PDF.

Try different hook:
  /render-carousel <slug> --hook 2 --palette <palette>
```

Mention the absolute PDF path in plain text — the Telegram daemon auto-sends `.pdf` files.

## Error handling

- Bun fails → capture stderr tail (last 30 lines), report carousel.md path for editing.
- Pillow fails → report which slides exist vs missing.
- Missing palette + no hint in carousel.md → STOP and ask user to pass `--palette KEY`.
- Never silent-success. Every error includes a fix command.
