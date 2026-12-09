"""P5 Library carousels: discovery from the renderer's out/ tree, the wall payload, the slide route
(auth, names, traversal, 404, content type), the zip download, and notes / picks for carousel keys."""
from __future__ import annotations

import io
import json
import os
import tarfile
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reels_kg.web.app import app
from reels_kg.wmv import carousel_studio as studio
from reels_kg.wmv import config, library

from .content_helpers import mock_providers  # noqa: F401

BEARER = {"Authorization": "Bearer test-token-123"}
CID = "a01-busiest-night"
SOLO = "b02-solo-plan"
STYLES = ["big-number", "type-led"]
SLIDES = 4


def _jpeg(tag: str) -> bytes:
    """Not a real image, but a JPEG header plus a tag so tests can tell files apart."""
    return b"\xff\xd8\xff\xe0" + tag.encode()


def _meta(cid: str, city: str, series: str, styles: list[str], date_bound: bool = False) -> dict:
    return {
        "id": cid, "series": series, "city": city, "title": f"Busiest night in {city}",
        "angle": "A10", "shape": "guess-reveal", "mechanic": "guess", "styles": styles,
        "date_bound": date_bound, "slides": SLIDES,
        "hooks": [{"id": "a", "type": "question", "cover": f"Guess {city}'s busiest night.", "sub": "It isn't Friday."},
                  {"id": "b", "type": "guess-reveal", "cover": "One night beats the rest.", "sub": None},
                  {"id": "c", "type": "phone-moment", "cover": "The group chat got it wrong.", "sub": None}],
        "caption": f"Guess the night in {city}.\n\nSave this.", "hashtags": ["dubainightlife", "#weekend"],
        "alt": [f"slide {i}" for i in range(1, SLIDES + 1)],
        "facts_used": [{"key": f"{city}.insights.busiest_day.count", "as_of": "2026-11-20"}],
    }


def write_carousel(base: Path, cid: str, city: str, series: str, styles: list[str], **kw) -> Path:
    city_dir = base / cid / city
    for style in styles:
        style_dir = city_dir / style
        style_dir.mkdir(parents=True, exist_ok=True)
        for n in range(1, SLIDES + 1):
            (style_dir / f"{n:02d}.jpg").write_bytes(_jpeg(f"{cid}/{city}/{style}/{n:02d}"))
        for hook in "abc":
            (style_dir / f"cover-{hook}.jpg").write_bytes(_jpeg(f"{cid}/{city}/{style}/cover-{hook}"))
    (city_dir / "meta.json").write_text(json.dumps(_meta(cid, city, series, styles, **kw)), encoding="utf-8")
    return city_dir


@pytest.fixture
def libdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lib = tmp_path / "library"
    lib.mkdir()
    monkeypatch.setattr(config, "WMV_LIBRARY_DIR", lib)
    monkeypatch.setattr(config, "WMV_MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(library, "CAROUSEL_SCAN_TTL", 0.0)  # every call rescans
    library.clear_carousel_cache()
    yield lib
    library.clear_carousel_cache()


@pytest.fixture
def cdir(libdir: Path) -> Path:
    base = libdir / "carousels"
    write_carousel(base, CID, "dubai", "A", STYLES, date_bound=True)
    write_carousel(base, CID, "bangalore", "A", STYLES)
    write_carousel(base, SOLO, "dubai", "B", ["type-led"])
    (base / "series.json").write_text(json.dumps([{"code": "B", "name": "Plans"}, {"code": "A", "name": "Guess"}]))
    (libdir.parent / "secret.jpg").write_bytes(b"outside the library")
    return base


@pytest.fixture
def client(wmv_config, mock_providers, libdir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WMV_WORKER", False)
    with TestClient(app, base_url="http://testserver") as c:
        yield c


@pytest.fixture
def session(client):
    assert client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False).status_code == 303
    return client


def _img(cid: str = CID, city: str = "dubai", style: str = "big-number", name: str = "01.jpg") -> str:
    return f"/wmv/media/library-carousels/{cid}/{city}/{style}/{name}"


def _zip(style: str = "big-number", hook: str = "a", city: str = "dubai") -> str:
    return f"/wmv/media/library-carousels/{CID}/{city}/{style}.zip?hook={hook}"


# ── discovery ──

def test_should_discover_each_carousel_once_with_both_cities(cdir):
    found = library.carousels()
    assert sorted(found) == [CID, SOLO]
    assert list(found[CID]["cities"]) == ["dubai", "bangalore"]


def test_should_list_styles_in_meta_order_with_slides_in_number_order(cdir):
    dubai = library.carousels()[CID]["cities"]["dubai"]
    assert dubai["styles"] == STYLES
    assert [u.split("?")[0].rsplit("/", 1)[1] for u in dubai["slides"]["type-led"]] == ["01.jpg", "02.jpg", "03.jpg", "04.jpg"]
    assert sorted(dubai["covers"]["big-number"]) == ["a", "b", "c"]


def test_should_mark_the_carousel_date_bound_when_any_city_is(cdir):
    assert library.carousels()[CID]["date_bound"] is True and library.carousels()[SOLO]["date_bound"] is False


def test_should_skip_broken_meta_and_bad_ids(cdir):
    (cdir / "c03-broken" / "dubai").mkdir(parents=True)
    (cdir / "c03-broken" / "dubai" / "meta.json").write_text("{not json")
    write_carousel(cdir, "Bad_ID", "dubai", "C", ["type-led"])
    assert sorted(library.carousels()) == [CID, SOLO]


def test_should_skip_a_style_folder_with_no_numbered_slides(cdir):
    (cdir / CID / "dubai" / "marker").mkdir()
    assert library.carousels()[CID]["cities"]["dubai"]["styles"] == STYLES


def test_should_pick_up_a_new_upload_after_the_ttl_without_a_restart(cdir, monkeypatch):
    monkeypatch.setattr(library, "CAROUSEL_SCAN_TTL", 60.0)
    library.clear_carousel_cache()
    assert len(library.carousels()) == 2
    write_carousel(cdir, "c09-new-one", "dubai", "C", ["type-led"])
    assert len(library.carousels()) == 2  # cached inside the TTL
    monkeypatch.setattr(library, "CAROUSEL_SCAN_TTL", 0.0)
    assert "c09-new-one" in library.carousels()


def test_should_find_nothing_when_the_carousels_folder_is_missing(libdir):
    assert library.carousels() == {} and library.carousel_series() == []


def test_should_order_series_from_series_json_and_append_unlisted_codes(cdir):
    write_carousel(cdir, "c01-extra", "dubai", "C", ["type-led"])
    assert [s["code"] for s in library.carousel_series()] == ["B", "A", "C"]


def test_should_fall_back_to_letter_order_when_series_json_is_missing_or_broken(cdir):
    (cdir / "series.json").write_text("[oops")
    assert library.carousel_series() == [{"code": "A", "name": ""}, {"code": "B", "name": ""}]


def test_should_accept_series_json_as_a_code_to_name_map(cdir):
    (cdir / "series.json").write_text(json.dumps({"A": "Guess", "B": "Plans"}))
    assert [(s["code"], s["name"]) for s in library.carousel_series()] == [("A", "Guess"), ("B", "Plans")]


# ── wall payload ──

def test_should_return_carousels_on_the_wall_in_series_order(session, cdir):
    data = session.get("/wmv/api/library/wall").json()
    assert [c["id"] for c in data["carousels"]] == [SOLO, CID]  # series.json puts B before A
    assert [s["code"] for s in data["carousel_series"]] == ["B", "A"]


def test_should_carry_meta_fields_and_media_urls_per_city(session, cdir):
    car = {c["id"]: c for c in session.get("/wmv/api/library/wall").json()["carousels"]}[CID]
    assert {k: car[k] for k in ("series", "shape", "mechanic", "angle", "date_bound", "file", "pick", "style", "hook", "views")} == {
        "series": "A", "shape": "guess-reveal", "mechanic": "guess", "angle": "A10", "date_bound": True,
        "file": f"carousel:{CID}", "pick": "", "style": "", "hook": "", "views": ""}
    blr = car["cities"]["bangalore"]
    assert blr["slides"]["big-number"][0].startswith(f"media/library-carousels/{CID}/bangalore/big-number/01.jpg?v=")
    assert blr["covers"]["type-led"]["c"].startswith(f"media/library-carousels/{CID}/bangalore/type-led/cover-c.jpg?v=")
    assert [h["id"] for h in blr["hooks"]] == ["a", "b", "c"] and blr["slide_count"] == SLIDES
    assert blr["hashtags"] and blr["caption"] and len(blr["alt"]) == SLIDES and blr["facts_used"][0]["as_of"]


def test_should_return_an_empty_carousel_list_when_there_are_none(session):
    data = session.get("/wmv/api/library/wall").json()
    assert data["carousels"] == [] and data["carousel_series"] == [] and data["videos"]


# ── slide route ──

def test_should_require_auth_for_a_slide(client, cdir):
    assert client.get(_img()).status_code == 401


def test_should_serve_a_slide_as_jpeg_with_cache_validators(session, cdir):
    res = session.get(_img(name="03.jpg"))
    assert res.status_code == 200 and res.content == _jpeg(f"{CID}/dubai/big-number/03")
    assert res.headers["content-type"] == "image/jpeg"
    assert res.headers["etag"] and res.headers["last-modified"] and "max-age" in res.headers["cache-control"]
    assert res.headers["x-content-type-options"] == "nosniff"


def test_should_serve_a_cover_with_a_bearer_token(client, cdir):
    assert client.get(_img(name="cover-b.jpg"), headers=BEARER).status_code == 200


@pytest.mark.parametrize("name", ["meta.json", "1.jpg", "001.jpg", "cover-d.jpg", "cover-a.png", "01.jpeg",
                                  "..%2Fmeta.json", "%2E%2E%2F%2E%2E%2Fsecret.jpg", ".01.jpg", "99.jpg"])
def test_should_404_bad_or_missing_slide_names(session, cdir, name):
    assert session.get(_img(name=name)).status_code == 404


@pytest.mark.parametrize("cid,city,style", [("..", "dubai", "big-number"), (CID, "..", "big-number"), (CID, "dubai", ".."),
                                            ("A01-Busiest", "dubai", "big-number"), (CID, "mumbai", "big-number"),
                                            (CID, "dubai", "marker"), ("%2E%2E", "dubai", "big-number")])
def test_should_404_bad_or_missing_path_parts(session, cdir, cid, city, style):
    assert session.get(_img(cid, city, style)).status_code == 404


def test_should_never_serve_a_file_outside_the_library_through_dot_segments(session, cdir):
    res = session.get(f"/wmv/media/library-carousels/{CID}/dubai/big-number/../../../../secret.jpg")
    assert res.status_code == 404 and b"outside the library" not in res.content


def test_should_refuse_a_symlinked_style_folder_that_points_outside(cdir, libdir):
    outside = libdir.parent / "elsewhere"
    outside.mkdir()
    (outside / "01.jpg").write_bytes(b"outside the library")
    (cdir / CID / "dubai" / "evil").symlink_to(outside)
    assert library.carousel_image_path(CID, "dubai", "evil", "01.jpg") is None


def test_should_refuse_a_symlinked_slide_that_points_outside(cdir, libdir):
    link = cdir / CID / "dubai" / "big-number" / "05.jpg"
    link.symlink_to(libdir.parent / "secret.jpg")
    assert library.carousel_image_path(CID, "dubai", "big-number", "05.jpg") is None


def test_should_change_the_slide_url_when_it_is_re_rendered(cdir):
    first = library.carousels()[CID]["cities"]["dubai"]["slides"]["big-number"][0]
    path = cdir / CID / "dubai" / "big-number" / "01.jpg"
    later = time.time() + 120
    os.utime(path, (later, later))
    assert library.carousels()[CID]["cities"]["dubai"]["slides"]["big-number"][0] != first


# ── motion slides (MP4 next to the JPG poster) ──

def _mp4(tag: str) -> bytes:
    return b"\x00\x00\x00\x18ftypmp42" + tag.encode()


@pytest.fixture
def motion(cdir: Path) -> Path:
    """big-number in Dubai gets a moving slide 02 and an animated cover; meta names that cover's hook."""
    style_dir = cdir / CID / "dubai" / "big-number"
    (style_dir / "02.mp4").write_bytes(_mp4("02"))
    (style_dir / "cover-m.mp4").write_bytes(_mp4("cover-m"))
    (style_dir / "cover-m.jpg").write_bytes(_jpeg("cover-m"))
    (style_dir / "03.mp4.txt").write_bytes(b"not a slide")
    (style_dir / "09.mp4").write_bytes(_mp4("no poster"))
    meta_path = cdir / CID / "dubai" / "meta.json"
    meta = json.loads(meta_path.read_text())
    meta["motion_hooks"] = {"big-number": {"cover": "The chat has been typing since Tuesday.", "sub": "Which one are you?"}}
    meta_path.write_text(json.dumps(meta))
    return style_dir


def test_should_list_motion_clips_per_style_only_where_a_poster_exists(motion):
    dubai = library.carousels()[CID]["cities"]["dubai"]
    assert sorted(dubai["motion"]) == ["big-number"]
    assert sorted(dubai["motion"]["big-number"]) == ["02", "cover-m"]
    assert dubai["motion"]["big-number"]["02"].startswith(f"media/library-carousels/{CID}/dubai/big-number/02.mp4?v=")


def test_should_offer_the_animated_cover_with_its_own_hook(motion):
    dubai = library.carousels()[CID]["cities"]["dubai"]
    assert list(dubai["covers"]["big-number"]) == ["a", "b", "c", "m"]
    assert dubai["motion_hooks"]["big-number"]["cover"] == "The chat has been typing since Tuesday."


def test_should_report_no_motion_for_a_carousel_of_stills(cdir):
    dubai = library.carousels()[CID]["cities"]["dubai"]
    assert dubai["motion"] == {} and dubai["motion_hooks"] == {}


def test_should_serve_a_motion_slide_as_mp4(session, motion):
    res = session.get(_img(name="02.mp4"))
    assert res.status_code == 200 and res.headers["content-type"] == "video/mp4"
    assert res.content == _mp4("02")


def test_should_serve_a_byte_range_of_a_motion_slide(session, motion):
    res = session.get(_img(name="cover-m.mp4"), headers={"Range": "bytes=0-3"})
    assert res.status_code == 206 and res.content == _mp4("cover-m")[:4]


@pytest.mark.parametrize("name", ["03.mp4", "02.mov", "02.mp4.txt", "cover-d.mp4", "03.mp4.txt"])
def test_should_404_motion_names_that_are_missing_or_not_allowed(session, motion, name):
    assert session.get(_img(name=name)).status_code == 404


def test_should_require_auth_for_a_motion_slide(client, motion):
    assert client.get(_img(name="02.mp4")).status_code == 401


def test_should_zip_the_mp4_in_place_of_the_jpeg_for_a_motion_slide(session, motion):
    zf = zipfile.ZipFile(io.BytesIO(session.get(_zip(hook="a")).content))
    assert zf.namelist() == ["01.jpg", "02.mp4", "03.jpg", "04.jpg", "caption.txt"]
    assert zf.read("02.mp4") == _mp4("02")


def test_should_zip_the_animated_cover_first_when_hook_m_is_chosen(session, motion):
    zf = zipfile.ZipFile(io.BytesIO(session.get(_zip(hook="m")).content))
    assert zf.namelist() == ["01.mp4", "02.mp4", "03.jpg", "04.jpg", "caption.txt"]
    assert zf.read("01.mp4") == _mp4("cover-m")


def test_should_404_the_animated_zip_for_a_style_without_an_animated_cover(session, cdir):
    assert session.get(_zip(hook="m")).status_code == 404


def test_should_save_the_animated_cover_as_the_cover_choice(session, motion):
    assert session.put("/wmv/api/library/notes", json={"file": f"carouselhook:{CID}", "text": "m"}).status_code == 200


# ── zip ──

def _names(res) -> list[str]:
    return zipfile.ZipFile(io.BytesIO(res.content)).namelist()


@pytest.mark.parametrize("hook", ["a", "b", "c"])
def test_should_zip_slides_in_order_with_the_chosen_cover_first(session, cdir, hook):
    res = session.get(_zip(hook=hook))
    assert res.status_code == 200 and res.headers["content-type"] == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(res.content))
    assert zf.namelist() == ["01.jpg", "02.jpg", "03.jpg", "04.jpg", "caption.txt"]
    assert zf.read("01.jpg") == _jpeg(f"{CID}/dubai/big-number/cover-{hook}")
    assert zf.read("04.jpg") == _jpeg(f"{CID}/dubai/big-number/04")


