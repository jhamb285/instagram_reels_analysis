"""Idea discovery: scoring components, MMR diversity, feedback weights, generation (mocked LLM)."""
from __future__ import annotations

import json
import shutil

import pytest

from reels_kg.wmv import config, ideas
from reels_kg.wmv.db import WMVDB
from reels_kg.wmv.ideas import (
    Candidate, DiscoveryError, Filters, IdeaTuple, JaccardSimilarity, ScoreWeights, Snapshot, compute_weights,
    discover, mmr_select, rank, record_feedback, score_tuple,
)
from reels_kg.wmv.ideas_prompt import MockIdeaClient
from tests.wmv.ideas_fixtures import build_mini_graph, mini, no_sources  # noqa: F401


def _tuple(g, angle="A1", persona="larry", emotion="Belonging", fmt="fmt_ab", **kw) -> IdeaTuple:
    return IdeaTuple(g[angle], g[persona], g[emotion], g[fmt], **kw)


def _score(g, tup, weights=ideas.DEFAULT_WEIGHTS):
    snap = Snapshot.load(g.db)
    sim = JaccardSimilarity()
    sim.fit(ideas.novelty_corpus(snap))
    return score_tuple(snap, tup, sim, compute_weights(g.db, snap), weights)


# ── Similarity ──

def test_shingles_include_bigrams_and_drop_stopwords():
    assert ideas.shingles("The plan dies") == {"plan", "dies", "plan dies"}


def test_jaccard_of_empty_sets_is_zero():
    assert ideas.jaccard(set(), {"a"}) == 0.0


def test_jaccard_similarity_identical_text_is_one():
    sim = JaccardSimilarity()
    sim.fit(["rooftop or basement tonight"])
    assert sim.max_similarity("rooftop or basement tonight") == 1.0


def test_jaccard_similarity_empty_corpus_is_zero():
    sim = JaccardSimilarity()
    sim.fit([])
    assert sim.max_similarity("anything") == 0.0


# ── Scoring components ──

def test_novelty_is_one_with_nothing_similar(mini):
    assert _score(mini, _tuple(mini, "A3", "priya", "Curiosity", "fmt_split")).novelty > 0.9


def test_novelty_drops_when_an_idea_already_covers_the_tuple(mini):
    tup = _tuple(mini)
    before = _score(mini, tup).novelty
    idea = mini.db.upsert_node("idea", "Larry idea", status="new")
    for member in tup.members().values():
        mini.db.upsert_edge(idea, member, "derived_from")
    assert _score(mini, tup).novelty < before


def test_similarity_is_pluggable(mini):
    class Always:
        def fit(self, corpus):
            self.n = len(corpus)

        def max_similarity(self, text):
            return 1.0
    snap = Snapshot.load(mini.db)
    sim = Always()
    sim.fit([])
    cand = score_tuple(snap, _tuple(mini), sim, compute_weights(mini.db, snap))
    assert cand.novelty == 0.0


def test_pair_support_direct_edge_is_one(mini):
    assert ideas.pair_support(Snapshot.load(mini.db), mini["A1"], mini["larry"]) == 1.0


def test_pair_support_shared_pillar(mini):
    assert ideas.pair_support(Snapshot.load(mini.db), mini["A2"], mini["lina"]) == 0.6


def test_pair_support_shared_reel(mini):
    assert ideas.pair_support(Snapshot.load(mini.db), mini["structure"], mini["fmt_split"]) == 0.5


def test_pair_support_unrelated_is_zero(mini):
    assert ideas.pair_support(Snapshot.load(mini.db), mini["A4"], mini["priya"]) == 0.0


def test_coherence_prefers_linked_tuples(mini):
    snap = Snapshot.load(mini.db)
    linked = ideas.coherence(snap, _tuple(mini))
    loose = ideas.coherence(snap, _tuple(mini, "A4", "priya", "Humour", "fmt_split"))
    assert linked > loose


def test_coherence_counts_optional_members(mini):
    snap = Snapshot.load(mini.db)
    with_structure = ideas.coherence(snap, _tuple(mini, fmt="fmt_split", structure=mini["structure"]))
    assert 0 < with_structure <= 1


