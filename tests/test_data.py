"""Config, DITA, bronze/silver/gold, indexes, CubeRAG, graph and ontology."""
import copy
import shutil

import pytest
from conftest import TMP

from plm import config, synth
from plm.lake import dita, pipeline
from plm.lake.pipeline import Lake, QualityGateError, Raw, chunk_text
from plm.release import index_manager
from plm.stores.graph import graph
from plm.stores.ontology import run_named
from plm.stores.search import cube_search, search


def changed(**kw):
    d = config.load().model_dump()
    for path, v in kw.items():
        cur = d
        *head, last = path.split("__")
        for k in head:
            cur = cur[k]
        cur[last] = v
    return config.Config(**d)


# ---- config ------------------------------------------------------------
@pytest.mark.parametrize("edit,msg", [
    (lambda d: d["products"].append(dict(d["products"][0])), "duplicate product"),
    (lambda d: d["products"][0].update(family="nope"), "unknown family"),
    (lambda d: d["cube"]["routing"]["nx"]["also_search"].update(nope=1.0), "unknown family"),
    (lambda d: d["tool_policy"]["roles"]["viewer"].append("drop_table"), "unknown tool"),
    (lambda d: d["release"]["canary"].update(steps=[10, 50]), "end at 100"),
])
def test_bad_config_is_rejected(edit, msg):
    d = config.load().model_dump()
    edit(d)
    with pytest.raises(ValueError, match=msg):
        config.Config(**d)


def test_only_index_settings_change_the_index_version():
    a = config.load()
    routing = changed(cube__routing__nx__also_search={"polarion": 0.9})
    assert routing.version() != a.version() and routing.index_version("nx") == a.index_version("nx")
    ch = changed(families__nx__chunking__max_words=200)
    assert ch.index_version("nx") != a.index_version("nx")
    assert ch.index_version("polarion") == a.index_version("polarion")


# ---- DITA --------------------------------------------------------------
def reader(files):
    def read(p):
        if p not in files:
            raise dita.DitaError(f"file not found: {p}")
        return files[p].encode()
    return read


def test_reuse_keys_and_filters_are_resolved():
    f = {"p/m.ditamap": '<map><title>B</title><topicmeta><othermeta name="release" content="1"/></topicmeta>'
                         '<keydef keys="n"><topicmeta><keywords><keyword>Prod</keyword></keywords></topicmeta></keydef><topicref href="t.dita"/></map>',
         "p/t.dita": '<concept id="t"><title>T</title><conbody><p>Use <ph keyref="n"/> now.</p><p>Keep <ph audience="internal">SECRET</ph> this.</p><note conref="../s/w.dita#w/a"/></conbody></concept>',
         "s/w.dita": '<concept id="w"><title>W</title><conbody><note id="a">Back up.</note></conbody></concept>'}
    m = dita.read_map("p/m.ditamap", reader(f))
    m.filters = [("audience", "internal")]
    root, deps = dita.resolve("p/t.dita", m, reader(f))
    text = " ".join(b["text"] for b in dita.blocks(root))
    assert "Use Prod now." in text and "Back up." in text and "SECRET" not in text and "Keep this." in text
    assert deps == {"p/t.dita", "s/w.dita"}


def test_hostile_xml_is_safe():
    evil = '<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><concept id="t"><title>T</title><conbody><p>&e;</p></conbody></concept>'
    assert "root:" not in dita.text_of(dita.parse(evil.encode(), "x"))
    with pytest.raises(dita.DitaError, match="leaves the raw folder"):
        dita.norm("a/b.dita", "../../etc/passwd")


def test_conref_loop_is_reported():
    f = {"a.dita": '<concept id="a"><title>A</title><conbody><p id="x" conref="a.dita#a/x"/></conbody></concept>'}
    m = dita.DitaMap("m", "B", "1", {}, [], [])
    with pytest.raises(dita.DitaError, match="loop"):
        dita.resolve("a.dita", m, reader(f))


def test_steps_stay_together():
    steps = {"kind": "steps", "text": " ".join(["w"] * 90)}
    out = chunk_text([{"kind": "text", "text": " ".join(["a"] * 60)}, steps, {"kind": "text", "text": "z"}], 80, "keep_steps", "keep_whole")
    assert any(steps["text"] in c for c in out)


# ---- pipeline ----------------------------------------------------------
def test_100_products_and_only_broken_topics_are_quarantined():
    lake = Lake(str(TMP / "lake"))
    refs = lake.read("silver_refs")
    assert len({r["product"] for r in refs}) == 100
    assert {q["product"] for q in lake.read("silver_quarantine")} == set(synth.BROKEN)
    assert "capital-integration" in {r["product"] for r in refs}, "one bad topic must not remove the whole product"
    shared = [c for c in lake.read("gold_chunks") if c["source"] == "shared/license.dita" and c["family"] == "nx"]
    assert len(shared) == 1 and len(shared[0]["products"]) == 10


@pytest.fixture
def sandbox(tmp_path):
    shutil.copytree(TMP / "raw", tmp_path / "raw")
    c = config.load()
    c.platform.raw_uri, c.platform.lake_uri = str(tmp_path / "raw"), str(tmp_path / "lake")
    pipeline.run(c)
    return tmp_path, c


