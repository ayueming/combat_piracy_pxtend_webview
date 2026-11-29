# picker_web_view.py
"""
此 WebView 不校验 TLS 证书，仅用于预览不可信源站，不得用于登录/支付场景

可复用的 WebView + Picker 组件。

对外只暴露信号；锁、UA 切换、注入逻辑全部内部处理。
"""
import re
from urllib.parse import quote
import json
from PySide6.QtCore import QUrl, QFile, QIODevice, Signal, Qt, QSize
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QProgressBar, QHBoxLayout,
    QLineEdit, QToolButton, QStyle
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineScript

from app_state import app_state
from webview_profile_factory import create_preview_profile
from picker_injector import build_picker_js
from picker_js_bridge import PickerJsBridge


# 页面创建阶段注入，用来接管 window.open / target=_blank
POPUP_GUARD_JS = r"""
(function() {
    if (window.__apt_popup_guard_installed__) return;
    window.__apt_popup_guard_installed__ = true;

    var USER_NAV_DEBOUNCE_MS = 400;   // 用户主动点击：仅防连点
    var lastNavAt = 0;

    function userGestureActive() {
        return !!(navigator.userActivation && navigator.userActivation.isActive);
    }

    function allowUserNav(url) {
        var now = Date.now();
        if (now - lastNavAt < USER_NAV_DEBOUNCE_MS) {
            console.warn('[Picker] 点击过快，防抖:', url);
            return false;
        }
        lastNavAt = now;
        return true;
    }

    // 1) window.open：无手势一律拒；有手势同页跳
    window.open = function(url, name, features) {
        if (!url) return null;
        if (!userGestureActive()) {
            console.warn('[Picker] 拦截无手势 window.open:', url);
            return null;
        }
        if (!allowUserNav(url)) return null;
        window.location.href = url;
        return null;   // ★ 永远不返回 window
    };

    // 2) target=_blank 点击：同页跳 + 防抖
    document.addEventListener('click', function(e) {
        if (!e.isTrusted) return;
        var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
        if (!a) return;
        if ((a.getAttribute('target') || '').toLowerCase() !== '_blank') return;
        var href = a.href;
        if (!href) return;
        e.preventDefault();
        if (allowUserNav(href)) window.location.href = href;
    }, true);
})();
"""


_QWEBCHANNEL_JS_CACHE = None


def _get_qwebchannel_js() -> str:
    """读取并缓存 QWebChannel 客户端脚本（提前注入时内联进文档）。"""
    global _QWEBCHANNEL_JS_CACHE
    if _QWEBCHANNEL_JS_CACHE is None:
        f = QFile(":/qtwebchannel/qwebchannel.js")
        if f.open(QIODevice.ReadOnly):
            _QWEBCHANNEL_JS_CACHE = bytes(f.readAll()).decode("utf-8")
            f.close()
        else:
            _QWEBCHANNEL_JS_CACHE = ""
    return _QWEBCHANNEL_JS_CACHE


def _build_early_picker_source(ctx: dict) -> str:
    """DocumentCreation 阶段执行：环境就绪（webChannel + body）即挂载面板。"""
    qwc = _get_qwebchannel_js()
    picker_js = build_picker_js(ctx)
    boot = """
(function () {
    var tries = 0;
    function ready() {
        // ★ 只等 body：面板不再依赖 QWebChannel 握手，桥接由面板自己异步重试
        return !!document.body && !!window.__apt_mount_picker__;
    }
    function boot() {
        if (window.__webview_picker_injected) return;
        if (!ready()) {
            // 最多等 10 秒（200 × 50ms），超时交给 loadFinished 兜底
            if (tries++ < 200) { setTimeout(boot, 50); }
            return;
        }
        try {
            window.__apt_mount_picker__();
        } catch (e) {
            console.warn('[Picker] 提前注入异常，等待 loadFinished 兜底', e);
        }
    }
    document.addEventListener('DOMContentLoaded', boot, { once: true });
    boot();
})();
"""
    return "\n".join([
        qwc,
        "window.__apt_mount_picker__ = function () {" + picker_js + "};",
        boot,
    ])