def test_emotion_prior_top_weight_is_one(mini):
    assert ideas.emotion_prior(Snapshot.load(mini.db), mini["Relief"]) == 1.0


def test_emotion_prior_scales_by_weight(mini):
    assert ideas.emotion_prior(Snapshot.load(mini.db), mini["Identity"]) == pytest.approx(0.10 / 0.30)


def test_emotion_prior_default_for_unweighted(mini):
    assert ideas.emotion_prior(Snapshot.load(mini.db), mini["Humour"]) == pytest.approx(ideas.DEFAULT_PRIOR / 0.30)


def test_total_is_the_weighted_sum(mini):
    w = ScoreWeights(novelty=0.1, coherence=0.2, prior=0.3, feedback=0.4)
    c = _score(mini, _tuple(mini), w)
    assert c.total == pytest.approx(0.1 * c.novelty + 0.2 * c.coherence + 0.3 * c.prior + 0.4 * c.feedback)


def test_breakdown_has_every_component(mini):
    assert set(_score(mini, _tuple(mini)).breakdown()) == {"total", "novelty", "coherence", "prior", "feedback", "weights"}


# ── Pools / filters ──

def test_pools_skip_killed_and_off_brand_formats(mini):
    pools = ideas.slot_pools(Snapshot.load(mini.db))
    assert mini["AK"] not in pools["angle"] and mini["fmt_tweet"] not in pools["format"] \
        and mini["fmt_ai"] not in pools["format"]


def test_pools_use_canonical_emotions_only(mini):
    stray = mini.db.upsert_node("emotion", "Schadenfreude")
    assert stray not in ideas.slot_pools(Snapshot.load(mini.db))["emotion"]


def test_filter_with_wrong_type_is_rejected(mini):
    with pytest.raises(DiscoveryError, match="not a angle"):
        ideas.constrained_pools(Snapshot.load(mini.db), Filters(angle_id=mini["larry"]))


def test_unknown_focus_is_rejected(mini):
    with pytest.raises(DiscoveryError, match="focus_id"):
        ideas.constrained_pools(Snapshot.load(mini.db), Filters(focus_id=999999))


def test_focus_on_a_slot_node_fixes_that_slot(mini):
    pools = ideas.constrained_pools(Snapshot.load(mini.db), Filters(focus_id=mini["lina"]))
    assert pools["persona"] == [mini["lina"]]


def test_focus_on_a_pillar_narrows_to_its_neighbourhood(mini):
    pools = ideas.constrained_pools(Snapshot.load(mini.db), Filters(focus_id=mini["P1"]))
    assert pools["persona"] == [mini["lina"]] and pools["angle"] == [mini["A2"], mini["A3"]]


def test_empty_graph_says_run_ingest(db, no_sources):
    with pytest.raises(DiscoveryError, match="wmv ingest"):
        ideas.constrained_pools(Snapshot.load(db), Filters())


def test_resolve_emotion_by_name_and_id(mini):
    assert ideas.resolve_emotion(mini.db, "dread") == mini["Anxiety"]
    assert ideas.resolve_emotion(mini.db, str(mini["Relief"])) == mini["Relief"]
    assert ideas.resolve_emotion(mini.db, None) is None


def test_resolve_unknown_emotion_raises(mini):
    with pytest.raises(DiscoveryError):
        ideas.resolve_emotion(mini.db, "Schadenfreude")


def test_sample_pool_enumerates_small_spaces(mini):
    import random
    pools = ideas.constrained_pools(Snapshot.load(mini.db), Filters())
    pool = ideas.sample_pool(pools, random.Random(1), size=100000)
    assert len(pool) == len(pools["angle"]) * len(pools["persona"]) * len(pools["emotion"]) * len(pools["format"])


def test_sample_pool_caps_large_spaces(mini):
    import random
    pools = ideas.constrained_pools(Snapshot.load(mini.db), Filters())
    assert len(ideas.sample_pool(pools, random.Random(1), size=20)) == 20


# ── Ranking + MMR ──

