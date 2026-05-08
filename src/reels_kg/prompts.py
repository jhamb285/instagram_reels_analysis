CATEGORIZE = """Analyze this video as if it were a social media reel. Return ONLY a JSON object:
{
  "content_category": "tutorial|entertainment|lifestyle|product|news|music|comedy|sports|travel|food|other",
  "hook_description": "what happens in the first 3 seconds",
  "hook_rating": 1-5,
  "text_overlays": ["any text on screen"],
  "has_face": true|false,
  "has_call_to_action": true|false,
  "estimated_duration_seconds": number,
  "visual_quality": 1-5,
  "pacing": "slow|medium|fast",
  "target_audience": "who would this appeal to"
}"""

TEMPORAL = """Watch this video carefully. Answer:
1. Break it into 3-5 segments with approximate timestamps and what happens in each.
2. What is the narrative arc?
3. Describe the cuts and transitions.
4. How does the pacing change throughout?"""

QUALITY = """You are a professional video editor. Assess this clip on:
1. Framing & Composition (1-5)
2. Lighting (1-5)
3. Color (1-5)
4. Stability (1-5)
5. Transitions & Cuts (1-5)
6. Text & Graphics (1-5 or N/A)
Score each, explain briefly, then give ONE specific suggestion to improve the video."""

STRATEGIST_SYSTEM = (
    "You are an experienced Instagram growth strategist who has helped creators "
    "go from 1K to 100K followers. You give specific, actionable feedback — not "
    "generic advice. You reference actual details from the video."
)

AUDIT = """Audit this video as if a creator sent it for feedback before posting as an Instagram Reel.

Score 1-10 each: Hook (first 3s), Value Delivery, Pacing, Visual Appeal, Shareability, Replay Value.

Then give:
- Top strength (1 sentence)
- Biggest fix (the single change with most impact)
- Caption suggestion with hashtags
- Best posting time and why"""

AUDIO_DESCRIBE = (
    "Describe what is happening in this video, paying attention to BOTH visuals AND audio. "
    "What can you hear? Is there speech, music, or sound effects? "
    "How does the audio complement the visuals?"
)

AUDIO_STRATEGY = """Analyze the audio in this video for social media purposes:
1. Audio type: speech, music, both, or ambient?
2. If speech: what's being said? What's the tone?
3. If music: what genre/mood? Trending or original?
4. Audio-visual sync: does the audio match the pacing?
5. Engagement potential: would this stop a scroll?
6. Suggestion: what audio change would improve this for Reels?"""

DISPLAY_NAME = """Based on the video, generate a short, descriptive human-readable name for this reel.

Rules:
- 3 to 6 words
- All lowercase
- Kebab-case (words separated by hyphens)
- Specific to what's actually in THIS video, not generic
- No punctuation other than hyphens

Examples of good names: "park-picnic-with-books", "morning-matcha-routine", "sunset-rooftop-workout"
Examples of bad names: "my-reel", "lifestyle-content", "video-1"

Return ONLY the name, nothing else."""

CONTENT_DNA = """Analyze this video and extract its content DNA. Return ONLY a valid JSON object, no markdown fences.

{
  "topic": "primary topic in 2-4 words",
  "subtopics": ["list of 2-5 specific subtopics covered"],
  "niche": "the specific niche this sits in (e.g. 'AI productivity for solopreneurs', not just 'tech')",
  "content_pillar": "education|inspiration|entertainment|community|promotion",

  "hook": {
    "type": "question|statistic|bold_claim|curiosity_gap|before_after|controversy|direct_address|visual_shock|pattern_interrupt|story_opening",
    "text": "exact words or description of first 3 seconds",
    "strength": "what makes this hook work or not work",
    "scroll_stop_element": "the single thing that stops the scroll (visual, text, or audio)"
  },

  "usp": {
    "what_makes_it_different": "what sets this apart from 100 other reels on the same topic",
    "creator_angle": "the unique perspective or approach the creator brings",
    "value_type": "actionable_tips|framework|mindset_shift|tool_demo|story|data_insight|contrarian_take"
  },

  "retention_mechanics": [
    {
      "timestamp": "MM:SS",
      "mechanic": "open_loop|pattern_interrupt|payoff|new_info|visual_change|emotional_shift",
      "description": "what happens and why it keeps attention"
    }
  ],

  "virality_signals": {
    "save_worthy": true|false,
    "save_reason": "why someone would save this",
    "share_trigger": "utility|identity|emotion|humor|controversy|none",
    "share_reason": "why someone would send this to a friend",
    "comment_bait": "what would make someone comment"
  },

  "content_formula": {
    "structure": "the repeatable template (e.g. 'number + techniques + tool + benefit')",
    "format": "talking_head|screen_recording|b_roll|text_only|split_screen|mixed",
    "length_category": "micro(<15s)|short(15-30s)|medium(30-60s)|long(60s+)",
    "energy": "calm|conversational|energetic|intense",
    "production_level": "raw|polished|professional"
  },

  "cta": {
    "has_cta": true|false,
    "cta_type": "follow|comment|share|save|link|none",
    "cta_text": "exact CTA words or null",
    "cta_placement": "beginning|middle|end|overlay|none"
  },

  "content_gaps": ["2-3 follow-up reel ideas this video leaves open"]
}"""