def test_should_put_caption_and_hashtags_in_caption_txt(session, cdir):
    text = zipfile.ZipFile(io.BytesIO(session.get(_zip(city="bangalore", style="type-led")).content)).read("caption.txt").decode()
    assert text == "Guess the night in bangalore.\n\nSave this.\n\n#dubainightlife #weekend\n"


def test_should_name_the_zip_download_after_carousel_city_style_and_hook(session, cdir):
    res = session.get(_zip(style="type-led", hook="c"))
    assert f'filename="{CID}-dubai-type-led-c.zip"' in res.headers["content-disposition"]


def test_should_default_the_zip_to_cover_a(session, cdir):
    res = session.get(f"/wmv/media/library-carousels/{CID}/dubai/big-number.zip")
    assert zipfile.ZipFile(io.BytesIO(res.content)).read("01.jpg") == _jpeg(f"{CID}/dubai/big-number/cover-a")


@pytest.mark.parametrize("url", [f"/wmv/media/library-carousels/{CID}/dubai/big-number.zip?hook=d",
                                 f"/wmv/media/library-carousels/{CID}/dubai/marker.zip",
                                 f"/wmv/media/library-carousels/{CID}/mumbai/big-number.zip",
                                 "/wmv/media/library-carousels/nope/dubai/big-number.zip",
                                 "/wmv/media/library-carousels/..%2F..%2Fx/dubai/big-number.zip"])
def test_should_404_a_zip_for_unknown_parts(session, cdir, url):
    assert session.get(url).status_code in (404, 422)


def test_should_require_auth_for_the_zip(client, cdir):
    assert client.get(_zip()).status_code == 401


# ── notes and picks ──

def _wall_car(session, cid: str = CID) -> dict:
    return {c["id"]: c for c in session.get("/wmv/api/library/wall").json()["carousels"]}[cid]


@pytest.mark.parametrize("pick", ["pick", "maybe", "no"])
def test_should_save_a_carousel_pick_through_the_notes_endpoint(session, cdir, pick):
    assert session.put("/wmv/api/library/notes", json={"file": f"carouselpick:{CID}", "text": pick}).status_code == 200
    assert _wall_car(session)["pick"] == pick


def test_should_clear_a_carousel_pick(session, cdir):
    session.put("/wmv/api/library/notes", json={"file": f"carouselpick:{CID}", "text": "pick"})
    session.put("/wmv/api/library/notes", json={"file": f"carouselpick:{CID}", "text": ""})
    assert session.get("/wmv/api/library/notes", headers=BEARER).json()["notes"] == {}


def test_should_save_views_style_and_cover_choice_for_a_carousel(session, cdir):
    for file, text in [(f"carousel:{CID}", " slide 3 is slow "), (f"carouselstyle:{CID}", "type-led"),
                       (f"carouselhook:{CID}", "c")]:
        assert session.put("/wmv/api/library/notes", json={"file": file, "text": text}).status_code == 200
    car = _wall_car(session)
    assert (car["views"], car["style"], car["hook"]) == ("slide 3 is slow", "type-led", "c")