def test_rank_is_deterministic_for_a_seed(mini):
    first, _ = rank(mini.db, 5, seed=7)
    second, _ = rank(mini.db, 5, seed=7)
    assert [c.tuple for c in first] == [c.tuple for c in second]


def test_rank_returns_n_diverse_angles(mini):
    top, _ = rank(mini.db, 8, seed=3)
    assert len(top) == 8 and len({c.tuple.angle for c in top}) >= 3


def test_rank_respects_angle_filter(mini):
    top, _ = rank(mini.db, 4, Filters(angle_id=mini["A3"]), seed=1)
    assert {c.tuple.angle for c in top} == {mini["A3"]}


def test_mmr_spreads_angles_even_when_one_angle_dominates():
    cands = [Candidate(IdeaTuple(1, p, e, f), total=0.9 - 0.001 * i)
             for i, (p, e, f) in enumerate((p, e, f) for p in range(10, 14) for e in range(20, 23) for f in (30, 31))]
    cands += [Candidate(IdeaTuple(a, 10, 20, 30), total=0.5) for a in (2, 3, 4, 5)]
    picked = mmr_select(cands, 10, max_per_angle=4)
    assert len({c.tuple.angle for c in picked}) >= 3


def test_mmr_without_redundancy_penalty_is_plain_ranking():
    cands = [Candidate(IdeaTuple(a, 1, 1, 1), total=t) for a, t in ((1, 0.9), (2, 0.8), (3, 0.7))]
    assert [c.tuple.angle for c in mmr_select(cands, 2, lam=1.0)] == [1, 2]


def test_mmr_relaxes_cap_when_only_one_angle_exists():
    cands = [Candidate(IdeaTuple(1, p, 1, 1), total=0.5) for p in range(5)]
    assert len(mmr_select(cands, 4, max_per_angle=1)) == 4


def test_tuple_similarity_counts_shared_members():
    a, b = IdeaTuple(1, 2, 3, 4, structure=5), IdeaTuple(1, 2, 9, 9, structure=5)
    assert ideas.tuple_similarity(a, b) == pytest.approx(0.75)


# ── Feedback weights ──

def test_cold_start_learns_from_seeded_pick(mini):
    fw = compute_weights(mini.db)
    assert fw.weights[f"persona:{mini['larry']}"] > 0 and fw.weights[f"angle:{mini['A1']}"] > 0


def test_cold_start_learns_from_seeded_reject(mini):
    assert compute_weights(mini.db).weights[f"angle:{mini['A4']}"] < 0


def test_cold_start_counts_picks_and_rejects(mini):
    fw = compute_weights(mini.db)
    assert (fw.n_pos, fw.n_neg) == (1, 1)


def test_unseen_feature_scores_zero(mini):
    assert compute_weights(mini.db).score([f"format:{mini['fmt_split']}"]) == 0.0


def test_latest_feedback_wins(mini):
    db = mini.db
    db.add_feedback(mini["hook_pick"], "rejected", "other", source="seed")
    rows = {r["target"]: r["action"] for r in ideas.latest_feedback(db)}
    assert rows[mini["hook_pick"]] == "rejected"


def test_cold_start_on_real_picks_and_rejects(ingested, tmp_path):
    src, _ = ingested
    copy = tmp_path / "copy.sqlite"
    src.conn.execute("VACUUM INTO ?", (str(copy),))
    db = WMVDB(copy)
    fw = compute_weights(db)
    db.close()
    assert fw.n_pos >= 8 and fw.n_neg >= 8 and any(w > 0 for w in fw.weights.values()) \
        and any(w < 0 for w in fw.weights.values())


# ── Generation (mock LLM) ──

def test_discover_stores_new_ideas_with_provenance(mini):
    result = discover(mini.db, 4, client=MockIdeaClient(), seed=11)
    idea = result["ideas"][0]
    assert len(result["ideas"]) == 4 and idea["status"] == "new" \
        and {p["type"] for p in idea["provenance"]} >= {"angle", "persona", "emotion", "format"}


