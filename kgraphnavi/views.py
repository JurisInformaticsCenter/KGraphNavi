#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
##---------------------------------------------------------------------------##
##  File:
##      views.py
##  Author:
##      Fumihito NISHINO       nishino@nii.ac.jp
##  Description:
##      FlaskのHTTPリクエストを受け、ページ生成を呼び出す
"""

import json
import logging
import urllib.parse
from werkzeug.exceptions import HTTPException
from flask import current_app, request, render_template, send_from_directory, Response, redirect
from urllib.parse import urlencode, urlsplit, parse_qsl
from html import escape
from werkzeug.datastructures import MultiDict
from .render_utils import get_highest_priority_item, get_localname
from .app import error
from .makehtml import make_html
from .facets import request_params, facet_selection, SEARCH_PARAM, SEARCH_MODE_PARAM, ARGS_PARAM
from .app import BUILTIN_COLLECTION_PAGE, BUILTIN_SEARCH_PAGE, TYPE_FACET, expand_prefixed
from .errors import KGraphError, SparqlError, CollectionError      # 作成した例外クラス
from .collection import Collection
from .terms import is_iri, predicate_term
from .saved import check_name, OPERATIONS
from .topic import TopicBuilder, CommandTopicBuilder, render_topic, render_topic_progress, override_from_args
from .compare import items_from_args, choose_view, sort_items, render_compare, COMPARE_MAX
from .explore import Explorer, render_explore
from .textlink import render_textlink, result_json
from .watch import (is_rerunnable, why_not_rerunnable, diff_for, render_diff, render_not_rerunnable, atom_feed)
logger = logging.getLogger(__name__)

def render_page(
    application,
    page_name: str,
    uri: str | None,
    *,
    params: dict | None = None,
    page_title: str="",
    category: str | None = None,
    base_collection=None,
    lead_html: str = "",
    crumb_title: str | None = None,
    crumb_parent: dict | None = None,
) -> Response:
    """
    page名 と uri に対応するページを生成して返す。lead_html はガジェットの前に置く HTML（探索グラフへのボタンなど）
    """
    frames = application.make_page(page_name, uri, params=params, base_collection=base_collection)
    page_body = lead_html + "\n".join(frames)
    if page_name.startswith("_"):
        # 組み込みのページはページ名を出さない
        title = page_title or page_name
    else:
        title = f"{page_title}({page_name})" if uri else (page_title or page_name)
    html = make_html(
        page_body,
        title,
        navi=application.navi,
        libraries=["jsgrid", "cytoscape", "chartjs"],
        category=category or page_name,
        crumb_title=crumb_title,
        crumb_parent=crumb_parent,
    )
    return Response(html, mimetype="text/html")


# --------------------------------------------------
# パンくずリストの段の名前・所属コレクション（2026.11.9。表示は templates/js/breadcrumb.js）
# --------------------------------------------------

def collection_crumb_title(title, params, include_text=True):
    """コレクションの段の名前: 見出しに絞り込みの条件を添える（例: CaseLawDocument［行政訴訟; 2000–2010］）。

    同じクラスでも条件の違う一覧を経路の中で見分けられるようにする。IRI の値はローカル名で表す（問い合わせはしない）
    """
    parts = []
    text = (params.get(SEARCH_PARAM) or "").strip() if include_text else ""
    if text:
        parts.append(f"「{text}」")
    values, ranges = facet_selection(params)
    for name, vals in values.items():
        if name == TYPE_FACET:
            continue
        shown = [get_localname(v) if is_iri(v) else str(v) for v in vals]
        if shown:
            parts.append(",".join(shown))
    for name, bounds in ranges.items():
        low, high = (bounds or {}).get("min", ""), (bounds or {}).get("max", "")
        if low or high:
            parts.append(f"{low}–{high}")
    return f"{title}［{'; '.join(parts)}］" if parts else title


def resource_label(application, uri):
    """リソースのラベル（label_predicate。label_lang の言語を優先）。無い・問い合わせに失敗したときは None"""
    predicate = getattr(application, "label_predicate", None) or "rdfs:label"
    try:
        rows = application.sparql_client.query(
            f"SELECT ?label WHERE {{ $uri {predicate_term(predicate)} ?label }} LIMIT 50", {"uri": uri})
    except Exception as e:    # パンくずの名前のためにページを失敗させない
        logger.info("パンくずのラベルを取得できない %s: %s", uri, e)
        return None
    labels = [(r["label"].get("value"), r["label"].get("xml:lang") or "") for r in rows if "label" in r]
    labels = [(v, lang) for v, lang in labels if v]
    if not labels:
        return None
    lang = (getattr(application, "label_lang", None) or "").lower()
    for wanted in ([lang] if lang else []) + [""]:
        for value, value_lang in labels:
            if value_lang.lower() == wanted or (wanted and value_lang.lower().startswith(wanted + "-")):
                return value
    return labels[0][0]


def resource_parent(application, rdftype):
    """リソースの所属コレクション（その種類のコレクションのページが設定にあるときだけ）: {"title", "href"}"""
    if not rdftype:
        return None
    try:
        page = application.collection_page(str(rdftype))
    except Exception as e:
        logger.info("所属コレクションのページを決められない %s: %s", rdftype, e)
        return None
    if not page or page == BUILTIN_COLLECTION_PAGE:
        return None
    return {"title": get_localname(str(rdftype)), "href": "/collection?" + urlencode({"class": str(rdftype)})}

class CollectionRequestError(Exception):
    """コレクションの URL の誤り"""

    def __init__(self, title, message, status=400):
        super().__init__(message)
        self.title, self.message, self.status = title, message, status


def resolve_collection_request(application, path, args):
    """コレクションのページの URL（/collection・/search とその引数）から、ページ名・コレクションなどを決める。

    返り値: {"page_name", "uri", "params", "page_title", "base_collection", "class_uri"}
    （名前を付けて保存するときも、同じ URL から同じコレクションを作るために使う。2026.10.19）
    """
    params = request_params(args, path=path)
    if path == "/search":
        text = (params.get(SEARCH_PARAM) or "").strip()
        if not text:
            raise CollectionRequestError('検索語がありません', '/search?q=xxxと指定してください')
        values, _ranges = facet_selection(params)
        types = values.get(TYPE_FACET) or []
        exact = params.get(SEARCH_MODE_PARAM) == "perfect"
        return {
            "page_name": BUILTIN_SEARCH_PAGE,
            "uri": None,
            "params": params,
            "page_title": f"検索結果（{text}）",
            "base_collection": application.search_collection(text, exact),
            "class_uri": types[0] if len(types) == 1 else None,
        }
    view = params.get("view")
    class_uri = params.get("class")
    source = params.get("from")
    saved = params.get("saved")
    if saved:
        store = application.saved_store
        if store is None:
            raise CollectionRequestError("コレクションを保存できない", "設定 saved_collections_dir を指定してください", 404)
        try:
            data = store.get(saved)
        except CollectionError as e:
            raise CollectionRequestError("保存したコレクションがない", str(e), 404)
        saved_class = data.get("class")
        page_name = application.collection_page(saved_class) if saved_class else BUILTIN_COLLECTION_PAGE
        return {
            "page_name": page_name,
            "uri": None,
            "params": params,
            "page_title": f"保存したコレクション: {data['name']}",
            "base_collection": Collection.from_uris(application.sparql_client, data["uris"]),
            "class_uri": saved_class,
        }
    if source:
        gadget = application.gadgetset.get(source)
        if gadget is None or not getattr(gadget, "collection_config", None):
            raise CollectionRequestError("コレクションにできる一覧がない", f"from={source} というガジェットはコレクションにできません", 404)
        target = params.get("uri")
        base = application.gadget_collection(source, target)
        if view:
            page = application.pages.pagedict.get(view)
            if page is None or page.get("type") != "collection":
                raise CollectionRequestError("コレクションのページがない", f"view={view} というコレクションのページは定義されていません", 404)
            page_name = view
        elif class_uri:
            page_name = application.collection_page(class_uri)
        else:
            page_name = BUILTIN_COLLECTION_PAGE
        list_title = gadget.collection_config.get("title") or application.gadget_title(source, gadget)
        return {
            "page_name": page_name,
            "uri": None,
            "params": params,
            "page_title": f"{get_localname(target)}: {list_title}" if target else list_title,
            "base_collection": base,
            "class_uri": expand_prefixed(class_uri, application.prefixes) if class_uri else gadget.collection_config.get("class"),
        }
    if view:
        page = application.pages.pagedict.get(view)
        if page is None or page.get("type") != "collection":
            raise CollectionRequestError("コレクションのページがない", f"view={view} というコレクションのページは定義されていません", 404)
        page_name = view
        if not class_uri and not page.get("query") and page.get("class"):
            # query が無く class だけのページ（Topics など）。保存のときのクラスにも使う（2026.11.8）
            return {
                "page_name": page_name,
                "uri": None,
                "params": params,
                "page_title": get_localname(page["class"][0]),   # class は読み込み時に展開したリスト
                "base_collection": None,
                "class_uri": page["class"][0],
            }
    elif class_uri:
        page_name = application.collection_page(class_uri)
    else:
        raise CollectionRequestError(
            "classパラメタがない",
            "/collection?class=<クラスURI> または /collection?view=<ページ名> と指定してください",
        )
    return {
        "page_name": page_name,
        "uri": class_uri,
        "params": params,
        "page_title": get_localname(expand_prefixed(class_uri, application.prefixes)) if class_uri else view,
        "base_collection": None,
        "class_uri": expand_prefixed(class_uri, application.prefixes) if class_uri else None,
    }


def source_uris(application, source):
    """保存したコレクションの元のページ（/collection・/search の URL）を問い直して、今の要素の URI のリスト。
    名前を付けて保存するときと、保存した条件の差分（kgraphnavi/watch.py。2026.11.22）で使う"""
    parts = urlsplit(source or "")
    if parts.path not in ("/collection", "/search"):
        raise CollectionError(f"コレクションのページではありません: {source}")
    args = MultiDict(parse_qsl(parts.query, keep_blank_values=True))
    try:
        info = resolve_collection_request(application, parts.path, args)
    except CollectionRequestError as e:
        raise CollectionError(e.message) from e
    target = application.page_collection(info["page_name"], info["uri"], info["params"], info["base_collection"])
    if target is None:
        raise CollectionError("このページにはコレクションがありません")
    count = target.count()
    limit = int(application.saved_max)
    if count > limit:
        raise CollectionError(f"要素が {count:,} 件あり、保存できる上限（{limit:,} 件）を超えています。絞り込んでから保存してください")
    return target.get_uris(limit=limit), info


def render_saved_collections(items, message="", err=""):
    """保存したコレクションの一覧（まとめるフォームを兼ねる）"""
    rows = []
    for item in items:
        name = item["name"]
        merged = ""
        if item.get("merged_from"):
            merged = f'{escape(OPERATIONS.get(item.get("operation"), "").split("（")[0])}: ' + "、".join(escape(n) for n in item["merged_from"])
        source = item.get("source")
        origin = f'<a href="{escape(source)}">元のページ</a>' if source else merged
        rows.append(
            "<tr>"
            f'<td><input type="checkbox" name="names" value="{escape(name)}"></td>'
            f'<td><a href="/collection?{escape(urlencode([("saved", name)]))}">{escape(name)}</a></td>'
            f'<td class="num">{int(item.get("count", 0)):,}</td>'
            f'<td>{escape(get_localname(item["class"])) if item.get("class") else ""}</td>'
            f'<td>{escape(item.get("checked") or item.get("created", ""))}</td>'
            f'<td>{origin}</td>'
            # 要素が少なければ列に並べて比べる（2026.10.26）
            + (f'<td><a href="/compare?{escape(urlencode([("saved", name)]))}">比べる</a></td>'
               if 2 <= int(item.get("count", 0)) <= COMPARE_MAX else '<td></td>')
            # 条件を問い直して差分を見る（2026.11.22）
            + (f'<td><a href="/collections/diff?{escape(urlencode([("name", name)]))}" '
               'title="元のページの条件を問い直して、保存したときと比べます">差分を見る</a></td>'
               if is_rerunnable(item) else '<td></td>') +
            f'<td><button type="submit" formaction="/collections/delete" name="delete" value="{escape(name)}" '
            f'formnovalidate>消す</button></td>'
            "</tr>"
        )
    options = "".join(f'<option value="{k}">{escape(v)}</option>' for k, v in OPERATIONS.items())
    notice = ""
    if message:
        notice += f'<p class="saved-message">{escape(message)}</p>'
    if err:
        notice += f'<p class="saved-error">{escape(err)}</p>'
    if not rows:
        body = '<p>保存したコレクションはまだありません。コレクションのページの「名前を付けて保存」で保存できます。</p>'
    else:
        body = (
            '<form class="saved-collections" method="POST" action="/collections/merge">'
            '<table class="saved-table"><thead><tr><th></th><th>名前</th><th>件数</th><th>クラス</th><th>保存した・確かめた日時</th>'
            '<th>元のページ／まとめ方</th><th></th><th></th><th></th></tr></thead><tbody>'
            + "".join(rows)
            + '</tbody></table>'
            '<div class="saved-merge">選んだコレクションを '
            f'<select name="operation">{options}</select> で '
            '<input type="text" name="name" required maxlength="60" placeholder="新しい名前"> '
            '<label><input type="checkbox" name="overwrite" value="1">上書き</label> '
            '<button type="submit">まとめて保存</button></div>'
            '</form>'
        )
    return f'<div class="container">{notice}{body}</div>'


# ルーティング
def init_app(app):

    @app.route("/")
    def root():
        # Flask のコンテキストから Application を取得
        application = current_app.extensions["application"]
        def collection_param(value):
            if application.pages.pagedict.get(value, {}).get("type") == "collection":
                return urllib.parse.urlencode({"view": value})
            return urllib.parse.urlencode({"class": value})

        resource_samples_encode = [
            (urllib.parse.urlencode({"uri": uri}), label)
            for uri, label in application.resource_samples
        ]
        collection_samples_encode = [
            (collection_param(value), label)
            for value, label in application.collection_samples
        ]
        # 見出しごとのまとまり（2026.11.8）。リンクは コレクション → 検索語 → リソース の順
        sections = []
        for sec in getattr(application, "sample_sections", []) or []:
            links = [("/collection?" + collection_param(v), label, "一覧") for v, label in sec["collection"]]
            links += [("/search?" + urllib.parse.urlencode({"q": q}), q, "検索") for q in sec["search"]]
            links += [("/resource?" + urllib.parse.urlencode({"uri": u}), label, "") for u, label in sec["resource"]]
            sections.append({"title": sec["title"], "describe": sec["describe"], "links": links})
        return render_template(
            'index.html',
            query_samples=application.query_samples,
            resource_samples=resource_samples_encode,
            collection_samples=collection_samples_encode,
            sections=sections,
            page_title=application.title,
            describe=application.describe,
        )

    @app.route("/search", methods=["GET"])
    def search():
        """検索結果（ラベルに検索語を含むリソース）をコレクションとして表示する（2026.10.19）。

        /search?q=語[&mode=perfect]   種類（rdf:type）のファセットと一覧のページ
        種類のファセットでクラスを1つ選ぶと（f._type=<クラス>）、そのクラスのコレクションのページ
        /collection?class=<クラス>&q=語 に移る（検索語・ほかの条件はそのまま）
        """
        application = current_app.extensions["application"]
        params = request_params(request.args, path=request.path)
        text = params.get(SEARCH_PARAM)
        if not text or not text.strip():
            return error('検索語がありません', '/search?q=xxxと指定してください')
        values, _ranges = facet_selection(params)
        types = values.get(TYPE_FACET) or []
        if len(types) == 1:
            items = [(k, v) for k, v in params.get(ARGS_PARAM, []) if k != f"f.{TYPE_FACET}" and k != "page"]
            return redirect("/collection?" + urlencode([("class", types[0])] + items))
        info = resolve_collection_request(application, request.path, request.args)
        return render_page(
            application,
            info["page_name"],
            None,
            params=info["params"],
            page_title=info["page_title"],
            category=info["page_name"],
            base_collection=info["base_collection"],
            crumb_title=collection_crumb_title(info["page_title"], info["params"], include_text=False),
        )

# RDFエンティティのページ
    @app.route("/resource", methods=['GET', 'POST'])
    def get_resource() -> Response:
        application = current_app.extensions["application"]
        sparql_client = application.sparql_client
        uristr = request.args.get("uri")
        logger.debug("resource uri=%r", uristr)
        if not uristr:
            return error('uriパラメタがない', '/resource?uri=xxxと指定してください')
        uri_rdftypes = sparql_client.get_target(uristr, 'a')
        logger.debug(
            "Page selection: uri=%s, rdf_types=%s",
            uristr,
            str(uri_rdftypes),
            )
        if not uri_rdftypes:
            return error(f'{uristr}にはrdf:typeが設定されていない', 'rdf:typeを設定してください')
        # ページのある種類の中から優先度で選ぶ(2026.11.5)。以前は全部の種類から選んでからページを探したので、
        # ページの無い種類(skos:Concept など)が選ばれると、ページのある種類(lawo:Keyword)があっても既定のページ(Out・In)になった
        with_page = [t for t in uri_rdftypes if application.pages.pages_of_type(str(t))]
        uri_rdftype = get_highest_priority_item(with_page or uri_rdftypes, application.priority_list)
        page_name = application.pages.rdftype2page(uri_rdftype)
        page_title = get_localname(uristr)
        return render_page(
            application,
            page_name,
            uristr,
            page_title=page_title,
            category=page_name,
            lead_html=explore_button(application, uristr, uri_rdftypes),
            crumb_title=resource_label(application, uristr) or page_title,
            crumb_parent=resource_parent(application, uri_rdftype),
        )

# RDFエンティティ集合のページ
    @app.route("/collection", methods=['GET'])
    def collection() -> Response:
        """エンティティの集合（コレクション）を表示する。

        /collection?class=<クラスURI>   クラスに対応するページ（なければ組み込みのページ）
        /collection?view=<ページ名>     ページを直接指定（ページの query で集合を定義する場合など）
        /collection?from=<ガジェット名>&uri=<URI>
                                        ガジェットの一覧をコレクションとして表示
                                        （class= があればそのクラスのページで表示）
        /collection?saved=<名前>        名前を付けて保存したコレクション（2026.10.19）
        """
        application = current_app.extensions["application"]
        try:
            info = resolve_collection_request(application, request.path, request.args)
        except CollectionRequestError as e:
            return error(e.title, e.message), e.status
        return render_page(
            application,
            info["page_name"],
            uri=info["uri"],
            params=info["params"],
            page_title=info["page_title"],
            category=info["page_name"],
            base_collection=info["base_collection"],
            crumb_title=collection_crumb_title(info["page_title"], info["params"]),
        )

# 保存したコレクション（2026.10.19）
    @app.route("/collections", methods=["GET"])
    def saved_collections() -> Response:
        """保存したコレクションの一覧と、まとめる（和・積・差）・消すフォーム"""
        application = current_app.extensions["application"]
        store = application.saved_store
        if store is None:
            return error("コレクションを保存できない", "設定 saved_collections_dir を指定してください"), 404
        html = make_html(
            render_saved_collections(store.list(), request.args.get("msg", ""), request.args.get("err", "")),
            "保存したコレクション",
            navi=application.navi,
            libraries=[],
            category="_SavedCollections",
        )
        return Response(html, mimetype="text/html")

    @app.route("/collections/save", methods=["POST"])
    def save_collection() -> Response:
        """今のコレクション（form の source の URL）の要素に名前を付けて保存する"""
        application = current_app.extensions["application"]
        store = application.saved_store
        if store is None:
            return error("コレクションを保存できない", "設定 saved_collections_dir を指定してください"), 404
        source = request.form.get("source", "")
        name = request.form.get("name", "")
        try:
            check_name(name)
            uris, info = source_uris(application, source)
            data = store.save(name, uris, source=source, class_uri=info.get("class_uri"),
                              overwrite=bool(request.form.get("overwrite")))
        except CollectionRequestError as e:
            return redirect("/collections?" + urlencode([("err", e.message)]))
        except CollectionError as e:
            return redirect("/collections?" + urlencode([("err", str(e))]))
        return redirect("/collections?" + urlencode([("msg", f"「{data['name']}」として {data['count']:,} 件を保存しました")]))

    # 保存した条件の差分（kgraphnavi/watch.py。2026.11.22）
    def saved_or_error(name):
        application = current_app.extensions["application"]
        store = application.saved_store
        if store is None:
            return None, (error("コレクションを保存できない", "設定 saved_collections_dir を指定してください"), 404)
        try:
            return store.get(name), None
        except CollectionError as e:
            return None, (error("保存したコレクションがない", str(e)), 404)

    @app.route("/collections/diff", methods=["GET"])
    def saved_diff() -> Response:
        """保存したコレクションの元のページの条件を問い直して、保存したときとの差分を出す"""
        application = current_app.extensions["application"]
        data, failed = saved_or_error(request.args.get("name", ""))
        if failed:
            return failed
        title = f"差分: {data['name']}"
        if not is_rerunnable(data):
            body = render_not_rerunnable(data)
        else:
            try:
                diff = diff_for(application, data, lambda source: source_uris(application, source)[0])
            except CollectionError as e:
                return error("条件を問い直せない", str(e)), 400
            body = render_diff(application, data, diff, request.args.get("msg", ""), request.args.get("err", ""))
        html = make_html(body, title, navi=application.navi, libraries=[], category="_SavedCollections")
        return Response(html, mimetype="text/html")

    @app.route("/collections/refresh", methods=["POST"])
    def saved_refresh() -> Response:
        """条件を問い直した今の要素で保存し直す（確かめた印。差分の起点が今になる）"""
        application = current_app.extensions["application"]
        name = request.form.get("name", "")
        data, failed = saved_or_error(name)
        if failed:
            return failed
        if not is_rerunnable(data):
            return error("保存し直せない", why_not_rerunnable(data)), 400
        try:
            diff = diff_for(application, data, lambda source: source_uris(application, source)[0])
            saved = application.saved_store.refresh(name, diff["current"], added=len(diff["added"]),
                                                    removed=len(diff["removed"]))
        except CollectionError as e:
            return redirect("/collections/diff?" + urlencode([("name", name), ("err", str(e))]))
        return redirect("/collections/diff?" + urlencode([
            ("name", name), ("msg", f"今の {saved['count']:,} 件で保存し直しました（新しく入った {len(diff['added']):,}・外れた {len(diff['removed']):,}）")]))

    @app.route("/collections/feed", methods=["GET"])
    def saved_feed() -> Response:
        """新しく入った要素の Atom フィード"""
        application = current_app.extensions["application"]
        data, failed = saved_or_error(request.args.get("name", ""))
        if failed:
            return failed
        if not is_rerunnable(data):
            return error("フィードを作れない", why_not_rerunnable(data)), 400
        try:
            diff = diff_for(application, data, lambda source: source_uris(application, source)[0])
        except CollectionError as e:
            return error("条件を問い直せない", str(e)), 400
        return Response(atom_feed(application, data, diff, request.host_url), mimetype="application/atom+xml")

    @app.route("/collections/save_uris", methods=["POST"])
    def save_selected_uris() -> Response:
        """ネットワーク図で選んだノード（URI）に名前を付けて保存し、そのコレクションを開く（2026.10.28）"""
        application = current_app.extensions["application"]
        store = application.saved_store
        if store is None:
            return error("コレクションを保存できない", "設定 saved_collections_dir を指定してください"), 404
        uris = [u.strip() for u in request.form.getlist("uris") if u.strip()]
        try:
            name = check_name(request.form.get("name", ""))
            if not uris:
                raise CollectionError("保存するノードが選ばれていません")
            bad = [u for u in uris if not is_iri(u)]
            if bad:
                raise CollectionError(f"URI として使えない値があります: {bad[0]}")
            limit = int(application.saved_max)
            if len(uris) > limit:
                raise CollectionError(f"{len(uris):,} 件あり、保存できる上限（{limit:,} 件）を超えています")
            class_uri = (request.form.get("class") or "").strip() or None
            if class_uri:
                class_uri = expand_prefixed(class_uri, application.prefixes)
                if not is_iri(class_uri):
                    raise CollectionError(f"クラスとして使えない値です: {class_uri}")
            source = request.form.get("source", "")
            # 探索グラフ（/explore）から保存したときは、source に探索の手順を含む URL が入る（2026.11.9）
            selected_from = "explore" if request.form.get("selected_from") == "explore" else "graph"
            data = store.save(name, uris, source=source, class_uri=class_uri,
                              overwrite=bool(request.form.get("overwrite")),
                              extra={"selected_from": selected_from})
        except CollectionError as e:
            return redirect("/collections?" + urlencode([("err", str(e))]))
        return redirect("/collection?" + urlencode([("saved", data["name"])]))

    @app.route("/collections/merge", methods=["POST"])
    def merge_collections() -> Response:
        """選んだ保存したコレクションを和・積・差でまとめて、新しい名前で保存する"""
        application = current_app.extensions["application"]
        store = application.saved_store
        if store is None:
            return error("コレクションを保存できない", "設定 saved_collections_dir を指定してください"), 404
        try:
            data = store.merge(request.form.getlist("names"), request.form.get("name", ""),
                               request.form.get("operation", "union"), overwrite=bool(request.form.get("overwrite")))
        except CollectionError as e:
            return redirect("/collections?" + urlencode([("err", str(e))]))
        return redirect("/collections?" + urlencode([("msg", f"「{data['name']}」（{data['count']:,} 件）を作りました")]))

    @app.route("/collections/delete", methods=["POST"])
    def delete_collection() -> Response:
        application = current_app.extensions["application"]
        store = application.saved_store
        name = request.form.get("delete", "")
        if store is None:
            return error("コレクションを保存できない", "設定 saved_collections_dir を指定してください"), 404
        try:
            store.delete(name)
        except CollectionError as e:
            return redirect("/collections?" + urlencode([("err", str(e))]))
        return redirect("/collections?" + urlencode([("msg", f"「{name}」を消しました")]))

# キーワードからトピックのコレクション（2026.10.26）
    def build_topic(application, args):
        cfg = application.topic_config
        keyword = (args.get("q") or "").strip()
        if not keyword:
            raise CollectionError("キーワードがありません（/topic?q=xxx）")
        try:
            # 外のコマンドが作る（判例: hanrei の src/topic_keyword.py --json）。&builder=sparql なら SPARQL の版（比べるため）
            if cfg.get("builder") == "command" and not (args.get("builder") == "sparql" and cfg.get("link_properties")):
                builder = CommandTopicBuilder(cfg)
            else:                                    # SPARQL だけで作る
                method = cfg.get("text_search") or application.text_search_method(cfg["text_properties"][0])
                builder = TopicBuilder(application.sparql_client, cfg, text_method=method)
            return keyword, builder.build(keyword, override_from_args(args))
        except ValueError as e:
            raise CollectionError(str(e)) from e

    @app.route("/topic", methods=["GET"])
    def topic() -> Response:
        """キーワードからトピックの案（語・主なリンク・補助リンク）と要素（確かさ 強・中・弱）を作る。
        /topic?q=語            案を作る
        /topic?q=語&edit=1&r.<リンク先>=main|aux|   画面でリンクの役割を選び直したもの
        """
        application = current_app.extensions["application"]
        if not application.topic_config:
            return error("トピックの設定がない", "設定ファイルに topic: を書いてください"), 404
        cfg = application.topic_config
        keyword = (request.args.get("q") or "").strip()
        if keyword and cfg.get("builder") == "command" and not (request.args.get("builder") == "sparql" and cfg.get("link_properties")):
            # 外のコマンドは数分かかるので裏で動かし、途中の段階を表示する（2026.11.1）
            try:
                res, job = CommandTopicBuilder(cfg).start(keyword, override_from_args(request.args))
            except ValueError as e:
                return error("トピックを作れない", str(e)), 400
            if res is None:
                if job.state == "error":
                    return error("トピックを作れない", job.error), 400
                html = make_html(render_topic_progress(job, request.full_path), f"トピック: {keyword}（作成中）",
                                 navi=application.navi, libraries=[], category="_Topic")
                return Response(html, mimetype="text/html")
        else:
            try:
                keyword, res = build_topic(application, request.args)
            except CollectionError as e:
                return error("トピックを作れない", str(e)), 400
        body = render_topic(res, application.topic_config, keyword, override_from_args(request.args) is not None,
                            request.full_path, application.saved_store is not None)
        html = make_html(body, f"トピック: {keyword}", navi=application.navi, libraries=[], category="_Topic")
        return Response(html, mimetype="text/html")

    @app.route("/topic/status", methods=["GET"])
    def topic_status() -> Response:
        """作っている途中のトピックの段階（/topic の作成中のページが2秒ごとに読む。2026.11.1）"""
        import json
        job = CommandTopicBuilder.JOBS.get(request.args.get("id", ""))
        if job is None:
            body = {"state": "error", "error": "作っているトピックが見つかりません（KGraphNavi を起動し直した？）。ページを読み直してください",
                    "elapsed": 0, "steps": []}
        else:
            body = job.status()
        return Response(json.dumps(body, ensure_ascii=False), mimetype="application/json")

    @app.route("/topic/save", methods=["POST"])
    def save_topic() -> Response:
        """トピックの要素（強・中。弱も選べる）を名前を付けて保存したコレクションにする"""
        application = current_app.extensions["application"]
        store = application.saved_store
        if store is None or not application.topic_config:
            return error("コレクションを保存できない", "設定 saved_collections_dir と topic を書いてください"), 404
        source = request.form.get("source", "")
        parts = urlsplit(source)
        try:
            name = check_name(request.form.get("name", ""))
            if parts.path != "/topic":
                raise CollectionError(f"トピックのページではありません: {source}")
            args = MultiDict(parse_qsl(parts.query, keep_blank_values=True))
            _keyword, res = build_topic(application, args)
            levels = {"強", "中", "弱"} if request.form.get("weak") else {"強", "中"}
            uris = [m[0] for m in res.members if m[2] in levels]
            if len(uris) > int(application.saved_max):
                raise CollectionError(f"要素が {len(uris):,} 件あり、保存できる上限（{int(application.saved_max):,} 件）を超えています")
            data = store.save(name, uris, source=source, class_uri=application.topic_config.get("item_class") and
                              expand_prefixed(application.topic_config["item_class"], application.prefixes),
                              overwrite=bool(request.form.get("overwrite")))
        except CollectionError as e:
            return redirect("/collections?" + urlencode([("err", str(e))]))
        return redirect("/collection?" + urlencode([("saved", data["name"])]))

# 少数のリソースを列に並べて比べる（kgraphnavi/compare.py。2026.10.26）
    @app.route("/compare", methods=["GET"])
    def compare() -> Response:
        """/compare?uri=A&uri=B[&uri=C…][&view=比べ方]、/compare?saved=名前、/compare?from=ガジェット&uri=X"""
        application = current_app.extensions["application"]
        try:
            uris = items_from_args(application, request.args)
            view = choose_view(application, uris, request.args.get("view"))
        except (ValueError, CollectionError) as e:
            return error("比べられない", str(e)), 400
        limit = view["max"] if view else COMPARE_MAX
        if len(uris) < 2:
            return error("比べられない", "2つ以上のリソースを指定してください（/compare?uri=A&uri=B）"), 400
        if len(uris) > limit:
            return error("比べられない", f"{len(uris):,} 件あります。比べられるのは {limit} 件までです"), 400
        uris = sort_items(application, uris, view)
        body = render_compare(application, uris, view, request.args)
        title = "比べる: " + (view.get("title") or view["name"] if view else "プロパティごと")
        html = make_html(body, title, navi=application.navi, libraries=["jsgrid", "chartjs"], category="_Compare")
        return Response(html, mimetype="text/html")

# 探索グラフ（kgraphnavi/explore.py。2026.11.9）
    def explore_button(application, uri, rdftypes):
        """リソースのページの「このページから探索」（探索グラフの種類にあたるリソースだけ）"""
        conf = getattr(application, "explore_config", None)
        if not conf:
            return ""
        kind = Explorer(application.sparql_client, conf).kind_of_types(str(t) for t in rdftypes)
        if not kind:
            return ""
        from html import escape
        from urllib.parse import quote
        return (f'<div class="kg-explore-entry"><a class="kg-explore-entry-button" href="/explore?uri={quote(uri, safe="")}" '
                f'title="この{escape(kind)}を種にして、関係（件数つき）をたどる図を開きます">'
                f'この{escape(kind)}から探索グラフで広げる ›</a></div>')

    def explorer_or_none():
        application = current_app.extensions["application"]
        if not getattr(application, "explore_config", None):
            return None
        return Explorer(application.sparql_client, application.explore_config)

    def json_response(body, status=200):
        import json
        return Response(json.dumps(body, ensure_ascii=False), status=status, mimetype="application/json")

    @app.route("/explore", methods=["GET"])
    def explore() -> Response:
        """種（?q=語 または ?uri=…）から始める探索グラフ。手順は URL の #s=… に入る（画面が再現する）"""
        application = current_app.extensions["application"]
        explorer = explorer_or_none()
        if explorer is None:
            return error("探索グラフの設定がない", "設定ファイルに explore: を書いてください"), 404
        q = (request.args.get("q") or "").strip()
        notice = ""
        seeds = []
        try:
            for uri in request.args.getlist("uri"):
                if not is_iri(uri):
                    raise ValueError(f"URI として使えない値です: {uri}")
                node = explorer.node(uri)
                if node["kind"] is None:
                    notice = f"「{node['label']}」は探索グラフの種類（{'・'.join(explorer.kinds)}）にあたらないため、種にできません"
                    continue
                seeds.append(node)
            if q:
                found = explorer.seeds_from_text(q)
                if not found:
                    notice = f"「{q}」をラベルに含む、種にできるリソースは見つかりませんでした"
                seeds.extend(found)
        except ValueError as e:
            return error("探索グラフを開けない", str(e)), 400
        body = render_explore(explorer, seeds, q=q, notice=notice, can_save=application.saved_store is not None,
                              save_max=application.saved_max)
        title = explorer.settings["title"] + (f": {q}" if q else "")
        html = make_html(body, title, navi=application.navi, libraries=["jsgrid", "cytoscape"], category="_Explore")
        return Response(html, mimetype="text/html")

    @app.route("/explore/node", methods=["GET"])
    def explore_node() -> Response:
        """ノードの情報と、広げられる関係ごとの件数（JSON）"""
        explorer = explorer_or_none()
        if explorer is None:
            return json_response({"error": "探索グラフの設定がありません"}, 404)
        uri = request.args.get("uri", "")
        try:
            node = explorer.node(uri, request.args.get("kind") or None)
            relations = explorer.counts(uri, node["kind"]) if node["kind"] else []
        except ValueError as e:
            return json_response({"error": str(e)}, 400)
        except SparqlError as e:
            return json_response({"error": e.message}, 502)
        return json_response({"node": node, "relations": relations})

    @app.route("/explore/expand", methods=["GET"])
    def explore_expand() -> Response:
        """関係の先のノードと辺（JSON）"""
        explorer = explorer_or_none()
        if explorer is None:
            return json_response({"error": "探索グラフの設定がありません"}, 404)
        try:
            result = explorer.expand(request.args.get("uri", ""), request.args.get("rel", ""),
                                     offset=int(request.args.get("offset") or 0),
                                     limit=int(request.args.get("limit") or 0) or None)
        except ValueError as e:
            return json_response({"error": str(e)}, 400)
        except SparqlError as e:
            return json_response({"error": e.message}, 502)
        return json_response(result)

