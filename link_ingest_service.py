# link_ingest_service.py
"""
链接摄入服务。三段式职责：

  1. save_picked_link        入口：极简写库，全量 PENDING，不做任何判断
  2. organize_pending_links  流水线：短链展开→白黄黑查重→详情剥壳→分类→写终态
                              （依赖 link_resolver 做 URL 变换，本函数只做业务决策）
  3. archive_batch_by_ids    归档：终态记录写入 sites / ignored_links / 删除

不属于本模块的：URL 的"展开/剥壳"（→ link_resolver），短链规则定义（→ data_app/crawl_consts.py）。
"""

import sqlite3
import time
import random
import json
import re
import threading
from datetime import datetime

from db_config import get_conn
from db_schema import ensure_schema
from data_signals import (
    notify_draft_inserted, notify_drafts_changed, notify_sites_changed,
)
from feature_extractor import extract_pure_feature
from url_canonical import canonical_url
from app_data.crawl_status_consts import (
    CRAWL_STATUS_PENDING, CRAWL_STATUS_ORGANIZED, CRAWL_STATUS_DONE,
    CRAWL_STATUS_PARSE_FAILED, CRAWL_STATUS_UNMATCHED,
    CRAWL_STATUS_WHITELIST, CRAWL_STATUS_IGNORED, CRAWL_STATUS_DUPLICATE
)
from app_data.copyright_whitelist_consts import (
    COPYRIGHT_WHITELIST_DOMAINS,
    COPYRIGHT_WHITELIST_KEYWORDS,
    COPYRIGHT_WHITELIST_SOURCE_ALIASES,
)
from app_data.crawl_consts import CRAWL_REDIRECT_TIMEOUT_MS
from app_data.complaint_platform_consts import PLATFORM_DOMAINS, ACTIVE_NETDISK_DOMAINS

from app_data.ext_search_strategies import get_ext_strategy

from search_relevance_scorer import score as score_relevance
from app_data.relevance_signal_consts import RELEVANCE_SIGNALS


def _hit_whitelist(title, source_site, url=""):
    """白名单匹配：只看 source_site 和 url，绝对不看 title"""
    s = source_site or ""
    u = (url or "").lower()

    # 1. 来源站点名称包含白名单关键词
    for kw in COPYRIGHT_WHITELIST_KEYWORDS:
        if kw in s:
            return True
    # 2. URL 包含白名单域名
    for d in COPYRIGHT_WHITELIST_DOMAINS:
        if d in u:
            return True
    # 3. 来源站点完全等于简称
    for alias in COPYRIGHT_WHITELIST_SOURCE_ALIASES:
        if s.strip() == alias:
            return True

    return False


# ============================================================
# organize_pending_links 的阶段辅助函数
# 拆分原则：纯策略/纯查询 → 抽函数；写库（UPDATE/DELETE/commit）留主循环
# ============================================================

def _clean_text_for_match(t):
    """关键词匹配前的归一化：去掉所有空白和特殊符号"""
    return re.sub(r'[\s\W]+', '', t or "")


def _resolve_url(raw_url, resolver, is_mobile=0):
    if not resolver.needs_resolve(raw_url):          # ★ 原来是 _is_short_url
        return raw_url
    try:
        parsed = resolver.resolve_single(raw_url, is_mobile)
        if parsed and not resolver.needs_resolve(parsed):   # ★ 同步改
            return parsed
        return None
    except Exception:
        return None


def _is_blacklisted(cursor, url, feature_code, stage="first"):
    """查询 ignored_links，OR site_url 兜底历史数据，同时按特征值匹配"""
    col = f"{stage}_url"
    return cursor.execute(
        f"SELECT id FROM ignored_links WHERE {col} = ? OR site_url = ? OR (feature_code = ? AND feature_code != '')",
        (url, url, feature_code or "")
    ).fetchone() is not None