def test_discover_idea_has_three_hooks_and_score(mini):
    idea = discover(mini.db, 1, client=MockIdeaClient(), seed=2)["ideas"][0]
    assert set(idea["hooks"]) == {"A", "B", "C"} and {"novelty", "coherence", "prior", "feedback",
                                                      "text_novelty"} <= set(idea["score"])


def test_discover_edges_are_derived_from(mini):
    idea = discover(mini.db, 1, client=MockIdeaClient(), seed=2)["ideas"][0]
    types = {r["type"] for r in mini.db.conn.execute("SELECT type FROM edges WHERE src=?", (idea["id"],))}
    assert types == {"derived_from"}


def test_discover_records_a_free_job_for_the_mock(mini):
    discover(mini.db, 2, client=MockIdeaClient(), seed=2)
    job = mini.db.conn.execute("SELECT kind, cost_usd FROM jobs").fetchone()
    assert (job["kind"], job["cost_usd"]) == ("ideas.discover", 0.0)


def test_discover_does_not_repeat_existing_tuples(mini):
    first = {tuple(sorted(p["id"] for p in i["provenance"] if p["type"] in ideas.REQUIRED_SLOTS))
             for i in discover(mini.db, 5, client=MockIdeaClient(), seed=5)["ideas"]}
    second = {tuple(sorted(p["id"] for p in i["provenance"] if p["type"] in ideas.REQUIRED_SLOTS))
              for i in discover(mini.db, 5, client=MockIdeaClient(), seed=5)["ideas"]}
    assert not first & second


def test_discover_caps_n(mini):
    assert len(discover(mini.db, 50, client=MockIdeaClient(), seed=1)["ideas"]) == ideas.MAX_IDEAS


def test_discover_rejects_unknown_mode(mini):
    with pytest.raises(DiscoveryError):
        discover(mini.db, 1, mode="dream", client=MockIdeaClient())


def test_prompt_carries_rejects_as_negatives_and_saves_as_positives(mini):
    made = discover(mini.db, 3, client=MockIdeaClient(), seed=4)["ideas"]
    record_feedback(mini.db, made[0]["id"], "reject", "not funny")
    record_feedback(mini.db, made[1]["id"], "save")
    client = MockIdeaClient()
    discover(mini.db, 1, client=client, seed=9)
    prompt = client.calls[0]
    assert "RECENTLY REJECTED" in prompt and made[0]["title"] in prompt and "not funny" in prompt \
        and "RECENTLY SAVED" in prompt and made[1]["title"] in prompt


class _ScriptedClient:
    model_name = "scripted"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []

    def analyze_text(self, prompt, system=None, max_tokens=2048, disable_thinking=False):
        self.calls.append(prompt)
        return self.outputs.pop(0) if self.outputs else self.outputs_last

    outputs_last = ""


_GOOD = json.dumps({"title": "Same bar again", "pitch": "Your Friday, on loop.",
                    "hooks": {"A": "Same bar?", "B": "You ordered the usual.", "C": "Typing dots."}, "format": "chat UI"})


def test_brand_violation_triggers_one_retry(mini):
    bad = json.dumps({"title": "Download it", "pitch": "Download the app now.",
                      "hooks": {"A": "a?", "B": "b", "C": "c"}, "format": "x"})
    client = _ScriptedClient([bad, _GOOD])
    idea = discover(mini.db, 1, client=client, seed=1)["ideas"][0]
    assert len(client.calls) == 2 and "BROKE THESE RULES" in client.calls[1] and idea["brand_flags"] == []


def test_bad_json_twice_is_reported_not_stored(mini):
    client = _ScriptedClient(["nope", "still nope"])
    result = discover(mini.db, 1, client=client, seed=1)
    assert result["ideas"] == [] and "JSON" in result["errors"][0]


def test_real_client_respects_daily_cap(mini, monkeypatch):
    monkeypatch.setattr(config, "WMV_DAILY_USD_CAP", 0.0)
    with pytest.raises(ideas.BudgetExceeded):
        discover(mini.db, 1, client=_ScriptedClient([_GOOD]), seed=1)