# グラフのページ
    @app.route("/textlink", methods=["GET", "POST"])
    def textlink() -> Response:
        """貼り付けたテキストの判例の引用を、判例のページへのリンクにする画面（設定 textlink:。2026.11.10）"""
        application = current_app.extensions["application"]
        linker = application.textlinker
        if linker is None:
            return error("テキストのリンクの設定がない", "設定ファイルに textlink: を書いてください"), 404
        cfg = linker.cfg
        text = request.values.get("text") or ""
        mc = request.values.get("min_confidence") or cfg["min_confidence"]
        items, meta, message, status = None, None, "", 200
        if text.strip():
            try:
                items = linker.run(text, mc)
                meta = linker.meta
            except ValueError as e:
                message, status = str(e), 400
            except Exception as e:      # 索引が無い・モジュールが無いなど
                logger.exception("textlink")
                message, status = f"リンクを付けられません: {e}", 500
        body = render_textlink(cfg, text, items, meta, mc, message, linker.labels)
        html = make_html(body, cfg["title"], navi=application.navi, libraries=[], category="_TextLink")
        return Response(html, status=status, mimetype="text/html")

    @app.route("/api/textlink", methods=["GET", "POST", "OPTIONS"])
    def api_textlink() -> Response:
        """Web API。POST: JSON {"text": …, "min_confidence": "中"}（またはフォーム）、GET: ?text=…&min_confidence=…
        → {"length", "citations", "linked", "index", "items": [{start, end, text, linked, target, ecli, key, …}]}。
        target・id_uri は判例のリソースの URI。KGraphNavi のページは /resource?uri=<target>"""
        application = current_app.extensions["application"]
        linker = application.textlinker

        def reply(obj, status=200):
            res = Response(json.dumps(obj, ensure_ascii=False), status=status, mimetype="application/json")
            if linker is not None and linker.cfg.get("cors"):
                res.headers["Access-Control-Allow-Origin"] = str(linker.cfg["cors"])
                res.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
                res.headers["Access-Control-Allow-Headers"] = "Content-Type"
            return res

        if linker is None:
            return reply({"error": "設定ファイルに textlink: がありません"}, 404)
        if request.method == "OPTIONS":
            return reply({})
        data = request.get_json(silent=True) if request.is_json else None
        if data is None:
            data = request.values
        elif not isinstance(data, dict):
            return reply({"error": "JSON はオブジェクト {\"text\": …} で送ってください"}, 400)
        text = data.get("text")
        if not isinstance(text, str) or not text:
            return reply({"error": "text（テキスト）がありません"}, 400)
        try:
            items = linker.run(text, data.get("min_confidence") or None)
            meta = linker.meta
        except ValueError as e:
            return reply({"error": str(e)}, 400)
        except Exception as e:
            logger.exception("api/textlink")
            return reply({"error": f"リンクを付けられません: {e}"}, 500)
        base = request.host_url.rstrip("/")
        for x in items:
            if x.get("target"):
                x["page"] = base + "/resource?" + urllib.parse.urlencode({"uri": x["target"]})
        return reply(result_json(items, meta, len(text)))

    @app.route("/graph", methods=["GET"])
    def graph() -> Response:
        """KG全体を対象とするGraphページ（type: graph の最初のページ）を表示する。"""
        application = current_app.extensions["application"]
        page_name = application.graph_page()
        if page_name is None:
            return error(
                "KG全体用のページがない",
                "設定ファイルに type: graph のページを定義してください",
            ), 404
        return render_page(
            application,
            page_name,
            None,
            params=request_params(request.args, path=request.path),
            page_title="Knowledge Graph",
            category=page_name,
        )

