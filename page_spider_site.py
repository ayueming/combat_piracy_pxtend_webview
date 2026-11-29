# page_spider_site.py
# ================================================================
# 待抓取页（盗文网站）—— 数据来源说明
# ----------------------------------------------------------------
# 本页显示的 sites 数据 = category 属于 MODULE_SEARCH 的记录：
#   当前 = "百度搜索" / "夸克搜索" / "uc搜索"
#
# 其他 module 不进入本页：
#   - MODULE_NETDISK：网盘链接，无需抓章节
#   - MODULE_FORUM  ：论坛 tab 处理
#   - MODULE_PANSITE：有内部搜索逻辑
#   - MODULE_OTHER  ：垃圾/兜底，有意不兜底
#
# 布局（与论坛页共用 spider_base.SpiderBasePage）：
#   左：预览面板（内嵌 picker，双击表格链接即可预览/拾取）
#   右上：工具栏（文字 + 筛选下拉 + 抓取按钮）+ 可预览链接表
#   右下：拾取结果面板
# 抓取结果不再挤在本页下方，而是弹出一个结果窗口（CrawlResultDialog）。
# ================================================================
import sqlite3
import threading

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QHeaderView, QAbstractItemView, QMessageBox,
    QSizePolicy,
)

from app_data.complaint_platform_consts import PLATFORM_CONFIG, MODULE_SEARCH
from app_data.crawl_status_consts import CRAWL_STATUS_DONE  # noqa: F401  （保留常量名供外部引用）

from data_signals import notify_sites_changed
from db_config import get_conn
from feature_extractor import extract_pure_feature
from license_manager import license_mgr
from spider_base import SpiderBasePage
from spider_crawler import crawl_sites
from url_mobile_utils import resolve_is_mobile

from ui_components import CenteredCheckBoxDelegate
from ui_styles import ROW_SELECTED_BG, TABLE_HEADER_BASE


CRAWL_STATUS_FETCHED = "已抓取"

SEARCH_MODULE_CATEGORIES = [
    display_name
    for sub_list in PLATFORM_CONFIG.values()
    for display_name, _p, m_code, _w, _a in sub_list
    if m_code == MODULE_SEARCH
]