def _find_duplicate_by_stage(cursor, url, stage, feature_code):
    col = f"{stage}_url"

    # ★ 新增：如果是爱网盘链接，截取 /doc/ 后面的唯一 ID
    like_url = ""
    if "iwangpan.cc/doc/" in url:
        doc_id = url.split("iwangpan.cc/doc/")[1].split("?")[0].split("#")[0].strip()
        like_url = f"%{doc_id}%"

    sql = f"SELECT id FROM sites WHERE {col} = ? OR site_url = ? OR (feature_code = ? AND feature_code != '')"
    params = [url, url, feature_code or ""]

    if like_url:
        sql += f" OR {col} LIKE ?"
        params.append(like_url)

    sql += " LIMIT 1"
    row = cursor.execute(sql, params).fetchone()
    return row[0] if row else None


def _should_block_by_keyword(title, body, keyword):
    """按关键词规则判断是否应拦截该条数据。

    返回 True  = 拦截（主循环会标 UNMATCHED）
    返回 False = 放行（无关键词，或有关键词且命中）

    语义说明：无关键词时视为放行，与"手动拾取靠 is_manual 跳过"是同一种放行语义。
    """
    if not keyword:
        return False
    clean_kw = keyword.split()[0]           # 与原代码一致
    if not clean_kw:
        return False
    kw_clean = _clean_text_for_match(clean_kw)
    t_clean = _clean_text_for_match(title)
    b_clean = _clean_text_for_match(body)
    return not (kw_clean in t_clean or kw_clean in b_clean)


def _classify_platform(url, fallback_platform):
    """扫描 PLATFORM_DOMAINS 识别目标平台。返回 (平台名, 是否命中)。

    未命中时直接返回 fallback_platform（通常是 source_platform），
    不再额外兜底成“其他”；来源为空时才返回空字符串，由 UI 决定怎么显示。
    """
    for plat_name, domains in PLATFORM_DOMAINS.items():
        if any(d in url for d in domains):
            return plat_name, 1
    return (fallback_platform or ""), 0


def _calc_relevance(title, body, source_site, signals):
    """计算加权相关度并序列化命中词。返回 (分数, hits_json 或 None)。"""
    val, hits_list = score_relevance(title, body, source_site, signals)
    hits_json = json.dumps(hits_list, ensure_ascii=False) if hits_list else None
    return val, hits_json


def _detect_netdisk(title, body):
    """检测标题/正文是否含网盘链接。返回 1/0。"""
    check_text = ((title or "") + " " + (body or "")).lower()
    return 1 if any(d in check_text for d in ACTIVE_NETDISK_DOMAINS) else 0


PICKER_STATUS_PICKED = "已拾取"


def _mark_parent_picked(cursor, parent_kind=None, parent_id=None, parent_url=""):
    """把「被预览的来源记录」标记为已拾取。

    三种来源共用一份逻辑，宿主只声明 parent_kind / parent_id：
      - draft：专注预览打开的是搜索结果的草稿卡片
      - sites：论坛/站点预览打开的是已入库链接
      - 未声明时：按 parent_url 的特征值回退匹配 sites（兼容老调用方）

    返回实际被标记的行数（0 表示来源已不存在或本来就是已拾取）。
    """
    pid = None
    try:
        if parent_id not in (None, "", 0):
            pid = int(parent_id)
    except (TypeError, ValueError):
        pid = None

    marked = 0
    if pid:
        if parent_kind == "draft":
            cursor.execute(
                "UPDATE draft_links SET picker_status = ? WHERE id = ?",
                (PICKER_STATUS_PICKED, pid)
            )
            marked += cursor.rowcount
        elif parent_kind == "sites":
            cursor.execute(
                "UPDATE sites SET picker_status = ? WHERE id = ?",
                (PICKER_STATUS_PICKED, pid)
            )
            marked += cursor.rowcount

    if marked == 0 and parent_url:
        p_code = extract_pure_feature(parent_url)
        if p_code:
            cursor.execute(
                "UPDATE sites SET picker_status = ? WHERE feature_code = ? AND "
                "(picker_status IS NULL OR picker_status = '' OR picker_status = '未拾取')",
                (PICKER_STATUS_PICKED, p_code)
            )
            marked += cursor.rowcount
    return marked