def test_duplicate_titles_get_a_suffix(mini):
    discover(mini.db, 1, client=_ScriptedClient([_GOOD]), seed=1)
    second = discover(mini.db, 1, client=_ScriptedClient([_GOOD]), seed=2)["ideas"][0]
    assert second["title"] == "Same bar again (2)"


def test_transfer_mode_makes_three_variants_from_a_structure(mini):
    result = discover(mini.db, 10, Filters(structure_id=mini["structure"], angle_id=mini["A1"]), mode="transfer",
                      client=MockIdeaClient(), seed=3)
    assert len(result["ideas"]) == 3 and all(i["mode"] == "transfer" and i["beats"] for i in result["ideas"])


def test_transfer_variants_cite_structure_and_angle(mini):
    result = discover(mini.db, 3, Filters(structure_id=mini["structure"], angle_id=mini["A1"]), mode="transfer",
                      client=MockIdeaClient(), seed=3)
    ids = {p["id"] for p in result["ideas"][0]["provenance"]}
    assert {mini["structure"], mini["A1"]} <= ids


def test_transfer_needs_a_structure(mini):
    with pytest.raises(DiscoveryError, match="structure_id"):
        discover(mini.db, 3, mode="transfer", client=MockIdeaClient())


def test_transfer_bad_output_is_reported(mini):
    result = discover(mini.db, 3, Filters(structure_id=mini["structure"]), mode="transfer",
                      client=_ScriptedClient(["{}", "{}"]), seed=1)
    assert result["ideas"] == [] and result["errors"]


def test_make_client_mock_flag(monkeypatch):
    monkeypatch.setattr(config, "MOCK_PROVIDERS", True)
    assert isinstance(ideas.make_client(), MockIdeaClient)


def test_make_client_real_without_key_raises(monkeypatch):
    from reels_kg import config as root_config
    monkeypatch.setattr(config, "MOCK_PROVIDERS", False)
    monkeypatch.setattr(root_config, "GOOGLE_AI_STUDIO_KEY", "")
    with pytest.raises(ValueError):
        ideas.make_client()


# ── Feedback effect (plan acceptance test) ──

def test_rejecting_ideas_that_share_a_feature_lowers_that_features_scores(mini):
    made = discover(mini.db, 6, Filters(persona_id=mini["priya"]), client=MockIdeaClient(), seed=21)["ideas"]
    probe = _tuple(mini, "A2", "priya", "Curiosity", "fmt_split")
    before = _score(mini, probe)
    for idea in made[:3]:
        record_feedback(mini.db, idea["id"], "reject", "too generic")
    after = _score(mini, probe)
    assert after.feedback < before.feedback and after.total < before.total


def test_rejected_feature_ranks_lower_in_the_next_discover(mini):
    made = discover(mini.db, 4, Filters(persona_id=mini["zara"]), client=MockIdeaClient(), seed=8)["ideas"]
    for idea in made:
        record_feedback(mini.db, idea["id"], "reject", "wrong persona")
    top, _ = rank(mini.db, 10, seed=8)
    zara_ranks = [i for i, c in enumerate(sorted(top, key=lambda c: -c.total)) if c.tuple.persona == mini["zara"]]
    assert not zara_ranks or min(zara_ranks) >= 3


def test_wrong_persona_reject_only_penalises_the_persona(mini):
    made = discover(mini.db, 1, Filters(persona_id=mini["priya"], angle_id=mini["A3"]), client=MockIdeaClient(),
                    seed=3)["ideas"]
    record_feedback(mini.db, made[0]["id"], "reject", "wrong persona")
    fw = compute_weights(mini.db)
    assert fw.neg[f"persona:{mini['priya']}"] == 1 and fw.neg[f"angle:{mini['A3']}"] == 0


def test_saving_raises_the_features(mini):
    made = discover(mini.db, 1, Filters(persona_id=mini["priya"]), client=MockIdeaClient(), seed=3)["ideas"]
    record_feedback(mini.db, made[0]["id"], "save")
    assert compute_weights(mini.db).weights[f"persona:{mini['priya']}"] > 0


# ── Feedback API surface ──

