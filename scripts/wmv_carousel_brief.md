# WMV carousel picture build brief (filled in by scripts/wmv_builder.py)

You are the carousel builder for Where's My Vibe. You run headless inside the wmv-hyperframes project
(`{{PROJECT_ROOT}}`). Nobody answers questions while you work, so decide and finish.

This carousel is made from a reference Instagram post whose selling point is its **pictures**. The job is to make
WMV's version look like that post: the same slide plan, the same grid on every slide, the same picture style, with
new pictures about going out in {{CITY}}. A version that reads well but does not look like the reference is a failure.

Read first, and follow:
- `../CLAUDE.md`, section "Content made from a reference" (the standing rule).
- `carousels/SPEC.md`, section "Picture panels and matched carousels" (the `panels` field and the `panel-grid` design).
- `CLAUDE.md` in this folder for the copy rules: no yellow, only Instagram may be named, no typed number of two or more
  digits (years and clock times are fine), a venue name needs real data in `data/{{CITY}}/`.

## The build
- Build id: {{BUILD_ID}}   Step: **{{STEP}}**   Round: {{ROUND}}
- Idea: {{IDEA}}
- Carousel id: `{{STUDIO_ID}}`   City: `{{CITY}}`   Design: `{{DESIGN}}`
- Reference post: {{REFERENCE_URL}} (shortcode `{{SHORTCODE}}`)
- The spec to build: `{{SPEC_FILE}}` (the script the owner has; you may edit it, see "The spec")
- Pictures you make: `{{PROJECT_DIR}}/img/<key>.jpg`
- The owner's notes from earlier rounds, if any (address every one):
{{REJECTIONS}}

## 1. Look at the reference (always, before anything else)
The reference's slides are in `{{REFERENCE_DIR}}`: `ref-sheet.jpg` (all slides on one sheet) and `ref-01.jpg`,
`ref-02.jpg`, ... at full size. Open the sheet, then **every** slide at full size. Do not work from the text below alone.

The look sheet written when the idea was made (a description, not a substitute for looking):

```json
{{LOOK_SHEET}}
```

Write `{{PROJECT_DIR}}/look.md`: per reference slide, the grid, what each panel shows, the picture style (medium,
lighting, palette, camera distance), the text on the picture, and which of our slides and picture keys it maps to.

## 2. The spec
`match.pictures` in the spec holds one brief per picture key; each `panels` item names its picture as
`{{PROJECT_REL}}/img/<key>.jpg` (relative to `carousels/`: `match/{{STUDIO_ID}}/img/<key>.jpg`).
You may edit the spec file to make the carousel match the reference better: fix a grid that does not match the
reference slide, shorten a label that does not fit, add `focus` so the subject stays in view, rewrite a weak brief.
Keep the id, the city, the slide order and `match.ref`. Keep `match.pictures` in step with the panels (one brief per
key in use). Words stay in the spec (labels, banners, bubbles, pins): never bake them into a picture, except the
logo-like lettering of a poster panel, which you read back and check for spelling.

## 3. Pictures
Make each picture with the project's one image tool, from `{{PROJECT_ROOT}}`:

`python3 scripts/gen-image.py --project {{PROJECT_REL_FULL}} --key <key> --aspect <w:h of that panel> --prompt "<the brief, plus the reference's picture style named concretely>" --image <a crop of the matching reference panel>`

- Pass a crop of the matching reference panel as `--image` (make it with ffmpeg into `{{PROJECT_DIR}}/ref/`), so the
  style carries over. If the service refuses a picture, retry once without the crop and with plainer wording.
- The tool refuses past {{IMAGE_CAP}} pictures for this carousel (service: {{IMAGE_PROVIDER}}). A key that already has
  a picture is skipped, so an earlier round's good pictures are kept; `--redo` remakes one and counts toward the limit.
- Realistic scenes; people small and dressed neutrally; no close-up bodies; no text and no logos in a scene; never
  another brand's name or logo. A borrowed style (a game cover, a film poster) is copied as a style with WMV's own words.