# ================================================================
# 抓取结果窗口：原来的「提取结果」整块搬到这里
# ================================================================
class CrawlResultDialog(QDialog):
    """一次抓取的结果窗口：勾选 / 删除 / 写入 / 放弃。"""

    COLUMNS = ["勾选", "关联作品", "提取到的链接", "分类", "名称(可修改)", "属性(可修改)"]

    def __init__(self, parent, results, stats=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle("抓取结果")
        self.resize(1100, 700)
        self._results = list(results or [])
        self._stats = list(stats or [])
        self._saved_count = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        tip = QLabel(self._build_summary())
        tip.setStyleSheet("QLabel { color: #374151; font-size: 13px; border: none; }")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        self.table = QTableWidget()
        self.table.setColumnCount(len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        header.setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 45)
        self.table.setItemDelegateForColumn(0, CenteredCheckBoxDelegate(self.table))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.SelectedClicked)
        self.table.verticalHeader().setFixedWidth(35)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.setShowGrid(True)
        self.table.setStyleSheet(
            f"""
            QTableWidget {{ border: 1px solid #E9ECEF; background-color: #FFFFFF; }}
            QTableWidget::item:selected {{ background-color: {ROW_SELECTED_BG}; color: #333; }}
            """
            + TABLE_HEADER_BASE
        )
        self.table.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        layout.addWidget(self.table, 1)

        # 底部按钮：删除 / 写入 / 放弃
        btn_bar = QHBoxLayout()
        btn_bar.addStretch()

        self.btn_delete = QPushButton("删除")
        self.btn_delete.setStyleSheet(
            "QPushButton { background: #FEF2F2; color: #DC2626; border: 1px solid #FECACA; "
            "padding: 7px 18px; border-radius: 4px; font-weight: bold; } "
            "QPushButton:hover { background: #FEE2E2; }")
        self.btn_delete.clicked.connect(self.delete_checked)

        self.btn_save = QPushButton("写入")
        self.btn_save.setStyleSheet(
            "QPushButton { background: #10B981; color: white; padding: 7px 22px; "
            "border-radius: 4px; font-weight: bold; border: none; } "
            "QPushButton:hover { background: #059669; } "
            "QPushButton:disabled { background: #9CA3AF; }")
        self.btn_save.clicked.connect(self.save_checked)

        self.btn_cancel = QPushButton("放弃")
        self.btn_cancel.setStyleSheet(
            "QPushButton { background: #F3F4F6; color: #374151; border: 1px solid #D1D5DB; "
            "padding: 7px 18px; border-radius: 4px; } "
            "QPushButton:hover { background: #E5E7EB; }")
        self.btn_cancel.clicked.connect(self.reject)

        btn_bar.addWidget(self.btn_delete)
        btn_bar.addWidget(self.btn_save)
        btn_bar.addWidget(self.btn_cancel)
        layout.addLayout(btn_bar)

        self._fill_table()

    # ---------- 摘要 ----------
    def _build_summary(self):
        if not self._stats:
            return "抓取完成。"
        ok = sum(1 for s in self._stats if s[4] == "ok")
        fail = len(self._stats) - ok
        detail = "；".join(
            f"{s[0]}·{s[1]}：{('成功 ' + str(s[3]) + ' 条') if s[4] == 'ok' else '失败'}"
            for s in self._stats
        )
        return (f"抓取完成：{ok} 个站点成功、{fail} 个失败。"
                f"本次共提取 {len(self._results)} 条链接。\n{detail}")

    # ---------- 表格 ----------
    def _fill_table(self):
        self.table.setRowCount(0)
        for i, r in enumerate(self._results):
            self.table.insertRow(i)
            payload = {
                "url": r.get("url", ""),
                "cat": r.get("category", ""),
                "book_name": r.get("book_name", ""),
                "source_id": r.get("source_id"),
                "is_mobile": int(bool(r.get("is_mobile", 0))),
            }
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Checked)
            chk.setData(Qt.UserRole, payload)
            self.table.setItem(i, 0, chk)

            self.table.setItem(i, 1, self._ro(r.get("book_name") or "未关联"))
            self.table.setItem(i, 2, self._ro(r.get("url") or ""))
            self.table.setItem(i, 3, self._ro(r.get("category") or ""))
            # 名称 / 属性 允许修改（与旧版一致）
            self.table.setItem(i, 4, QTableWidgetItem(r.get("title") or ""))
            self.table.setItem(i, 5, QTableWidgetItem(r.get("attr") or ""))

    @staticmethod
    def _ro(text):
        item = QTableWidgetItem(str(text))
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        return item

    # ---------- 选择联动 ----------
    def _on_selection_changed(self, selected, deselected):
        selected_rows = {idx.row() for idx in selected.indexes()}
        deselected_rows = {idx.row() for idx in deselected.indexes()} - selected_rows
        self.table.blockSignals(True)
        try:
            for r in deselected_rows:
                item = self.table.item(r, 0)
                if item:
                    item.setCheckState(Qt.Unchecked)
            for r in selected_rows:
                item = self.table.item(r, 0)
                if item:
                    item.setCheckState(Qt.Checked)
        finally:
            self.table.blockSignals(False)
        self.table.viewport().update()

    def _checked_rows(self):
        rows = []
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            if item and item.checkState() == Qt.Checked:
                rows.append(r)
        return rows

    def _target_rows(self):
        """删除时优先用勾选行；没勾选就用当前选中的行。"""
        rows = self._checked_rows()
        if rows:
            return rows
        sel = self.table.selectionModel()
        if sel:
            rows = sorted({idx.row() for idx in sel.selectedRows()})
        return rows

    # ---------- 删除 ----------
    def delete_checked(self):
        rows = self._target_rows()
        if not rows:
            QMessageBox.warning(self, "提示", "请先勾选要删除的行。")
            return
        for r in sorted(rows, reverse=True):
            self.table.removeRow(r)

    # ---------- 写入 ----------
    def save_checked(self):
        if license_mgr.is_expired:
            QMessageBox.warning(self, "功能受限", "您的会员已过期，无法将抓取结果保存到库中。")
            return

        rows = self._checked_rows()
        if not rows:
            QMessageBox.warning(self, "提示", "没有勾选任何有效数据！")
            return

        conn = get_conn()
        cursor = conn.cursor()
        saved_count = 0
        duplicate_count = 0
        source_ids_to_mark = set()
        try:
            for r in rows:
                chk = self.table.item(r, 0)
                payload = (chk.data(Qt.UserRole) if chk else None) or {}
                url = payload.get("url") or ""
                if not url:
                    continue
                cat = payload.get("cat") or "其他"
                book_name = payload.get("book_name") or ""
                source_id = payload.get("source_id")
                is_mobile = payload.get("is_mobile", 0)
                name = self.table.item(r, 4).text().strip() if self.table.item(r, 4) else ""
                attr = self.table.item(r, 5).text().strip() if self.table.item(r, 5) else ""

                if source_id:
                    source_ids_to_mark.add(source_id)

                book_id = None
                if book_name:
                    res = cursor.execute(
                        "SELECT id FROM books WHERE name=?", (book_name,)).fetchone()
                    if res:
                        book_id = res[0]

                code = extract_pure_feature(url)
                if cursor.execute(
                        "SELECT id FROM sites WHERE feature_code=?", (code,)).fetchone():
                    duplicate_count += 1
                    continue

                try:
                    cursor.execute(
                        '''INSERT INTO sites
                           (category, target_platform, site_url, feature_code, book_id, book_name,
                            name, attr, crawl_status, is_mobile)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                        (cat, cat, url, code, book_id, book_name,
                         name, attr, CRAWL_STATUS_FETCHED, is_mobile))
                    saved_count += 1
                except sqlite3.IntegrityError:
                    duplicate_count += 1

            for s_id in source_ids_to_mark:
                cursor.execute(
                    "UPDATE sites SET crawl_status=? WHERE id=?", (CRAWL_STATUS_FETCHED, s_id))

            conn.commit()
        finally:
            conn.close()

        self._saved_count = saved_count
        # ★ 写库层统一广播：本页链接表 / 其他面板都会刷新
        if saved_count or source_ids_to_mark:
            notify_sites_changed(saved_count)

        QMessageBox.information(
            self, "保存成功",
            f"已向库中新增 {saved_count} 条记录！\n跳过重复 {duplicate_count} 条。")

        self.accept()

    # ---------- 关闭 ----------
    def reject(self):
        # 「放弃」= 不写入直接关闭；已删除的行不会恢复
        super().reject()


# ================================================================
# 抓取页（盗文网站）
# ================================================================
class SpiderPage(SpiderBasePage):
    MODULE_CATEGORIES = SEARCH_MODULE_CATEGORIES
    TOOLBAR_LABEL = "可预览链接"
    BATCH_ID = "SPIDER_PICK"
    SHOW_PICKED_PANEL = True
    PLACEHOLDER_TEXT = "双击下方链接，预览网页并拾取"

    # ★ 抓取在后台线程跑，UI 只通过信号收进度/结果，避免卡死
    crawl_progress = Signal(str)
    crawl_done = Signal(object)

    TABLE_COLUMNS = [
        ("check", "勾选", 45),
        ("book", "关联作品", None),
        ("category", "分类", None),
        ("url", "页面链接", None),
        ("name", "名称", None),
        ("attr", "属性", None),
    ]

    def __init__(self, main_window):
        self._crawl_running = False
        super().__init__(main_window)
        self.crawl_progress.connect(self._on_crawl_progress)
        self.crawl_done.connect(self._on_crawl_done)

    # ---------- 工具栏 ----------
    def action_text(self):
        return "🔗 开始抓取/提取"

    def filter_options(self):
        # ★ 只保留三种：未抓取 / 已抓取 / 全部（默认未抓取）
        return [("未抓取", "pending"), ("已抓取", "done"), ("全部", "all")]

    def default_filter_index(self):
        return 0

    # ---------- 数据 ----------
    def fetch_rows(self, filter_value):
        if not self.MODULE_CATEGORIES:
            return []

        placeholders = ",".join("?" * len(self.MODULE_CATEGORIES))
        # ★ 只显示「未投诉」的链接（complaint_time 为空）
        sql = f"""SELECT s.id,
                         COALESCE(b.name, s.book_name) AS real_book_name,
                         s.category,
                         s.site_url,
                         s.name,
                         s.attr,
                         s.is_mobile
                  FROM sites s
                  LEFT JOIN books b ON s.book_id = b.id
                  WHERE COALESCE(s.category, '') IN ({placeholders})
                    AND (s.complaint_time IS NULL OR s.complaint_time = '')"""
        params = list(self.MODULE_CATEGORIES)

        if filter_value == "done":
            sql += " AND s.crawl_status = ?"
            params.append(CRAWL_STATUS_FETCHED)
        elif filter_value == "pending":
            sql += " AND (s.crawl_status IS NULL OR s.crawl_status = '' OR s.crawl_status <> ?)"
            params.append(CRAWL_STATUS_FETCHED)

        sql += " ORDER BY s.id DESC"

        conn = get_conn()
        try:
            records = conn.execute(sql, params).fetchall()
        finally:
            conn.close()

        rows = []
        for i, (db_id, book_name, cat, url, name, attr, is_mobile) in enumerate(records):
            final_mobile = resolve_is_mobile(is_mobile, url)
            rows.append({
                "seq": i + 1,
                "checked": False,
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
                    "name": name or "",
                    "attr": attr or "",
                    "is_mobile": final_mobile,
                },
            })
        return rows

    # ---------- 抓取动作 ----------
    def on_action(self, rows):
        if self._crawl_running:
            return
        self._crawl_running = True
        self.action_btn.setText("抓取中...")
        self.action_btn.setEnabled(False)

        rows_to_crawl = []
        for p in rows:
            rows_to_crawl.append((
                p.get("id"), p.get("book_name") or "", p.get("category") or "其他",
                p.get("url") or "", p.get("name") or "", p.get("attr") or "",
                p.get("is_mobile") or 0,
            ))

        # ★ 后台线程跑抓取：crawl_sites 内部再投递到浏览器线程，UI 全程不阻塞
        t = threading.Thread(target=self._crawl_worker, args=(rows_to_crawl,), daemon=True)
        t.start()

    def _crawl_worker(self, rows_to_crawl):
        result = None
        try:
            result = crawl_sites(
                rows_to_crawl,
                on_progress=lambda text: self.crawl_progress.emit(str(text)),
            )
        except Exception as e:
            print(f"[SpiderSite] 抓取异常: {e}")
        finally:
            self.crawl_done.emit(result)

    def _on_crawl_progress(self, text):
        try:
            self.action_btn.setText(text)
        except RuntimeError:
            pass

    def _on_crawl_done(self, result):
        self._crawl_running = False
        self.action_btn.setText(self.action_text())
        self.action_btn.setEnabled(not license_mgr.is_expired)

        if not result:
            QMessageBox.warning(self, "未抓取到内容", "所有网页均未加载成功。")
            return

        _total_chapters, _total_intros, _failed, results, stats = result

        if not results:
            msg = "抓取完成，但没有提取到有效链接。\n\n"
            for b_name, cat, _dom, n, status in stats:
                msg += f"《{b_name}》- [{cat}]：{'失败' if status == 'failed' else f'成功 {n} 条'}\n"
            QMessageBox.information(self, "抓取结果", msg)
            return

        dlg = CrawlResultDialog(self, results, stats)
        dlg.exec()

        # 写入成功后刷新本页列表（信号已触发，这里再兜一次）
        self.refresh_links()


# 兼容旧导入名
SpiderSitePage = SpiderPage
