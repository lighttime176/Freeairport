# -*- coding: utf-8 -*-
"""
轻语机场自动注册（单文件版）
==========================================
站点：https://www.lajiaoyun.xyz/#/register

风格沿用 Freeairport：编号分节 + 中文注释 + 截图存证
+ 异常推送 + finally 关浏览器。

本版本需要上传到仓库的文件：
- lajiaoyun.py（本文件）
- .github/workflows/run.yml
- counter.txt（计数器，可手动修改，脚本跑完自动推进并推回）

数据读取：
- email.txt 不放在本地，运行时从原仓库 raw 地址在线读取
- 已注册过的邮箱在 SKIP_EMAILS 里跳过
- 仅用环境变量传敏感信息（ydyp / SC_KEY）
"""
import ast
import email as email_lib
import imaplib
import logging
import os
import random
import re
import time
import traceback
from email.header import decode_header

import requests
from DrissionPage import ChromiumOptions, ChromiumPage

# ==========================================
# 1. 站点配置
# ==========================================
SITE_NAME = "lajiaoyun"
REGISTER_URL = "https://www.lajiaoyun.xyz/#/register"
LOGIN_URL = "https://www.lajiaoyun.xyz/#/login"
PASSWORD = "11111111"
EMAIL_DOMAIN = "@outlook.com"

# 邮箱池直接读原仓库的 email.txt（不用上传这个文件）
EMAIL_SOURCE_URL = (
    "https://raw.githubusercontent.com/lighttime176/Freeairport/main/email.txt"
)
# 已经注册成功的邮箱，从池子里跳过（原仓库的 email.txt 改不了）
SKIP_EMAILS = {"f1rytym78", "e1gbfgh55"}

# ==========================================
# 2. 收件邮箱（IMAP 读验证码）
# ==========================================
IMAP_HOST = "imap.163.com"
IMAP_PORT = 993
IMAP_ADDRESS = "luo1764682172@163.com"              # 收件邮箱，明文固定
IMAP_PASSWORD = os.environ.get("ydyp", "")
IMAP_ID_ARGS = ("name", "imaplib", "version", "1.0.0")  # 163 需要 ID 命令
IMAP_RECENT_COUNT = 5

CODE_PATTERN = r"\b(\d{6})\b"
# 关键词只用于「优先挑选」，不再作为硬过滤：只要邮件里有 6 位数字就算验证码，
# 避免站点换邮件模板后关键词不匹配导致一直读不到。
CODE_KEYWORDS = ("轻语", "验证码")
WAIT_SECONDS = 120
POLL_INTERVAL = 3
SEND_CODE_RETRY = 1  # 超时后重新点一次「发送验证码」再等一轮

# ==========================================
# 3. 通知（微信推送，沿用原仓库 xtuis 风格）
# ==========================================
SC_KEY = os.environ.get("SC_KEY", "")
PUSH_URL = f"https://wx.xtuis.cn/{SC_KEY}.send" if SC_KEY else ""

# ==========================================
# 4. 浏览器 / 路径
# ==========================================
HEADLESS = os.environ.get("HEADLESS", "1") != "0"
BROWSER_PATH = os.environ.get("BROWSER_PATH", "")

# 关键：UA 必须和运行环境一致。
# GitHub Actions 是 Linux，如果还写 Windows UA，headless 指纹对不上，
# 站点风控很容易识别并拒绝发送验证码。本地 Windows 调试则用 Windows UA。
_USER_AGENT_LINUX = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_USER_AGENT_WINDOWS = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/124.0.0.0 Safari/537.36")
USER_AGENT = _USER_AGENT_LINUX if os.name == 'posix' else _USER_AGENT_WINDOWS

BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/opt/google/chrome/chrome",
    "/opt/google/chrome/google-chrome",
]
# GitHub Actions 在仓库根目录运行脚本，用当前工作目录作为根目录，
# 这样 output / logs 都落在仓库根目录，git add -A 才能提交。
# 本地测试时请先 cd 到本文件所在目录再运行。
BASE_DIR = os.getcwd()
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
SCREENSHOT_DIR = os.path.join(OUTPUT_DIR, "screenshots")
LOG_DIR = os.path.join(BASE_DIR, "logs")
RESULT_FILE = os.path.join(OUTPUT_DIR, "results.txt")