@pytest.mark.parametrize("file,text", [(f"carouselpick:{CID}", "love"), (f"carouselhook:{CID}", "d"),
                                       (f"carouselstyle:{CID}", "marker"), (f"carouselstyle:{SOLO}", "big-number")])
def test_should_422_a_value_a_carousel_key_cannot_hold(session, cdir, file, text):
    assert session.put("/wmv/api/library/notes", json={"file": file, "text": text}).status_code == 422


@pytest.mark.parametrize("file", ["carousel:nope", "carouselpick:nope", "carouselstyle:", "carouselhook:../x"])
def test_should_404_a_note_for_an_unknown_carousel(session, cdir, file):
    assert session.put("/wmv/api/library/notes", json={"file": file, "text": "pick"}).status_code == 404


def test_should_require_auth_for_carousel_notes(client, cdir):
    assert client.put("/wmv/api/library/notes", json={"file": f"carousel:{CID}", "text": "x"}).status_code == 401


# ── carousel studio: scripts and designs apart ──

NEWID = "c02-new-script"
BARE_SPEC_SLIDES = [
    {"layout": "cover"},
    {"layout": "stake", "headline": "Friday gets all the credit", "body": "Make your guess before you swipe.", "loop": "Lock one in"},
    {"layout": "poll", "question": "Which night is busiest?", "options": [{"key": "A", "text": "Friday"}, {"key": "B", "text": "Saturday"}]},
    {"layout": "stat", "kicker": "The answer", "value": "{{dubai.insights.busiest_weekday}}", "label": "of the week", "body": "No shock."},
    {"layout": "close", "payoff": "Sunday counts.", "ask": {"type": "send", "text": "Send this to a friend."}},
]


def _spec(cid: str, city: str, series: str = "A", title: str = "Which night is busiest") -> dict:
    return {"id": cid, "series": series, "city": city, "title": title, "angle": "A10", "shape": "guess-reveal",
            "mechanic": "guess", "date_bound": False, "persona": "Last-to-Know Larry", "pillar": "Curiosity Gap",
            "hooks": [{"id": "a", "type": "question", "cover": "Spec hook A {{dubai.x}}", "sub": "Spec sub."},
                      {"id": "b", "type": "guess-reveal", "cover": "Spec hook B", "sub": None},
                      {"id": "c", "type": "phone-moment", "cover": "Spec hook C", "sub": None}],
            "slides": BARE_SPEC_SLIDES, "caption": "Spec caption.", "hashtags": ["dubainightlife"], "alt": ["a", "b", "c", "d", "e"]}


@pytest.fixture
def specs(libdir: Path) -> Path:
    """Spec files for CID (both cities, as the kit writes them) and one script that is not rendered at all."""
    base = libdir / "carousel-specs"
    base.mkdir()
    for cid, city in [(CID, "dubai"), (CID, "bangalore"), (NEWID, "dubai")]:
        (base / f"{cid}.{city}.json").write_text(json.dumps(_spec(cid, city, "C" if cid == NEWID else "A", "A new script" if cid == NEWID else "Which night is busiest")))
    library.clear_carousel_cache()
    return base


@pytest.fixture
def catalogue(libdir: Path) -> Path:
    path = libdir / "carousel-designs.json"
    path.write_text(json.dumps({"designs": [
        {"slug": "big-number", "name": "Big Number", "description": "One giant figure.", "group": "Site look", "motion": ["none", "cover", "all"]},
        {"slug": "polaroid-wall", "name": "Polaroid Wall", "description": "Photos on a wall.", "group": "Pilot themes", "motion": ["none", "cover"]},
        {"slug": "midnight-glass", "name": "Midnight Glass", "group": "Off-brand"},
        {"slug": "BAD SLUG", "name": "ignored"}]}))
    return path


def add_motion(cdir: Path, style: str, level: str, city: str = "dubai", cid: str = CID) -> Path:
    """MP4s the way `render.py --motion cover|all` leaves them: next to the JPGs they replace."""
    style_dir = cdir / cid / city / style
    names = ["01"] + [f"cover-{h}" for h in "abc"]
    if level == "all":
        names += [f"{n:02d}" for n in range(2, SLIDES + 1)]
    for name in names:
        (style_dir / f"{name}.mp4").write_bytes(_mp4(name))
    return style_dir


def _studio(path: str) -> str:
    return "/wmv/api/carousel-studio/" + path


def _worker(path: str) -> str:
    return "/wmv/api/carousel-worker/" + path


# scripts

def test_should_list_spec_scripts_with_cities_and_hooks(session, cdir, specs):
    items = {s["id"]: s for s in session.get(_studio("scripts")).json()["scripts"]}
    assert items[CID]["cities"] == ["dubai", "bangalore"] and items[NEWID]["cities"] == ["dubai"]
    assert items[NEWID]["hooks"]["dubai"] == ["Spec hook A {{dubai.x}}", "Spec hook B", "Spec hook C"]


def test_should_list_a_rendered_carousel_with_no_spec_from_its_meta(session, cdir, specs):
    items = {s["id"]: s for s in session.get(_studio("scripts")).json()["scripts"]}
    assert SOLO in items and items[SOLO]["series"] == "B"


def test_should_filter_scripts_by_city(session, cdir, specs):
    ids = [s["id"] for s in session.get(_studio("scripts?city=bangalore")).json()["scripts"]]
    assert ids == [CID]


def test_should_order_scripts_by_series_json_then_id(session, cdir, specs):
    ids = [s["id"] for s in session.get(_studio("scripts")).json()["scripts"]]
    assert ids == [SOLO, CID, NEWID]  # series.json puts B before A; C is unlisted and goes last


def test_should_return_hooks_outline_and_caption_of_one_script(session, cdir, specs):
    script = session.get(_studio(f"scripts/{NEWID}")).json()
    dubai = script["cities"]["dubai"]
    assert [h["id"] for h in dubai["hooks"]] == ["a", "b", "c"] and dubai["caption"] == "Spec caption."
    assert [(o["n"], o["layout"]) for o in dubai["outline"]] == [(1, "cover"), (2, "stake"), (3, "poll"), (4, "stat"), (5, "close")]


def test_should_outline_each_layout_from_its_own_fields(session, cdir, specs):
    outline = session.get(_studio(f"scripts/{NEWID}")).json()["cities"]["dubai"]["outline"]
    assert outline[1]["headline"] == "Friday gets all the credit" and outline[1]["body"] == "Make your guess before you swipe."
    assert outline[2]["headline"] == "Which night is busiest?" and outline[2]["details"] == ["A Friday", "B Saturday"]
    assert outline[3]["headline"] == "The answer {{dubai.insights.busiest_weekday}}"
    assert outline[4]["details"] == ["Ask (send): Send this to a friend."]


def test_should_prefer_the_rendered_meta_text_over_the_spec_tokens(session, cdir, specs):
    dubai = session.get(_studio(f"scripts/{CID}")).json()["cities"]["dubai"]
    assert dubai["resolved"] is True and dubai["hooks"][0]["cover"] == "Guess dubai's busiest night."


def test_should_outline_from_alt_text_when_there_is_no_spec(session, cdir, specs):
    dubai = session.get(_studio(f"scripts/{SOLO}")).json()["cities"]["dubai"]
    assert dubai["source"] == "meta" and [o["headline"] for o in dubai["outline"]][:2] == ["slide 1", "slide 2"]


def test_should_404_an_unknown_script(session, cdir, specs):
    assert session.get(_studio("scripts/z99-nothing")).status_code == 404


def test_should_ignore_spec_files_with_bad_names_or_broken_json(session, cdir, specs):
    (specs / "Bad_Name.dubai.json").write_text(json.dumps(_spec("Bad_Name", "dubai")))
    (specs / "d04-broken.dubai.json").write_text("{nope")
    (specs / "d05-no-slides.dubai.json").write_text(json.dumps({"id": "d05-no-slides"}))
    ids = {s["id"] for s in session.get(_studio("scripts")).json()["scripts"]}
    assert ids == {CID, SOLO, NEWID}


# designs

def test_should_list_catalogue_designs_with_groups_and_motion_options(session, cdir, catalogue):
    body = session.get(_studio("designs")).json()
    by_slug = {d["slug"]: d for d in body["designs"]}
    assert by_slug["polaroid-wall"]["motion"] == ["none", "cover"] and by_slug["polaroid-wall"]["group"] == "Pilot themes"
    assert body["groups"] == ["Site look", "Off-brand", "Pilot themes"] and "BAD SLUG" not in by_slug


def test_should_add_rendered_styles_the_catalogue_does_not_list(session, cdir, catalogue):
    by_slug = {d["slug"]: d for d in session.get(_studio("designs")).json()["designs"]}
    assert by_slug["type-led"]["name"] == "Type-led" and by_slug["type-led"]["group"] == "Site look"


def test_should_derive_designs_from_rendered_folders_without_a_catalogue(session, cdir):
    slugs = [d["slug"] for d in session.get(_studio("designs")).json()["designs"]]
    assert sorted(slugs) == sorted(STYLES)


def test_should_give_each_rendered_design_a_sample_cover_thumbnail(session, cdir, catalogue):
    by_slug = {d["slug"]: d for d in session.get(_studio("designs")).json()["designs"]}
    assert by_slug["big-number"]["thumb"].startswith(f"media/library-carousels/{CID}/dubai/big-number/cover-a.jpg?v=")
    assert by_slug["polaroid-wall"]["thumb"] is None and by_slug["big-number"]["rendered"] == 2


# pair state

def test_should_report_a_pair_of_stills_as_rendered_at_none_only(session, cdir, specs):
    pair = session.get(_studio(f"pair/{CID}/dubai/type-led")).json()
    assert pair["rendered"] is True and pair["levels"] == ["none"] and len(pair["slides"]) == SLIDES
    assert sorted(pair["covers"]) == ["a", "b", "c"] and "01.jpg" in pair["files"]


