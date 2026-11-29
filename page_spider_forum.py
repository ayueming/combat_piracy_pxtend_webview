# page_spider_forum.py
"""待抓取页面 —— 论坛/网盘 Tab。

现在与「盗文网站」页共用 spider_base.SpiderBasePage 骨架：
  左：预览面板（双击中列任意行 → 在此预览）
  右上：可预览链接列表（sites 表里 MODULE_FORUM ∪ MODULE_PANSITE 分类）
  右下：拾取结果面板（全库 manual 草稿，复用 CardListWidget + DataCard）

差异只在配置：没有抓取按钮、没有勾选列、列表过滤条件不同。
"""
from app_data.complaint_platform_consts import (
    PLATFORM_CONFIG, MODULE_FORUM, MODULE_PANSITE,
)
from db_config import get_conn
from url_mobile_utils import resolve_is_mobile

from spider_base import SpiderBasePage


# ============ 模块 → 分类映射 ============
FORUM_PANSITE_CATEGORIES = [
    display_name
    for sub_list in PLATFORM_CONFIG.values()
    for display_name, _p, m_code, _w, _a in sub_list
    if m_code in (MODULE_FORUM, MODULE_PANSITE)
]


class SpiderForumPage(SpiderBasePage):
    MODULE_CATEGORIES = FORUM_PANSITE_CATEGORIES
    TOOLBAR_LABEL = "可预览链接"
    BATCH_ID = "SPIDER_FORUM_PICK"
    SHOW_PICKED_PANEL = True
    PLACEHOLDER_TEXT = "双击链接，预览网页，拾取链接"

    TABLE_COLUMNS = [
        ("book", "关联作品", None),
        ("category", "分类", None),
        ("url", "页面链接", None),
        ("name", "名称", None),
        ("attr", "属性", None),
    ]

    # 论坛页没有下拉筛选、没有动作按钮
    def filter_options(self):
        return []

    def action_text(self):
        return ""

    def fetch_rows(self, filter_value=None):
        if not self.MODULE_CATEGORIES:
            return []

        ph = ",".join("?" * len(self.MODULE_CATEGORIES))
        conn = get_conn()
        try:
            rows = conn.execute(
                f"""SELECT s.id,
                           COALESCE(b.name, s.book_name) AS real_book_name,
                           s.category, s.site_url, s.name, s.attr, s.is_mobile
                    FROM sites s
                    LEFT JOIN books b ON s.book_id = b.id
                    WHERE COALESCE(s.category, '') IN ({ph})
                      AND (s.complaint_time IS NULL OR s.complaint_time = '')
                      AND (s.resource_status IS NULL OR s.resource_status = '')
                      AND (s.picker_status IS NULL OR s.picker_status = '' OR s.picker_status = '未拾取')
                    ORDER BY s.id DESC""",
                list(self.MODULE_CATEGORIES),
            ).fetchall()
        finally:
            conn.close()

        out = []
        for i, (db_id, book_name, cat, url, name, attr, is_mobile) in enumerate(rows):
            final_mobile = resolve_is_mobile(is_mobile, url)
            out.append({
                "seq": i + 1,
                "book_name": book_name or "未关联",
                "category": cat or "未分类",
                "url": url or "",
                "name": name or "",
                "attr": attr or "",
                "payload": {
                    "id": db_id,
                    "book_name": book_name if book_name and book_name != "未关联" else "",
                    "category": cat or "其他",
                    "url": url or "",
                    "is_mobile": final_mobile,
                },
            })
        return out