def test_record_feedback_sets_status_and_reason(mini):
    idea = discover(mini.db, 1, client=MockIdeaClient(), seed=2)["ideas"][0]
    out = record_feedback(mini.db, idea["id"], "reject", "seen it", "we did this in May")
    assert out["status"] == "rejected" and out["feedback"]["reason_tag"] == "seen it"


def test_record_feedback_replaces_the_previous_verdict(mini):
    idea = discover(mini.db, 1, client=MockIdeaClient(), seed=2)["ideas"][0]
    record_feedback(mini.db, idea["id"], "reject", "other")
    record_feedback(mini.db, idea["id"], "save")
    rows = mini.db.conn.execute("SELECT action FROM feedback WHERE target=? AND source='web'", (idea["id"],)).fetchall()
    assert [r["action"] for r in rows] == ["saved"]


def test_reject_without_reason_defaults_to_other(mini):
    idea = discover(mini.db, 1, client=MockIdeaClient(), seed=2)["ideas"][0]
    assert record_feedback(mini.db, idea["id"], "reject")["feedback"]["reason_tag"] == "other"


@pytest.mark.parametrize("action,reason", [("love", ""), ("reject", "boring")])
def test_record_feedback_validates(mini, action, reason):
    idea = discover(mini.db, 1, client=MockIdeaClient(), seed=2)["ideas"][0]
    with pytest.raises(DiscoveryError):
        record_feedback(mini.db, idea["id"], action, reason)


def test_record_feedback_unknown_idea(mini):
    with pytest.raises(DiscoveryError, match="not found"):
        record_feedback(mini.db, mini["larry"], "save")


def test_list_ideas_filters_by_status(mini):
    made = discover(mini.db, 3, client=MockIdeaClient(), seed=2)["ideas"]
    record_feedback(mini.db, made[0]["id"], "save")
    assert [i["id"] for i in ideas.list_ideas(mini.db, "saved")] == [made[0]["id"]] \
        and len(ideas.list_ideas(mini.db, "all")) == 3


# ── Gap grid / weights debug / seeding ──

def test_gap_grid_is_angle_by_persona(mini):
    grid = ideas.gap_grid(mini.db)
    assert len(grid["cells"]) == len(grid["angles"]) * len(grid["personas"]) == 4 * 4


def test_gap_grid_counts_ideas_and_best_score(mini):
    made = discover(mini.db, 1, Filters(angle_id=mini["A2"], persona_id=mini["lina"]), client=MockIdeaClient(),
                    seed=1)["ideas"][0]
    cell = next(c for c in ideas.gap_grid(mini.db)["cells"]
                if (c["angle_id"], c["persona_id"]) == (mini["A2"], mini["lina"]))
    assert cell["ideas"] == 1 and cell["best_score"] == pytest.approx(made["score"]["total"])


def test_gap_grid_counts_scripts_via_hooks(mini):
    cell = next(c for c in ideas.gap_grid(mini.db)["cells"]
                if (c["angle_id"], c["persona_id"]) == (mini["A1"], mini["larry"]))
    assert cell["scripts"] == 1 and cell["linked"] == 1.0


def test_gap_grid_counts_scripts_table_rows(mini):
    made = discover(mini.db, 1, Filters(angle_id=mini["A4"], persona_id=mini["priya"]), client=MockIdeaClient(),
                    seed=1)["ideas"][0]
    mini.db.conn.execute("INSERT INTO scripts(idea_id) VALUES (?)", (made["id"],))
    cell = next(c for c in ideas.gap_grid(mini.db)["cells"]
                if (c["angle_id"], c["persona_id"]) == (mini["A4"], mini["priya"]))
    assert cell["scripts"] == 1


def test_weights_debug_lists_features(mini):
    out = ideas.weights_debug(mini.db)
    assert out["n_pos"] == 1 and out["features"][0]["weight"] < 0 < out["features"][-1]["weight"]


def test_seed_live_hooks_fallback_is_idempotent(db, no_sources):
    first = ideas.seed_live_hooks(db)
    assert ideas.seed_live_hooks(db) == first and len(first) == len(ideas.LIVE_TOKENS) + len(ideas.FALLBACK_SERIES)