def test_should_report_cover_motion_when_every_cover_has_an_mp4(session, cdir, specs):
    add_motion(cdir, "type-led", "cover")
    pair = session.get(_studio(f"pair/{CID}/dubai/type-led")).json()
    assert pair["levels"] == ["none", "cover"] and "cover-a" in pair["motion"] and "02" not in pair["motion"]


def test_should_report_all_motion_when_every_slide_has_an_mp4(session, cdir, specs):
    add_motion(cdir, "big-number", "all")
    assert session.get(_studio(f"pair/{CID}/dubai/big-number")).json()["levels"] == ["none", "cover", "all"]


def test_should_not_report_cover_motion_when_only_one_cover_has_an_mp4(session, cdir, specs):
    (cdir / CID / "dubai" / "type-led" / "cover-a.mp4").write_bytes(_mp4("a"))
    assert session.get(_studio(f"pair/{CID}/dubai/type-led")).json()["levels"] == ["none"]


def test_should_report_an_unrendered_pair_with_no_levels(session, cdir, specs):
    pair = session.get(_studio(f"pair/{NEWID}/dubai/big-number")).json()
    assert pair["rendered"] is False and pair["levels"] == [] and pair["slides"] == [] and pair["latest_request"] is None


@pytest.mark.parametrize("path", ["z99-none/dubai/big-number", f"{CID}/mumbai/big-number", f"{CID}/dubai/BAD", f"{NEWID}/bangalore/big-number"])
def test_should_404_a_pair_with_an_unknown_script_city_or_design(session, cdir, specs, path):
    assert session.get(_studio("pair/" + path)).status_code == 404


def test_should_list_rendered_pairs_in_the_matrix_for_one_city(session, cdir, specs):
    add_motion(cdir, "big-number", "cover")
    rows = session.get(_studio("matrix?city=dubai")).json()["rows"]
    assert rows[CID] == {"big-number": ["none", "cover"], "type-led": ["none"]} and rows[SOLO] == {"type-led": ["none"]}


# zip + motion

def _names_for(session, motion: str | None, hook: str = "a") -> list[str]:
    suffix = f"&motion={motion}" if motion else ""
    res = session.get(_zip(hook=hook) + suffix)
    assert res.status_code == 200
    return _names(res)


@pytest.fixture
def all_motion(cdir: Path) -> Path:
    return add_motion(cdir, "big-number", "all")


def test_should_zip_jpegs_only_when_motion_is_none(session, all_motion):
    assert _names_for(session, "none") == ["01.jpg", "02.jpg", "03.jpg", "04.jpg", "caption.txt"]


def test_should_zip_the_slide_one_mp4_and_jpegs_when_motion_is_cover(session, all_motion):
    assert _names_for(session, "cover") == ["01.mp4", "02.jpg", "03.jpg", "04.jpg", "caption.txt"]


def test_should_zip_mp4s_wherever_they_exist_when_motion_is_all(session, all_motion):
    assert _names_for(session, "all") == ["01.mp4", "02.mp4", "03.mp4", "04.mp4", "caption.txt"]


def test_should_keep_todays_zip_when_motion_is_omitted(session, motion):
    assert _names_for(session, None) == ["01.jpg", "02.mp4", "03.jpg", "04.jpg", "caption.txt"]


def test_should_use_the_chosen_covers_mp4_as_slide_one_for_cover_motion(session, all_motion):
    zf = zipfile.ZipFile(io.BytesIO(session.get(_zip(hook="b") + "&motion=cover").content))
    assert zf.read("01.mp4") == _mp4("cover-b")


def test_should_fall_back_to_the_jpeg_when_the_cover_has_no_mp4(session, cdir):
    assert _names_for(session, "cover") == ["01.jpg", "02.jpg", "03.jpg", "04.jpg", "caption.txt"]


def test_should_use_the_animated_cover_poster_for_motion_none(session, motion):
    zf = zipfile.ZipFile(io.BytesIO(session.get(_zip(hook="m") + "&motion=none").content))
    assert zf.namelist()[:2] == ["01.jpg", "02.jpg"] and zf.read("01.jpg") == _jpeg("cover-m")


def test_should_422_a_zip_with_an_unknown_motion(session, cdir):
    assert session.get(_zip() + "&motion=sideways").status_code == 422


def test_should_name_a_motion_zip_after_its_motion(session, all_motion):
    assert f'filename="{CID}-dubai-big-number-a-cover.zip"' in session.get(_zip() + "&motion=cover").headers["content-disposition"]


# render requests

def _render(client, motion: str = "none", design: str = "polaroid-wall", script: str = NEWID, headers: dict | None = None):
    return client.post(_studio("render-requests"), json={"script_id": script, "city": "dubai", "design": design, "motion": motion},
                       headers=headers or {})


def test_should_queue_a_render_request_from_the_page(session, cdir, specs, catalogue):
    res = _render(session, "cover")
    body = res.json()
    assert res.status_code == 202 and body["created"] is True
    assert {k: body["request"][k] for k in ("script_id", "city", "design", "motion", "status", "error")} == {
        "script_id": NEWID, "city": "dubai", "design": "polaroid-wall", "motion": "cover", "status": "queued", "error": None}
    assert body["request"]["requested_at"] and body["request"]["started_at"] is None and body["request"]["finished_at"] is None


def test_should_return_the_same_request_for_an_identical_active_one(session, cdir, specs, catalogue):
    first, second = _render(session).json(), _render(session).json()
    assert second["created"] is False and second["request"]["id"] == first["request"]["id"]


def test_should_queue_a_second_request_when_the_motion_differs(session, cdir, specs, catalogue):
    assert _render(session, "none").json()["request"]["id"] != _render(session, "cover").json()["request"]["id"]


@pytest.mark.parametrize("script,design,motion,code", [("z99-none", "polaroid-wall", "none", 404), (NEWID, "no-such-design", "none", 404),
                                                       (NEWID, "polaroid-wall", "all", 422), (NEWID, "polaroid-wall", "wild", 422),
                                                       (NEWID, "-x", "none", 404)])
def test_should_refuse_a_render_request_for_unknown_or_unsupported_parts(session, cdir, specs, catalogue, script, design, motion, code):
    assert _render(session, motion, design, script).status_code == code


def test_should_refuse_a_render_for_a_city_the_script_has_no_text_for(session, cdir, specs, catalogue):
    res = session.post(_studio("render-requests"), json={"script_id": NEWID, "city": "bangalore", "design": "big-number", "motion": "none"})
    assert res.status_code == 404


def test_should_stop_queueing_when_the_queue_is_full(session, cdir, specs, catalogue, monkeypatch):
    monkeypatch.setattr(studio, "MAX_ACTIVE_REQUESTS", 1)
    _render(session, "none")
    assert _render(session, "cover").status_code == 429


def test_should_claim_the_oldest_queued_request_and_mark_it_rendering(client, session, cdir, specs, catalogue):
    first = _render(session, "none").json()["request"]
    _render(session, "cover")
    claimed = client.post(_worker("claim"), json={"worker": "mac"}, headers=BEARER).json()["request"]
    assert claimed["id"] == first["id"] and claimed["status"] == "rendering" and claimed["started_at"]
    assert "worker" not in claimed


def test_should_claim_nothing_when_the_queue_is_empty(client, cdir, specs):
    assert client.post(_worker("claim"), json={}, headers=BEARER).json() == {"request": None}


def test_should_not_hand_the_same_request_to_two_claims(client, session, cdir, specs, catalogue):
    _render(session)
    assert client.post(_worker("claim"), json={}, headers=BEARER).json()["request"] is not None
    assert client.post(_worker("claim"), json={}, headers=BEARER).json()["request"] is None


def test_should_complete_a_claimed_request(client, session, cdir, specs, catalogue):
    rid = _render(session).json()["request"]["id"]
    client.post(_worker("claim"), json={}, headers=BEARER)
    done = client.post(_worker(f"{rid}/complete"), headers=BEARER).json()
    assert done["status"] == "done" and done["finished_at"] and done["error"] is None
    assert session.get(_studio(f"render-requests/{rid}")).json()["status"] == "done"


def test_should_fail_a_claimed_request_and_keep_the_error(client, session, cdir, specs, catalogue):
    rid = _render(session).json()["request"]["id"]
    client.post(_worker("claim"), json={}, headers=BEARER)
    failed = client.post(_worker(f"{rid}/fail"), json={"error": "chrome crashed"}, headers=BEARER).json()
    assert failed["status"] == "failed" and failed["error"] == "chrome crashed"


def test_should_show_a_failed_request_as_the_pairs_latest_request(client, session, cdir, specs, catalogue):
    rid = _render(session).json()["request"]["id"]
    client.post(_worker("claim"), json={}, headers=BEARER)
    client.post(_worker(f"{rid}/fail"), json={"error": "boom"}, headers=BEARER)
    latest = session.get(_studio(f"pair/{NEWID}/dubai/polaroid-wall")).json()["latest_request"]
    assert (latest["status"], latest["error"]) == ("failed", "boom")


def test_should_allow_a_new_request_after_a_failed_one(client, session, cdir, specs, catalogue):
    rid = _render(session).json()["request"]["id"]
    client.post(_worker("claim"), json={}, headers=BEARER)
    client.post(_worker(f"{rid}/fail"), json={"error": "boom"}, headers=BEARER)
    assert _render(session).json()["created"] is True


@pytest.mark.parametrize("action,body", [("complete", None), ("fail", {"error": "x"})])
def test_should_409_finishing_a_request_that_is_not_being_rendered(client, session, cdir, specs, catalogue, action, body):
    rid = _render(session).json()["request"]["id"]  # still queued
    assert client.post(_worker(f"{rid}/{action}"), json=body, headers=BEARER).status_code == 409