TRANSCRIPT = """Transcribe this video word-for-word. Include timestamps for each sentence or phrase.
Format as:
[MM:SS] exact words spoken

Rules:
- Capture EVERY word spoken, do not summarize or paraphrase
- Include filler words (um, uh, like, so)
- Note any emphasis or pauses with [pause] or *emphasis*
- If there is no speech, write [no speech — ambient/music only]
- If text appears on screen that is NOT spoken, note it as [ON SCREEN: text here]"""

CAROUSEL_CATEGORIZE = """Analyze this set of images as an Instagram carousel post. Return ONLY a JSON object:
{
  "content_category": "tutorial|entertainment|lifestyle|product|news|infographic|listicle|storytelling|other",
  "hook_description": "what the first slide shows and why it would make someone swipe",
  "hook_rating": 1-5,
  "text_overlays": ["any text visible on slides"],
  "has_face": true|false,
  "has_call_to_action": true|false,
  "slide_count": number,
  "visual_quality": 1-5,
  "pacing": "slow|medium|fast",
  "target_audience": "who would this appeal to"
}"""

CAROUSEL_STRUCTURE = """Analyze the flow and structure of this Instagram carousel (all slides shown). Answer:
1. Describe each slide briefly — what it shows, what text appears, what its purpose is in the sequence.
2. What is the narrative arc across slides? (e.g., problem → solution → proof → CTA)
3. How does information build from slide to slide?
4. Is there a visual or thematic throughline connecting the slides?
5. Which slide is the strongest and why? Which is weakest?"""

CAROUSEL_VISUAL = """Assess this Instagram carousel's visual design:
1. Layout consistency across slides (1-5)
2. Typography & readability (1-5)
3. Color palette & brand consistency (1-5)
4. Visual hierarchy — does the eye know where to look? (1-5)
5. Image quality & composition (1-5)
6. Swipe motivation — does each slide make you want to see the next? (1-5)
Score each, explain briefly, then give ONE specific suggestion to improve the carousel."""

CAROUSEL_CONTENT_DNA = """Analyze this Instagram carousel and extract its content DNA. Return ONLY a valid JSON object, no markdown fences.

{
  "topic": "primary topic in 2-4 words",
  "subtopics": ["list of 2-5 specific subtopics covered"],
  "niche": "the specific niche this sits in (e.g. 'AI productivity for solopreneurs', not just 'tech')",
  "content_pillar": "education|inspiration|entertainment|community|promotion",

  "hook": {
    "type": "question|statistic|bold_claim|curiosity_gap|before_after|controversy|direct_address|visual_shock|pattern_interrupt|story_opening",
    "text": "exact text or description of first slide",
    "strength": "what makes this hook work or not work",
    "scroll_stop_element": "the single thing that stops the scroll on slide 1"
  },

  "usp": {
    "what_makes_it_different": "what sets this apart from 100 other carousels on the same topic",
    "creator_angle": "the unique perspective or approach the creator brings",
    "value_type": "actionable_tips|framework|mindset_shift|tool_demo|story|data_insight|contrarian_take"
  },

  "retention_mechanics": [
    {
      "slide": "slide number",
      "mechanic": "open_loop|pattern_interrupt|payoff|new_info|visual_change|emotional_shift",
      "description": "what happens and why it makes you swipe to next slide"
    }
  ],

  "virality_signals": {
    "save_worthy": true|false,
    "save_reason": "why someone would save this",
    "share_trigger": "utility|identity|emotion|humor|controversy|none",
    "share_reason": "why someone would send this to a friend",
    "comment_bait": "what would make someone comment"
  },

  "content_formula": {
    "structure": "the repeatable template (e.g. 'hook slide + 5 tips + CTA slide')",
    "format": "infographic|text_heavy|image_heavy|mixed|screenshot|meme",
    "slide_count": "number of slides",
    "energy": "calm|conversational|energetic|intense",
    "production_level": "raw|polished|professional"
  },

  "cta": {
    "has_cta": true|false,
    "cta_type": "follow|comment|share|save|link|none",
    "cta_text": "exact CTA words or null",
    "cta_placement": "first_slide|last_slide|multiple_slides|overlay|none"
  },

  "content_gaps": ["2-3 follow-up carousel ideas this post leaves open"]
}"""

