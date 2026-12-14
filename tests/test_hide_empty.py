"""ガジェットの hide_empty（該当するデータが無いとき、見出しも出さない。2026.11.26）"""
import pytest

from kgraphnavi.app import Application, setconfig
from kgraphnavi.errors import ConfigError

DOC = "http://ds.rois.ac.jp/caselaw/resource/D000001"


def config(**extra):
    return {
        "def": "gadget",
        "name": "Punishment",
        "title": "量刑（主文）",
        "get": {"type": "sparql", "src": "select ?kind where { $uri <http://example.org/kind> ?kind }"},
        "show": {"type": "htable", "columns": [{"id": "kind", "label": "量刑"}]},
        **extra,
    }


class SPARQL:
    def __init__(self, rows):
        self.rows = rows

    def query(self, query, params=None):
        return self.rows


def make(rows, **extra):
    gadget = setconfig([config(**extra)])["gadgetset"]["Punishment"]
    sparql = SPARQL(rows)
    gadget.sparql_client = sparql
    application = Application.__new__(Application)
    application.gadgetset = {"Punishment": gadget}
    application.sparql_client = sparql
    application.max_rows = 100
    return application


ROW = [{"kind": {"type": "literal", "value": "実刑"}}]


def test_hide_empty_hides_gadget_without_rows():
    assert make([], hide_empty=True).make_gadget("Punishment", DOC) == ""


def test_hide_empty_shows_gadget_with_rows():
    html = make(ROW, hide_empty=True).make_gadget("Punishment", DOC)
    assert "量刑（主文）" in html and "実刑" in html


def test_without_hide_empty_shows_title_of_empty_gadget():
    html = make([]).make_gadget("Punishment", DOC)
    assert "量刑（主文）" in html


def test_hide_empty_is_a_known_key():
    # 未知のキーとして ConfigError にならない
    try:
        setconfig([config(hide_empty=True)])
    except ConfigError as e:
        pytest.fail(str(e))


def test_note_is_shown_under_title():
    html = make(ROW, note="被告人が複数なら最も重いもの").make_gadget("Punishment", DOC)
    assert '<p class="gadget-note">被告人が複数なら最も重いもの</p>' in html
