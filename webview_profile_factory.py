# webview_profile_factory.py
import os

from PySide6.QtWebEngineCore import (
    QWebEngineProfile, QWebEngineScript, QWebEngineUrlRequestInterceptor
)

from app_paths import get_user_dir
from db_config import get_current_user
from app_data.mobile_consts import DESKTOP_UA, MOBILE_UA
from app_data.preview_resource_rules import (
    AD_HOST_SUFFIXES, is_ad_host, get_extra_block_file_path
)

# =========================================================
# 全局字典保活：防止 Profile 被 GC 提前释放
# =========================================================
_GLOBAL_PROFILES = {}
_GLOBAL_INTERCEPTORS = {}

# ★ 与 mobile_consts._CR_VER 严格一致（实测引擎版本）
_CHROMIUM_VER = "140.0.0.0"
_CHROMIUM_MAJOR = "140"


def _build_stealth_js() -> str:
    """构造 stealth 脚本，版本号注入后返回 JS 字符串"""
    js = r"""
(() => {
    // ---------- 1. webdriver ----------
    try {
        Object.defineProperty(navigator, 'webdriver', { get: () => false, configurable: true });
    } catch (e) {}

    // ---------- 2. window.chrome（百度系必查） ----------
    try {
        if (!window.chrome) window.chrome = {};
        if (!window.chrome.runtime) window.chrome.runtime = {};
        if (!window.chrome.loadTimes) window.chrome.loadTimes = function(){ return {}; };
        if (!window.chrome.csi)       window.chrome.csi       = function(){ return {}; };
        if (!window.chrome.app)       window.chrome.app       = { isInstalled: false };
    } catch (e) {}

    // ---------- 3. userAgentData（仅当存在时 patch，移动 UA 下自然跳过） ----------
    try {
        if (navigator.userAgentData) {
            const brands = [
                { brand: "Not=A?Brand",   version: "99" },
                { brand: "Chromium",      version: "__MAJOR__" },
                { brand: "Google Chrome", version: "__MAJOR__" }
            ];
            const fullVersionList = [
                { brand: "Not=A?Brand",   version: "99.0.0.0" },
                { brand: "Chromium",      version: "__VER__" },
                { brand: "Google Chrome", version: "__VER__" }
            ];

            Object.defineProperty(navigator.userAgentData, 'brands', {
                get: () => brands, configurable: true
            });

            const origGHEV = navigator.userAgentData.getHighEntropyValues.bind(navigator.userAgentData);
            navigator.userAgentData.getHighEntropyValues = async (hints) => {
                const real = await origGHEV(hints);
                real.brands = brands;
                real.fullVersionList = fullVersionList;
                real.uaFullVersion = "__VER__";
                real.platform = "Windows";
                real.platformVersion = "10.0.0";
                real.architecture = "x86";
                real.bitness = "64";
                real.model = "";
                real.mobile = false;
                real.wow64 = false;
                return real;
            };
        }
    } catch (e) {}

    // ---------- 4. plugins / mimeTypes ----------
    try {
        Object.defineProperty(navigator, 'plugins', {
            get: () => [
                { name: "PDF Viewer",              filename: "internal-pdf-viewer" },
                { name: "Chrome PDF Viewer",       filename: "internal-pdf-viewer" },
                { name: "Chromium PDF Viewer",     filename: "internal-pdf-viewer" },
                { name: "Microsoft Edge PDF Viewer", filename: "internal-pdf-viewer" },
                { name: "WebKit built-in PDF",     filename: "internal-pdf-viewer" }
            ],
            configurable: true
        });
        Object.defineProperty(navigator, 'mimeTypes', {
            get: () => [{ type: "application/pdf" }, { type: "text/pdf" }],
            configurable: true
        });
    } catch (e) {}

    // ---------- 5. languages ----------
    try {
        Object.defineProperty(navigator, 'languages', {
            get: () => ['zh-CN', 'zh', 'en'],
            configurable: true
        });
    } catch (e) {}

    // ---------- 6. WebGL renderer（仅在走 SwiftShader 时兜底，见下方说明） ----------
    try {
        const patchGL = (proto) => {
            const orig = proto.getParameter;
            proto.getParameter = function(p) {
                const r = orig.apply(this, arguments);
                if (p === 0x9245) return 'Google Inc. (Intel)';
                if (p === 0x9246) return 'ANGLE (Intel, Intel(R) UHD Graphics 620 Direct3D11 vs_5_0 ps_5_0, D3D11)';
                return r;
            };
        };
        if (window.WebGLRenderingContext)  patchGL(WebGLRenderingContext.prototype);
        if (window.WebGL2RenderingContext) patchGL(WebGL2RenderingContext.prototype);
    } catch (e) {}
})();
"""
    return (js.replace("__MAJOR__", _CHROMIUM_MAJOR)
              .replace("__VER__", _CHROMIUM_VER))