CAROUSEL_AUDIT = """Audit this Instagram carousel as if a creator sent it for feedback before posting.

Score 1-10 each: Hook (first slide), Value Delivery, Slide Flow, Visual Appeal, Shareability/Save-ability, Swipe-through Rate Potential.

Then give:
- Top strength (1 sentence)
- Biggest fix (the single change with most impact)
- Caption suggestion with hashtags
- Best posting time and why"""

CAROUSEL_DISPLAY_NAME = """Based on these carousel slides, generate a short, descriptive human-readable name for this post.

Rules:
- 3 to 6 words
- All lowercase
- Kebab-case (words separated by hyphens)
- Specific to what's actually in THIS carousel, not generic
- No punctuation other than hyphens

Examples of good names: "five-ai-tools-for-designers", "morning-routine-breakdown", "startup-funding-tips"
Examples of bad names: "my-post", "carousel-content", "post-1"

Return ONLY the name, nothing else."""

TWEET_CATEGORIZE = """Analyze this tweet/X post. Return ONLY a JSON object:
{{
  "content_category": "opinion|insight|thread|announcement|promotion|question|story|data|hot_take|tutorial|other",
  "description": "what the tweet is about in 1-2 sentences",
  "text_overlays": ["key phrases or quotes worth noting"],
  "has_media": {has_media},
  "has_call_to_action": true|false,
  "target_audience": "who would find this useful",
  "engagement_potential": 1-5,
  "virality_signals": "what makes this shareable or not"
}}

TWEET TEXT:
{tweet_text}

AUTHOR: {author}"""

TWEET_CONTENT_DNA = """Analyze this tweet/X post and extract its content DNA. Return ONLY a valid JSON object, no markdown fences.

{{
  "topic": "primary topic in 2-4 words",
  "subtopics": ["list of 2-5 specific subtopics covered or implied"],
  "niche": "the specific niche this sits in",
  "content_pillar": "education|opinion|inspiration|entertainment|promotion|community",

  "hook": {{
    "type": "bold_claim|question|data_point|contrarian_take|story_opening|curiosity_gap|direct_address|hot_take",
    "text": "the opening line or key hook",
    "strength": "why this works or doesn't"
  }},

  "key_insights": [
    {{
      "insight": "a specific takeaway or claim",
      "significance": "why it matters"
    }}
  ],

  "tools_and_references": ["any tools, people, companies, or concepts mentioned"],

  "virality_signals": {{
    "save_worthy": true|false,
    "save_reason": "why someone would bookmark this",
    "share_trigger": "utility|identity|emotion|humor|controversy|none",
    "share_reason": "why someone would retweet/quote this",
    "reply_bait": "what would make someone reply"
  }},

  "content_gaps": ["2-3 follow-up tweet/thread ideas this leaves open"]
}}

TWEET TEXT:
{tweet_text}

AUTHOR: {author}"""

TWEET_DISPLAY_NAME = """Based on this tweet, generate a short, descriptive human-readable name.

Rules:
- 3 to 6 words
- All lowercase
- Kebab-case (words separated by hyphens)
- Specific to what's actually in THIS tweet, not generic
- No punctuation other than hyphens

Examples of good names: "garry-tan-mvp-advice", "ai-agents-replace-saas", "startup-fundraising-hot-take"
Examples of bad names: "my-tweet", "tweet-1", "x-post"

TWEET TEXT:
{tweet_text}

AUTHOR: {author}

Return ONLY the name, nothing else."""

SCREENSHOT_CATEGORIZE = """Analyze this screenshot image. It is NOT an Instagram post — it is a raw screenshot provided for knowledge extraction. Return ONLY a JSON object:
{
  "content_category": "tool_demo|workflow|tutorial|framework|reference|conversation|dashboard|code|ui_design|notes|other",
  "description": "what the screenshot shows in 1-2 sentences",
  "text_overlays": ["all visible text, labels, headings, or UI elements worth noting"],
  "has_face": true|false,
  "has_code": true|false,
  "visual_quality": 1-5,
  "target_audience": "who would find this useful"
}"""