def test_should_409_completing_a_request_twice(client, session, cdir, specs, catalogue):
    rid = _render(session).json()["request"]["id"]
    client.post(_worker("claim"), json={}, headers=BEARER)
    client.post(_worker(f"{rid}/complete"), headers=BEARER)
    assert client.post(_worker(f"{rid}/complete"), headers=BEARER).status_code == 409


def test_should_return_a_stale_claim_to_the_queue(db, cdir, specs, catalogue):
    request, _ = studio.create_request(db, NEWID, "dubai", "polaroid-wall", "none")
    t0 = 1_000_000.0
    claimed = studio.claim_next(db, "mac-1", now=t0)
    assert claimed["id"] == request["id"] and studio.claim_next(db, "mac-2", now=t0 + 60) is None
    again = studio.claim_next(db, "mac-2", now=t0 + studio.STALE_CLAIM_SECONDS + 1)
    assert again["id"] == request["id"] and again["started_at"] == t0 + studio.STALE_CLAIM_SECONDS + 1


def test_should_keep_a_claim_inside_the_twenty_minute_window(db, cdir, specs, catalogue):
    studio.create_request(db, NEWID, "dubai", "polaroid-wall", "none")
    studio.claim_next(db, "mac-1", now=1_000_000.0)
    assert studio.claim_next(db, "mac-2", now=1_000_000.0 + studio.STALE_CLAIM_SECONDS - 1) is None


def test_should_refuse_to_complete_a_claim_that_went_stale_and_was_requeued(db, cdir, specs, catalogue):
    request, _ = studio.create_request(db, NEWID, "dubai", "polaroid-wall", "none")
    studio.claim_next(db, "mac-1", now=1.0)
    studio.claim_next(db, "mac-1", now=1.0 + studio.STALE_CLAIM_SECONDS + 5)  # requeued, then re-claimed
    studio.claim_next(db, "mac-2", now=1.0 + 2 * studio.STALE_CLAIM_SECONDS + 10)  # stale again, claimed by another
    assert studio.complete_request(db, request["id"])["status"] == "done"


def test_should_cut_a_long_failure_message(db, cdir, specs, catalogue):
    request, _ = studio.create_request(db, NEWID, "dubai", "polaroid-wall", "none")
    studio.claim_next(db, "mac")
    assert len(studio.fail_request(db, request["id"], "x" * 5000)["error"]) == studio.ERROR_MAX_CHARS


def test_should_list_requests_newest_first_and_filter_by_status(client, session, cdir, specs, catalogue):
    a = _render(session, "none").json()["request"]["id"]
    b = _render(session, "cover").json()["request"]["id"]
    client.post(_worker("claim"), json={}, headers=BEARER)
    assert [r["id"] for r in session.get(_studio("render-requests")).json()["requests"]] == [b, a]
    assert [r["id"] for r in session.get(_studio("render-requests?status=rendering")).json()["requests"]] == [a]


def test_should_show_the_new_style_on_the_pair_after_the_request_is_done(client, session, cdir, specs, catalogue):
    rid = _render(session).json()["request"]["id"]
    client.post(_worker("claim"), json={}, headers=BEARER)
    _upload(client, _style_files(), design="polaroid-wall", cid=NEWID)
    client.post(_worker(f"{rid}/complete"), headers=BEARER)
    pair = session.get(_studio(f"pair/{NEWID}/dubai/polaroid-wall")).json()
    assert pair["rendered"] is True and pair["latest_request"]["status"] == "done"


# uploads

def _style_files(motion: str = "none", slides: int = SLIDES) -> dict[str, bytes]:
    files = {f"{n:02d}.jpg": _jpeg(f"up/{n:02d}") for n in range(1, slides + 1)}
    files.update({f"cover-{h}.jpg": _jpeg(f"up/cover-{h}") for h in "abc"})
    if motion in ("cover", "all"):
        files.update({f"cover-{h}.mp4": _mp4(f"up/cover-{h}") for h in "abc"} | {"01.mp4": _mp4("up/01")})
    if motion == "all":
        files.update({f"{n:02d}.mp4": _mp4(f"up/{n:02d}") for n in range(2, slides + 1)})
    return files