def _install_stealth(profile: QWebEngineProfile):
    """在 profile 上挂 stealth 脚本，DocumentCreation 时机、MainWorld 世界"""
    # 兼容不同 PySide6 小版本的枚举名
    def _enum(cls, *names):
        for n in names:
            if hasattr(cls, n):
                return getattr(cls, n)
        raise AttributeError(f"找不到枚举：{names}")

    script = QWebEngineScript()
    script.setName("stealth_patch")
    script.setSourceCode(_build_stealth_js())
    script.setInjectionPoint(_enum(QWebEngineScript, "DocumentCreation",
                                   "InjectionPoint.DocumentCreation"))
    script.setWorldId(_enum(QWebEngineScript, "MainWorld",
                            "ScriptWorldId.MainWorld"))
    script.setRunsOnSubFrames(True)
    profile.scripts().insert(script)


class PreviewAdInterceptor(QWebEngineUrlRequestInterceptor):
    """预览专用：只拦第三方广告/统计域名的请求。

    刻意「不按资源类型」拦截：拦 image 会把页面图片元素打空，正文结构退化。
    这里只按域名清单判断，命中才 block，其余请求一律放行。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.blocked_count = 0

    def interceptRequest(self, info):
        try:
            host = info.requestUrl().host() or ""
            if is_ad_host(host):
                info.block(True)
                self.blocked_count += 1
                if self.blocked_count <= 20:
                    print(f"🚫 [AdBlock] 已拦截: {host}")
        except Exception:
            # 拦截器里绝不能抛异常，否则整个加载链会断
            pass


def _install_ad_interceptor(profile, profile_name):
    """给预览 profile 挂广告拦截器（每个 profile 只挂一次）。"""
    if profile_name in _GLOBAL_INTERCEPTORS:
        return
    try:
        interceptor = PreviewAdInterceptor()
        profile.setUrlRequestInterceptor(interceptor)
        _GLOBAL_INTERCEPTORS[profile_name] = interceptor
        extra_path = get_extra_block_file_path()
        print(f"[AdBlock] 预览广告拦截已启用：内置 {len(AD_HOST_SUFFIXES)} 条"
              f"，外挂文件（可选）{extra_path or '不可用'}")
    except Exception as e:
        print(f"⚠️ [Profile] 广告拦截器挂载失败（不影响预览）: {e}")


def create_preview_profile(parent, is_mobile):
    user_id = get_current_user()
    base_dir = get_user_dir(user_id) if user_id else os.path.expanduser("~")
    profile_dir = os.path.join(base_dir, "webview_profile")
    os.makedirs(profile_dir, exist_ok=True)

    profile_name = f"preview_profile_{user_id}"

    if profile_name in _GLOBAL_PROFILES:
        profile = _GLOBAL_PROFILES[profile_name]
        # 动态切换桌面/移动 UA
        profile.setHttpUserAgent(MOBILE_UA if is_mobile else DESKTOP_UA)
        return profile

    profile = QWebEngineProfile(profile_name, None)

    profile.setPersistentStoragePath(os.path.join(profile_dir, "storage"))
    profile.setCachePath(os.path.join(profile_dir, "cache"))
    profile.setPersistentCookiesPolicy(QWebEngineProfile.ForcePersistentCookies)
    profile.setHttpUserAgent(MOBILE_UA if is_mobile else DESKTOP_UA)

    # ★ 只在首次创建时挂 stealth 脚本（避免重复插入）
    _install_stealth(profile)
    # ★ 只拦第三方广告/统计域名，保留首方图片与页面结构
    _install_ad_interceptor(profile, profile_name)

    _GLOBAL_PROFILES[profile_name] = profile
    print(f"[Profile] 已初始化持久化上下文: {profile_name}")
    return profile