def save_picked_link(url, title, ctx, body="", source_site="", parent_url="", parent_title="", is_manual=False,
                     category=None, parent_kind=None, parent_id=None):
    """
    极简入库：只清洗 URL，原样全量存入 draft_links，状态一律 pending。
    不查重、不查白名单、不匹配关键词。

    ★ PENDING 阶段不写最终分类：target_platform 尚未判断，category 也留空。
      只有 organize_pending_links 判断完成后，才会把 target 赋给 category。
      category 参数仅为兼容旧调用方保留，这里不再使用。

    parent_kind / parent_id：
      - "draft" → 标记 draft_links.picker_status = '已拾取'（专注预览的来源卡片）
      - "sites" → 标记 sites.picker_status       = '已拾取'（论坛/站点预览的来源链接）
      - 都为 None 时退回老逻辑：按 parent_url 的特征值去 sites 里匹配。
    """
    ensure_schema()

    # 极简清洗
    url = (url or "").replace(" ", "").replace("\n", "").replace("\r", "")
    if not url.lower().startswith(("http://", "https://")):
        return None, False, False

    ctx = ctx or {}
    source_platform = (ctx.get("source_platform") or "").strip()
    source_keyword = (ctx.get("keyword") or "").strip()
    source_url = (ctx.get("source_url") or "").strip()
    book_name = (ctx.get("book_name") or "").strip()
    book_id = ctx.get("book_id")
    batch_id = (ctx.get("batch_id") or "").strip()
    pick_origin = (ctx.get("pick_origin") or "").strip()
    is_mobile = 1 if ctx.get("is_mobile") else 0

    if not source_url and parent_url:
        source_url = parent_url

    if book_id in (None, "", 0):
        book_id = None
    elif isinstance(book_id, str) and book_id.isdigit():
        book_id = int(book_id)

    # PENDING 阶段还没有 target_platform，因此 category 不能提前填来源。
    category = ""

    feature_code = extract_pure_feature(url)
    page_title = (title or "").strip()[:200]
    source_site_text = (source_site or "").strip()
    fetch_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    bg_text = ""
    if parent_title: bg_text += f"[来源页面: {parent_title}] "
    if body: bg_text += body
    body_text = bg_text.strip()

    conn = get_conn()
    cursor = conn.cursor()
    try:
        _mark_parent_picked(cursor, parent_kind, parent_id, parent_url)

        cursor.execute(
            "INSERT INTO draft_links (first_url, second_url, site_url, name, body_text, source_site, feature_code, "
            "source_platform, source_keyword, source_url, attr, book_id, book_name, category, "
            "crawl_status, fetch_time, batch_id, parent_url, parent_title, is_mobile) "
            "VALUES (?, NULL, NULL, ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",  # ★ 末尾多一个 ?
            (url, page_title, body_text, source_site_text, feature_code,
             source_platform, source_keyword, source_url, pick_origin,
             book_id, book_name or None, category, CRAWL_STATUS_PENDING, fetch_time,
             batch_id, parent_url or None, parent_title or None, is_mobile)
        )
        conn.commit()
        db_id = str(cursor.lastrowid)
    finally:
        conn.close()

    # ★ 写库层统一广播：任何链路（picker / 插件 / 搜索分发 / 导入）插入草稿，UI 都会刷新
    notify_draft_inserted(db_id)

    record = {
        "db_id": db_id, "book_name": book_name, "category": "", "site_url": url,
        "name": page_title, "body_text": body_text, "source_site": source_site_text,
        "attr": pick_origin, "feature_code": feature_code, "crawl_status": CRAWL_STATUS_PENDING,
        "complaint_time": "", "resource_status": "", "source_platform": source_platform,
        "target_platform": "", "domain_matched": 0,
        "source_keyword": source_keyword, "source_url": source_url, "fetch_time": fetch_time,
        "batch_id": batch_id, "is_mobile": is_mobile
    }
    return record, False, True