def test_only_what_changed_is_rebuilt(sandbox):
    tmp, c = sandbox
    assert pipeline.run(c)["rebuilt"] == 0
    p = tmp / "raw/nx-core/overview.dita"
    p.write_text(p.read_text().replace("Main parts", "Key parts"))
    assert pipeline.run(c)["rebuilt"] == 1
    p = tmp / "raw/shared/warnings.dita"  # reused by the install topic of every product except the three broken ones
    p.write_text(p.read_text().replace("Back up your data", "Save a copy of your data"))
    r = pipeline.run(c)
    assert r["rebuilt"] >= 97
    assert not any("Back up your data" in x["text"] for x in Lake(c.platform.lake_uri).read("gold_chunks"))


def test_product_101_and_removal_need_config_only(sandbox):
    tmp, c = sandbox
    for name, text in synth.product_files("nx", 10, "Cloud").items():
        (tmp / "raw/nx-cloud").mkdir(exist_ok=True)
        (tmp / "raw/nx-cloud" / name).write_text(text)
    c2 = copy.deepcopy(c)
    c2.products.append(config.Product(id="nx-cloud", name="NX Cloud", family="nx", releases=["2312", "2406"]))
    assert pipeline.run(c2)["rebuilt"] == 1
    assert any("nx-cloud" in x["products"] for x in Lake(c.platform.lake_uri).read("gold_chunks"))
    c2.products[-1].enabled = False
    assert pipeline.run(c2)["removed"] == 1
    assert not any("nx-cloud" in x["products"] for x in Lake(c.platform.lake_uri).read("gold_chunks"))


def test_too_many_broken_files_stop_the_run(sandbox):
    tmp, c = sandbox
    for p in list((tmp / "raw").glob("polarion-*/overview.dita")):
        p.write_text("<concept")
    with pytest.raises(QualityGateError, match="silver gate"):
        pipeline.run(c)


def test_missing_file_is_a_clear_error():
    with pytest.raises(dita.DitaError, match="file not found"):
        Raw(str(TMP / "raw")).read("nx-core/none.dita")


# ---- indexes and search ------------------------------------------------
def test_new_chunking_builds_a_second_index_for_one_family(data):
    before = search().ids(data["indexes"]["nx"])
    m = index_manager.build("next", changed(families__nx__chunking__max_words=200))
    diff = {f for f in m["indexes"] if m["indexes"][f] != data["indexes"][f]}
    assert diff == {"nx"} and search().ids(data["indexes"]["nx"]) == before  # the old index still serves
    assert index_manager.cleanup(["dev", "next"]) == []
    assert index_manager.cleanup(["dev"]) == [m["indexes"]["nx"]]


def test_weak_search_quality_blocks_the_release(monkeypatch):
    monkeypatch.setattr(index_manager, "recall_at_5", lambda *a: 0.5)
    with pytest.raises(QualityGateError, match="recall@5"):
        index_manager.build("weak")
    with pytest.raises(FileNotFoundError):
        index_manager.manifest("weak")


def test_cube_search(data):
    ix = data["indexes"]
    r = cube_search(ix, "how to fix NX-301", ["plm-support"], "nx-integration", "2312", "fix")
    assert r["hits"][0]["error_code"] == "NX-301" and r["searched"] == ["nx", "teamcenter", "designcenter"]
    wide = cube_search(ix, "install", ["plm-support"], "nx-core", "1899", "how_to")
    assert len(wide["path"]) > 1 and wide["hits"], "an empty cell must roll up"
    book = "NX Core User Guide"
    assert all(book in h["book_titles"] for h in cube_search(ix, "install", ["plm-support"], "nx-core", include_books=[book])["hits"] if h["family"] == "nx")
    assert not any(h["book_titles"] == [book] for h in cube_search(ix, "install", ["plm-support"], "nx-core", exclude_books=[book])["hits"])


def test_groups_hide_restricted_content(data):
    assert cube_search(data["indexes"], "install", ["plm-support"], "capital-core")["hits"] == []
    assert cube_search(data["indexes"], "install", ["plm-support-restricted"], "capital-core")["hits"]


def test_graph_and_ontology():
    e = graph().error("NX-301")
    assert e["component"] == "Data Bridge" and e["product"] == "nx-integration"
    hops = {(r["product_id"], r["component"]): r["hops"] for r in graph().impact(e["component_id"])}
    assert hops[("teamcenter-integration", "Data Bridge")] == 1 and hops[("polarion-integration", "Data Bridge")] == 2
    assert graph().error("NX-999") is None
    rows = run_named("sites_running", {"tenant": "demo", "product": "nx-integration", "release": "2312"})
    assert [r["site"] for r in rows] == ["Pune Plant", "Stuttgart Plant"]  # Osaka belongs to another customer
    with pytest.raises(ValueError):
        run_named("sites_running", {"tenant": 'x" } #', "product": "nx-core"})
    with pytest.raises(ValueError):
        run_named("drop_all", {})