# 计数器文件：仿照原仓库 coco.py 的写法，放在脚本同目录（例如 lj/counter.txt）。
# 如果仓库根目录已经有一个 counter.txt，就继续用根目录那个，兼容之前的布局。
# 你可以随时手动改这个文件里的数字来指定从哪个邮箱开始。
COUNTER_FILE_NEAR_SCRIPT = os.path.join(SCRIPT_DIR, "counter.txt")
COUNTER_FILE_AT_ROOT = os.path.join(BASE_DIR, "counter.txt")
COUNTER_FILE = (COUNTER_FILE_NEAR_SCRIPT
                if os.path.exists(COUNTER_FILE_NEAR_SCRIPT)
                else COUNTER_FILE_AT_ROOT)


# ==========================================
# 5. 日志 + 通知
# ==========================================
def logging_init(name, log_dir=LOG_DIR):
    """同时输出到控制台和文件。"""
    os.makedirs(log_dir, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    file_handler = logging.FileHandler(
        os.path.join(log_dir, f"{name}.log"), encoding='utf-8')
    file_handler.setFormatter(formatter)
    logger.addHandler(console)
    logger.addHandler(file_handler)
    return logger


def send_notification(title, content):
    """未配置 SC_KEY 时只打印，不报错。"""
    if not PUSH_URL:
        print(f"[通知未配置] {title}\n{content}")
        return None
    try:
        return requests.get(
            PUSH_URL, params={"text": title, "desp": content}, timeout=10).text
    except Exception as e:
        print(f"发送通知失败: {e}")
        return None


# ==========================================
# 6. 邮箱池 + 计数器（数据从 GitHub 在线读取）
# ==========================================
def load_emails(logger):
    """从原仓库 raw 地址读取 email.txt，失败则回退到本地缓存。"""
    try:
        response = requests.get(EMAIL_SOURCE_URL, timeout=20)
        response.raise_for_status()
        emails = ast.literal_eval(response.text)
        logger.info(f"从原仓库读取邮箱池成功，共 {len(emails)} 个")
    except Exception as e:
        logger.warning(f"在线读取邮箱池失败：{e}，尝试本地 email.txt")
        with open(os.path.join(BASE_DIR, "email.txt"), encoding="utf-8") as f:
            emails = ast.literal_eval(f.read())
    # 跳过已经注册过的邮箱
    emails = [e for e in emails if e not in SKIP_EMAILS]
    return emails


def read_counter():
    """读取本地 counter.txt（仿照原仓库 coco.py 读 coconum.txt 的方式）。
    文件不存在时自动创建并写入 0；内容不是数字时也按 0 处理。"""
    if not os.path.exists(COUNTER_FILE):
        with open(COUNTER_FILE, "w", encoding="utf-8") as file:
            file.write("0")
    with open(COUNTER_FILE, "r", encoding="utf-8") as file:
        try:
            return int(file.read().strip())
        except ValueError:
            return 0


def write_counter(number, logger=None):
    """把新数字写回本地 counter.txt，由 workflow 的 git add -A 提交推回。"""
    with open(COUNTER_FILE, "w", encoding="utf-8") as file:
        file.write(str(number))
    if logger:
        logger.info(f"counter.txt 递增，新数字已写入: {number}")


def next_email(logger):
    emails = load_emails(logger)
    number = read_counter()
    if number >= len(emails):
        raise ValueError("邮箱池已用完，请补充原仓库 email.txt 或重置计数器缓存")
    sign_email = emails[number] + EMAIL_DOMAIN
    logger.info(f"准备注册邮箱: {sign_email}（序号 {number}）")
    return sign_email, number


# ==========================================
# 7. IMAP 收信工具
# ==========================================
def _decode_header(value):
    if not value:
        return ""
    return "".join(
        part.decode(charset or "utf-8") if isinstance(part, bytes) else part
        for part, charset in decode_header(value)
    )


def _get_body(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() in ("text/plain", "text/html") \
                    and "attachment" not in str(part.get("Content-Disposition")):
                charset = part.get_content_charset() or "utf-8"
                return part.get_payload(decode=True).decode(charset, errors="replace")
        return ""
    charset = msg.get_content_charset() or "utf-8"
    return msg.get_payload(decode=True).decode(charset, errors="replace")


def connect_mailbox(logger):
    server = imaplib.IMAP4_SSL(host=IMAP_HOST, port=IMAP_PORT)
    imaplib.Commands['ID'] = ('NONAUTH', 'AUTH', 'SELECTED')
    args = IMAP_ID_ARGS
    typ, dat = server._simple_command('ID', '("' + '" "'.join(args) + '")')
    server._untagged_response(typ, dat, 'ID')
    server.login(IMAP_ADDRESS, IMAP_PASSWORD)
    server.select("INBOX")
    logger.info("连接 IMAP 邮箱成功")
    return server


def get_known_mail_ids(logger):
    """记录点击发送验证码之前 INBOX 里已有的邮件 ID，避免误用旧验证码。"""
    server = connect_mailbox(logger)
    try:
        typ, data = server.search(None, 'ALL')
        ids = set(data[0].split())
        logger.info(f"已记录 {len(ids)} 封旧邮件，只取新邮件验证码")
        return ids
    finally:
        try:
            server.close()
            server.logout()
        except Exception:
            pass


def _dump_recent_mails(server, logger, known_ids):
    """超时后打印 INBOX 最近 3 封的主题，用来判断有没有新邮件进来。"""
    logger.warning("[诊断] 超时，列出 INBOX 最近邮件:")
    try:
        typ, data = server.search(None, 'ALL')
        ids = data[0].split() if data and data[0] else []
        for num in ids[-3:]:
            typ, fetch_data = server.fetch(num, '(RFC822)')
            msg = email_lib.message_from_bytes(fetch_data[0][1])
            subject = _decode_header(msg['subject'])
            flag = '旧' if num in known_ids else '新'
            logger.warning(
                f"[诊断]   {flag} {msg['date'] or ''} | {subject[:70]}")
    except Exception as e:
        logger.warning(f"[诊断] 读取最近邮件失败: {e}")


def wait_for_code(logger, known_ids, timeout=None):
    """轮询 INBOX 直到拿到验证码。

    关键词只作为「优先挑选」的信号，不再作为硬过滤条件。
    站点换邮件模板（比如去掉「轻语」二字）时，只要正文有 6 位数字就能取到。
    """
    server = connect_mailbox(logger)
    deadline = time.time() + (timeout or WAIT_SECONDS)
    try:
        while time.time() < deadline:
            typ, data = server.search(None, 'ALL')
            all_ids = data[0].split()
            candidate_ids = [i for i in all_ids if i not in known_ids]
            matched_any = None
            matched_keyword = None
            for num in candidate_ids:
                typ, fetch_data = server.fetch(num, '(RFC822)')
                msg = email_lib.message_from_bytes(fetch_data[0][1])
                subject = _decode_header(msg['subject'])
                logger.info(f"[诊断] 新邮件主题: {subject[:80]}")
                content = f"{subject}\n{_get_body(msg)}"
                match = re.search(CODE_PATTERN, content)
                if not match:
                    continue
                if matched_any is None:
                    matched_any = match.group(1)
                if any(k in content for k in CODE_KEYWORDS):
                    matched_keyword = match.group(1)
                    break
            code = matched_keyword or matched_any
            if code:
                logger.info(f"提取到验证码: {code}")
                return code
            logger.info(f"等待邮箱中，剩余 {int(deadline - time.time())} S")
            time.sleep(POLL_INTERVAL)
        _dump_recent_mails(server, logger, known_ids)
        return None
    finally:
        try:
            server.close()
            server.logout()
        except Exception:
            pass


# ==========================================
# 8. 浏览器
# ==========================================
def launch_browser(logger=None):
    """启动浏览器。

    每次都用全新的随机 user-data-dir（干净 cookie / localStorage），
    并抹掉常见的自动化特征，降低被站点风控识别的概率。
    """
    # auto_port() 会自动分配一个全新的临时 user-data-dir（PortFinder），
    # 每次运行都是干净 profile。千万不要再手动 set_user_data_path()——
    # 那会把 is_auto_port 置为 False，导致 address 为空并报
    # "not enough values to unpack (expected 2, got 1)"。
    co = ChromiumOptions().auto_port()
    co.headless(HEADLESS)
    co.set_argument('--no-sandbox')
    if HEADLESS:
        co.set_argument('--headless=new')
    co.set_argument('--disable-gpu')
    co.set_argument('--blink-settings=imagesEnabled=false')
    co.set_user_agent(USER_AGENT)

    # 抹掉自动化特征
    co.set_argument('--disable-blink-features=AutomationControlled')

    browser_path = BROWSER_PATH if BROWSER_PATH and os.path.exists(BROWSER_PATH) else ""
    if not browser_path:
        for path in BROWSER_CANDIDATES:
            if os.path.exists(path):
                browser_path = path
                break
    if browser_path:
        co.set_paths(browser_path=browser_path)
    co.remove_extensions()
    browser = ChromiumPage(co)
    return browser, browser.latest_tab


# ==========================================
# 9. 注册主流程
# ==========================================
class LajiaoyunSignup:
    def __init__(self):
        self.logger = logging_init(SITE_NAME)
        self.browser = None
        self.tab = None
        self.sign_email = None
        self.number = None
        self.code = None
        self.result = None
        self.known_mail_ids = None

    # ---------- 工具：多重选择器查找 ----------
    def _find(self, locators, timeout=5, required=True):
        for locator in locators:
            try:
                ele = self.tab.ele(locator, timeout=timeout)
                if ele:
                    return ele
            except Exception as e:
                self.logger.debug(f"定位失败 {locator}: {e}")
        if required:
            raise ValueError(f"未找到元素，尝试过: {locators}")
        return None

    def _find_button_by_text(self, text, timeout=5):
        """兼容“发送验证码60 s”这类带倒计时的按钮文案。"""
        try:
            eles = self.tab.eles(f'text={text}', timeout=timeout)
        except Exception:
            eles = []
        for ele in eles:
            tag = str(getattr(ele, 'tag', '')).lower()
            if tag in ('button', 'a', 'span', 'div') and ele.text.strip().startswith(text):
                return ele
        return self._find([f'text={text}'], timeout=timeout, required=False)

    def _select_email_domain(self, domain):
        """站点把邮箱拆成「输入框 + 域名下拉」，这里选中对应域名。"""
        sel = self.tab.ele('css=.ant-select-selection', timeout=5)
        if not sel:
            self.logger.warning("未找到域名下拉框，跳过选择")
            return
        sel.click()
        time.sleep(0.5)
        for item in self.tab.eles('css=.ant-select-dropdown-menu-item', timeout=5):
            if item.text.strip() == domain:
                item.click()
                self.logger.info(f"已选择邮箱域名: {domain}")
                return
        raise ValueError(f"域名选项中没有 {domain}")

    @staticmethod
    def _extract_link(text):
        patterns = [
            r'https?://[^\s"\'<>]+\.ya?ml[^\s"\'<>]*',
            r'https?://[^\s"\'<>]+/api/v1/user/[^\s"\'<>]+',
            r'https?://[^\s"\'<>]+/(?:clash|sub|subscribe|subscription)[^\s"\'<>]*',
            r'(?:clash|trojan|vless|vmess)://[^\s"\'<>]+',
        ]
        for pattern in patterns:
            match = re.search(pattern, text or '', re.I)
            if match:
                return match.group(0)
        return None

    def screenshot(self, name):
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        path = os.path.join(SCREENSHOT_DIR, f"{SITE_NAME}_{name}.png")
        self.tab.get_screenshot(path=path, full_page=True)
        self.logger.info(f"截图已保存: {path}")

    # ---------- 站点步骤 ----------
    def open_page(self):
        self.tab.get(REGISTER_URL)
        self.logger.info(f"打开 {SITE_NAME} 注册页")
        # 导航完成后再抹掉 webdriver 标记，否则会被页面跳转覆盖掉。
        # 配合 launch_browser 里的 --disable-blink-features 一起用。
        try:
            self.tab.run_js(
                "Object.defineProperty(navigator, 'webdriver', "
                "{get: () => undefined});")
        except Exception:
            pass
        time.sleep(2)
        self.screenshot("打开网页")

    @staticmethod
    def _human_pause(min_s=0.4, max_s=1.3):
        """随机真人停顿，避免毫秒级连续操作暴露自动化。"""
        time.sleep(random.uniform(min_s, max_s))

    @staticmethod
    def _type_slowly(ele, text, min_s=0.03, max_s=0.11):
        """逐字符输入，模拟真人打字节奏（DrissionPage 的 input 不支持 interval）。"""
        for ch in text:
            ele.input(ch)
            time.sleep(random.uniform(min_s, max_s))

    def fill_form(self):
        email_ele = self._find([
            'css=input[placeholder="邮箱"]',
            'css=input[type=email]',
            'css=input[placeholder*="@"]',
            'css=input[name*=email i]',
        ])
        local_part, _, suffix = self.sign_email.rpartition('@')
        # 真人打字不是一瞬间完成的：逐字符输入
        self._type_slowly(email_ele, local_part)
        self._human_pause()
        self._select_email_domain('@' + suffix)
        self.logger.info(f"输入邮箱成功: {self.sign_email}")
        self.screenshot("输入邮箱")

        pwd_eles = self.tab.eles('css=input[type=password]', timeout=3)
        if pwd_eles:
            self._human_pause()
            self._type_slowly(pwd_eles[0], PASSWORD)
            self._human_pause()
            if len(pwd_eles) > 1:
                self._type_slowly(pwd_eles[1], PASSWORD)
            self.logger.info("输入密码完成")

        checkbox = self._find([
            'css=input[type=checkbox]',
            'text=我已阅读并同意',
        ], required=False)
        if checkbox:
            self._human_pause(0.6, 1.5)
            try:
                checkbox.click(by_js=True)
            except Exception:
                checkbox.click()
            self.logger.info("点击我同意")
        self.screenshot("点击我同意")

    def _collect_send_diagnostics(self):
        """采集「点完发送验证码」之后的现场，用于判断站点到底受理了没有。

        记录三样东西：
        1) 网络接口响应（状态码 + body 片段）
        2) 页面上的提示文字（Ant Design message / alert / toast）
        3) 发送按钮当前文本（进入 60s 倒计时 = 请求被受理）
        """
        # 1) 接口响应
        try:
            for _ in range(8):
                try:
                    res = self.tab.listen.wait(timeout=1).response
                except Exception:
                    break
                body = res.body
                body = body if isinstance(body, str) else str(body)
                self.logger.info(
                    f"[诊断] 发码接口: {str(res.url)[:150]} => {body[:400]}")
        except Exception as e:
            self.logger.warning(f"[诊断] 采集接口响应失败: {e}")

        # 2) 页面提示文字
        try:
            tips = self.tab.run_js("""
                return Array.from(document.querySelectorAll(
                  '.ant-message, .ant-notification, .ant-alert, [class*=toast], [class*=message]'
                )).map(function(e){return (e.innerText||'').trim();})
                  .filter(function(t){return t.length>0;}).slice(0,8);
            """)
            if tips:
                self.logger.warning(f"[诊断] 页面提示: {tips}")
            else:
                self.logger.info("[诊断] 页面无可见提示")
        except Exception as e:
            self.logger.warning(f"[诊断] 抓页面提示失败: {e}")

        # 3) 按钮状态（倒计时说明请求受理）
        try:
            btn = (self._find_button_by_text('发送验证码', timeout=1)
                   or self._find_button_by_text('重新发送', timeout=1)
                   or self._find_button_by_text('获取验证码', timeout=1))
            text = (btn.text or '').strip() if btn else ''
            self.logger.info(f"[诊断] 发送按钮当前文本: {text!r}")
            if re.search(r'\d+\s*s|\d+秒|重新发送', text):
                self.logger.info("[诊断] 按钮进入倒计时，发码请求已被站点受理")
            else:
                self.logger.warning("[诊断] 按钮无倒计时，发码请求可能未被受理")
        except Exception as e:
            self.logger.warning(f"[诊断] 检查按钮状态失败: {e}")

    def send_code(self):
        btn = (self._find_button_by_text('发送验证码')
               or self._find_button_by_text('获取验证码'))
        if not btn:
            raise ValueError("未找到发送验证码按钮")
        # 点击前开监听，抓发码接口的返回（targets='api' 覆盖绝大多数后端接口）
        try:
            self.tab.listen.start(targets='api')
        except Exception:
            pass
        btn.click()
        self.logger.info("发送验证码按钮已点击")
        time.sleep(3)
        self._collect_send_diagnostics()
        self.screenshot("发完邮件")

    def submit(self):
        code_ele = self._find([
            'css=input[placeholder*="验证码"]',
            'css=input[placeholder*="code" i]',
            'css=input[type=text][maxlength="6"]',
        ], required=False)
        if code_ele:
            code_ele.input(self.code or '')
            self.logger.info("输入验证码完成")
        else:
            self.logger.warning("未找到验证码输入框，继续尝试提交")

        btn = self._find_button_by_text('注册')

        # 仿照原仓库 coco.py：点击注册前先把计数器 +1 写回本地文件。
        # 这样即使后面的登录 / 提取订阅失败，下次运行也会换下一个邮箱，
        # 不会卡在同一个邮箱上反复注册。
        write_counter(self.number + 1, self.logger)

        btn.click()
        self.logger.info("注册按钮已点击")
        time.sleep(3)
        dashboard_url = self.tab.url
        self.screenshot("点击注册后")
        if '#/login' in dashboard_url or '#/dashboard' in dashboard_url:
            self.logger.info(f"注册后已跳转: {dashboard_url}")
        else:
            # 原仓库 coco.py 不强制校验注册后的跳转，这里也只记警告。
            # 后面的 login() 会主动打开登录页，照样能取到订阅链接。
            self.logger.warning(f"注册后仍停留在 {dashboard_url}，继续尝试登录取订阅")

    def login(self):
        if '#/login' not in self.tab.url:
            self.tab.get(LOGIN_URL)
        time.sleep(1)
        self.tab.ele('css=input[placeholder="邮箱"]', timeout=5).input(self.sign_email)
        self.tab.ele('css=input[placeholder="密码"]', timeout=5).input(PASSWORD)
        btn = self._find_button_by_text('登录')
        if not btn:
            raise ValueError("未找到登录按钮")

        self.tab.listen.start(targets='getSubscribe')
        btn.click()
        self.logger.info("登录按钮已点击")
        time.sleep(4)
        self.screenshot("登录后")
        if '#/dashboard' not in self.tab.url:
            raise ValueError(f"登录后未进入面板，当前 URL: {self.tab.url}")

    def extract_result(self):
        self.login()
        link = None
        for _ in range(10):
            try:
                res = self.tab.listen.wait(timeout=2).response
                body = res.body
                if isinstance(body, dict):
                    subscribe_url = (body.get('data') or {}).get('subscribe_url')
                    if subscribe_url:
                        link = subscribe_url
                        break
            except Exception:
                break
        if not link:
            link = self._extract_link(self.tab.html)
        if not link:
            self.logger.warning("未提取到订阅链接，请查看截图与日志")
            return None
        self.logger.info(f"成功获取订阅链接: {link}")

        try:
            res = requests.get(link, headers={"User-Agent": "clash"}, timeout=20)
            res.raise_for_status()
            os.makedirs(OUTPUT_DIR, exist_ok=True)
            yaml_path = os.path.join(OUTPUT_DIR, f"{SITE_NAME}.yaml")
            with open(yaml_path, "w", encoding="utf-8") as f:
                f.write(res.text.replace('enable: true', 'enable: false'))
            self.logger.info(f"Clash 配置已保存: {yaml_path}")
        except Exception as e:
            self.logger.warning(f"下载 Clash 配置失败: {e}")
        return link

    def save_result(self):
        if not self.result:
            return
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        with open(RESULT_FILE, "a", encoding="utf-8") as f:
            f.write(f"{SITE_NAME}\t{self.sign_email}\t{self.result}\n")
        self.logger.info(f"结果已写入: {RESULT_FILE}")

    def _mark_failure(self, error, error_stack):
        """写失败标记，让 workflow 在上传完日志/截图后再把 job 标红。"""
        try:
            os.makedirs(OUTPUT_DIR, exist_ok=True)
            with open(os.path.join(OUTPUT_DIR, "FAILED.txt"), "w",
                      encoding="utf-8") as f:
                f.write(f"当前邮箱: {self.sign_email}\n")
                f.write(f"错误信息: {error}\n\n{error_stack}")
            self.logger.info("失败标记已写入 output/FAILED.txt")
        except Exception as e:
            self.logger.warning(f"写失败标记失败: {e}")

    def run(self):
        try:
            # 1. 从 GitHub 在线取邮箱池 + 计数器
            self.sign_email, self.number = next_email(self.logger)

            # 2. 初始化浏览器
            self.browser, self.tab = launch_browser(self.logger)
            self.logger.info("浏览器已启动")

            # 3~8. 站点步骤
            self.open_page()
            self.fill_form()
            self.known_mail_ids = get_known_mail_ids(self.logger)
            self.send_code()
            self.screenshot("发完验证码")

            self.code = wait_for_code(self.logger, self.known_mail_ids)
            if not self.code and SEND_CODE_RETRY:
                # 站点偶尔会漏发第一封；重发一次并刷新「旧邮件」基线后再等一轮。
                self.logger.warning("首轮未收到验证码，重新点击发送验证码")
                self.known_mail_ids = get_known_mail_ids(self.logger)
                self.send_code()
                self.code = wait_for_code(self.logger, self.known_mail_ids)
            if not self.code:
                raise TimeoutError(
                    f"{WAIT_SECONDS} 秒内未获取到验证码（已重试 {SEND_CODE_RETRY} 次）")
            self.logger.info("已获取验证码")

            self.submit()
            self.screenshot("提交后")

            self.result = self.extract_result()
            if not self.result:
                raise ValueError("未能提取注册结果")

            # 9. 保存结果 + 通知（计数器已在 submit() 点注册前推进）
            self.save_result()
            send_notification(
                title=f"🎉 {SITE_NAME} 注册成功",
                content=f"邮箱: {self.sign_email}\n结果: {self.result}",
            )
        except Exception as error:
            error_stack = "".join(traceback.format_exc())
            self.logger.error(f"脚本执行报错:\n{error_stack}")
            send_notification(
                title=f"❌ {SITE_NAME} 脚本报错",
                content=(f"当前邮箱: {self.sign_email}\n"
                         f"错误信息: {error}\n\n详细堆栈:\n{error_stack}"),
            )
            # 不再 raise：脚本正常退出（exit 0），保证 workflow 的
            # Commit / Upload artifacts 步骤能执行，把日志和截图保存下来。
            # 失败状态写进标记文件，由 workflow 最后一步据此让 job 变红。
            self._mark_failure(error, error_stack)
        finally:
            if self.browser:
                self.browser.quit()
                self.logger.info("浏览器已关闭，主流程结束")


if __name__ == '__main__':
    LajiaoyunSignup().run()