def organize_pending_links(is_exact_match=False, work_page=None, batch_id=None,
                           process_events_func=None, only_manual=False,
                           target_db_id=None):
    ensure_schema()
    from link_resolver import LinkResolver
    from browser_manager import BrowserManager

    conn = get_conn()
    cursor = conn.cursor()

    _sel = ("SELECT id, first_url, source_platform, name, source_keyword, body_text, source_site, attr, is_mobile "
            "FROM draft_links WHERE crawl_status = ?")

    # ★ 单条模式优先
    if target_db_id is not None:
        cond = " AND id = ?"
        params = [CRAWL_STATUS_PENDING, int(target_db_id)]
    elif batch_id == "LEGACY_BATCH":
        cond = " AND (batch_id IS NULL OR batch_id = '')"
        params = [CRAWL_STATUS_PENDING]
        if only_manual:
            cond += " AND attr = '手动获取'"
    elif batch_id and batch_id != "ALL":
        cond = " AND batch_id = ?"
        params = [CRAWL_STATUS_PENDING, batch_id]
        if only_manual:
            cond += " AND attr = '手动获取'"
    else:
        # batch_id 为 None 或 "ALL" 都查全库
        cond = ""
        params = [CRAWL_STATUS_PENDING]
        if only_manual:
            cond += " AND attr = '手动获取'"

    records = cursor.execute(_sel + cond, params).fetchall()
    total = len(records)
    if total == 0:
        conn.close()
        return 0, 0, 0, 0, 0, 0, 0, 0, 0

    success_count, failed_count, unmatched_count = 0, 0, 0
    whitelist_skipped, blacklist_skipped = 0, 0
    matched_count, unknown_count, duplicate_count = 0, 0, 0

    user_sigs_rows = cursor.execute("SELECT word, weight FROM user_signals").fetchall()
    user_signals = [{"word": r[0], "weight": r[1]} for r in user_sigs_rows]
    all_signals = RELEVANCE_SIGNALS + user_signals

    bm = BrowserManager.instance()
    resolver = LinkResolver(bm)

    processed_first_urls = set()  # 阶段 1 批内去重 (URL)
    processed_second_urls = set()  # 阶段 2 批内去重 (URL)
    processed_first_features = set()  # ★ 新增：阶段 1 批内去重 (特征值)
    processed_second_features = set()  # ★ 新增：阶段 2 批内去重 (特征值)

    try:
        for (db_id, first_url_raw, source_platform, page_title, source_keyword,
             body_text, source_site_text, attr, is_mobile) in records:

            is_manual = (attr == "手动获取")
            strategy = get_ext_strategy(source_platform)

            # ================= 阶段 1 =================
            first_url = _resolve_url(first_url_raw, resolver, is_mobile)
            if first_url is None:
                cursor.execute("UPDATE draft_links SET crawl_status = ?, match_status = ? WHERE id = ?",
                               (CRAWL_STATUS_PARSE_FAILED, "parse_failed", db_id))
                conn.commit()
                failed_count += 1
                continue

            # ★ 特征值提前提取
            feature_code_1 = extract_pure_feature(first_url)

            # ===== manual 数据跳过：批内去重 / 白名单 / 黑名单 =====
            #   ★ 明确不跳过「在库验证」：人工拾取同样不允许把已在库的链接重复写进 sites
            if not is_manual:
                # 批内去重
                if first_url in processed_first_urls or (feature_code_1 and feature_code_1 in processed_first_features):
                    cursor.execute("DELETE FROM draft_links WHERE id = ?", (db_id,))
                    conn.commit()
                    continue
                processed_first_urls.add(first_url)
                if feature_code_1:
                    processed_first_features.add(feature_code_1)

                # 白名单
                if _hit_whitelist(page_title, source_site_text, first_url):
                    cursor.execute("UPDATE draft_links SET first_url = ?, site_url = ?, crawl_status = ? WHERE id = ?",
                                   (first_url, first_url, CRAWL_STATUS_WHITELIST, db_id))
                    conn.commit()
                    whitelist_skipped += 1
                    continue

                # 黑名单
                if _is_blacklisted(cursor, first_url, feature_code_1, "first"):
                    cursor.execute("UPDATE draft_links SET first_url = ?, site_url = ?, crawl_status = ? WHERE id = ?",
                                   (first_url, first_url, CRAWL_STATUS_IGNORED, db_id))
                    conn.commit()
                    blacklist_skipped += 1
                    continue

            # 查库去重（manual / 非 manual 一律执行）
            dup_id_1 = _find_duplicate_by_stage(cursor, first_url, "first", feature_code_1)
            if dup_id_1:
                cursor.execute(
                    "UPDATE draft_links SET first_url = ?, site_url = ?, feature_code = ?, crawl_status = ?, "
                    "duplicate_of_id = ?, duplicate_of_table = 'sites' WHERE id = ?",
                    (first_url, first_url, feature_code_1, CRAWL_STATUS_DUPLICATE, dup_id_1, db_id)
                )
                conn.commit()
                duplicate_count += 1
                continue

            # ================= 阶段 2 =================
            final_url = first_url
            second_url = None
            final_feature_code = feature_code_1

            if not is_manual and strategy.get("detailExtract") and strategy["detailExtract"].get("rules"):
                # ★ 核心修复：调用 resolve_detail 进入详情页剥壳
                second_url = resolver.resolve_detail(first_url, strategy, is_mobile)

                # ★ 剥壳失败 = 返回 None，或返回的还是 first_url 本身（说明没真正提取到）
                if not second_url or second_url == first_url:
                    cursor.execute(
                        "UPDATE draft_links SET first_url = ?, site_url = NULL, crawl_status = ?, match_status = 'parse_failed' WHERE id = ?",
                        (first_url, CRAWL_STATUS_PARSE_FAILED, db_id))
                    conn.commit()
                    failed_count += 1
                    continue

                final_url = second_url
                final_feature_code = extract_pure_feature(second_url)

                # ★ 批内去重：同时看 URL 和 特征值
                if second_url in processed_second_urls or (
                        final_feature_code and final_feature_code in processed_second_features):
                    cursor.execute("DELETE FROM draft_links WHERE id = ?", (db_id,))
                    conn.commit()
                    continue
                processed_second_urls.add(second_url)
                if final_feature_code:
                    processed_second_features.add(final_feature_code)

                if _hit_whitelist(page_title, source_site_text, second_url):
                    cursor.execute(
                        "UPDATE draft_links SET first_url = ?, second_url = ?, site_url = ?, crawl_status = ? WHERE id = ?",
                        (first_url, second_url, second_url, CRAWL_STATUS_WHITELIST, db_id))
                    conn.commit()
                    whitelist_skipped += 1
                    continue

                # ★ 黑名单校验传特征值
                if _is_blacklisted(cursor, second_url, final_feature_code, "second"):
                    cursor.execute(
                        "UPDATE draft_links SET first_url = ?, second_url = ?, site_url = ?, crawl_status = ? WHERE id = ?",
                        (first_url, second_url, second_url, CRAWL_STATUS_IGNORED, db_id))
                    conn.commit()
                    blacklist_skipped += 1
                    continue

                dup_id_2 = _find_duplicate_by_stage(cursor, second_url, "second", final_feature_code)

                if dup_id_2:
                    # ★ 1. 识别真实网盘分类（只为了 UI 显示正确）
                    real_platform, _ = _classify_platform(second_url, source_platform)

                    # ★ 2. 极简修复老数据：如果老数据的核心字段是空的，就把新的补进去
                    #    使用 COALESCE 和 NULLIF，意思是：如果老字段是 NULL 或空字符串，就用新值，否则保留老值。
                    cursor.execute(
                        "UPDATE sites SET "
                        "first_url = COALESCE(NULLIF(first_url, ''), ?), "
                        "second_url = COALESCE(NULLIF(second_url, ''), ?), "
                        "site_url = COALESCE(NULLIF(site_url, ''), ?), "
                        "feature_code = COALESCE(NULLIF(feature_code, ''), ?) "
                        "WHERE id = ?",
                        (first_url, second_url, second_url, final_feature_code, dup_id_2)
                    )

                    # ★ 3. 更新草稿状态为已在库，并修正分类，让 UI 不显示错乱
                    cursor.execute(
                        "UPDATE draft_links SET first_url = ?, second_url = ?, site_url = ?, feature_code = ?, crawl_status = ?, "
                        "category = ?, target_platform = ?, "
                        "duplicate_of_id = ?, duplicate_of_table = 'sites' WHERE id = ?",
                        (first_url, second_url, second_url, final_feature_code, CRAWL_STATUS_DUPLICATE,
                         real_platform, real_platform,
                         dup_id_2, db_id)
                    )
                    conn.commit()
                    duplicate_count += 1
                    continue

            # ================= 终态处理 =================
            if not is_manual and _should_block_by_keyword(page_title, body_text, source_keyword):
                cursor.execute(
                    "UPDATE draft_links SET first_url = ?, second_url = ?, site_url = ?, feature_code = ?, crawl_status = ? WHERE id = ?",
                    (first_url, second_url, final_url, final_feature_code, CRAWL_STATUS_UNMATCHED, db_id)
                )
                conn.commit()
                unmatched_count += 1
                continue

            target_platform, domain_matched = _classify_platform(final_url, source_platform)
            if domain_matched == 0:
                relevance_val, relevance_hits_json = _calc_relevance(page_title, body_text, source_site_text,
                                                                     all_signals)
            else:
                relevance_val, relevance_hits_json = 0.0, None
            has_pan = _detect_netdisk(page_title, body_text)

            cursor.execute(
                "UPDATE draft_links SET first_url = ?, second_url = ?, site_url = ?, category = ?, target_platform = ?, "
                "match_status = 'matched', feature_code = ?, crawl_status = ?, "
                "domain_matched = ?, relevance = ?, relevance_hits = ?, has_pan = ? WHERE id = ?",
                (first_url, second_url, final_url, target_platform, target_platform, final_feature_code,
                 CRAWL_STATUS_ORGANIZED, domain_matched, relevance_val, relevance_hits_json, has_pan, db_id)
            )
            conn.commit()
            success_count += 1
            if domain_matched == 1:
                matched_count += 1
            else:
                unknown_count += 1

    finally:
        conn.close()

    # ★ 解析会改状态 / 删批内重复 / 标重复，统一通知一次（UI 只按 count 刷新）
    notify_drafts_changed(total)

    return total, success_count, failed_count, unmatched_count, whitelist_skipped, \
        blacklist_skipped, matched_count, unknown_count, duplicate_count


