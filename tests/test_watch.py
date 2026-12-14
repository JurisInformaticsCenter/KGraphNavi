"""保存した条件の差分（kgraphnavi/watch.py。2026.11.22）のテスト"""
import xml.etree.ElementTree as ET

import pytest

from kgraphnavi.app import build_application, create_app, check_saved
from kgraphnavi.saved import SavedCollectionStore
from kgraphnavi.watch import compute_diff, is_rerunnable, why_not_rerunnable, check_all
from tests.test_pages import CONFIG, DBO

A, B, C = "http://example.org/A", "http://example.org/B", "http://example.org/C"
SOURCE = f"/collection?class={DBO}Mountain"


def test_compute_diff_and_rerunnable():
    d = compute_diff([A, C], [B, A])
    assert d == {"added": [B], "removed": [C], "kept": 1}
    assert is_rerunnable({"source": SOURCE})
    assert is_rerunnable({"source": "/search?q=山"})
    assert not is_rerunnable({"source": "/collection?saved=x"})          # 保存したものから保存したもの
    assert not is_rerunnable({"source": "/explore?q=x#s=[]"})
    assert not is_rerunnable({"source": None, "merged_from": ["a", "b"]})
    assert "探索グラフ" in why_not_rerunnable({"source": "/explore?q=x"})
    assert "まとめた" in why_not_rerunnable({"source": None, "merged_from": ["a"]})


def test_refresh_keeps_source_and_history(tmp_path):
    store = SavedCollectionStore(tmp_path)
    first = store.save("山", [A, C], source=SOURCE, class_uri=DBO + "Mountain")
    data = store.refresh("山", [A, B], added=1, removed=1)
    assert data["uris"] == [A, B] and data["source"] == SOURCE and data["class"] == DBO + "Mountain"
    assert data["first_created"] == first["created"] and data["checked"]
    assert data["history"][-1]["added"] == 1 and data["history"][-1]["removed"] == 1
    data = store.refresh("山", [A, B])
    assert len(data["history"]) == 2 and data["first_created"] == first["created"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    from kgraphnavi import sparql as sparql_module

    def fake_exsparql(self, query):
        if "VALUES ?uri" in query:               # 差分の要素の名前とデータに入った日
            return [
                {"uri": {"type": "uri", "value": B}, "label": {"type": "literal", "value": "B山"},
                 "added": {"type": "literal", "value": "2099-01-01"}},
                {"uri": {"type": "uri", "value": C}, "label": {"type": "literal", "value": "C山"}},
            ]
        if "COUNT(DISTINCT ?uri)" in query and "?value" not in query:
            return [{"count": {"type": "literal", "value": "2"}}]
        if query.startswith("SELECT DISTINCT ?uri") and "LIMIT" in query:
            return [{"uri": {"type": "uri", "value": A}}, {"uri": {"type": "uri", "value": B}}]
        return []

    monkeypatch.setattr(sparql_module.SPARQL, "exsparql", fake_exsparql)
    config = tmp_path / "test.yaml"
    config.write_text(CONFIG, encoding="utf-8")
    application = build_application(str(config), endpoint="http://example.org/sparql")
    application.date_added_predicate = "dbo:added"
    application.saved_store.save("山", [A, C], source=SOURCE, class_uri=DBO + "Mountain")
    application.saved_store.save("探索", [A], source="/explore?q=x#s=[]")
    app = create_app(application)
    return app, app.test_client(), application


def test_diff_page(client):
    app, c, application = client
    html = c.get("/collections/diff?name=山").get_data(as_text=True)
    assert "保存したとき 2 件 → 今 2 件" in html
    assert "新しく入った（1）" in html and "外れた（1）" in html
    assert "B山" in html and "C山" in html
    assert 'class="watch-new"' in html                 # 保存した日より後にデータに入った
    assert "2099-01-01" in html
    assert 'action="/collections/refresh"' in html and "/collections/feed?name=" in html


def test_diff_page_not_rerunnable(client):
    app, c, application = client
    html = c.get("/collections/diff?name=探索").get_data(as_text=True)
    assert "探索グラフで選んだ要素" in html
    assert c.get("/collections/diff?name=無い").status_code == 404


def test_refresh_then_no_diff(client):
    app, c, application = client
    r = c.post("/collections/refresh", data={"name": "山"})
    assert r.status_code == 302 and "/collections/diff" in r.headers["Location"]
    data = application.saved_store.get("山")
    assert data["uris"] == [A, B] and data["history"][-1]["added"] == 1
    html = c.get("/collections/diff?name=山").get_data(as_text=True)
    assert "新しく入った（0）" in html and "外れた（0）" in html and "確かめた履歴" in html


def test_feed(client):
    app, c, application = client
    r = c.get("/collections/feed?name=山")
    assert r.status_code == 200 and r.mimetype == "application/atom+xml"
    root = ET.fromstring(r.get_data())
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries = root.findall("a:entry", ns)
    assert len(entries) == 1 and entries[0].find("a:title", ns).text == "B山"
    assert entries[0].find("a:updated", ns).text.startswith("2099-01-01")
    assert c.get("/collections/feed?name=探索").status_code == 400


def test_list_has_diff_link(client):
    app, c, application = client
    html = c.get("/collections").get_data(as_text=True)
    assert "/collections/diff?name=%E5%B1%B1" in html          # 山（問い直せる）
    assert "/collections/diff?name=%E6%8E%A2%E7%B4%A2" not in html  # 探索（問い直せない）


def test_check_saved(client, capsys):
    app, c, application = client
    assert check_saved(app, application) == 0
    out = capsys.readouterr().out
    assert "山" in out and "探索" in out and "問い直す条件がありません" in out
    with app.test_request_context("/collections"):
        from kgraphnavi.views import source_uris
        rows = {r[0]: r for r in check_all(application, lambda s: source_uris(application, s)[0])}
    assert rows["山"][2:5] == (2, 1, 1)