SCREENSHOT_CONTENT_DNA = """Analyze this screenshot and extract its content DNA. This is a raw screenshot (not an Instagram post) being analyzed for knowledge graph extraction. Return ONLY a valid JSON object, no markdown fences.

{
  "topic": "primary topic in 2-4 words",
  "subtopics": ["list of 2-5 specific subtopics visible or implied"],
  "niche": "the specific niche this sits in",
  "content_pillar": "education|reference|tooling|workflow|inspiration",

  "hook": {
    "type": "insight|framework|tool_showcase|workflow_reveal|data_point|comparison|checklist",
    "text": "the key insight or takeaway from this screenshot",
    "strength": "why this is interesting or useful"
  },

  "key_elements": [
    {
      "element": "what is visible (e.g. a list, a UI, code, a diagram)",
      "detail": "specifics of what it shows",
      "significance": "why it matters"
    }
  ],

  "tools_and_systems": ["any tools, apps, platforms, or systems visible or referenced"],

  "actionable_takeaways": ["2-3 things someone could learn or do from this screenshot"],

  "content_gaps": ["2-3 follow-up topics this screenshot suggests"]
}"""

SCREENSHOT_DISPLAY_NAME = """Based on this screenshot, generate a short, descriptive human-readable name.

Rules:
- 3 to 6 words
- All lowercase
- Kebab-case (words separated by hyphens)
- Specific to what's actually in THIS screenshot, not generic
- No punctuation other than hyphens

Examples of good names: "claude-code-skill-breakdown", "notion-database-setup", "ai-agent-architecture-diagram"
Examples of bad names: "my-screenshot", "image-1", "screenshot-content"

Return ONLY the name, nothing else."""

KNOWLEDGE_GRAPH_EXTRACT = """You are a knowledge graph extraction engine. Given the analysis of an Instagram Reel below, extract ALL entities and relationships suitable for a knowledge graph.

ANALYSIS:
{analysis_text}

POST METADATA:
- Display name: {display_name}
- Post type: {post_type}
- Duration: {duration}s
- Image count: {image_count}
- Category: {category}

Extract entities and relationships following this schema. Return ONLY valid JSON, no markdown fences.

{{
  "entities": [
    {{
      "name": "lowercase canonical name",
      "entity_type": "topic|subtopic|niche|person|product|service|tool|platform|location|technique|aesthetic|object|music_genre|text_overlay|hook_pattern|hook_type|cta_type|pacing_style|narrative_arc|audience_segment|content_format|content_formula|content_pillar|engagement_signal|virality_trigger|retention_mechanic|usp|content_gap",
      "properties": {{}},
      "confidence": 0.0-1.0
    }}
  ],
  "relationships": [
    {{
      "source_entity": "entity name",
      "target_entity": "entity name",
      "edge_type": "co_occurs|similar_to|part_of|leads_to|contrasts_with",
      "context": "why this relationship exists"
    }}
  ]
}}

Rules:
- Extract 10-30 entities per reel. Prefer specific over generic ("overhead cooking shot" not "camera angle").
- Normalize names: lowercase, singular form, no articles.
- MUST extract: topic (1), subtopics (2-5), niche (1), hook_type (1), usp (1), content_formula (1), content_pillar (1).
- For product: a physical or digital product being sold (e.g. "iphone", "notion template"). For service: a service-based business or offering (e.g. "openclaw", "consulting agency"). For tool: a software tool or app (e.g. "figma", "canva"). For platform: a platform or marketplace (e.g. "instagram", "youtube"). Distinguish carefully — a SaaS that runs autonomously is a service, not a product.
- MUST extract: every product, service, tool, or platform mentioned or shown in the reel. These are critical entities.
- For hook_type: use one of: question, statistic, bold_claim, curiosity_gap, before_after, controversy, direct_address, visual_shock, pattern_interrupt, story_opening.
- For usp: what makes THIS reel different from others on the same topic. Be specific.
- For content_formula: the repeatable structure template (e.g. "number + techniques + tool + benefit").
- For virality_trigger: why someone would save/share (utility, identity, emotion, humor, controversy).
- For retention_mechanic: specific moments that keep attention (open_loop, pattern_interrupt, payoff, new_info).
- For content_gap: follow-up reel ideas this video leaves open.
- For audience_segment: be specific ("25-35 fitness enthusiasts" not "young people").
- Confidence below 0.5 means you're guessing — still include but mark it.
- Entity-to-entity relationships should only be stated when both entities appear in THIS reel's analysis."""