def write_organized_links():
    return 0


def archive_batch_by_ids(keep_items, drop_ids, blacklist_ids, normalize=True):
    """把草稿归档进 sites / ignored_links（终态写库）。

    normalize=True 时，keep_items 的 site_url 会在写库前做一次离线标准化
    （百度知道等有固定格式的平台）。只改 site_url；first_url / second_url
    保留原始链路，方便追溯。search_result_panel 的“入库”会先问用户，
    用户拒绝时传 normalize=False。
    """
    if not keep_items and not drop_ids and not blacklist_ids:
        return 0, 0, 0

    conn = get_conn()
    try:
        cursor = conn.cursor()
        inserted_count, dropped_count, black_count = 0, 0, 0

        if keep_items:
            for db_id, category in keep_items:
                row = cursor.execute(
                    "SELECT site_url, name, body_text, source_site, feature_code, "
                    "  source_platform, source_keyword, source_url, attr, "
                    "  book_id, book_name, target_platform, fetch_time, batch_id, "
                    "  parent_url, parent_title, is_mobile, first_url, second_url, "
                    "  domain_matched "
                    "FROM draft_links WHERE id = ?", (db_id,)
                ).fetchone()

                if not row: continue

                (url, name, body, source_site, code,
                 plat, kw, src_url, attr,
                 book_id, book_name, target_platform, fetch_time, batch_id,
                 parent_url, parent_title, is_mobile, first_url, second_url,
                 domain_matched) = row  # ★ 增加解包

                # ★ B：book_id 缺失时按书名反查 books 表兜底
                #    覆盖历史脏数据 / 手动拾取 / 表格导入等 book_id 为空的路径
                if not book_id and book_name:
                    b = cursor.execute(
                        "SELECT id FROM books WHERE name = ? LIMIT 1", (book_name,)
                    ).fetchone()
                    if b:
                        book_id = b[0]

                # ★ 归档前离线标准化（百度知道等有固定格式的平台）。
                #   只改 site_url；first_url / second_url 保留原始链路。
                if normalize:
                    fixed_url = canonical_url(url)
                    if fixed_url and fixed_url != url:
                        url = fixed_url
                        code = extract_pure_feature(url) or code

                try:
                    # category 是卡片最终确认值（对外唯一分类）；
                    # target_platform 保留系统判断值，仅作审计，不再决定页面展示。
                    cursor.execute(
                        "INSERT OR IGNORE INTO sites (category, target_platform, site_url, name, original_title, body_text, "
                        "  attr, feature_code, book_id, book_name, "
                        "  source_platform, source_keyword, source_url, fetch_time, "
                        "  batch_id, domain_matched, parent_url, parent_title, is_mobile, first_url, second_url) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",  # ★ 改回 21 个问号
                        (category, target_platform or "", url,
                         source_site or "未知来源", name, body, attr, code, book_id, book_name,
                         plat, kw, src_url, fetch_time, batch_id,
                         int(domain_matched or 0), parent_url, parent_title, is_mobile,
                         first_url, second_url)
                    )
                    if cursor.rowcount > 0:
                        inserted_count += 1
                    # rowcount == 0：已在库，静默跳过（draft 照常删）
                except sqlite3.IntegrityError:
                    pass
                cursor.execute("DELETE FROM draft_links WHERE id = ?", (db_id,))

        if blacklist_ids:
            placeholders = ','.join('?' * len(blacklist_ids))
            # ★ 增加查询 feature_code
            rows = cursor.execute(
                f"SELECT id, site_url, name, first_url, second_url, feature_code FROM draft_links WHERE id IN ({placeholders})",
                blacklist_ids).fetchall()
            for r in rows:
                # ★ 写入 feature_code
                cursor.execute(
                    "INSERT OR IGNORE INTO ignored_links (site_url, title, add_time, first_url, second_url, feature_code) VALUES (?, ?, ?, ?, ?, ?)",
                    (r[1], r[2], datetime.now().strftime("%Y-%m-%d %H:%M:%S"), r[3], r[4], r[5]))
                cursor.execute("DELETE FROM draft_links WHERE id = ?", (r[0],))
                black_count += 1

        if drop_ids:
            placeholders = ','.join('?' * len(drop_ids))
            cursor.execute(f"DELETE FROM draft_links WHERE id IN ({placeholders})", drop_ids)
            dropped_count = cursor.rowcount

        conn.commit()
        # ★ 归档会同时改 sites 和删 draft_links，两种信号都发
        notify_sites_changed(inserted_count)
        notify_drafts_changed(inserted_count + dropped_count + black_count)
        return inserted_count, dropped_count, black_count
    finally:
        conn.close()


