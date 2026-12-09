## WMV carousel playbook (condensed from SPEC.md and the wmv-carousels skill)

A carousel is a 1080x1350 swipe post of 7 to 9 slides, written as ONE JSON spec per city (Dubai or Bangalore). The kit renders it; you write the words and pick the layouts. Voice: casual and playful, roast the behaviour never the person, warm underneath. Resolution is relief ("Tonight is allowed.", added by the kit).

### Slide order (always)
1. `cover`: no text of its own. The kit renders it three times from `hooks`. Optional `visual: {"kind": "number|chat|still|map|cards|type"}`.
2. `stake`: the second cover, because Instagram re-serves slide 2 to people who skipped slide 1. `headline` 3 to 9 words, `body` 25 words or fewer. Says why this is about the viewer. Never setup, never names WMV.
3. Body, 3 to 5 slides, layouts from: `stat`, `list`, `chat`, `card`, `map`, `story`, `compare`, `mythfact`, `poll`, `type`. One idea each. Each body slide ends on an open loop in `loop` (8 words or fewer) that the next slide pays off. The last body slide hands straight to the recap.
4. `recap`: the one slide worth a screenshot or a save. Real names, times or shares. Readable with no context. No `loop`.
5. `close`: `payoff` (7 words or fewer), then `ask`: {"type": "save|send|comment", "text": 10 words or fewer}. Exactly one ask. No `loop`. Never write "Tonight is allowed." or the URL: the kit adds them.

One visual template per carousel. Layout does not change mid-swipe except cover and recap.

### Layout fields (names are fixed)
- stake: headline, body
- stat: kicker (4 words), value (a fact token or a word, 3 words), label (8), body? (25)
- list: headline (7), items 3-6 of {title (6), meta? (8)}, body? (25)
- chat: headline? (7), sub? (8), messages 1-6 of {from: "them" | "me" | "group:<Name>", text (12 words)}, body? (25)
- card: headline?, events 1-3 of {title, venue, area, time, category, handle?}. Only with real event data; otherwise do not use.
- map: headline (7), areas 2-5 of {name, note? (6)}, body?. Only with area data.
- story: needs a real footage clip id and handle; do not use unless the idea notes name one.
- compare: headline?, left and right {label (4), value? (3), note (10)}
- mythfact: myth (10), verdict "Myth" | "Fact" | "Half true", fact (25)
- poll: question (8), options 2-3 of {key "A" | "B" | "C", text (6)}
- type: headline (9), body? (25)
- recap: headline (6), items 3-6 of {title (6), meta? (8)} or answer (12)
- close: payoff (7), ask {type, text (10)}

### Cover hooks (top-level `hooks`, exactly three, ids a, b, c, three DIFFERENT types)
- `question`: a question or playful jab at the viewer.
- `guess-reveal`: asks for a guess; the real number is the punchline on the sub line, never in the cover headline.
- `phone-moment`: a tiny phone or night moment the viewer recognises as their own. (`jab` is also a valid type.)
Rules: cover 8 words or fewer, sub 12 words or fewer or null. The number is the punchline, never the opener. Self-diagnosis beats lecture: the viewer sees something they have actually sent, typed, saved or skipped. Add something specific when generic (a named tension, a very specific noun, "this week"). No WMV on the cover. No emojis.
Never reuse or lightly reword the rejected shapes: stat-led statements ("45 minutes. Zero plans."), POV labels, abstract enemy claims ("Who decided you're staying in? Not you."), vague teases and countdowns, "Stop scrolling", app-sprawl lines ("How many apps..."), "Search 'what's on tonight'. Good luck.", read receipts, receipts and check-in lists, "We read..." openers, "Rate your Friday".
Picked for the pattern: "idk, you pick", "let's just stay in", "name the last new place you went to", "your phone had a big Friday", "free entry pays them nothing, so it's not listed", "guess how many venues... how many do you follow?".

### Pick shape, mechanic, styles from what the viewer does with it
| idea is | shape | mechanic | primary style |
|---|---|---|---|
| a number to guess | guess-reveal | guess | big-number |
| two real options | this-or-that | pick-a-side | event-cards or story-frame |
| a belief about the city | myth-fact | guess | type-led |
| a set to act on this week | guide | save | event-cards |
| a person in a moment | persona-story | find-yourself | chat |
| a sequence over hours or days | timeline | save | event-cards or map |
| a tiny phone moment taken apart | anatomy | send | chat |
| where things are | map-tour | save | map |
| one city or day against another | league | pick-a-side | big-number |
| a type to recognise | which-one | find-yourself | type-led |
| how the machine works | machine | guess or send | story-frame |
| a joke a friend should get | send-this | send | chat or type-led |
`styles` is exactly two different values [primary, alternate] from: type-led, big-number, story-frame, map, chat, event-cards, cream, marker. Use story-frame only with a real clip, map only with area data.

