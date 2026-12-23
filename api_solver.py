import os
import sys
import time
import uuid
import json
import random
import logging
import asyncio
import re
import argparse
from quart import Quart, request, jsonify
from camoufox.async_api import AsyncCamoufox
from patchright.async_api import async_playwright


COLORS = {
    'MAGENTA': '\033[35m',
    'BLUE': '\033[34m',
    'GREEN': '\033[32m',
    'YELLOW': '\033[33m',
    'RED': '\033[31m',
    'RESET': '\033[0m',
}


class CustomLogger(logging.Logger):
    @staticmethod
    def format_message(level, color, message):
        timestamp = time.strftime('%H:%M:%S')
        return f"[{timestamp}] [{COLORS.get(color)}{level}{COLORS.get('RESET')}] -> {message}"

    def debug(self, message, *args, **kwargs):
        super().debug(self.format_message('DEBUG', 'MAGENTA', message), *args, **kwargs)

    def info(self, message, *args, **kwargs):
        super().info(self.format_message('INFO', 'BLUE', message), *args, **kwargs)

    def success(self, message, *args, **kwargs):
        super().info(self.format_message('SUCCESS', 'GREEN', message), *args, **kwargs)

    def warning(self, message, *args, **kwargs):
        super().warning(self.format_message('WARNING', 'YELLOW', message), *args, **kwargs)

    def error(self, message, *args, **kwargs):
        super().error(self.format_message('ERROR', 'RED', message), *args, **kwargs)


logging.setLoggerClass(CustomLogger)
logger = logging.getLogger("TurnstileAPIServer")
logger.setLevel(logging.DEBUG)
handler = logging.StreamHandler(sys.stdout)
logger.addHandler(handler)