def get_draft_site_url(db_id):
    """取草稿的最终链接（优先 site_url，回退 first_url），供 UI 入库前提示用。"""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT COALESCE(NULLIF(site_url, ''), first_url) FROM draft_links WHERE id = ?",
            (db_id,)
        ).fetchone()
        return (row[0] or "") if row else ""
    finally:
        conn.close()


def change_draft_book(db_id, book_name):
    conn = get_conn()
    try:
        cursor = conn.cursor()
        new_book_id = None
        if book_name:
            row = cursor.execute(
                "SELECT id FROM books WHERE name = ? LIMIT 1", (book_name,)
            ).fetchone()
            if row:
                new_book_id = row[0]
        cursor.execute(
            "UPDATE draft_links SET book_name = ?, book_id = ? WHERE id = ?",
            (book_name, new_book_id, db_id)
        )
        conn.commit()
    finally:
        conn.close()


def clear_draft_category(ids):
    if not ids:
        return
    conn = get_conn()
    try:
        placeholders = ','.join('?' * len(ids))
        conn.execute(f"DELETE FROM draft_links WHERE id IN ({placeholders})", ids)
        conn.commit()
    finally:
        conn.close()


def check_drafts_exist():
    conn = get_conn()
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM draft_links WHERE crawl_status IN (?, ?, ?, ?)",
            (CRAWL_STATUS_PENDING, CRAWL_STATUS_UNMATCHED, CRAWL_STATUS_PARSE_FAILED, CRAWL_STATUS_ORGANIZED)
        ).fetchone()[0]
        return count
    finally:
        conn.close()


def clear_all_drafts():
    conn = get_conn()
    try:
        conn.execute(
            "DELETE FROM draft_links WHERE crawl_status IN (?, ?, ?, ?)",
            (CRAWL_STATUS_PENDING, CRAWL_STATUS_UNMATCHED, CRAWL_STATUS_PARSE_FAILED, CRAWL_STATUS_ORGANIZED)
        )
        conn.commit()
        print("[批次] 已彻底清空全库历史草稿（draft_links）。")
    finally:
        conn.close()