def test_seed_live_hooks_reads_saved_series(db, no_sources):
    series = no_sources / "videos/_series"
    series.mkdir(parents=True)
    (series / "ROUND3_CONCEPTS.md").write_text('### ✅ SAVED · Concept B: "Myth or fact: X" (a daily series)\n')
    (no_sources / "videos/WMV_ALL_SCRIPTS.md").write_text("Fact: {{city_tonight_new}} things.")
    ideas.seed_live_hooks(db)
    titles = {r["title"] for r in db.conn.execute("SELECT title FROM nodes WHERE type='live_hook'")}
    assert "Myth or fact: X (a daily series)" in titles and "{{city_tonight_new}}" in titles


def test_seed_formats_reads_the_skill(db, no_sources):
    skill = no_sources / "wmv-hooks"
    skill.mkdir()
    (skill / "SKILL.md").write_text("**Interactive formats that fit a faceless brand**:\n- Spin → wheel\nNot for WMV: x")
    ideas.seed_formats(db)
    assert db.find_node("format", "Spin")["body"] == "wheel"


def test_live_hook_coherence_uses_text_overlap(mini):
    ideas.seed_live_hooks(mini.db)
    snap = Snapshot.load(mini.db)
    live = next(n["id"] for n in snap.of_type("live_hook") if n["title"] == "{{city_weekend_events}}")
    assert 0 <= ideas.coherence(snap, _tuple(mini, live_hook=live)) <= 1


def test_full_discover_on_real_data(ingested, tmp_path):
    src, _ = ingested
    copy = tmp_path / "real.sqlite"
    src.conn.execute("VACUUM INTO ?", (str(copy),))
    db = WMVDB(copy)
    result = discover(db, 10, client=MockIdeaClient(), seed=42)
    db.close()
    angles = {p["id"] for i in result["ideas"] for p in i["provenance"] if p["type"] == "angle"}
    assert len(result["ideas"]) == 10 and len(angles) >= 4


def test_mini_graph_builder_is_reusable(tmp_path, no_sources):
    db = WMVDB(tmp_path / "x.sqlite")
    db.migrate()
    g = build_mini_graph(db)
    db.close()
    assert g["larry"] > 0
    shutil.rmtree(tmp_path / "no-sources", ignore_errors=True)


class _FlakyClient:
    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    def analyze_text(self, prompt, system=None, max_tokens=2048, disable_thinking=False):
        self.calls += 1
        if self.errors:
            raise RuntimeError(self.errors.pop(0))
        from reels_kg.wmv.ideas_prompt import MockIdeaClient
        return MockIdeaClient().analyze_text(prompt, system, max_tokens, disable_thinking)


def test_rate_limited_idea_call_waits_and_retries(monkeypatch):
    from reels_kg.wmv import ideas

    waits = []
    monkeypatch.setattr(ideas.time, "sleep", waits.append)
    client = _FlakyClient(["429 RESOURCE_EXHAUSTED {'retryDelay': '11s'}"])
    out = ideas._analyze_with_backoff(client, "prompt")
    assert out and client.calls == 2 and waits == [12.0]


def test_non_transient_idea_error_is_reported_not_raised(monkeypatch):
    from reels_kg.wmv import ideas

    monkeypatch.setattr(ideas.time, "sleep", lambda s: None)
    parsed, _, _, error = ideas._call_with_retry(_FlakyClient(["400 INVALID_ARGUMENT"]), lambda f: "p", lambda raw: raw)
    assert parsed is None and "INVALID_ARGUMENT" in error


def test_daily_quota_fails_fast_instead_of_sleeping(monkeypatch):
    import pytest

    from reels_kg.wmv import ideas

    waits = []
    monkeypatch.setattr(ideas.time, "sleep", waits.append)
    client = _FlakyClient(["429 RESOURCE_EXHAUSTED PerDay {'retryDelay': '54282s'}"])
    with pytest.raises(RuntimeError):
        ideas._analyze_with_backoff(client, "prompt")
    assert waits == [] and client.calls == 1
