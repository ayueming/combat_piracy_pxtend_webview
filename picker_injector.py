# picker_injector.py
"""把 picker 注入页面的 JS 构建逻辑抽出来，供 focus / spider 共用。

只做字符串拼接，不依赖任何 Qt / 数据库对象。
"""
import json


def build_picker_js(ctx: dict) -> str:
    """
    ctx 结构：
        book_name: str               当前选中的书（下拉框初始值）
        category: str                当前选中的分类（下拉框初始值）
        keyword: str                 搜索关键词（spider 传 ""）
        batch_id: str                保存本批时传给后端的批号
        books: list[str]             书籍下拉选项
        categories: list[str]        分类下拉选项
        is_mobile: int               0/1，UA 模式
        allow_change_book: bool      是否允许用户改书
        allow_change_category: bool  是否允许用户改分类
    """
    ctx_json = json.dumps(ctx, ensure_ascii=False)

    return f"""
    (function() {{
        if (window.__webview_picker_injected) return;
        // 宿主在 document.body 就绪后才会调用到这里，所以 UI 可以直接挂
        var ctx = {ctx_json};

        // ★ 先挂面板，再连桥：QWebChannel 的握手可能被页面加载拖到很晚，
        //   之前把「挂面板」绑在握手回调里，就是面板迟迟不出现的根因。
        initPicker(ctx);

        // ★ 桥接异步进行：按钮每次点击都会检查 window.pyBridge，晚到也能用
        connectBridge(0);

        function connectBridge(tries) {{
            if (window.pyBridge) return;
            if (!window.QWebChannel || !(window.qt && window.qt.webChannelTransport)) {{
                if (tries < 100) setTimeout(function () {{ connectBridge(tries + 1); }}, 100);
                return;
            }}
            if (window.__apt_bridge_requested__) return;
            window.__apt_bridge_requested__ = true;
            try {{
                new QWebChannel(window.qt.webChannelTransport, function (channel) {{
                    window.pyBridge = channel.objects.pyBridge;
                    console.log('[Picker] 桥接就绪');
                }});
            }} catch (e) {{
                window.__apt_bridge_requested__ = false;
                if (tries < 100) setTimeout(function () {{ connectBridge(tries + 1); }}, 200);
                return;
            }}
            // 看门狗：3 秒还没拿到 pyBridge，就再发起一次握手（最多 5 次）
            setTimeout(function () {{
                if (!window.pyBridge && tries < 5) {{
                    window.__apt_bridge_requested__ = false;
                    connectBridge(tries + 1);
                }}
            }}, 3000);
        }}

        function initPicker(ctx) {{
            // 幂等：同一文档只挂一次（防止兜底注入重复建面板）
            if (window.__webview_picker_injected) return;
            if (document.getElementById("__apt_picker_host__")) return;
            const host = document.createElement("div");
            host.id = "__apt_picker_host__";
            host.style.cssText = "all: initial; position:fixed; right:20px; bottom:20px; z-index:2147483647; font-family:Microsoft YaHei,Arial,sans-serif;";

            const parent = document.body || document.documentElement;
            parent.appendChild(host);

            const shadow = host.attachShadow({{ mode: "open" }});

            const style = document.createElement("style");
            style.textContent = `
                :host, * {{ box-sizing: border-box; }}
                .panel {{ width: 240px; background: #ffffff; border: 1px solid #d0d7de; border-radius: 8px; box-shadow: 0 4px 16px rgba(0,0,0,.12); font-size: 12px; color: #24292f; overflow: hidden; pointer-events: auto !important; }}
                .head {{ background: #f6f8fa; padding: 8px 10px; font-weight: 600; border-bottom: 1px solid #eaeef2; display: flex; justify-content: space-between; align-items: center; cursor: move; user-select: none; }}
                .ctx-area {{ padding: 8px 10px; border-bottom: 1px solid #eaeef2; display: flex; flex-direction: column; gap: 6px; }}
                .ctx-row {{ display: flex; align-items: center; justify-content: space-between; }}
                .ctx-row label {{ color: #57606a; font-weight: 600; }}
                .ctx-row select {{ flex: 1; margin-left: 8px; padding: 2px 4px; border: 1px solid #d0d7de; border-radius: 4px; font-size: 12px; background: white; }}
                .ctx-row select:disabled {{ background: #f6f8fa; color: #8b949e; cursor: not-allowed; }}
                .ctx-kw {{ color: #57606a; word-break: break-all; }}
                .ctx-kw b {{ color: #24292f; }}
                .actions {{ display: flex; flex-direction: column; gap: 6px; padding: 8px 10px; }}
                button {{ padding: 6px 0; border-radius: 5px; cursor: pointer !important; font-size: 12px; font-weight: 600; border: 1px solid transparent; font-family: inherit; pointer-events: auto !important; }}
                .btn-save-page {{ background: #f6f8fa; color: #24292f; border-color: #d0d7de; }}
                .btn-save-page:hover {{ background: #eaeef2; }}
                .btn-pick {{ background: #f6f8fa; color: #24292f; border-color: #d0d7de; }}
                .btn-pick.active {{ background: #fff8c5; border-color: #d4a72c; color: #7d4e00; }}
                .btn-ua-toggle {{ background: #f6f8fa; color: #24292f; border-color: #d0d7de; margin-top: 4px; }}
                .btn-ua-toggle:hover {{ background: #eaeef2; }}
                .btn-save-batch {{ background: #10B981; color: #fff; margin-top: 4px; }}
                .btn-save-batch:hover {{ background: #059669; }}
            `;
            shadow.appendChild(style);

            const panel = document.createElement("div");
            panel.className = "panel";
            panel.innerHTML = `
                <div class="head" id="apt-head"><span>反盗版助手 · 拾取</span></div>
                <div class="ctx-area">
                    <div class="ctx-row"><label>作品:</label><select id="apt-book"></select></div>
                    <div class="ctx-row"><label>分类:</label><select id="apt-category"></select></div>
                    <div class="ctx-kw">关键词: <b id="apt-kw">-</b></div>
                </div>
                <div class="actions">
                    <button class="btn-save-page" id="btn-save-page">保存当前页面网址</button>
                    <button class="btn-pick" id="btn-pick">手动拾取链接（或按住ALT）</button>
                    <button class="btn-ua-toggle" id="btn-ua-toggle"></button>
                    <button class="btn-save-batch" id="btn-save-batch">解析本次拾取</button>
                </div>
            `;
            shadow.appendChild(panel);

            const mask = document.createElement("div");
            mask.style.cssText = "all: initial; position:fixed; top:0; left:0; width:100vw; height:100vh; z-index:2147483645; background:transparent; display:none; cursor:crosshair;";
            parent.appendChild(mask);

            const overlay = document.createElement("div");
            overlay.style.cssText = "all: initial; position:fixed; pointer-events:none; border:2px solid #1f6feb; background:rgba(31,111,235,.12); border-radius:3px; display:none; z-index:2147483646; transition:all .08s ease;";
            parent.appendChild(overlay);

            const selBook = shadow.getElementById("apt-book");
            const selCat = shadow.getElementById("apt-category");
            const kwEl = shadow.getElementById("apt-kw");
            kwEl.textContent = ctx.keyword || "-";

            ctx.books.forEach(name => {{
                const opt = document.createElement("option");
                opt.value = name; opt.textContent = name;
                if (name === ctx.book_name) opt.selected = true;
                selBook.appendChild(opt);
            }});
            if (!ctx.allow_change_book) selBook.disabled = true;

            ctx.categories.forEach(name => {{
                const opt = document.createElement("option");
                opt.value = name; opt.textContent = name;
                if (name === ctx.category) opt.selected = true;
                selCat.appendChild(opt);
            }});
            if (!ctx.allow_change_category) selCat.disabled = true;

            let isDragging = false, dragStartX, dragStartY, initialLeft, initialTop;
            const head = shadow.getElementById("apt-head");
            head.addEventListener("mousedown", (e) => {{
                isDragging = true;
                dragStartX = e.clientX; dragStartY = e.clientY;
                const rect = host.getBoundingClientRect();
                initialLeft = rect.left; initialTop = rect.top;
                host.style.left = initialLeft + "px"; host.style.top = initialTop + "px";
                host.style.right = "auto"; host.style.bottom = "auto";
                e.preventDefault();
            }});
            document.addEventListener("mousemove", (e) => {{
                if (!isDragging) return;
                host.style.left = (initialLeft + e.clientX - dragStartX) + "px";
                host.style.top = (initialTop + e.clientY - dragStartY) + "px";
            }});
            document.addEventListener("mouseup", () => isDragging = false);

            let isPicking = false, hoverEl = null;
            const btnPick = shadow.getElementById("btn-pick");
            const btnSavePage = shadow.getElementById("btn-save-page");
            const btnSaveBatch = shadow.getElementById("btn-save-batch");
            const btnUAToggle = shadow.getElementById("btn-ua-toggle");

            function enterPicking() {{
                isPicking = true; btnPick.classList.add("active");
                btnPick.textContent = "🔴 拾取中（点击退出）";
                mask.style.display = "block"; host.style.borderLeft = "4px solid #EF4444";
            }}
            function exitPicking() {{
                isPicking = false; btnPick.classList.remove("active");
                btnPick.textContent = "手动拾取链接（或按住ALT）";
                mask.style.display = "none"; overlay.style.display = "none";
                host.style.borderLeft = ""; hoverEl = null;
            }}
            
            // ---- 幂等保护 ----
            function enterPicking() {{
                if (isPicking) return;                      // ★ 防重复触发
                isPicking = true; btnPick.classList.add("active");
                btnPick.textContent = "🔴 拾取中（点击退出）";
                mask.style.display = "block"; host.style.borderLeft = "4px solid #EF4444";
            }}
            function exitPicking() {{
                if (!isPicking) return;                     // ★ 防重复触发
                isPicking = false; btnPick.classList.remove("active");
                btnPick.textContent = "手动拾取链接（或按住ALT）";
                mask.style.display = "none"; overlay.style.display = "none";
                host.style.borderLeft = ""; hoverEl = null;
            }}

            // ★ 暴露给 Qt 宿主窗口调用（WebView 失焦时转发 Alt 用）
            window.__apt_enter_picking__ = enterPicking;
            window.__apt_exit_picking__  = exitPicking;
            window.__apt_is_picking__    = () => isPicking;

            btnPick.addEventListener("click", () => isPicking ? exitPicking() : enterPicking());

            document.addEventListener("keydown", (e) => {{
                if (e.key === "Alt" && !e.repeat) {{
                    if (!isPicking) enterPicking();
                }}
            }}, true);
            document.addEventListener("keyup", (e) => {{
                if (e.key === "Alt") exitPicking();
            }}, true);

            mask.addEventListener("mousemove", (e) => {{
                if (!isPicking) return;
                mask.style.pointerEvents = "none";
                const realTarget = document.elementFromPoint(e.clientX, e.clientY);
                mask.style.pointerEvents = "auto";
                if (!realTarget) {{ overlay.style.display = "none"; return; }}

                if (realTarget !== hoverEl) {{
                    hoverEl = realTarget;
                    const r = hoverEl.getBoundingClientRect();
                    overlay.style.left = r.left + "px"; overlay.style.top = r.top + "px";
                    overlay.style.width = r.width + "px"; overlay.style.height = r.height + "px";
                    overlay.style.display = "block";
                }}
            }});

            mask.addEventListener("mousedown", (e) => {{
                if (!isPicking) return;
                mask.style.pointerEvents = "none";
                const realTarget = document.elementFromPoint(e.clientX, e.clientY);
                mask.style.pointerEvents = "auto";
                if (!realTarget) return;
                e.preventDefault(); e.stopPropagation();

                let finalUrl = "";
                let curNode = realTarget;
                while (curNode && curNode !== document.documentElement) {{
                    if (curNode.tagName === "A" && curNode.href) {{ finalUrl = curNode.href; break; }}
                    curNode = curNode.parentElement;
                }}
                let bodyText = (realTarget.innerText || realTarget.textContent || "").trim();
                if (!finalUrl) {{
                    const match = bodyText.match(/https?:\\/\\/[^\\s]+/);
                    if (match) finalUrl = match[0];
                }}
                if (!finalUrl) return;

                let titleText = document.title || "未命名网页";
                if (bodyText.length > 0 && bodyText.length < 50) titleText = bodyText;

                if (window.pyBridge) {{
                    window.pyBridge.manual_pick(finalUrl, titleText, bodyText, selBook.value, selCat.value);
                    // ★ 拾取后，向 Python 询问最新的数量
                }}
            }}, true);

            btnSavePage.addEventListener("click", () => {{
                if (window.pyBridge) {{
                    window.pyBridge.save_page(window.location.href, document.title, document.body.innerText.substring(0, 500), selBook.value, selCat.value);
                    // ★ 仅保存当前网址后，数量也会增加，刷新一下
                }}
            }});

            btnSaveBatch.addEventListener("click", () => {{
                if (window.pyBridge) {{
                    window.pyBridge.save_batch(ctx.batch_id);
                    // ★ 保存后，数量会归零或减少
                }}
            }});

            btnUAToggle.textContent = ctx.is_mobile
                ? "切换到桌面 UA"
                : "切换到移动 UA";
            btnUAToggle.addEventListener("click", () => {{
                if (!window.pyBridge) return;
                const target = btnUAToggle.textContent.includes("桌面") ? "0" : "1";
                window.pyBridge.switch_ua(target);
            }});

            // ★ 宿主复用窗口时：不重新加载页面，只刷新上下文（书名/分类/批号/UA 文案）
            window.__apt_refresh_ctx__ = function (next) {{
                if (!next) return;
                Object.keys(next).forEach(function (k) {{ ctx[k] = next[k]; }});
                kwEl.textContent = ctx.keyword || "-";

                if (typeof next.book_name === "string" && !selBook.disabled) {{
                    selBook.value = next.book_name;
                    if (selBook.value !== next.book_name) {{
                        const opt = document.createElement("option");
                        opt.value = next.book_name; opt.textContent = next.book_name;
                        selBook.appendChild(opt); selBook.value = next.book_name;
                    }}
                }}
                if (typeof next.category === "string" && !selCat.disabled) {{
                    selCat.value = next.category;
                    if (selCat.value !== next.category) {{
                        const opt = document.createElement("option");
                        opt.value = next.category; opt.textContent = next.category;
                        selCat.appendChild(opt); selCat.value = next.category;
                    }}
                }}
                if (next.is_mobile !== undefined) {{
                    btnUAToggle.textContent = Number(next.is_mobile)
                        ? "切换到桌面 UA" : "切换到移动 UA";
                }}
            }};

            // ★ 挂载完成标记：兜底注入 / 重复调用都靠它幂等
            window.__webview_picker_injected = true;
        }}
    }})();
    """