### Top-level fields (all required unless marked)
`id` (given in the task, keep it exactly), `series` (given, one capital letter), `city` ("dubai" or "bangalore"), `title` (working title), `angle` (exactly one of A1, A2, A4, A5, A6, A7, A8, A9, A10, A11, A12; never A3), `pillar` (one behavioural pillar, e.g. "Curiosity Gap", "FOMO", "Social Proof", "Identity", "Scarcity", "Zeigarnik Effect", "Paradox of Choice", "Peak-End Rule", "Contrast Effect", "Nostalgia"), `persona` (string or null), `shape`, `mechanic`, `styles`, `date_bound` (true when it names specific events or dates), `hooks`, `slides` (7 to 9), `caption`, `hashtags` (3 to 5, lowercase, no #), `alt` (one plain description per slide, same count as slides), `facts_used` (list), `media` (list, usually empty).
Caption: hook line, 3 to 5 short lines, one ask that matches the close. Straight quotes.

### Numbers and facts
Any figure of two digits or more must be a `{{token}}` that resolves from the facts sheet. You do NOT have the facts sheet here, so do not type counts at all: use words ("five friends"), shares described in words, or tokens the idea notes explicitly give you. Allowed typed: clock times ("6 pm"), the year, "24 hours". Never invent a token key. Cross-city comparison uses shares, not raw counts. When a slide needs data you do not have, change the slide to a behaviour or a choice instead of a statistic.

### Copy rules (checked by the validator and the kit's lint)
- Only Instagram may be named. Say "ticket platforms", "social sites", "your maps app". Never name another brand or network.
- Never "AI", "download", "exhibit". WMV is a free website, never "an app". No emojis.
- No features WMV lacks: chat, community, bookings, ticket sales, live crowd levels, "real-time vibe". Stating a limit is fine.
- No free-events count, no community count. Dubai and Bangalore only.
- Venue names only with real data behind them; every venue still carries its own `@handle`. Without data, do not name venues.
- Roast the behaviour, never the person. Attack the incentive, never a competitor's feature gap.
- Plain direct sentences. Avoid "it's not X, it's Y" reveals, "no X, no Y, no Z" lists, and sentences that trail into extra comma clauses.
- Relief, not anxiety, at the end.
- WMV is never the first thing on the cover or the stake slide.

### Stickiness checklist (every line must pass)
1. Cover test: at thumbnail size a stranger can tell what it is and why it is for them, without WMV and without the sub line.
2. Slide-2 test: the stake stands alone as a post; it raises the stakes or sharpens the question, never restates the cover.
3. Every body slide ends on a loop the next slide pays off. If slide 3 gives the whole answer, move it to slide 5.
4. The recap is useful on its own (real names, times or shares a person would screenshot).
5. One ask only, matching the caption.
6. Promise equals delivery: if the cover implies a full list, the recap is complete.
7. Do the city versions as separate writing; never translate one into the other by swapping a name.

### Minimal valid shape
{"id": "...", "series": "I", "city": "dubai", "title": "...", "angle": "A10", "pillar": "Curiosity Gap", "persona": null,
 "shape": "myth-fact", "mechanic": "guess", "styles": ["type-led", "big-number"], "date_bound": false,
 "hooks": [{"id": "a", "type": "question", "cover": "...", "sub": "..."}, {"id": "b", "type": "guess-reveal", "cover": "...", "sub": "..."}, {"id": "c", "type": "phone-moment", "cover": "...", "sub": null}],
 "slides": [{"layout": "cover", "visual": {"kind": "type"}}, {"layout": "stake", "headline": "...", "body": "...", "loop": "..."},
            {"layout": "type", "headline": "...", "body": "...", "loop": "..."}, {"layout": "poll", "question": "...", "options": [{"key": "A", "text": "..."}, {"key": "B", "text": "..."}], "loop": "..."},
            {"layout": "type", "headline": "...", "body": "..."}, {"layout": "recap", "headline": "...", "items": [{"title": "...", "meta": "..."}, {"title": "...", "meta": "..."}, {"title": "...", "meta": "..."}]},
            {"layout": "close", "payoff": "...", "ask": {"type": "send", "text": "..."}}],
 "caption": "...", "hashtags": ["dubainightlife", "dubaiweekend", "dubaithingstodo"], "alt": ["... one per slide, 7 here"], "facts_used": [], "media": []}