class TurnstileAPIServer:
    HTML_TEMPLATE = """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Turnstile Solver</title>
        <script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async></script>
        <script>
            async function fetchIP() {
                try {
                    const response = await fetch('https://api64.ipify.org?format=json');
                    const data = await response.json();
                    document.getElementById('ip-display').innerText = `Your IP: ${data.ip}`;
                } catch (error) {
                    console.error('Error fetching IP:', error);
                    document.getElementById('ip-display').innerText = 'Failed to fetch IP';
                }
            }
            window.onload = fetchIP;
        </script>
    </head>
    <body>
        <!-- cf turnstile -->
        <p id="ip-display">Fetching your IP...</p>
    </body>
    </html>
    """

    def __init__(self, headless: bool, useragent: str, debug: bool, browser_type: str, thread: int, proxy_support: bool):
        self.app = Quart(__name__)
        self.debug = debug
        self.results = self._load_results()
        self.browser_type = browser_type
        self.headless = headless
        self.useragent = useragent
        self.thread_count = thread
        self.proxy_support = proxy_support
        self.browser_pool = asyncio.Queue()
        self.browser_args = ["--no-sandbox"]  # NAS Docker packaging: non-root container
        if useragent:
            self.browser_args.append(f"--user-agent={useragent}")

        self._setup_routes()

    @staticmethod
    def _load_results():
        """Load previous results from results.json."""
        try:
            if os.path.exists("results.json"):
                with open("results.json", "r") as f:
                    return json.load(f)
        except (json.JSONDecodeError, IOError) as e:
            logger.warning(f"Error loading results: {str(e)}. Starting with an empty results dictionary.")
        return {}

    def _save_results(self):
        """Save results to results.json."""
        try:
            with open("results.json", "w") as result_file:
                json.dump(self.results, result_file, indent=4)
        except IOError as e:
            logger.error(f"Error saving results to file: {str(e)}")

    def _setup_routes(self) -> None:
        """Set up the application routes."""
        self.app.before_serving(self._startup)
        self.app.route('/turnstile', methods=['GET'])(self.process_turnstile)
        self.app.route('/javzimu_search', methods=['GET'])(self.javzimu_search)
        self.app.route('/ltx-gate', methods=['POST'])(self.ltx_gate)
        self.app.route('/ltx-diag', methods=['POST'])(self.ltx_diag)
        self.app.route('/result', methods=['GET'])(self.get_result)
        self.app.route('/')(self.index)

    async def _startup(self) -> None:
        """Initialize the browser and page pool on startup."""
        logger.info("Starting browser initialization")
        try:
            await self._initialize_browser()
            # javzimu is dormant (javsubs deleted, twin plugin suspended);
            # solver now serves ltxlib only. No startup warmup / site visit
            # unless JAVZIMU_WARMUP=1; endpoint lazy-inits on first call.
            self._jz_lock = asyncio.Lock()
            self._jz_page = None
            self._jz_browser = None
            if os.environ.get("JAVZIMU_WARMUP") == "1":
                await self._jz_init()
        except Exception as e:
            logger.error(f"Failed to initialize browser: {str(e)}")
            raise

    async def _jz_init(self) -> None:
        """Dedicated browser + persistent page for javzimu_search (cookies/quota
        must survive across requests; a fresh context per request re-gates)."""
        if getattr(self, "_jz_lock", None) is None:
            self._jz_lock = asyncio.Lock()
        self._jz_page = None
        playwright = await async_playwright().start()
        self._jz_browser = await playwright.chromium.launch(
            headless=self.headless, args=self.browser_args)
        await self._jz_new_page()
        logger.success("javzimu browser ready")

    async def _jz_new_page(self) -> None:
        proxy = None
        if self.proxy_support:
            proxy_file_path = os.path.join(os.getcwd(), "proxies.txt")
            with open(proxy_file_path) as proxy_file:
                proxies = [line.strip() for line in proxy_file if line.strip()]
            proxy = random.choice(proxies) if proxies else None
        context = await self._jz_browser.new_context(proxy={"server": proxy} if proxy else None)
        self._jz_page = await context.new_page()
        await self._jz_page.goto("https://javzimu.com/", timeout=30000)
        await self._jz_page.wait_for_timeout(1500)

    async def _initialize_browser(self) -> None:
        """Initialize the browser and create the page pool."""

        if self.browser_type in ['chromium', 'chrome', 'msedge']:
            playwright = await async_playwright().start()
        elif self.browser_type == "camoufox":
            camoufox = AsyncCamoufox(headless=self.headless)

        for _ in range(self.thread_count):
            if self.browser_type in ['chromium', 'chrome', 'msedge']:
                browser = await playwright.chromium.launch(
                    channel=self.browser_type,
                    headless=self.headless,
                    args=self.browser_args
                )

            elif self.browser_type == "camoufox":
                browser = await camoufox.start()

            await self.browser_pool.put((_+1, browser))

            if self.debug:
                logger.success(f"Browser {_ + 1} initialized successfully")

        logger.success(f"Browser pool initialized with {self.browser_pool.qsize()} browsers")


    async def _solve_turnstile(self, task_id: str, url: str, sitekey: str, action: str = None, cdata: str = None):
        """Solve the Turnstile challenge."""
        proxy = None

        index, browser = await self.browser_pool.get()

        if self.proxy_support:
            proxy_file_path = os.path.join(os.getcwd(), "proxies.txt")

            with open(proxy_file_path) as proxy_file:
                proxies = [line.strip() for line in proxy_file if line.strip()]

            proxy = random.choice(proxies) if proxies else None

            if proxy:
                parts = proxy.split(':')
                if len(parts) == 3:
                    context = await browser.new_context(proxy={"server": f"{proxy}"})
                elif len(parts) == 5:
                    proxy_scheme, proxy_ip, proxy_port, proxy_user, proxy_pass = parts
                    context = await browser.new_context(proxy={"server": f"{proxy_scheme}://{proxy_ip}:{proxy_port}", "username": proxy_user, "password": proxy_pass})
                else:
                    raise ValueError("Invalid proxy format")
            else:
                context = await browser.new_context()
        else:
            context = await browser.new_context()

        page = await context.new_page()

        start_time = time.time()

        try:
            if self.debug:
                logger.debug(f"Browser {index}: Starting Turnstile solve for URL: {url} with Sitekey: {sitekey} | Proxy: {proxy}")
                logger.debug(f"Browser {index}: Setting up page data and route")

            url_with_slash = url + "/" if not url.endswith("/") else url
            turnstile_div = f'<div class="cf-turnstile" style="background: white;" data-sitekey="{sitekey}"' + (f' data-action="{action}"' if action else '') + (f' data-cdata="{cdata}"' if cdata else '') + '></div>'
            page_data = self.HTML_TEMPLATE.replace("<!-- cf turnstile -->", turnstile_div)

            await page.route(url_with_slash, lambda route: route.fulfill(body=page_data, status=200))
            await page.goto(url_with_slash)

            if self.debug:
                logger.debug(f"Browser {index}: Setting up Turnstile widget dimensions")

            await page.eval_on_selector("//div[@class='cf-turnstile']", "el => el.style.width = '70px'")

            if self.debug:
                logger.debug(f"Browser {index}: Starting Turnstile response retrieval loop")
            try:
                await page.wait_for_selector("iframe[src*='challenges.cloudflare.com']", timeout=15000)
            except Exception:
                pass
            await asyncio.sleep(2)

            for _ in range(30):
                try:
                    turnstile_check = await page.input_value("[name=cf-turnstile-response]", timeout=2000)
                    if turnstile_check == "":
                        if self.debug:
                            logger.debug(f"Browser {index}: Attempt {_} - No Turnstile response yet")
                        
                        await page.locator("//div[@class='cf-turnstile']").click(timeout=1000)
                        await asyncio.sleep(2)
                    else:
                        elapsed_time = round(time.time() - start_time, 3)

                        logger.success(f"Browser {index}: Successfully solved captcha - {COLORS.get('MAGENTA')}{turnstile_check[:10]}{COLORS.get('RESET')} in {COLORS.get('GREEN')}{elapsed_time}{COLORS.get('RESET')} Seconds")

                        self.results[task_id] = {"value": turnstile_check, "elapsed_time": elapsed_time}
                        self._save_results()
                        break
                except:
                    pass

            if self.results.get(task_id) == "CAPTCHA_NOT_READY":
                elapsed_time = round(time.time() - start_time, 3)
                self.results[task_id] = {"value": "CAPTCHA_FAIL", "elapsed_time": elapsed_time}
                if self.debug:
                    logger.error(f"Browser {index}: Error solving Turnstile in {COLORS.get('RED')}{elapsed_time}{COLORS.get('RESET')} Seconds")
        except Exception as e:
            elapsed_time = round(time.time() - start_time, 3)
            self.results[task_id] = {"value": "CAPTCHA_FAIL", "elapsed_time": elapsed_time}
            if self.debug:
                logger.error(f"Browser {index}: Error solving Turnstile: {str(e)}")
        finally:
            if self.debug:
                logger.debug(f"Browser {index}: Clearing page state")

            await context.close()
            await self.browser_pool.put((index, browser))


    async def ltx_gate(self):
        """Solve ltxlib Turnstile gate in-browser and export cookies+UA.

        POST {base, sitekey, action} -> {cookies, user_agent, expires_at}.
        base is allowlisted to ltxlib only (endpoint is unauthenticated on LAN).
        """
        data = await request.get_json(silent=True) or {}
        base = str(data.get('base', '')).rstrip('/')
        sitekey = str(data.get('sitekey', ''))
        action = str(data.get('action', 'gate'))
        if base != 'https://ltxlib.dpdns.org':
            return jsonify({"error": "base not allowed"}), 403
        if not re.fullmatch(r'[A-Za-z0-9_-]{10,64}', sitekey) or not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', action):
            return jsonify({"error": "bad sitekey/action"}), 400
        try:
            result = await asyncio.wait_for(self._solve_ltx_gate(base, sitekey, action), timeout=150)
        except asyncio.TimeoutError:
            return jsonify({"error": "gate timeout"}), 504
        except Exception as e:
            logger.error(f"ltx-gate failed: {type(e).__name__}")
            return jsonify({"error": "gate failed"}), 502
        if not result:
            return jsonify({"error": "gate failed"}), 502
        return jsonify(result)

    async def _ltx_context(self, browser):
        proxy = None
        if self.proxy_support:
            proxy_file_path = os.path.join(os.getcwd(), "proxies.txt")
            with open(proxy_file_path) as proxy_file:
                proxies = [line.strip() for line in proxy_file if line.strip()]
            proxy = random.choice(proxies) if proxies else None
        ctx_kw = {"locale": "ja-JP", "timezone_id": "Asia/Tokyo",
                  "viewport": {"width": 1366, "height": 768},
                  "bypass_csp": True}
        if proxy:
            parts = proxy.split(':')
            if len(parts) == 3:
                ctx_kw["proxy"] = {"server": proxy}
            elif len(parts) == 5:
                scheme, ip, port, user, pw = parts
                ctx_kw["proxy"] = {"server": f"{scheme}://{ip}:{port}", "username": user, "password": pw}
            else:
                raise ValueError("Invalid proxy format")
        return await browser.new_context(**ctx_kw)

    async def ltx_diag(self):
        """Script-layer diagnostics for api.js not defining window.turnstile.

        Experiments: blank+add_script_tag, CF demo page, ltxlib fetch+eval,
        ltxlib site-style script element, ltxlib add_script_tag. Returns
        typeof turnstile + errors per experiment. No secrets involved."""
        index, browser = await asyncio.wait_for(self.browser_pool.get(), timeout=30)
        api = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"
        out = {}
        context = None
        try:
            context = await self._ltx_context(browser)

            async def probe(page):
                try:
                    return await page.evaluate(
                        "() => ({ts: typeof window.turnstile,"
                        " iframes: document.querySelectorAll(\"iframe[src*='challenges.cloudflare.com']\").length,"
                        " title: document.title.slice(0, 60)})")
                except Exception as e:
                    return {"err": f"{type(e).__name__}:{str(e)[:100]}"}

            def watch(page, bucket):
                page.on("console", lambda m: bucket.append(f"{m.type}:{m.text[:160]}")
                        if len(bucket) < 20 else None)
                page.on("pageerror", lambda e: bucket.append(f"pageerror:{str(e)[:160]}")
                        if len(bucket) < 20 else None)
                page.on("requestfailed", lambda r: bucket.append(
                    f"reqfail:{r.url.split('?')[0][-70:]}:{r.failure}") if len(bucket) < 20 else None)

            async def ltx_page():
                page = await context.new_page()
                msgs = []
                watch(page, msgs)
                await page.goto("https://ltxlib.dpdns.org/", timeout=60000,
                                wait_until="domcontentloaded")
                await page.wait_for_timeout(3000)
                return page, msgs

            # A: blank page + add_script_tag
            try:
                page = await context.new_page(); msgs = []; watch(page, msgs)
                await page.goto("about:blank")
                await page.add_script_tag(url=api)
                await page.wait_for_timeout(3000)
                out["blank_add_script_tag"] = {**await probe(page), "console": msgs}
                await page.close()
            except Exception as e:
                out["blank_add_script_tag"] = {"err": f"{type(e).__name__}:{str(e)[:140]}"}

            # B: Cloudflare demo page
            try:
                page = await context.new_page(); msgs = []; watch(page, msgs)
                await page.goto("https://demo.turnstile.workers.dev/",
                                timeout=45000, wait_until="domcontentloaded")
                await page.wait_for_timeout(6000)
                out["cf_demo"] = {**await probe(page), "console": msgs}
                await page.close()
            except Exception as e:
                out["cf_demo"] = {"err": f"{type(e).__name__}:{str(e)[:140]}"}

            # C: ltxlib page, fetch api.js body + eval it
            try:
                page, msgs = await ltx_page()
                res = await page.evaluate("""async (api) => {
                    const o = {};
                    try {
                        const r = await fetch(api);
                        const t = await r.text();
                        o.fetch = {status: r.status, len: t.length,
                                   ctype: r.headers.get('content-type'),
                                   head: t.slice(0, 60), tail: t.slice(-40)};
                        try { (0, eval)(t); o.eval = 'ok'; }
                        catch (e) { o.eval = 'throw:' + String(e).slice(0, 200); }
                    } catch (e) { o.fetchErr = String(e).slice(0, 200); }
                    o.ts = typeof window.turnstile;
                    return o;
                }""", api)
                await page.wait_for_timeout(2000)
                out["ltx_fetch_eval"] = {**res, **await probe(page), "console": msgs}
                await page.close()
            except Exception as e:
                out["ltx_fetch_eval"] = {"err": f"{type(e).__name__}:{str(e)[:140]}"}

            # D: ltxlib page, site-style script element
            try:
                page, msgs = await ltx_page()
                await page.evaluate("""(api) => {
                    window.__diagEv = [];
                    const n = document.createElement('script');
                    n.src = api; n.async = true;
                    n.onload = () => window.__diagEv.push('onload ts=' + typeof window.turnstile);
                    n.onerror = () => window.__diagEv.push('onerror');
                    document.head.append(n);
                }""", api)
                await page.wait_for_timeout(8000)
                ev = await page.evaluate("() => window.__diagEv || []")
                out["ltx_script_element"] = {**await probe(page), "events": ev, "console": msgs}
                await page.close()
            except Exception as e:
                out["ltx_script_element"] = {"err": f"{type(e).__name__}:{str(e)[:140]}"}

            # E: ltxlib page, add_script_tag (current gate path)
            try:
                page, msgs = await ltx_page()
                await page.add_script_tag(url=api)
                await page.wait_for_timeout(5000)
                out["ltx_add_script_tag"] = {**await probe(page), "console": msgs}
                await page.close()
            except Exception as e:
                out["ltx_add_script_tag"] = {"err": f"{type(e).__name__}:{str(e)[:140]}"}
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            await self.browser_pool.put((index, browser))
        logger.info(f"ltx-diag result: {json.dumps(out)[:3000]}")
        return jsonify(out)

    async def _solve_ltx_gate(self, base, sitekey, action):
        """Real-page gate solve (2026-12-23): synthetic page no longer gets
        tokens after the site tightened Turnstile. Open the real homepage,
        let its human-check widget render explicitly, click the checkbox
        once, and let the page callback POST /api/verify itself; success =
        human-check element gone. Diagnostics: iframe presence, hc-err
        text, turnstile error-callback code (via render wrapper), title,
        console errors. Token/cookie values are never logged."""
        index, browser = await asyncio.wait_for(self.browser_pool.get(), timeout=30)
        context = None
        try:
            proxy = None
            if self.proxy_support:
                proxy_file_path = os.path.join(os.getcwd(), "proxies.txt")
                with open(proxy_file_path) as proxy_file:
                    proxies = [line.strip() for line in proxy_file if line.strip()]
                proxy = random.choice(proxies) if proxies else None
            ctx_kw = {"locale": "ja-JP", "timezone_id": "Asia/Tokyo",
                      "viewport": {"width": 1366, "height": 768},
                      # Site CSP (script-src 'self') blocks the injected
                      # Turnstile api.js / inline render; bypass for gate.
                      "bypass_csp": True}
            if proxy:
                parts = proxy.split(':')
                if len(parts) == 3:
                    ctx_kw["proxy"] = {"server": proxy}
                elif len(parts) == 5:
                    scheme, ip, port, user, pw = parts
                    ctx_kw["proxy"] = {"server": f"{scheme}://{ip}:{port}", "username": user, "password": pw}
                else:
                    raise ValueError("Invalid proxy format")
            context = await browser.new_context(**ctx_kw)
            page = await context.new_page()
            console_errs = []
            page.on("console", lambda m: console_errs.append(f"{m.type}:{m.text[:160]}")
                    if len(console_errs) < 20 else None)
            page.on("pageerror", lambda e: console_errs.append(f"pageerror:{str(e)[:160]}")
                    if len(console_errs) < 20 else None)
            net_log = []
            def _on_resp(r):
                if len(net_log) < 30:
                    net_log.append(f"{r.request.method} {r.url.split('?')[0].split('/')[-2:] } {r.status}")
            page.on("response", _on_resp)
            page.on("requestfailed", lambda r: net_log.append(
                f"FAILED {r.url.split('?')[0][-60:]} {r.failure}") if len(net_log) < 20 else None)
            # Wrap turnstile.render to capture error-callback codes.
            await page.add_init_script("""
                window.__ltxGateErr = null;
                const iv = setInterval(() => {
                  if (window.turnstile && window.turnstile.render && !window.__ltxWrapped) {
                    window.__ltxWrapped = true;
                    const orig = window.turnstile.render.bind(window.turnstile);
                    window.turnstile.render = (el, opts) => {
                      const o = Object.assign({}, opts);
                      const ec = o['error-callback'];
                      o['error-callback'] = (code) => { window.__ltxGateErr = String(code); if (ec) ec(code); };
                      return orig(el, o);
                    };
                    clearInterval(iv);
                  }
                }, 100);
                setTimeout(() => clearInterval(iv), 30000);
            """)
            # Strip CSP from documents: bypass_csp alone did not take
            # effect, and api.js (GET 200) never defines window.turnstile
            # in-page under patchright/Camoufox alike. Remove CSP headers
            # and any <meta http-equiv="Content-Security-Policy">, then
            # inject api.js via add_script_tag below.
            async def _strip_csp(route):
                if route.request.resource_type != "document":
                    await route.continue_()
                    return
                # Ask origin for identity encoding: fulfilling an encoded
                # (zstd/br) body through route.fulfill garbles the document
                # in Firefox/Camoufox (quirks mode, empty title, garbled
                # innerText, site scripts never run).
                req_headers = {k: v for k, v in route.request.headers.items()
                               if k.lower() != "accept-encoding"}
                req_headers["accept-encoding"] = "identity"
                resp = await route.fetch(headers=req_headers)
                dropped = [k for k in resp.headers
                           if k.lower() in ("content-security-policy",
                                            "content-security-policy-report-only")]
                headers = {k: v for k, v in resp.headers.items()
                           if k.lower() not in ("content-security-policy",
                                                "content-security-policy-report-only",
                                                "content-length", "content-encoding")}
                body = await resp.body()
                body, meta = re.subn(
                    rb"<meta[^>]+http-equiv\s*=\s*[\"']?content-security-policy[\"']?[^>]*>",
                    b"", body, flags=re.I)
                logger.info(f"ltx-gate strip-csp url={route.request.url.split('?')[0]} "
                            f"status={resp.status} dropped={dropped} meta_removed={meta} "
                            f"encoding={resp.headers.get('content-encoding')} body={len(body)}")
                await route.fulfill(status=resp.status, headers=headers, body=body)
            await page.route(base + "/**", _strip_csp)
            await page.goto(base + '/', timeout=60000, wait_until='domcontentloaded')
            logger.info(f"ltx-gate real page title={await page.title()!r}")
            await page.wait_for_timeout(3000)
            # Homepage itself does not render human-check (gate triggers on
            # API use); mirror the site's own ak() human-check: explicit
            # render in the real page, callback POSTs /api/verify.
            await page.evaluate("""([sitekey, action]) => {
                window.__ltxVerified = false;
                const host = document.createElement('div');
                host.className = 'boot human-check';
                host.innerHTML = '<div class="hc-widget"></div><p class="hc-err" role="alert" hidden></p>';
                host.style.cssText = 'position:fixed;inset:0;z-index:99999;background:#111;display:flex;align-items:center;justify-content:center';
                document.body.appendChild(host);
                const widget = host.querySelector('.hc-widget');
                const err = host.querySelector('.hc-err');
                const render = () => {
                  try {
                    window.__ltxRenderRet = String(window.turnstile.render(widget, {
                        sitekey, action, theme: 'dark',
                        callback: async (token) => {
                            try {
                                const r = await fetch('/api/verify', {method: 'POST', credentials: 'include',
                                    headers: {'Content-Type': 'application/json'},
                                    body: JSON.stringify({token})});
                                window.__ltxVerifyStatus = r.status;
                                if (r.ok) { window.__ltxVerified = true; host.remove(); }
                                else { err.textContent = 'verify ' + r.status; err.hidden = false; }
                            } catch (e) { err.textContent = String(e); err.hidden = false; }
                        },
                        'error-callback': (code) => { window.__ltxGateErr = String(code); },
                        'expired-callback': () => { try { window.turnstile.reset(); } catch (e) {} },
                    }));
                  } catch (e) { window.__ltxGateErr = 'render-throw:' + String(e).slice(0, 100); }
                };
                window.__ltxTsType = typeof window.turnstile;
                // api.js script onload fires before window.turnstile is
                // defined; poll until ready (up to 60s) then render once.
                let tries = 0;
                const iv = setInterval(() => {
                    window.__ltxTsType = typeof window.turnstile;
                    if (window.turnstile && window.turnstile.render) {
                        clearInterval(iv);
                        render();
                    } else if (++tries > 120) {
                        clearInterval(iv);
                        window.__ltxGateErr = 'turnstile-never-ready';
                    }
                }, 500);
            }""", [sitekey, action])
            # Site CSP blocks in-page script injection (api.js never
            # fetched); add_script_tag goes via CDP and bypasses CSP.
            try:
                await page.add_script_tag(
                    url="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit")
                logger.info("ltx-gate api.js injected via add_script_tag")
            except Exception as e:
                logger.info(f"ltx-gate add_script_tag failed: {type(e).__name__} {str(e)[:100]}")
            clicked_at = []
            passed = False
            seen_hc = False
            for i in range(110):
                state = await page.evaluate("""() => ({
                    hc: !!document.querySelector('.human-check'),
                    iframes: document.querySelectorAll("iframe[src*='challenges.cloudflare.com']").length,
                    err: (document.querySelector('.hc-err') || {}).textContent || '',
                    gateErr: window.__ltxGateErr, verified: !!window.__ltxVerified, verifyStatus: window.__ltxVerifyStatus || null,
                    tsType: window.__ltxTsType || null, renderRet: window.__ltxRenderRet || null,
                    bodyLen: document.body ? document.body.innerText.length : 0,
                })""")
                if i % 15 == 0:
                    logger.info(f"ltx-gate diag t={i}s hc={state['hc']} iframes={state['iframes']} "
                                f"err={state['err'][:60]!r} gateErr={state['gateErr']} bodyLen={state['bodyLen']} "
                                f"ts={state.get('tsType')} renderRet={state.get('renderRet')}")
                if state['hc']:
                    seen_hc = True
                if state['verified'] or (seen_hc and not state['hc'] and state['verifyStatus'] == 200):
                    passed = True
                    break
                # Click checkbox once shortly after iframe renders, retry at 40s.
                if state['iframes'] and ((not clicked_at and i >= 3) or (len(clicked_at) == 1 and i >= clicked_at[0] + 40)):
                    box = await page.locator("iframe[src*='challenges.cloudflare.com']").first.bounding_box()
                    if box:
                        await page.mouse.move(box["x"] + 120, box["y"] + 20, steps=12)
                        await page.wait_for_timeout(400)
                        await page.mouse.move(box["x"] + 27, box["y"] + box["height"] / 2, steps=8)
                        await page.wait_for_timeout(300)
                        await page.mouse.click(box["x"] + 27, box["y"] + box["height"] / 2)
                        clicked_at.append(i)
                        logger.info(f"ltx-gate clicked checkbox t={i}s")
                if state.get('tsType') == 'undefined' and i in (12, 30):
                    # Injection fallbacks: add_script_tag loads api.js
                    # (GET 200) but window.turnstile stays undefined.
                    try:
                        if i == 12:
                            fb = await page.evaluate("""async () => {
                                const api = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
                                const o = {};
                                try {
                                    const r = await fetch(api);
                                    const t = await r.text();
                                    o.fetch = {status: r.status, len: t.length, head: t.slice(0, 40)};
                                    try { (0, eval)(t); o.eval = 'ok'; }
                                    catch (e) { o.eval = 'throw:' + String(e).slice(0, 160); }
                                } catch (e) { o.fetchErr = String(e).slice(0, 160); }
                                o.ts = typeof window.turnstile;
                                return o;
                            }""")
                            logger.info(f"ltx-gate fallback fetch+eval: {fb}")
                        else:
                            await page.evaluate("""() => {
                                const n = document.createElement('script');
                                n.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
                                n.async = true;
                                document.head.append(n);
                            }""")
                            logger.info("ltx-gate fallback site-style script element")
                    except Exception as e:
                        logger.info(f"ltx-gate fallback failed: {type(e).__name__} {str(e)[:100]}")
                await page.wait_for_timeout(1000)
            if console_errs:
                logger.info(f"ltx-gate console: {console_errs}")
            logger.info(f"ltx-gate net: {net_log}")
            if not passed:
                try:
                    probe = await page.evaluate("""async () => {
                        const out = {body: document.body.innerText.slice(0, 160)};
                        try {
                            const r = await fetch('/api/crypto/session', {method: 'POST', credentials: 'include',
                                headers: {'Content-Type': 'application/json'}, body: '{}'});
                            out.sessionStatus = r.status;
                            const j = await r.json().catch(() => ({}));
                            out.reason = j.reason || null;
                        } catch (e) { out.sessionErr = String(e).slice(0, 120); }
                        out.resources = performance.getEntriesByType('resource')
                            .map(e => e.name.split('/').slice(-2).join('/') + ':' + e.transferSize).slice(0, 25);
                        out.appLen = (document.querySelector('#app') || {}).innerHTML?.length || 0;
                        out.scripts = [...document.scripts].map(x => x.src.split('/').pop() || 'inline');
                        return out;
                    }""")
                    logger.info(f"ltx-gate probe: {probe}")
                except Exception as e:
                    logger.info(f"ltx-gate probe failed: {type(e).__name__}")
            if not passed:
                logger.error("ltx-gate: human-check did not pass (real page)")
                return None
            await page.wait_for_timeout(1500)
            cookies = await context.cookies()
            ua = await page.evaluate("() => navigator.userAgent")
            out = [{"name": c["name"], "value": c["value"], "domain": c["domain"], "path": c["path"]}
                   for c in cookies if c["domain"].endswith("ltxlib.dpdns.org")]
            if not out:
                logger.error("ltx-gate: passed but no site cookies exported")
                return None
            exps = [c["expires"] for c in cookies if c.get("expires", -1) and c["expires"] > 0]
            expires_at = int(min(exps)) if exps else int(time.time()) + 3600
            logger.success(f"ltx-gate ok cookies={[c['name'] for c in out]}")
            return {"cookies": out, "user_agent": ua, "expires_at": expires_at}
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            await self.browser_pool.put((index, browser))

    async def _jz_fetch(self, page, name: str, token: str = None):
        """In-page fetch of the javzimu search API (real browser context)."""
        return await page.evaluate("""async ([name, tok]) => {
            const headers = tok ? {'X-Turnstile-Token': tok} : {};
            const r = await fetch('/api/search?name=' + encodeURIComponent(name), {headers});
            return {status: r.status, body: await r.text()};
        }""", [name, token])

    async def _jz_solve_widget(self, page, name: str):
        """Open the real search page, click the Turnstile checkbox once and
        wait patiently (<=~100s). Repeated rapid clicks reset the challenge;
        a single click + long poll is the reliable pattern."""
        await page.goto(f"https://javzimu.com/search/{name}", timeout=20000)
        try:
            await page.wait_for_selector("iframe[src*='challenges.cloudflare.com']", timeout=15000)
        except Exception:
            return None
        await page.wait_for_timeout(2500)
        box = await page.locator("iframe[src*='challenges.cloudflare.com']").first.bounding_box()
        if not box:
            return None
        async def _click():
            await page.mouse.move(box["x"] + 120, box["y"] + 20, steps=12)
            await page.wait_for_timeout(400)
            await page.mouse.move(box["x"] + 27, box["y"] + box["height"] / 2, steps=8)
            await page.wait_for_timeout(300)
            await page.mouse.click(box["x"] + 27, box["y"] + box["height"] / 2)
        await _click()
        for i in range(100):
            try:
                token = await page.evaluate(
                    "() => { try { return window.turnstile && window.turnstile.getResponse(); } catch(e) { return null; } }")
            except Exception:
                token = None
            if not token:
                try:
                    token = await page.input_value("[name=cf-turnstile-response]", timeout=600)
                except Exception:
                    token = None
            if token:
                return token
            if i == 35:
                await _click()
            await page.wait_for_timeout(1000)
        return None

    async def _jz_solve_captcha(self, page, name: str):
        """Complete the site SVG image verification in the real page:
        the captcha is a data-URI SVG whose <text> chars (sorted by x)
        spell the code. Success grants this egress IP a search quota
        window (same mechanism javsubs' Python path uses)."""
        import base64 as _b64
        await page.goto(f"https://javzimu.com/search/{name}", timeout=20000)
        try:
            await page.wait_for_selector('input[placeholder="输入验证码"]', timeout=15000)
        except Exception:
            return False
        for _try in range(3):
            src = await page.evaluate(
                "() => { const i=document.querySelector('img[alt=\"验证码\"]'); return i ? i.src : null; }")
            if not src or "base64," not in src:
                await page.wait_for_timeout(1500)
                continue
            svg = _b64.b64decode(src.split("base64,", 1)[1]).decode("utf-8", "replace")
            chars = re.findall(r'<text[^>]*\bx="([\d.]+)"[^>]*>([^<])</text>', svg)
            if not chars:
                chars = re.findall(r'<text[^>]*>([^<])</text>', svg)
                code = "".join(chars)
            else:
                code = "".join(ch for _, ch in sorted(chars, key=lambda t: float(t[0])))
            if not code:
                return False
            await page.fill('input[placeholder="输入验证码"]', code)
            await page.click('button:has-text("继续搜索")')
            await page.wait_for_timeout(2500)
            still = await page.query_selector('input[placeholder="输入验证码"]')
            if not still:
                return True
            logger.debug("javzimu captcha retry")
        return False

    async def javzimu_search(self):
        """GET /javzimu_search?name=KW -> {status, body} of the site search API,
        fetched from a persistent real-browser page on javzimu.com. The site
        gates non-browser clients (TLS fingerprint) with Turnstile even from
        IPs that pass in a real browser, and synthetic-page tokens fail its
        siteverify (2026-12-03 NAS tests). If the in-page fetch is gated,
        solve the real widget and retry with its token."""
        name = request.args.get('name')
        if not name:
            return jsonify({"status": "error", "error": "'name' is required"}), 400
        async with self._jz_lock:
            try:
                if getattr(self, "_jz_browser", None) is None:
                    await self._jz_init()
                if self._jz_page is None or self._jz_page.is_closed():
                    await self._jz_new_page()
                page = self._jz_page
                if "javzimu.com" not in page.url:
                    await page.goto("https://javzimu.com/", timeout=20000)
                res = await self._jz_fetch(page, name)
                _b = {}
                try:
                    _b = json.loads(res["body"])
                    gated = _b.get("turnstile_required")
                    logger.debug(f"javzimu search name={name} status={res['status']} remaining={_b.get('remaining')} gated={bool(gated)}")
                except Exception:
                    gated = False
                if isinstance(_b, dict) and _b.get("captcha_required"):
                    logger.debug("javzimu captcha required, solving in page")
                    if await self._jz_solve_captcha(page, name):
                        res = await self._jz_fetch(page, name)
                        try:
                            _b = json.loads(res["body"])
                            gated = _b.get("turnstile_required")
                        except Exception:
                            gated = False
                        logger.debug(f"javzimu post-captcha status={res['status']}")
                if gated:
                    logger.debug("javzimu gated, solving real widget")
                    token = await self._jz_solve_widget(page, name)
                    if token:
                        res = await self._jz_fetch(page, name, token)
                        logger.debug(f"javzimu token retry status={res['status']}")
                    else:
                        logger.debug("javzimu widget solve failed")
                return jsonify(res), 200
            except Exception as e:
                logger.error(f"javzimu_search error: {str(e)}")
                self._jz_page = None
                return jsonify({"status": "error", "error": str(e)}), 500

    async def process_turnstile(self):
        """Handle the /turnstile endpoint requests."""
        url = request.args.get('url')
        sitekey = request.args.get('sitekey')
        action = request.args.get('action')
        cdata = request.args.get('cdata')

        if not url or not sitekey:
            return jsonify({
                "status": "error",
                "error": "Both 'url' and 'sitekey' are required"
            }), 400

        task_id = str(uuid.uuid4())
        self.results[task_id] = "CAPTCHA_NOT_READY"

        try:
            asyncio.create_task(self._solve_turnstile(task_id=task_id, url=url, sitekey=sitekey, action=action, cdata=cdata))

            if self.debug:
                logger.debug(f"Request completed with taskid {task_id}.")
            return jsonify({"task_id": task_id}), 202
        except Exception as e:
            logger.error(f"Unexpected error processing request: {str(e)}")
            return jsonify({
                "status": "error",
                "error": str(e)
            }), 500

    async def get_result(self):
        """Return solved data"""
        task_id = request.args.get('id')

        if not task_id or task_id not in self.results:
            return jsonify({"status": "error", "error": "Invalid task ID/Request parameter"}), 400

        result = self.results[task_id]
        status_code = 200

        if "CAPTCHA_FAIL" in result:
            status_code = 422

        return result, status_code

    @staticmethod
    async def index():
        """Serve the API documentation page."""
        return """
            <!DOCTYPE html>
            <html lang="en">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>Turnstile Solver API</title>
                <script src="https://cdn.tailwindcss.com"></script>
            </head>
            <body class="bg-gray-900 text-gray-200 min-h-screen flex items-center justify-center">
                <div class="bg-gray-800 p-8 rounded-lg shadow-md max-w-2xl w-full border border-red-500">
                    <h1 class="text-3xl font-bold mb-6 text-center text-red-500">Welcome to Turnstile Solver API</h1>

                    <p class="mb-4 text-gray-300">To use the turnstile service, send a GET request to 
                       <code class="bg-red-700 text-white px-2 py-1 rounded">/turnstile</code> with the following query parameters:</p>

                    <ul class="list-disc pl-6 mb-6 text-gray-300">
                        <li><strong>url</strong>: The URL where Turnstile is to be validated</li>
                        <li><strong>sitekey</strong>: The site key for Turnstile</li>
                    </ul>

                    <div class="bg-gray-700 p-4 rounded-lg mb-6 border border-red-500">
                        <p class="font-semibold mb-2 text-red-400">Example usage:</p>
                        <code class="text-sm break-all text-red-300">/turnstile?url=https://example.com&sitekey=sitekey</code>
                    </div>

                    <div class="bg-red-900 border-l-4 border-red-600 p-4 mb-6">
                        <p class="text-red-200 font-semibold">This project is inspired by 
                           <a href="https://github.com/Body-Alhoha/turnaround" class="text-red-300 hover:underline">Turnaround</a> 
                           and is currently maintained by 
                           <a href="https://github.com/Theyka" class="text-red-300 hover:underline">Theyka</a> 
                           and <a href="https://github.com/sexfrance" class="text-red-300 hover:underline">Sexfrance</a>.</p>
                    </div>
                </div>
            </body>
            </html>
        """


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description="Turnstile API Server")

    parser.add_argument('--headless', type=bool, default=False, help='Run the browser in headless mode, without opening a graphical interface. This option requires the --useragent argument to be set (default: False)')
    parser.add_argument('--useragent', type=str, default=None, help='Specify a custom User-Agent string for the browser. If not provided, the default User-Agent is used')
    parser.add_argument('--debug', type=bool, default=False, help='Enable or disable debug mode for additional logging and troubleshooting information (default: False)')
    parser.add_argument('--browser_type', type=str, default='chromium', help='Specify the browser type for the solver. Supported options: chromium, chrome, msedge, camoufox (default: chromium)')
    parser.add_argument('--thread', type=int, default=1, help='Set the number of browser threads to use for multi-threaded mode. Increasing this will speed up execution but requires more resources (default: 1)')
    parser.add_argument('--proxy', type=bool, default=False, help='Enable proxy support for the solver (Default: False)')
    parser.add_argument('--host', type=str, default='127.0.0.1', help='Specify the IP address where the API solver runs. (Default: 127.0.0.1)')
    parser.add_argument('--port', type=str, default='5000', help='Set the port for the API solver to listen on. (Default: 5000)')
    return parser.parse_args()


def create_app(headless: bool, useragent: str, debug: bool, browser_type: str, thread: int, proxy_support: bool) -> Quart:
    server = TurnstileAPIServer(headless=headless, useragent=useragent, debug=debug, browser_type=browser_type, thread=thread, proxy_support=proxy_support)
    return server.app


if __name__ == '__main__':
    args = parse_args()
    browser_types = [
        'chromium',
        'chrome',
        'msedge',
        'camoufox',
    ]
    if args.browser_type not in browser_types:
        logger.error(f"Unknown browser type: {COLORS.get('RED')}{args.browser_type}{COLORS.get('RESET')} Available browser types: {browser_types}")
    elif args.headless is True and args.useragent is None and "camoufox" not in args.browser_type:
        logger.error(f"You must specify a {COLORS.get('YELLOW')}User-Agent{COLORS.get('RESET')} for Turnstile Solver or use {COLORS.get('GREEN')}camoufox{COLORS.get('RESET')} without useragent")
    else:
        app = create_app(headless=args.headless, debug=args.debug, useragent=args.useragent, browser_type=args.browser_type, thread=args.thread, proxy_support=args.proxy)
        app.run(host=args.host, port=int(args.port))
