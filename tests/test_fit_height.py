"""1ページに収まる表は行数に合わせて縮める（指定の高さを上限にする。2026.11.26）"""
from kgraphnavi.app import Gadget, Rows


def gadget(height=500):
    return Gadget({"type": "sparql", "src": "SELECT ?entity WHERE { ?entity ?p ?o }"},
                  {"type": "htable", "columns": [{"id": "entity", "type": "link"}]}, height)


def rows(n):
    return Rows([{"entity": {"type": "uri", "value": f"http://e/{i}"}} for i in range(n)])


def test_few_rows_fit_with_max_height():
    html = gadget(500).show(rows(3))
    assert 'height: "auto"' in html
    assert '"max-height": "450px"' in html
    assert "paging: true" in html


def test_many_rows_keep_fixed_height():
    html = gadget(500).show(rows(25))
    assert 'height: "450px"' in html
    assert "max-height" not in html


def test_default_height_is_upper_limit():
    html = gadget(None).show(rows(2))
    assert '"max-height": "450px"' in html


def test_few_rows_have_no_filter_row():
    """行の少ない表には列の中の検索と件数を付けない（2026.11.26）"""
    assert "filtering: true" not in gadget().show(rows(3))
    assert "filtering: true" in gadget().show(rows(15))


def test_vtable_skip_empty():
    from kgraphnavi.render_utils import show_vertical_table
    record = {"a": {"type": "literal", "value": "値あり"}, "b": {"type": "literal", "value": ""}}
    columns = [{"id": "a", "label": "属性A"}, {"id": "b", "label": "属性B"}]
    assert "属性B" in show_vertical_table([record], columns)
    html = show_vertical_table([record], columns, skip_empty=True)
    assert "属性A" in html and "属性B" not in html