class SafeWebPage(QWebEnginePage):
    def createWindow(self, _type):
        print("🛡️ [WebEngine] 兜底拦截一个新的弹窗请求（已被页面层守卫覆盖）")
        return None

    def javaScriptAlert(self, securityOrigin, msg):
        pass

    def javaScriptConfirm(self, securityOrigin, msg):
        return False

    def javaScriptPrompt(self, securityOrigin, msg, defaultValue):
        return (False, "")

    def certificateError(self, error):
        return True  # ★ 接受所有证书，保证盗文站可预览（业务必需）


class PickerWebView(QWidget):
    picked = Signal(dict)
    saved_page = Signal(dict)  # ★ 与 bridge 保持一致
    batch_saved = Signal(str)
    ua_switched = Signal(int)

    def __init__(self, parent,
                 context_provider,
                 lock_mode="previewing",
                 allow_change_book=True,
                 allow_change_category=True,
                 initial_is_mobile=0):
        super().__init__(parent)
        self._context_provider = context_provider
        self._lock_mode = lock_mode
        self._allow_change_book = allow_change_book
        self._allow_change_category = allow_change_category
        self._is_mobile = int(bool(initial_is_mobile))
        self._locked = False
        # ★ 清理阶段（about:blank）屏蔽进度条，防止闪一下
        self._suppress_loading = False

        # ★ 来源上下文：宿主只声明「我预览的是哪条记录」，回写由 picker 统一处理
        #   parent_kind: "draft"（搜索草稿卡片）/ "sites"（已入库链接）
        self._parent_context = {}
        # ★ 写入策略：confirm=只写草稿等用户确认；auto=解析成功后直接归档进 sites
        self._write_policy = "confirm"

        # ★ 内部抢锁
        if lock_mode and app_state.check_and_lock(lock_mode):
            self._locked = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # ★ 顶部 3px 进度条：始终占位，值 0 时背景透明视觉不可见
        self._progress_bar = QProgressBar()
        self._progress_bar.setFixedHeight(3)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setStyleSheet("""
            QProgressBar { background: transparent; border: none; }
            QProgressBar::chunk { background: #1f6feb; }
        """)
        layout.addWidget(self._progress_bar)

        # ★★★ 修复点：必须先实例化 web_view，导航栏里才能 connect 它的槽函数 ★★★
        self.web_view = QWebEngineView()
        self._setup_profile()

        # ★ 新增：地址栏导航条（必须放在 web_view 创建之后）
        self._setup_nav_bar(layout)

        layout.addWidget(self.web_view)

        self.channel = QWebChannel(self)
        # ★ 关键：桥也走 _build_picker_ctx，这样 set_parent_context / write_policy
        #   才能真正作用到保存链路（否则只影响 JS 面板，保存时拿不到 parent_*）
        self.bridge = PickerJsBridge(self._build_picker_ctx, self)
        self.channel.registerObject("pyBridge", self.bridge)
        self.web_view.page().setWebChannel(self.channel)
        self._install_popup_guard()

        self.bridge.picked.connect(self.picked.emit)
        self.bridge.saved_page.connect(self.saved_page.emit)
        self.bridge.batch_saved.connect(self.batch_saved.emit)
        self.bridge.ua_switched.connect(self._on_ua_switched)

        # ★ 加载进度信号
        self.web_view.loadStarted.connect(self._on_load_started)
        self.web_view.loadProgress.connect(self._on_load_progress)
        self.web_view.loadFinished.connect(self._on_load_finished)

        self.web_view.renderProcessTerminated.connect(
            lambda status, code: (
                self._progress_bar.setValue(0),
                print(f"❌ [Picker] 渲染进程死了: status={status}, code={code}")
            )
        )
        self.web_view.loadStarted.connect(
            lambda: print(f"▶️ [Picker] 开始加载网页...")
        )

        # ★ 地址栏与 WebView 状态同步
        self.web_view.urlChanged.connect(self._on_url_changed)
        self.web_view.loadFinished.connect(self._update_back_button_state)

    # ---------- 新增：构建顶部导航栏 ----------
    def _setup_nav_bar(self, parent_layout):
        nav_widget = QWidget()
        nav_widget.setFixedHeight(40)
        nav_widget.setStyleSheet("background-color: #f6f8fa; border-bottom: 1px solid #eaeef2;")
        nav_layout = QHBoxLayout(nav_widget)
        nav_layout.setContentsMargins(10, 5, 10, 5)
        nav_layout.setSpacing(8)

        # 后退按钮
        self.btn_back = QToolButton()
        self.btn_back.setIcon(self.style().standardIcon(QStyle.SP_ArrowBack))
        self.btn_back.setToolTip("后退")
        self.btn_back.setEnabled(False)
        self.btn_back.setCursor(Qt.PointingHandCursor)
        self.btn_back.setStyleSheet(
            "QToolButton { border: none; background: transparent; padding: 4px; } QToolButton:hover { background: #e1e4e8; border-radius: 4px; } QToolButton:disabled { opacity: 0.3; }")
        self.btn_back.clicked.connect(self.web_view.back)

        # 刷新按钮
        self.btn_refresh = QToolButton()
        self.btn_refresh.setIcon(self.style().standardIcon(QStyle.SP_BrowserReload))
        self.btn_refresh.setToolTip("刷新")
        self.btn_refresh.setCursor(Qt.PointingHandCursor)
        self.btn_refresh.setStyleSheet(
            "QToolButton { border: none; background: transparent; padding: 4px; } QToolButton:hover { background: #e1e4e8; border-radius: 4px; }")
        self.btn_refresh.clicked.connect(self.web_view.reload)

        # 地址栏 / 搜索框
        self.address_bar = QLineEdit()
        self.address_bar.setPlaceholderText("搜索或输入网址...")
        self.address_bar.setClearButtonEnabled(True)
        # 添加搜索图标
        search_action = self.address_bar.addAction(
            self.style().standardIcon(QStyle.SP_FileDialogContentsView),
            QLineEdit.LeadingPosition
        )

        # 模仿图片中的圆角蓝框样式
        self.address_bar.setStyleSheet("""
            QLineEdit {
                border: 1px solid #d0d7de;
                border-radius: 14px;
                padding: 4px 10px;
                background: white;
                font-size: 13px;
                color: #24292f;
            }
            QLineEdit:focus {
                border: 2px solid #1f6feb; /* 聚焦时蓝色边框 */
                padding: 3px 9px;          /* 调整内边距防止文字跳动 */
            }
        """)
        self.address_bar.returnPressed.connect(self._on_address_entered)

        nav_layout.addWidget(self.btn_back)
        nav_layout.addWidget(self.btn_refresh)
        nav_layout.addWidget(self.address_bar)

        parent_layout.addWidget(nav_widget)

    _BAIDU_SEARCH_URL = "https://www.baidu.com/s?ie=utf-8&wd={}"

    def _looks_like_url(self, text: str) -> bool:
        """判断用户输入是否更像一个网址，而不是搜索词。"""
        text = text.strip()
        if not text:
            return False
        # 有显式协议，直接当 URL
        if re.match(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://', text):
            return True
        # 含空白/中文，肯定是搜索词
        if " " in text or "\t" in text:
            return False
        if re.search(r'[\u4e00-\u9fff]', text):
            return False

        # 取出 host 部分（去掉路径 / 查询 / 端口）
        host = re.split(r'[/?#]', text, maxsplit=1)[0]
        if host.startswith("localhost"):
            return True
        if ":" in host:
            host = host.rsplit(":", 1)[0]

        # IP 直连
        if re.fullmatch(r'\d{1,3}(?:\.\d{1,3}){3}', host):
            return True

        # 域名：含点 且 TLD 是 ≥2 位字母
        if "." in host and re.search(r'\.[a-zA-Z]{2,}$', host):
            return True

        return False

    def _search_on_baidu(self, keyword: str):
        keyword = keyword.strip()
        if not keyword:
            return
        url = self._BAIDU_SEARCH_URL.format(quote(keyword, encoding="utf-8"))
        print(f"🔍 [Picker] 百度搜索: {keyword} -> {url}")
        self.load_url(url)

    def _on_address_entered(self):
        """地址栏按下回车：像网址就打开，否则用百度搜索。"""
        text = self.address_bar.text().strip()
        if not text:
            return
        if self._looks_like_url(text):
            self.load_url(text)
        else:
            self._search_on_baidu(text)
        self.web_view.setFocus()

    def _on_url_changed(self, qurl: QUrl):
        """网址变化时更新地址栏"""
        if not self.address_bar.hasFocus():
            self.address_bar.setText(qurl.toString())

    def _update_back_button_state(self, ok):
        """更新后退按钮的可用状态"""
        if hasattr(self, "web_view") and hasattr(self, "btn_back"):
            self.btn_back.setEnabled(self.web_view.history().canGoBack())

    # ---------- 对外：锁状态 ----------
    def is_locked_by_us(self) -> bool:
        if not self._lock_mode:
            return True
        return self._locked

    def release_lock(self):
        if self._locked:
            app_state.set_mode("idle")
            self._locked = False

    # ---------- 对外：上下文 / 写入策略 ----------
    def set_parent_context(self, parent_kind=None, parent_id=None,
                           parent_url="", parent_title=""):
        """声明当前预览的来源记录，拾取时自动回写它的「已拾取」状态。

        parent_kind: "draft" → 更新 draft_links.picker_status
                     "sites" → 更新 sites.picker_status
        """
        self._parent_context = {
            "parent_kind": parent_kind or "",
            "parent_id": parent_id,
            "parent_url": (parent_url or "").strip(),
            "parent_title": (parent_title or "").strip(),
        }
        # ★ 明确写进 ctx：page_search 复用窗口时直接改 web_view.load，也要带上最新来源
        self._push_ctx_to_page()

    def set_write_policy(self, policy):
        """confirm=只写草稿等用户确认（focus / 论坛）；auto=解析成功直接归档（站点抓取）。"""
        self._write_policy = "auto" if str(policy).lower() == "auto" else "confirm"

    def _build_picker_ctx(self):
        ctx = dict(self._context_provider() or {})
        # 宿主既可以在 context_provider 里直接给 parent_*，也可以用 set_parent_context 覆盖
        for k, v in (self._parent_context or {}).items():
            if v not in (None, ""):
                ctx[k] = v
        ctx["allow_change_book"] = self._allow_change_book
        ctx["allow_change_category"] = self._allow_change_category
        ctx["is_mobile"] = self._is_mobile
        ctx["write_policy"] = self._write_policy
        return ctx

    def _push_ctx_to_page(self):
        """窗口已加载过时，直接把最新上下文推给已注入的面板（避免重复 load）。"""
        try:
            payload = json.dumps(self._build_picker_ctx(), ensure_ascii=False)
            self.web_view.page().runJavaScript(
                "if (window.__webview_picker_injected && window.__apt_refresh_ctx__) {"
                f"  window.__apt_refresh_ctx__({payload});"
                "}"
            )
        except Exception as e:
            print(f"[Picker] 刷新上下文失败（忽略）: {e}")

    # ---------- 对外：操作 ----------
    def load_url(self, url: str):
        url = (url or "").strip()
        if not url:
            return

        # ★ 使用 QUrl.fromUserInput 让 Qt 自动智能推断协议
        qurl = QUrl.fromUserInput(url)

        if not qurl.isValid() or qurl.isEmpty():
            print(f"❌ [Picker] 无效的 URL，拒绝加载: {url}")
            return

        # ★ 提前注入：文档一创建就带上面板，不等图片/广告加载完
        self._install_early_picker_script()

        print(f"🌐 [Picker] 正在加载: {qurl.toString()}")
        self.web_view.load(qurl)

    def trigger_picking(self, enter: bool = True):
        """供 Qt 宿主窗口在 WebView 失焦时转发 Alt，进入/退出拾取。"""
        if not getattr(self, "web_view", None):
            return
        page = self.web_view.page()
        if not page:
            return
        fn = "__apt_enter_picking__" if enter else "__apt_exit_picking__"
        page.runJavaScript(f"window.{fn} && window.{fn}();")

    def set_mobile_mode(self, is_mobile: int):
        target = int(bool(is_mobile))
        if target == self._is_mobile:
            return
        self._is_mobile = target
        page = self.web_view.page()
        if page and page.profile():
            from app_data.mobile_consts import MOBILE_UA, DESKTOP_UA
            page.profile().setHttpUserAgent(MOBILE_UA if target else DESKTOP_UA)

    # ---------- 内部：加载进度 ----------
    def _on_load_started(self):
        if self._suppress_loading:
            return
        self._progress_bar.setValue(0)

    def _on_load_progress(self, p: int):
        if self._suppress_loading:
            return
        self._progress_bar.setValue(p)

    # ---------- 内部 ----------
    def _install_popup_guard(self):
        """在每个新文档创建时注入弹窗守卫（window.open / target=_blank）。"""
        script = QWebEngineScript()
        script.setName("picker_popup_guard")
        script.setInjectionPoint(QWebEngineScript.DocumentCreation)
        script.setWorldId(QWebEngineScript.MainWorld)
        script.setRunsOnSubFrames(True)
        script.setSourceCode(POPUP_GUARD_JS)
        self.page.scripts().insert(script)

    def _install_early_picker_script(self):
        """★ 提前注入：文档创建阶段就装好面板挂载器。

        盗文站的小广告/统计脚本经常把 load 拖到几十秒，原来的 loadFinished
        注入要等「整页加载完」面板才出现。这里改为：
          - DocumentCreation 注入 qwebchannel + 面板代码；
          - 脚本自己轮询等待 qt.webChannelTransport 与 document.body；
          - body 一就绪（DOMContentLoaded 前后）立即挂载，不等图片/广告。
        """
        try:
            ctx = self._build_picker_ctx()
            source = _build_early_picker_source(ctx)
            collection = self.page.scripts()
            old = None
            try:
                old = collection.find("picker_early")
            except Exception:
                old = None
            if old is not None:
                collection.remove(old)
            script = QWebEngineScript()
            script.setName("picker_early")
            script.setInjectionPoint(QWebEngineScript.DocumentCreation)
            script.setWorldId(QWebEngineScript.MainWorld)
            script.setRunsOnSubFrames(False)   # 只挂主框架，避免 iframe 里重复出面板
            script.setSourceCode(source)
            collection.insert(script)
        except Exception as e:
            print(f"⚠️ [Picker] 提前注入失败（回退 loadFinished 注入）: {e}")

    def _setup_profile(self):
        self.profile = create_preview_profile(self.web_view, self._is_mobile)
        # ★ 直接把原来的 QWebEnginePage 替换为 SafeWebPage，并传入 profile
        self.page = SafeWebPage(self.profile, self.web_view)
        self.web_view.setPage(self.page)

    def _on_ua_switched(self, mode):
        self.set_mobile_mode(mode)
        self.ua_switched.emit(mode)
        self.web_view.reload()

    def _on_load_finished(self, ok):
        # ★ 结束归零（进度条始终占位，视觉上即隐藏）
        self._progress_bar.setValue(0)

        # 同步一下后退按钮状态
        self._update_back_button_state(ok)

        if not ok:
            return
        # ★ 兜底注入：DocumentCreation 脚本若因环境未就绪没挂上，这里再补一次。
        #   build_picker_js 内部有 __webview_picker_injected 幂等保护，重复调用无副作用。
        js_channel = _get_qwebchannel_js()
        if not js_channel:
            print("❌ [Picker] 无法加载 qwebchannel.js")
            return
        self.web_view.page().runJavaScript(js_channel)
        self.web_view.page().runJavaScript(build_picker_js(self._build_picker_ctx()))

    def closeEvent(self, e):
        self.release_lock()
        self.destroy_picker()
        super().closeEvent(e)

    def destroy_picker(self):
        """安全停止 WebView 加载，防止后台网络线程崩溃"""
        # ★ 屏蔽清理阶段 about:blank 触发的进度条闪动
        self._suppress_loading = True
        try:
            if hasattr(self, "channel") and self.channel and hasattr(self, "bridge"):
                self.channel.deregisterObject(self.bridge)

            if hasattr(self, "web_view") and self.web_view:
                # ★ 先摘掉提前注入脚本：否则切到 about:blank 时会在空白页上再挂一次面板
                try:
                    collection = self.web_view.page().scripts()
                    old = collection.find("picker_early")
                    if old is not None:
                        collection.remove(old)
                except Exception:
                    pass
                self.web_view.stop()
                self.web_view.setUrl(QUrl("about:blank"))
                # ★ 绝对不要在这里写 self.web_view.deleteLater()
                # 交由 Qt 的 C++ 父子树自动安全回收
        except Exception as e:
            print(f"[Picker] 销毁 WebView 失败: {e}")