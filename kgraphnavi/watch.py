#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
##---------------------------------------------------------------------------##
##  File:
##      watch.py
##  Author:
##      Fumihito NISHINO       nishino@nii.ac.jp
##  Description:
##      保存した条件の差分（2026.11.22）
##      名前を付けて保存したコレクションの「元のページ」（/collection・/search の URL。絞り込みの条件を含む）を
##      問い直して、保存したときの要素と比べ、新しく入ったもの・外れたものを出す。
##      データを更新したあとに見ると、条件に合う新しい判決が分かる（新しい判決を見張って知らせる）。
##
##      /collections/diff?name=<名前>     差分の画面。「今の内容で保存し直す」で確かめた印を付ける
##      /collections/feed?name=<名前>     新しく入った要素の Atom フィード（RSS リーダーで見張る）
##      kgraphnavi <設定> --check-saved   保存したコレクションすべての差分の件数を表示して終わる
##
##      設定 date_added（例 caselawp:dateAdded）があれば、新しく入った要素のうち、保存した後にデータに入ったものを
##      「新しい要素」、前からあったが条件に合うようになったもの（分類の変更など）と分けて示す。
"""

import datetime
import logging
from html import escape
from urllib.parse import quote, urlencode, urlsplit, parse_qsl

from .errors import CollectionError
from .terms import iri_term, predicate_term

logger = logging.getLogger(__name__)

RERUNNABLE_PATHS = ("/collection", "/search")
DESCRIBE_BATCH = 200
SHOW_MAX = 500
FEED_MAX = 100


def is_rerunnable(data):
    """元のページの条件を問い直せるか（/collection・/search から保存したもの。保存したコレクションの集合からのものは除く）"""
    source = (data or {}).get("source") or ""
    parts = urlsplit(source)
    if parts.path not in RERUNNABLE_PATHS:
        return False
    return not any(k == "saved" for k, _ in parse_qsl(parts.query))


def why_not_rerunnable(data):
    source = (data or {}).get("source") or ""
    if data.get("merged_from"):
        return "ほかの保存したコレクションをまとめたもので、問い直す条件がありません"
    if urlsplit(source).path.startswith("/explore"):
        return "探索グラフで選んだ要素を保存したもので、問い直す条件がありません（元の探索は「元のページ」から開けます）"
    if not source:
        return "元のページが記録されていません"
    return "コレクションのページ（/collection・/search）から保存したものではないため、問い直せません"


def compute_diff(saved_uris, current_uris):
    """{"added": [...], "removed": [...], "kept": n}（added は今の順、removed は保存したときの順）"""
    saved = set(saved_uris)
    current = set(current_uris)
    return {
        "added": [u for u in current_uris if u not in saved],
        "removed": [u for u in saved_uris if u not in current],
        "kept": len(saved & current),
    }


def describe(application, uris):
    """URI ごとの名前と、データに入った日（設定 date_added があれば）。{uri: {"label", "added"}}"""
    info = {u: {"label": "", "added": ""} for u in uris}
    if not uris:
        return info
    label = predicate_term(getattr(application, "label_predicate", None) or "rdfs:label")
    date_pred = getattr(application, "date_added_predicate", None)
    date_part = ""
    if date_pred:
        date_part = f"OPTIONAL {{ ?uri {predicate_term(date_pred)} ?added }}"
    uris = list(uris)
    for i in range(0, len(uris), DESCRIBE_BATCH):
        chunk = uris[i:i + DESCRIBE_BATCH]
        query = (
            "SELECT ?uri (SAMPLE(?l) AS ?label) (MAX(?added) AS ?added)\n"
            "WHERE {\n"
            f"    VALUES ?uri {{ {' '.join(iri_term(u) for u in chunk)} }}\n"
            f"    OPTIONAL {{ ?uri {label} ?l }}\n"
            f"    {date_part}\n"
            "} GROUP BY ?uri"
        )
        try:
            rows = application.sparql_client.query(query, {})
        except Exception as e:   # 名前が取れなくても差分は出す
            logger.warning("差分の要素の名前を取れませんでした: %s", e)
            continue
        for row in rows:
            uri = (row.get("uri") or {}).get("value")
            if uri in info:
                info[uri]["label"] = (row.get("label") or {}).get("value", "")
                info[uri]["added"] = ((row.get("added") or {}).get("value") or "")[:10]
    return info


def diff_for(application, data, current_uris_func):
    """保存したコレクション data の差分。current_uris_func(source) は元のページの今の要素の URI のリスト"""
    current = current_uris_func(data["source"])
    result = compute_diff(data.get("uris") or [], current)
    result["current"] = current
    result["current_count"] = len(current)
    return result


def check_all(application, current_uris_func):
    """保存したコレクションすべての差分の件数。[(名前, 保存した件数, 今の件数 or None, 増, 減, 問題)]"""
    store = application.saved_store
    rows = []
    for item in store.list():
        data = store.get(item["name"])
        if not is_rerunnable(data):
            rows.append((data["name"], data["count"], None, None, None, why_not_rerunnable(data)))
            continue
        try:
            d = diff_for(application, data, current_uris_func)
            rows.append((data["name"], data["count"], d["current_count"], len(d["added"]), len(d["removed"]), ""))
        except Exception as e:
            rows.append((data["name"], data["count"], None, None, None, str(e)))
    return rows


# --------------------------------------------------
# 画面
# --------------------------------------------------

def _since(data):
    """保存した（確かめた）日（YYYY-MM-DD）"""
    return (data.get("checked") or data.get("created") or "")[:10]


def _item_table(items, info, since, title, note=""):
    if not items:
        return f'<h3 class="watch-head">{escape(title)}（0）</h3>'
    rows = []
    for uri in items[:SHOW_MAX]:
        d = info.get(uri) or {}
        added = d.get("added") or ""
        mark = ""
        if added and since and added >= since:
            mark = '<span class="watch-new">新しい</span>'
        rows.append(
            "<tr>"
            f'<td><a href="/resource?uri={quote(uri, safe="")}">{escape(d.get("label") or uri)}</a> {mark}</td>'
            f'<td>{escape(added)}</td>'
            "</tr>"
        )
    more = f'<p class="watch-more">ほか {len(items) - SHOW_MAX:,} 件</p>' if len(items) > SHOW_MAX else ""
    return (f'<h3 class="watch-head">{escape(title)}（{len(items):,}）</h3>'
            + (f'<p class="watch-note">{escape(note)}</p>' if note else "")
            + '<table class="watch-table"><thead><tr><th>名前</th><th>データに入った日</th></tr></thead><tbody>'
            + "".join(rows) + "</tbody></table>" + more)


def render_diff(application, data, diff, message="", err=""):
    """差分の画面の本文"""
    name = data["name"]
    since = _since(data)
    parts = ['<div class="container watch">']
    if message:
        parts.append(f'<p class="saved-message">{escape(message)}</p>')
    if err:
        parts.append(f'<p class="saved-error">{escape(err)}</p>')
    source = data.get("source") or ""
    parts.append(
        '<dl class="watch-facts">'
        f'<dt>保存したコレクション</dt><dd><a href="/collection?{escape(urlencode([("saved", name)]))}">{escape(name)}</a></dd>'
        f'<dt>条件（元のページ）</dt><dd><a href="{escape(source)}">{escape(source)}</a></dd>'
        f'<dt>保存した・確かめた日時</dt><dd>{escape(data.get("checked") or data.get("created") or "")}'
        + (f'（最初に保存: {escape(data["first_created"])}）' if data.get("first_created") else "") + '</dd>'
        f'<dt>件数</dt><dd>保存したとき {data["count"]:,} 件 → 今 {diff["current_count"]:,} 件'
        f'（新しく入った {len(diff["added"]):,}・外れた {len(diff["removed"]):,}・変わらない {diff["kept"]:,}）</dd>'
        '</dl>'
    )
    info = describe(application, diff["added"][:SHOW_MAX] + diff["removed"][:SHOW_MAX])
    has_date = bool(getattr(application, "date_added_predicate", None))
    if has_date and diff["added"]:
        newer = sum(1 for u in diff["added"][:SHOW_MAX] if (info.get(u) or {}).get("added", "") >= since and info[u]["added"])
        note = (f"「新しい」は、保存した日（{since}）以降にデータに入った要素（{newer:,} 件）。"
                "それ以外は、前からデータにあり、分類・トピックなどの変更で条件に合うようになったもの")
    else:
        note = ""
    parts.append(_item_table(sorted(diff["added"], key=lambda u: ((info.get(u) or {}).get("added") or "", (info.get(u) or {}).get("label") or ""), reverse=True)
                             if has_date else diff["added"], info, since, "新しく入った", note))
    parts.append(_item_table(diff["removed"], info, "", "外れた",
                             "条件に合わなくなったもの、データから片付けたもの" if diff["removed"] else ""))
    feed = f'/collections/feed?{urlencode([("name", name)])}'
    parts.append(
        '<div class="watch-actions">'
        '<form method="POST" action="/collections/refresh">'
        f'<input type="hidden" name="name" value="{escape(name)}">'
        '<button type="submit">今の内容で保存し直す（確かめた印を付ける）</button></form>'
        f'<p class="watch-note">保存し直すと、次からはこの時点との差分になります。'
        f'新しく入った要素を見張るには、<a href="{escape(feed)}">Atom フィード</a>を RSS リーダーに登録します'
        '（フィードは保存し直すまで同じ要素を出します）。</p>'
        '</div>'
    )
    history = data.get("history") or []
    if history:
        rows = "".join(f'<tr><td>{escape(h.get("date", ""))}</td><td class="num">{int(h.get("count", 0)):,}</td>'
                       f'<td class="num">+{int(h.get("added", 0)):,}</td><td class="num">−{int(h.get("removed", 0)):,}</td></tr>'
                       for h in reversed(history))
        parts.append('<h3 class="watch-head">確かめた履歴</h3><table class="watch-table"><thead><tr><th>日時</th><th>件数</th>'
                     f'<th>増</th><th>減</th></tr></thead><tbody>{rows}</tbody></table>')
    parts.append("</div>")
    return "".join(parts)


def render_not_rerunnable(data):
    name = data["name"]
    return (f'<div class="container watch"><p>「{escape(name)}」は、{escape(why_not_rerunnable(data))}。</p>'
            f'<p><a href="/collection?{escape(urlencode([("saved", name)]))}">保存したコレクションを開く</a>・'
            '<a href="/collections">保存したコレクションの一覧</a></p></div>')


def _xml(text):
    return escape(str(text or ""), quote=True)


def atom_feed(application, data, diff, base_url):
    """新しく入った要素の Atom フィード（新しくデータに入った順）"""
    name = data["name"]
    info = describe(application, diff["added"][:FEED_MAX])
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    base = base_url.rstrip("/")
    items = sorted(diff["added"][:FEED_MAX], key=lambda u: (info.get(u) or {}).get("added") or "", reverse=True)
    entries = []
    for uri in items:
        d = info.get(uri) or {}
        added = d.get("added") or ""
        updated = f"{added}T00:00:00Z" if added else now
        entries.append(
            "<entry>"
            f"<title>{_xml(d.get('label') or uri)}</title>"
            f'<link href="{_xml(base + "/resource?uri=" + quote(uri, safe=""))}"/>'
            f"<id>{_xml(uri)}</id>"
            f"<updated>{_xml(updated)}</updated>"
            f"<summary>{_xml(('データに入った日 ' + added + '。') if added else '')}「{_xml(name)}」の条件に新しく入った要素</summary>"
            "</entry>"
        )
    feed_url = base + "/collections/feed?" + urlencode([("name", name)])
    page_url = base + "/collections/diff?" + urlencode([("name", name)])
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        f"<title>{_xml(name)}: 新しく入った要素</title>"
        f'<link rel="self" href="{_xml(feed_url)}"/>'
        f'<link href="{_xml(page_url)}"/>'
        f"<id>{_xml(feed_url)}</id>"
        f"<updated>{_xml(now)}</updated>"
        f"<subtitle>保存した日時 {_xml(data.get('checked') or data.get('created'))} からの差分（{len(diff['added']):,} 件）</subtitle>"
        + "".join(entries) + "</feed>\n"
    )