# 既存HTML等のファイルを配信
    @app.route("/data/<path:filename>")
    def getfile(filename: str):
        application = current_app.extensions["application"]
        # /data/<名前>/<path>: 設定の data_dirs にその名前があれば、そのフォルダから配信する
        head, sep, rest = filename.partition("/")
        if sep and head in getattr(application, "data_dirs", {}):
            return send_from_directory(application.data_dirs[head], rest)
        if application.data_dir is None:
            return (
                error(
                    "データフォルダが設定されていない",
                    "設定ファイルの data_dir またはコマンドラインの --data-dir で指定してください",
                ),
                404,
            )
        # send_from_directory は data_dir の外（../ など）への参照を拒否する
        return send_from_directory(application.data_dir, filename)

    # 設定の static_dirs のフォルダを /<名前>/<path> で配信する
    # （判決HTML /data/<年>/<ID>_hanrei.html が ../../css/hanrei.css で参照するCSS → /css/hanrei.css）
    @app.route("/<name>/<path:filename>")
    def getstatic(name: str, filename: str):
        application = current_app.extensions["application"]
        folder = getattr(application, "static_dirs", {}).get(name)
        if folder is None:
            return (error("ページが見つからない", f"/{name}/{filename}"), 404)
        return send_from_directory(folder, filename)

    @app.errorhandler(KGraphError)
    def handle_kgraph_error(e):
        current_app.logger.warning("%s", e)
        return (
            render_template(
                "error.html",
                title="KGraphNavi Error",
                message=str(e),
            ),
            400,
        )

    @app.errorhandler(Exception)
    def handle_exception(e):
        # 404 などのHTTPエラーはそのまま返す
        if isinstance(e, HTTPException):
            return e
        current_app.logger.exception(e)
        return (
            render_template(
                "error.html",
                title="Internal Server Error",
                message="Unexpected internal error.",
            ),
            500,
        )

    @app.errorhandler(SparqlError)
    def handle_sparql_error(error):
        logger.error("SPARQL error: %s", getattr(error, "detail", None) or error)
        return render_template(
            "error.html",
            title="SPARQL エンドポイントのエラー",
            message=getattr(error, "message", None) or str(error),
            detail=getattr(error, "detail", None),
        ), 502