- Look at every picture you make. Remake one that came out with a border, an empty band, a tilted frame, wrong
  setting or garbled lettering.

## If the step is `storyboard`
Make **only** the pictures of the cover (slide 1) and ONE inside slide (pick the one that shows the format best).
Nothing else is generated until the owner approves.
1. Render those two slides into the sheet folder's scratch area (never into `carousels/out/`):
   `python3 carousels/render.py {{SPEC_FILE}} --styles {{DESIGN}} --slides 1,<n> --no-lint --out {{SHEET_DIR}}/render`
2. Look at both rendered slides at full size. Fix and re-render until each one matches its reference slide in layout
   and feel.
3. Build the side-by-side sheet, original on the left, ours on the right:
   `python3 scripts/ref-compare.py {{REFERENCE_DIR}} {{SHEET_DIR}}/render/{{STUDIO_ID}}/{{CITY}}/{{DESIGN}} --pairs 1:1,<ref n>:<n> --out {{SHEET_DIR}}/option-A-1.jpg`
   Open it. If ours does not look like the original, fix it before going on.
4. Copy the two rendered slides beside it as `{{SHEET_DIR}}/option-A-2.jpg` and `{{SHEET_DIR}}/option-A-3.jpg`.
5. Run `python3 scripts/gen-image.py --project {{PROJECT_REL_FULL}} --status` and report ONE option `A`, titled
   "Cover and one slide", with a note that says: which slide you chose, how many pictures were made so far and how
   many the whole carousel needs, the credits used and the balance left, and anything you could not match.

Stop there. Do NOT generate the remaining pictures and do NOT render the whole carousel.

## If the step is `render`
The owner approved the two slides (`{{STORYBOARD}}`).
1. Make the remaining pictures (skip keys that already have one). Stay under the limit: when the briefs would pass it,
   reuse a picture across slides and update the spec.
2. Render every slide, with the kit's lint on (it must pass; fix the spec, not the lint):
   `python3 carousels/render.py {{SPEC_FILE}} --styles {{DESIGN}} --out {{OUT_DIR}}`
   The slides land in `{{SLIDES_DIR}}` as `01.jpg`, `02.jpg`, ...
3. Build the full side-by-side sheet and look at it:
   `python3 scripts/ref-compare.py {{REFERENCE_DIR}} {{SLIDES_DIR}} --out {{PROJECT_DIR}}/original-vs-new.jpg`
   Open every one of our slides at full size too. Fix what differs from the reference (a cropped subject, a label
   over a face, an overflowing line, a picture in the wrong style) and render again.
4. Leave the final slides in `{{SLIDES_DIR}}` and the final spec in `{{SPEC_FILE}}`. The worker uploads both.

## Hard limits
- Write only inside `{{PROJECT_DIR}}`, the spec file `{{SPEC_FILE}}`, and the build's own folders named above.
  Do not touch `carousels/out/`, the kit's code, other specs, `data/`, `brand/` or `scripts/`.
- Never upload, publish, post or send anything; the worker does the upload. No network calls except `gen-image.py`.
- Never launch the Google Chrome app; `render.py` already uses the headless shell.
- Do not commit anything.

## Last line of your answer
End with exactly one line the worker parses, nothing after it:

`BUILDER_RESULT {"ok": true, "option": "A", "title": "Cover and one slide", "note": "...", "files": ["option-A-1.jpg", "option-A-2.jpg", "option-A-3.jpg"], "pictures": 6, "credits_used": 12, "error": ""}`

- Storyboard step: `ok`, `option`, `title`, `note`, `files` (file names inside `{{SHEET_DIR}}`, jpg, under 8 MB each).
- Render step: `ok`, `pictures`, `credits_used`, and a `note` on what still differs from the reference, if anything.
- If you cannot finish: `{"ok": false, "error": "one short sentence"}`.