def _zip_bytes(files: dict[str, bytes], infos: list[zipfile.ZipInfo] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        for info in infos or []:
            zf.writestr(info, "target")
    return buf.getvalue()


def _tar_bytes(files: dict[str, bytes], extra: list[tarfile.TarInfo] | None = None, mode: str = "w:gz") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        for info in extra or []:
            tf.addfile(info)
    return buf.getvalue()


def _meta_for(cid: str, city: str, design: str, **kw) -> bytes:
    meta = {**_meta(cid, city, "A", [design]), "slide_counts": {design: SLIDES}, **kw}
    return json.dumps(meta).encode()


def _upload(client, files: dict[str, bytes] | bytes, cid: str = CID, city: str = "dubai", design: str = "polaroid-wall",
            meta: bytes | None = None, headers: dict | None = BEARER, fmt: str = "zip", **fields):
    archive = files if isinstance(files, bytes) else (_zip_bytes(files) if fmt == "zip" else _tar_bytes(files))
    data = {"script_id": cid, "city": city, "design": design, **fields}
    parts = {"archive": ("style." + fmt, archive, "application/octet-stream"),
             "meta": ("meta.json", meta if meta is not None else _meta_for(cid, city, design), "application/json")}
    return client.post(_worker("upload"), data=data, files=parts, headers=headers or {})


def test_should_install_an_uploaded_style_folder_and_show_it_without_a_restart(client, cdir):
    res = _upload(client, _style_files())
    assert res.status_code == 200 and res.json()["design"] == "polaroid-wall" and res.json()["files"] == SLIDES + 3
    dubai = library.carousels()[CID]["cities"]["dubai"]
    assert "polaroid-wall" in dubai["styles"] and len(dubai["slides"]["polaroid-wall"]) == SLIDES


def test_should_merge_the_new_style_into_meta_and_keep_the_others(client, cdir):
    _upload(client, _style_files())
    meta = json.loads((cdir / CID / "dubai" / "meta.json").read_text())
    assert meta["styles"] == [*STYLES, "polaroid-wall"] and meta["slide_counts"] == {"polaroid-wall": SLIDES}
    assert (cdir / CID / "dubai" / "type-led" / "01.jpg").read_bytes() == _jpeg(f"{CID}/dubai/type-led/01")


def test_should_not_duplicate_a_style_that_is_uploaded_again(client, cdir):
    _upload(client, _style_files())
    _upload(client, _style_files())
    assert json.loads((cdir / CID / "dubai" / "meta.json").read_text())["styles"].count("polaroid-wall") == 1


def test_should_replace_the_style_folder_when_it_is_uploaded_again(client, cdir):
    _upload(client, _style_files("all"))
    _upload(client, _style_files("none"))
    assert sorted(p.name for p in (cdir / CID / "dubai" / "polaroid-wall").glob("*.mp4")) == []


def test_should_create_a_new_carousel_folder_for_a_script_never_rendered(client, libdir):
    assert _upload(client, _style_files(), cid=NEWID).status_code == 200
    assert library.carousels()[NEWID]["cities"]["dubai"]["styles"] == ["polaroid-wall"]


@pytest.mark.parametrize("motion,levels", [("none", ["none"]), ("cover", ["none", "cover"]), ("all", ["none", "cover", "all"])])
def test_should_infer_the_motion_level_of_an_uploaded_folder(client, session, cdir, specs, motion, levels):
    _upload(client, _style_files(motion))
    assert session.get(_studio(f"pair/{CID}/dubai/polaroid-wall")).json()["levels"] == levels


def test_should_accept_a_tar_upload_and_a_plain_tar(client, cdir):
    assert _upload(client, _style_files(), fmt="tar").status_code == 200
    plain = _tar_bytes(_style_files(), mode="w")
    assert _upload(client, plain, design="specimen").status_code == 200


def test_should_accept_files_inside_one_folder_named_after_the_design(client, cdir):
    files = {f"polaroid-wall/{n}": d for n, d in _style_files().items()}
    assert _upload(client, files).status_code == 200


def test_should_keep_the_animated_cover_hook_only_when_the_upload_has_cover_m(client, cdir, motion):
    files = _style_files("cover") | {"cover-m.mp4": _mp4("m"), "cover-m.jpg": _jpeg("m")}
    _upload(client, files, design="big-number", meta=_meta_for(CID, "dubai", "big-number", motion_hooks={"big-number": {"cover": "New", "sub": None}}))
    assert json.loads((cdir / CID / "dubai" / "meta.json").read_text())["motion_hooks"]["big-number"]["cover"] == "New"
    _upload(client, _style_files(), design="big-number")
    assert "big-number" not in json.loads((cdir / CID / "dubai" / "meta.json").read_text()).get("motion_hooks", {})


def test_should_drop_meta_fields_it_does_not_know(client, cdir):
    _upload(client, _style_files(), meta=_meta_for(CID, "dubai", "polaroid-wall", evil="<script>", series="AB", errors=["x"]))
    meta = json.loads((cdir / CID / "dubai" / "meta.json").read_text())
    assert "evil" not in meta and meta["series"] == "A" and "errors" not in meta


@pytest.mark.parametrize("name", ["notes.txt", "meta.json", "1.jpg", "001.jpg", "cover-d.jpg", "cover-a.png", "00.jpg", "31.jpg", ".01.jpg",
                                  "01.JPG", "sub/05.jpg", "other-design/05.jpg", "05.jpg.exe"])
def test_should_reject_an_archive_member_with_a_name_that_is_not_allowed(client, cdir, name):
    res = _upload(client, _style_files() | {name: _jpeg("x")})
    assert res.status_code == 400 and not (cdir / CID / "dubai" / "polaroid-wall").exists()


@pytest.mark.parametrize("name", ["../01.jpg", "../../meta.json", "/etc/passwd", "polaroid-wall/../../05.jpg", "..\\05.jpg", "./../05.jpg"])
def test_should_reject_path_traversal_in_a_zip(client, cdir, name):
    res = _upload(client, _style_files() | {name: _jpeg("x")})
    assert res.status_code == 400 and not (cdir / CID / "dubai" / "polaroid-wall").exists()
    assert not (cdir.parent / "05.jpg").exists() and not (cdir / CID / "meta.json").exists()


def test_should_reject_path_traversal_in_a_tar(client, cdir):
    assert _upload(client, _style_files() | {"../escape.jpg": _jpeg("x")}, fmt="tar").status_code == 400
    assert not (cdir / "escape.jpg").exists() and not (cdir.parent / "escape.jpg").exists()


def test_should_reject_a_symlink_in_a_tar(client, cdir):
    link = tarfile.TarInfo("05.jpg")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    assert _upload(client, _tar_bytes(_style_files(), [link]), fmt="tar").status_code == 400


def test_should_reject_a_symlink_in_a_zip(client, cdir):
    info = zipfile.ZipInfo("05.jpg")
    info.external_attr = (0o120777 << 16)
    assert _upload(client, _zip_bytes(_style_files(), [info])).status_code == 400


def test_should_reject_a_duplicate_member(client, cdir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in _style_files().items():
            zf.writestr(name, data)
        with pytest.warns(UserWarning, match="Duplicate name"):
            zf.writestr("02.jpg", _jpeg("dup"))
    assert _upload(client, buf.getvalue()).status_code == 400


def test_should_reject_a_jpeg_over_the_size_cap(client, cdir, monkeypatch):
    monkeypatch.setattr(studio, "MAX_JPG_BYTES", 64)
    res = _upload(client, _style_files() | {"05.jpg": b"\xff\xd8\xff" + b"x" * 100})
    assert res.status_code == 413 and not (cdir / CID / "dubai" / "polaroid-wall").exists()


def test_should_reject_an_mp4_over_the_size_cap(client, cdir, monkeypatch):
    monkeypatch.setattr(studio, "MAX_MP4_BYTES", 64)
    big = b"\x00\x00\x00\x18ftypmp42" + b"x" * 200
    assert _upload(client, _style_files() | {"05.jpg": _jpeg("p"), "05.mp4": big}).status_code == 413


def test_should_reject_an_upload_over_the_total_cap(client, cdir, monkeypatch):
    monkeypatch.setattr(studio, "MAX_UPLOAD_BYTES", 50)
    assert _upload(client, _style_files()).status_code == 413


def test_should_enforce_the_byte_cap_even_when_a_zip_header_understates_the_size(client, cdir, monkeypatch):
    monkeypatch.setattr(studio, "MAX_JPG_BYTES", 64)
    real = zipfile.ZipFile.open

    def lying_open(self, name, *a, **kw):  # a header that claims 10 bytes for a 500-byte file
        if hasattr(name, "file_size") and name.filename == "05.jpg":
            name.file_size = 10
        return real(self, name, *a, **kw)
    monkeypatch.setattr(zipfile.ZipFile, "open", lying_open)
    assert _upload(client, _style_files() | {"05.jpg": b"\xff\xd8\xff" + b"x" * 500}).status_code in (400, 413)


def test_should_reject_a_content_length_over_the_cap_before_reading_it(client, cdir, monkeypatch):
    monkeypatch.setattr(studio, "MAX_UPLOAD_BYTES", 10)
    assert _upload(client, _style_files() | {"05.jpg": _jpeg("x") * 3_000_000}).status_code == 413


def test_should_reject_too_many_members(client, cdir, monkeypatch):
    monkeypatch.setattr(studio, "MAX_ARCHIVE_MEMBERS", 5)
    assert _upload(client, _style_files()).status_code == 400


def test_should_reject_something_that_is_not_an_archive(client, cdir):
    assert _upload(client, b"just some text, not an archive").status_code == 400


@pytest.mark.parametrize("files,why", [
    ({k: v for k, v in _style_files().items() if k != "01.jpg"}, "no 01"),
    ({k: v for k, v in _style_files().items() if k != "02.jpg"}, "gap"),
    (_style_files() | {"01.jpg": b"GIF89a"}, "not a jpeg"),
    (_style_files() | {"05.jpg": _jpeg("p"), "05.mp4": b"not mp4 at all!!"}, "not an mp4"),
    (_style_files() | {"05.mp4": _mp4("orphan")}, "mp4 without a poster"),
    ({}, "empty")])
def test_should_reject_an_archive_with_a_broken_set_of_files(client, cdir, files, why):
    assert _upload(client, files).status_code == 400, why
    assert not (cdir / CID / "dubai" / "polaroid-wall").exists()


@pytest.mark.parametrize("fields", [{"cid": "A01-Busiest"}, {"cid": "../etc"}, {"cid": "a1-short"}, {"cid": "a01_busiest"}, {"city": "mumbai"},
                                    {"city": "../dubai"}, {"design": "../x"}, {"design": "-rf"}, {"design": "Polaroid"}, {"design": "a b"}, {"design": ""}])
def test_should_reject_ids_cities_and_designs_that_do_not_match_the_patterns(client, cdir, fields):
    assert _upload(client, _style_files(), **fields).status_code == 400
    assert not (cdir.parent / "etc").exists() and sorted(p.name for p in cdir.iterdir() if p.is_dir()) == [CID, SOLO]


@pytest.mark.parametrize("meta", [b"{not json", b"[]", b'{"id": "a02-other"}', b'{"city": "bangalore"}', b"\xff\xfe", b"{" + b" " * 300_000 + b"}"])
def test_should_reject_a_meta_json_that_is_broken_or_for_another_carousel(client, cdir, meta):
    assert _upload(client, _style_files(), meta=meta).status_code in (400, 413)
    assert not (cdir / CID / "dubai" / "polaroid-wall").exists()


@pytest.mark.parametrize("missing", ["script_id", "city", "design", "archive", "meta"])
def test_should_reject_an_upload_missing_a_part(client, cdir, missing):
    data = {"script_id": CID, "city": "dubai", "design": "polaroid-wall"}
    files = {"archive": ("s.zip", _zip_bytes(_style_files()), "application/zip"), "meta": ("meta.json", _meta_for(CID, "dubai", "polaroid-wall"), "application/json")}
    for key in (data, files):
        key.pop(missing, None)
    res = client.post(_worker("upload"), data=data, files=files or None, headers=BEARER)
    assert res.status_code in (400, 411, 422)


def test_should_leave_the_existing_style_untouched_when_a_new_upload_is_rejected(client, cdir):
    before = (cdir / CID / "dubai" / "type-led" / "01.jpg").read_bytes()
    assert _upload(client, _style_files() | {"x.txt": b"x"}, design="type-led").status_code == 400
    assert (cdir / CID / "dubai" / "type-led" / "01.jpg").read_bytes() == before


def test_should_leave_no_staging_folder_behind(client, cdir):
    _upload(client, _style_files())
    _upload(client, _style_files() | {"bad.txt": b"x"}, design="specimen")
    assert not any((cdir / ".incoming").iterdir())


def test_should_refuse_to_replace_a_target_that_is_a_symlink(client, cdir, libdir):
    outside = libdir.parent / "elsewhere"
    outside.mkdir()
    (cdir / CID / "dubai" / "polaroid-wall").symlink_to(outside)
    assert _upload(client, _style_files()).status_code == 409 and list(outside.iterdir()) == []


def test_should_not_serve_the_staging_folder_as_a_carousel(client, cdir):
    (cdir / ".incoming" / "x").mkdir(parents=True)
    (cdir / ".incoming" / "x" / "meta.json").write_text("{}")
    assert sorted(library.carousels()) == [CID, SOLO]


# chunked upload (for a proxy that caps the request body)

import hashlib  # noqa: E402


def _start(client, archive: bytes, cid: str = CID, city: str = "dubai", design: str = "polaroid-wall", **over):
    body = {"script_id": cid, "city": city, "design": design, "size": len(archive), "sha256": hashlib.sha256(archive).hexdigest(),
            "meta": json.loads(_meta_for(cid, city, design)), **over}
    return client.post(_worker("upload/start"), json=body, headers=BEARER)


def _chunk(client, uid: str, index: int, data: bytes, headers: dict | None = BEARER):
    return client.put(_worker(f"upload/{uid}/{index}"), content=data, headers={**(headers or {}), "Content-Type": "application/octet-stream"})


def _send_all(client, archive: bytes, size: int) -> str:
    uid = _start(client, archive).json()["upload_id"]
    for i in range(0, len(archive), size):
        assert _chunk(client, uid, i // size, archive[i:i + size]).status_code == 200
    return uid


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(studio, "CHUNK_SIZE", 64)
    return 64


def test_should_announce_a_512_kib_chunk_size(client, cdir):
    assert _start(client, _zip_bytes(_style_files())).json()["chunk_size"] == 512 * 1024


def test_should_install_a_style_folder_sent_in_many_chunks(client, cdir, small_chunks):
    archive = _zip_bytes(_style_files("cover"))
    uid = _send_all(client, archive, small_chunks)
    res = client.post(_worker(f"upload/{uid}/finish"), headers=BEARER)
    assert res.status_code == 200 and res.json()["design"] == "polaroid-wall" and res.json()["files"] == SLIDES + 3 + 4
    assert json.loads((cdir / CID / "dubai" / "meta.json").read_text())["styles"] == [*STYLES, "polaroid-wall"]
    assert library.carousels()[CID]["cities"]["dubai"]["styles"][-1] == "polaroid-wall"


def test_should_return_the_same_result_as_the_single_request_upload(client, cdir, small_chunks):
    single = _upload(client, _style_files()).json()
    uid = _send_all(client, _zip_bytes(_style_files()), small_chunks)
    assert client.post(_worker(f"upload/{uid}/finish"), headers=BEARER).json() == single


def test_should_accept_a_tar_sent_in_chunks(client, cdir, small_chunks):
    uid = _send_all(client, _tar_bytes(_style_files()), small_chunks)
    assert client.post(_worker(f"upload/{uid}/finish"), headers=BEARER).status_code == 200


def test_should_remove_the_session_after_finish(client, cdir, libdir, small_chunks):
    uid = _send_all(client, _zip_bytes(_style_files()), small_chunks)
    client.post(_worker(f"upload/{uid}/finish"), headers=BEARER)
    assert not (libdir / "carousel-uploads" / uid).exists()
    assert client.post(_worker(f"upload/{uid}/finish"), headers=BEARER).status_code == 404


def test_should_run_the_same_validation_when_a_chunked_archive_is_bad(client, cdir, small_chunks):
    uid = _send_all(client, _zip_bytes(_style_files() | {"../escape.jpg": _jpeg("x")}), small_chunks)
    assert client.post(_worker(f"upload/{uid}/finish"), headers=BEARER).status_code == 400
    assert not (cdir / CID / "dubai" / "polaroid-wall").exists() and not (cdir.parent / "escape.jpg").exists()


def test_should_refuse_a_chunk_out_of_order(client, cdir, small_chunks):
    archive = _zip_bytes(_style_files())
    uid = _start(client, archive).json()["upload_id"]
    assert _chunk(client, uid, 1, archive[64:128]).status_code == 409
    assert _chunk(client, uid, 0, archive[:64]).status_code == 200
    assert _chunk(client, uid, 2, archive[128:192]).status_code == 409


def test_should_accept_a_repeated_chunk_only_when_identical(client, cdir, small_chunks):
    archive = _zip_bytes(_style_files())
    uid = _start(client, archive).json()["upload_id"]
    _chunk(client, uid, 0, archive[:64])
    assert _chunk(client, uid, 0, archive[:64]).json()["next_index"] == 1
    assert _chunk(client, uid, 0, b"x" * 64).status_code == 409


def test_should_still_finish_after_a_retried_chunk(client, cdir, small_chunks):
    archive = _zip_bytes(_style_files())
    uid = _start(client, archive).json()["upload_id"]
    _chunk(client, uid, 0, archive[:64]); _chunk(client, uid, 0, archive[:64])
    for i in range(64, len(archive), 64):
        _chunk(client, uid, i // 64, archive[i:i + 64])
    assert client.post(_worker(f"upload/{uid}/finish"), headers=BEARER).status_code == 200


def test_should_refuse_a_chunk_over_the_chunk_size(client, cdir):
    uid = _start(client, _zip_bytes(_style_files())).json()["upload_id"]
    assert _chunk(client, uid, 0, b"x" * (studio.CHUNK_SIZE + 1)).status_code == 413


def test_should_refuse_more_bytes_than_announced(client, cdir, small_chunks):
    uid = client.post(_worker("upload/start"), json={"script_id": CID, "city": "dubai", "design": "polaroid-wall", "size": 100,
                                                     "sha256": "0" * 64}, headers=BEARER).json()["upload_id"]
    assert _chunk(client, uid, 0, b"x" * 64).status_code == 200
    assert _chunk(client, uid, 1, b"x" * 64).status_code == 413


def test_should_refuse_a_short_chunk_that_is_not_the_last(client, cdir, small_chunks):
    uid = client.post(_worker("upload/start"), json={"script_id": CID, "city": "dubai", "design": "polaroid-wall", "size": 200,
                                                     "sha256": "0" * 64}, headers=BEARER).json()["upload_id"]
    assert _chunk(client, uid, 0, b"x" * 10).status_code == 400


def test_should_refuse_an_announced_size_over_the_total_cap(client, cdir):
    res = client.post(_worker("upload/start"), json={"script_id": CID, "city": "dubai", "design": "polaroid-wall",
                                                     "size": studio.MAX_UPLOAD_BYTES + 1, "sha256": "0" * 64}, headers=BEARER)
    assert res.status_code == 413


@pytest.mark.parametrize("size", [0, -5, "10", True, None])
def test_should_refuse_a_bad_announced_size(client, cdir, size):
    res = client.post(_worker("upload/start"), json={"script_id": CID, "city": "dubai", "design": "polaroid-wall", "size": size,
                                                     "sha256": "0" * 64}, headers=BEARER)
    assert res.status_code in (400, 413)


def test_should_reject_a_wrong_sha256_at_finish_and_install_nothing(client, cdir, small_chunks):
    archive = _zip_bytes(_style_files())
    uid = _start(client, archive, sha256="f" * 64).json()["upload_id"]
    for i in range(0, len(archive), 64):
        _chunk(client, uid, i // 64, archive[i:i + 64])
    res = client.post(_worker(f"upload/{uid}/finish"), headers=BEARER)
    assert res.status_code == 400 and "sha256" in res.json()["detail"] and not (cdir / CID / "dubai" / "polaroid-wall").exists()


@pytest.mark.parametrize("sha", ["", "abc", "G" * 64, "A" * 64, 5])
def test_should_reject_a_malformed_sha256_at_start(client, cdir, sha):
    assert _start(client, b"abc", sha256=sha).status_code in (400, 422)


def test_should_refuse_to_finish_an_incomplete_upload(client, cdir, small_chunks):
    archive = _zip_bytes(_style_files())
    uid = _start(client, archive).json()["upload_id"]
    _chunk(client, uid, 0, archive[:64])
    assert client.post(_worker(f"upload/{uid}/finish"), headers=BEARER).status_code == 409


def test_should_delete_sessions_older_than_30_minutes_on_the_next_start(client, cdir, libdir):
    old = _start(client, b"abc").json()["upload_id"]
    folder = libdir / "carousel-uploads" / old
    ago = time.time() - 31 * 60
    os.utime(folder, (ago, ago))
    fresh = _start(client, b"abc").json()["upload_id"]
    assert not folder.exists() and (libdir / "carousel-uploads" / fresh).exists()
    assert _chunk(client, old, 0, b"abc").status_code == 404


def test_should_keep_a_session_younger_than_30_minutes(client, cdir, libdir):
    keep = _start(client, b"abc").json()["upload_id"]
    ago = time.time() - 29 * 60
    os.utime(libdir / "carousel-uploads" / keep, (ago, ago))
    _start(client, b"abc")
    assert (libdir / "carousel-uploads" / keep).exists()


def test_should_limit_how_many_uploads_run_at_once(client, cdir, monkeypatch):
    monkeypatch.setattr(studio, "MAX_SESSIONS", 2)
    assert [_start(client, b"abc").status_code for _ in range(3)] == [200, 200, 429]


@pytest.mark.parametrize("uid", ["../../etc", "A" * 32, "a" * 31, "a" * 33, "g" * 32, "a" * 32 + "x", "%2e%2e", "..%2f.."])
def test_should_404_a_chunk_or_finish_for_an_upload_id_that_is_not_a_uuid_hex(client, cdir, uid):
    assert _chunk(client, uid, 0, b"x").status_code in (404, 405)
    assert client.post(_worker(f"upload/{uid}/finish"), headers=BEARER).status_code in (404, 405)


def test_should_404_a_well_formed_but_unknown_upload_id(client, cdir):
    assert _chunk(client, "a" * 32, 0, b"x").status_code == 404


@pytest.mark.parametrize("fields", [{"cid": "../etc"}, {"cid": "A01"}, {"city": "mumbai"}, {"design": "../x"}, {"design": "-x"}])
def test_should_reject_bad_ids_at_start(client, cdir, fields):
    cid, city, design = fields.get("cid", CID), fields.get("city", "dubai"), fields.get("design", "polaroid-wall")
    assert _start(client, b"abc", cid=cid, city=city, design=design).status_code == 400


def test_should_reject_a_meta_for_another_carousel_at_start(client, cdir):
    assert _start(client, b"abc", meta={"id": "a02-other"}).status_code == 400


def test_should_reject_a_start_body_over_the_meta_cap(client, cdir):
    assert _start(client, b"abc", meta={"caption": "x" * 300_000}).status_code == 413


def test_should_keep_every_chunk_inside_the_session_folder(client, cdir, libdir, small_chunks):
    uid = _send_all(client, _zip_bytes(_style_files()), small_chunks)
    assert sorted(p.name for p in (libdir / "carousel-uploads" / uid).iterdir()) == ["data.bin", "session.json"]


def test_should_refuse_a_chunk_with_a_wrong_token(client, cdir):
    uid = _start(client, b"abc").json()["upload_id"]
    assert _chunk(client, uid, 0, b"abc", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_should_keep_the_single_request_upload_working(client, cdir):
    assert _upload(client, _style_files()).status_code == 200


# requeue after an interrupted run

def test_should_release_requests_this_worker_left_rendering(client, session, cdir, specs, catalogue):
    rid = _render(session).json()["request"]["id"]
    client.post(_worker("claim"), json={"worker": "my-mac"}, headers=BEARER)
    res = client.post(_worker("requeue-mine"), json={"worker": "my-mac"}, headers=BEARER)
    assert res.json() == {"requeued": 1}
    again = client.post(_worker("claim"), json={"worker": "my-mac"}, headers=BEARER).json()["request"]
    assert again["id"] == rid and again["status"] == "rendering"


def test_should_not_release_requests_another_worker_is_rendering(client, session, cdir, specs, catalogue):
    _render(session)
    client.post(_worker("claim"), json={"worker": "other-mac"}, headers=BEARER)
    assert client.post(_worker("requeue-mine"), json={"worker": "my-mac"}, headers=BEARER).json() == {"requeued": 0}
    assert client.post(_worker("claim"), json={"worker": "my-mac"}, headers=BEARER).json() == {"request": None}


def test_should_not_touch_finished_requests_when_releasing(client, session, cdir, specs, catalogue):
    rid = _render(session).json()["request"]["id"]
    client.post(_worker("claim"), json={"worker": "my-mac"}, headers=BEARER)
    client.post(_worker(f"{rid}/complete"), headers=BEARER)
    assert client.post(_worker("requeue-mine"), json={"worker": "my-mac"}, headers=BEARER).json() == {"requeued": 0}
    assert session.get(_studio(f"render-requests/{rid}")).json()["status"] == "done"


# spec and design catalogue uploads

def test_should_store_an_uploaded_spec_and_list_the_script(client, session, libdir):
    res = client.put(_worker(f"specs/{NEWID}/dubai"), json=_spec(NEWID, "dubai", "C"), headers=BEARER)
    assert res.status_code == 200
    assert NEWID in {s["id"] for s in session.get(_studio("scripts")).json()["scripts"]}
    assert (libdir / "carousel-specs" / f"{NEWID}.dubai.json").is_file()


@pytest.mark.parametrize("path,body", [(f"specs/{NEWID}/dubai", {"id": "c03-other", "slides": [], "hooks": []}),
                                       (f"specs/{NEWID}/dubai", {"slides": "no", "hooks": []}),
                                       (f"specs/{NEWID}/dubai", [1, 2]),
                                       (f"specs/{NEWID}/mumbai", {"slides": [], "hooks": []}),
                                       ("specs/Bad_ID/dubai", {"slides": [], "hooks": []}),
                                       (f"specs/{NEWID}/dubai", {"city": "bangalore", "slides": [], "hooks": []})])
def test_should_reject_a_bad_spec_upload(client, libdir, path, body):
    assert client.put(_worker(path), json=body, headers=BEARER).status_code == 400
    assert not (libdir / "carousel-specs").exists() or not list((libdir / "carousel-specs").iterdir())


def test_should_reject_a_spec_over_the_size_cap(client, libdir, monkeypatch):
    monkeypatch.setattr(studio, "MAX_SPEC_BYTES", 100)
    assert client.put(_worker(f"specs/{NEWID}/dubai"), json=_spec(NEWID, "dubai"), headers=BEARER).status_code == 413


def test_should_store_the_design_catalogue_and_serve_it(client, session, libdir):
    body = {"designs": [{"slug": "specimen", "name": "Specimen", "description": "Grid.", "group": "Pilot themes", "motion": ["none"]}]}
    assert client.put(_worker("designs"), json=body, headers=BEARER).json()["designs"] == 1
    assert [d["slug"] for d in session.get(_studio("designs")).json()["designs"]] == ["specimen"]


def test_should_reject_a_catalogue_with_a_bad_slug(client, libdir):
    assert client.put(_worker("designs"), json={"designs": [{"slug": "Bad Slug"}]}, headers=BEARER).status_code == 400
    assert not (libdir / "carousel-designs.json").exists()


# auth on every new endpoint

PAGE_ENDPOINTS = [("get", "scripts"), ("get", f"scripts/{CID}"), ("get", "designs"), ("get", "matrix"),
                  ("get", f"pair/{CID}/dubai/big-number"), ("get", "render-requests"), ("get", "render-requests/1"),
                  ("post", "render-requests")]
WORKER_ENDPOINTS = [("post", "upload/start"), ("put", "upload/" + "a" * 32 + "/0"), ("post", "upload/" + "a" * 32 + "/finish"), ("post", "requeue-mine"),
                    ("post", "claim"), ("post", "1/complete"), ("post", "1/fail"), ("put", f"specs/{NEWID}/dubai"),
                    ("put", "designs"), ("post", "upload")]


def _call(client, method: str, url: str, headers: dict | None = None):
    kwargs = {"json": {}} if method in ("post", "put") and not url.endswith("upload") else {}
    return getattr(client, method)(url, headers=headers or {}, **kwargs)


@pytest.mark.parametrize("method,path", PAGE_ENDPOINTS)
def test_should_require_login_or_bearer_on_every_page_endpoint(client, cdir, method, path):
    assert _call(client, method, _studio(path)).status_code == 401


@pytest.mark.parametrize("method,path", PAGE_ENDPOINTS[:-1])
def test_should_let_a_session_and_a_bearer_read_every_page_endpoint(client, cdir, specs, method, path):
    assert _call(client, method, _studio(path), BEARER).status_code in (200, 404)
    client.post("/wmv/login", data={"password": "correct horse"}, follow_redirects=False)
    assert _call(client, method, _studio(path)).status_code in (200, 404)


@pytest.mark.parametrize("method,path", WORKER_ENDPOINTS)
def test_should_require_the_bearer_token_on_every_worker_endpoint(client, cdir, method, path):
    assert _call(client, method, _worker(path)).status_code == 401
    assert _call(client, method, _worker(path), {"Authorization": "Bearer wrong-token"}).status_code == 401


@pytest.mark.parametrize("method,path", WORKER_ENDPOINTS)
def test_should_refuse_a_logged_in_session_on_the_worker_endpoints(session, cdir, method, path):
    assert _call(session, method, _worker(path)).status_code == 401


@pytest.mark.parametrize("method,path", WORKER_ENDPOINTS)
def test_should_still_require_the_bearer_when_auth_is_disabled(client, cdir, monkeypatch, method, path):
    monkeypatch.setattr(config, "WMV_AUTH_DISABLED", True)
    assert _call(client, method, _worker(path)).status_code == 401


def test_should_reject_a_wrong_token_upload_without_touching_the_library(client, cdir):
    res = _upload(client, _style_files(), headers={"Authorization": "Bearer nope"})
    assert res.status_code == 401 and not (cdir / CID / "dubai" / "polaroid-wall").exists()


def test_should_refuse_every_endpoint_when_no_api_token_is_configured(client, cdir, monkeypatch):
    monkeypatch.setattr(config, "WMV_API_TOKEN", "")
    assert _upload(client, _style_files(), headers={"Authorization": "Bearer "}).status_code == 401


# ── studio page ──

def test_should_send_the_studio_to_the_ideas_page_instead_of_showing_it(session):
    html = session.get("/wmv/library").text
    assert 'id="studio"' not in html and "function setupStudio" not in html
    assert 'To make a new carousel or try another design, <a href="ideas">open the idea</a>' in html
    assert "function slideStrip" in html


def test_should_number_cards_link_ideas_and_edit_through_the_items_route(session):
    html = session.get("/wmv/library").text
    assert "'V-' + pad2(" in html and "c.number_label" in html and "function jumpToHash" in html
    assert "'ideas#' + i.code" in html and "Script changed since this render" in html
    assert "api('library/items', { method: 'PATCH'" in html and "script →" in html
    assert "ideas?format=data%20hook" in html and "These are ideas too" in html
    assert 'id="f-type"' in html and 'id="f-pillar"' in html and 'id="f-story"' in html


def test_should_prefer_the_payload_score_and_keep_yellow_out_of_the_library_pages(session):
    html = session.get("/wmv/library").text
    assert "const s = given || HS[hsKey(line)]" in html
    for path in ("/wmv/library", "/wmv/reels", "/wmv/"):
        page = session.get(path).text.lower()
        assert "#f4c430" not in page and "244,196,48" not in page


# ── build_hook_scores.py (run against a copy of the page) ──

def _score(hook: str, score: float) -> dict:
    return {"hook": hook, "score": score, "verdict": "OK", "weakest": "LENGTH",
            "checks": {"LENGTH": {"score": score, "detail": "x"}}, "flags": []}


@pytest.fixture
def scorer(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("build_hook_scores", Path(__file__).resolve().parents[2] / "scripts/build_hook_scores.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    page = tmp_path / "library.html"
    page.write_text('<!-- HOOK-SCORES:START --><script type="application/json" id="hook-scores">{}</script><!-- HOOK-SCORES:END -->')
    monkeypatch.setattr(mod, "PAGE", page)

    def run(*files: object) -> dict:
        paths = []
        for i, f in enumerate(files):
            if isinstance(f, str):
                paths.append(f)
                continue
            p = tmp_path / f"in{i}.json"
            p.write_text(json.dumps(f))
            paths.append(str(p))
        mod.main(*mod._args(paths))
        html = page.read_text()
        return json.loads(html.split('id="hook-scores">', 1)[1].split("</script>", 1)[0])
    return run


def test_should_keep_the_two_argument_hook_scores_use(scorer):
    data = scorer([_score("Video hook.", 70)], [{"hook": "Video hook.", "fix": "f", "options": [{"hook": "Alt", "score": 80}]}])
    assert list(data) == ["video hook."] and data["video hook."]["options"][0]["hook"] == "Alt"


def test_should_embed_carousel_cover_scores_with_a_flag(scorer):
    data = scorer([_score("Video hook.", 70)], "--carousel", [_score("Guess Dubai's busiest night.", 64), _score("Video hook.", 1)])
    assert data["guess dubai's busiest night."]["carousel"] is True and data["video hook."]["score"] == 70


def test_should_embed_carousel_cover_scores_as_a_third_argument(scorer):
    data = scorer([_score("Video hook.", 70)], "-", [_score("One night beats the rest.", 55)])
    assert sorted(data) == ["one night beats the rest.", "video hook."]


# ── page ──

def test_should_ship_the_carousels_section_and_keep_working_without_carousels(session):
    html = session.get("/wmv/library").text
    assert 'id="carousels" hidden' in html and "function setupCarousels" in html and "if (!list.length) return;" in html


def test_scan_reports_the_newest_slide_time_per_carousel(tmp_path):
    import json
    import os

    from reels_kg.wmv import library

    for cid, when in (("a01-old-one", 1_000), ("a02-new-one", 2_000)):
        style_dir = tmp_path / cid / "dubai" / "type-led"
        style_dir.mkdir(parents=True)
        (style_dir.parent / "meta.json").write_text(json.dumps({"title": cid, "styles": ["type-led"]}))
        for name, at in (("01.jpg", when - 500), ("02.jpg", when)):
            (style_dir / name).write_bytes(b"x")
            os.utime(style_dir / name, (at, at))

    found = library._scan_carousels(tmp_path)

    assert found["a01-old-one"]["rendered_at"] == 1_000
    assert found["a02-new-one"]["rendered_at"] == 2_000
