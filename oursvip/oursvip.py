# -*- coding: utf-8 -*-
"""
我享云 (service.oursvip.com) 自动注册脚本
流程：
  浏览器自动化填表 -> 监听发码接口 -> IMAP 收验证码 -> 提交注册 -> 抓取订阅链接 -> 微信推送
版本: 2026-12-31-invite9c-bridge-fix
  上游 2026-12-25 中午开启强制邀请码 (guest/comm/config is_invite_force=1)，
  注册页新增「邀请码（必填）」；旧脚本不填邀请码，前端校验不过、注册请求
  根本不发出，表现为 capture 阶段拿不到订阅链接。本版注册前先做邀请码
  预检并取得邀请码，拿不到时在消耗邮箱序号/发验证码之前明确报错停下。
"""

import ast
import email
import imaplib
import json
import logging
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from email.header import decode_header

import requests
from bs4 import BeautifulSoup
from DrissionPage import ChromiumOptions, ChromiumPage

# ============================================================
# 1. 常量配置
# ============================================================
SITE = "https://service.oursvip.com"
REGISTER_URL = SITE + "/#/register"
DASHBOARD_URL = SITE + "/#/dashboard"

SC_KEY = "8b2jMqbzZj9YvGvIcvlSY7V00"
PUSH_URL = f"https://wx.xtuis.cn/{SC_KEY}.send"

EMAIL_ADDRESS = "luo1764682172@163.com"
PASSWORD = "11111111"

HERE = os.path.dirname(os.path.abspath(__file__))
NUM_FILE = os.path.join(HERE, "oursvipnum.txt")
URL_FILE = os.path.join(HERE, "oursvipurls.txt")
LOG_FILE = os.path.join(HERE, "oursvip.log")
STATUS_FILE = os.path.join(HERE, "status.json")
HTML_FILE = os.path.join(HERE, "debug_browser.html")

SESSION = requests.Session()
SESSION.trust_env = False  # 该站点走代理会超时，强制直连


def send_notification(title, content):
    try:
        r = SESSION.get(PUSH_URL, params={"text": title, "desp": content}, timeout=15)
        return r.text
    except Exception as e:
        print(f"发送通知失败: {e}")


def logging_init():
    logger = logging.getLogger("oursvip_logger")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(sh)
        logger.addHandler(fh)
    return logger


logger = logging_init()


def write_status(result, stage, used_number):
    """记录本次运行结果（不含订阅链接/密码等敏感信息）。

    seed_number = 上次成功注册的邮箱序号，下次可尝试用该账号登录
    生成邀请码（自链式邀请）；失败时保留旧值不覆盖。
    """
    seed_number = used_number if result == "success" else None
    if seed_number is None:
        try:
            with open(STATUS_FILE, encoding="utf-8") as f:
                seed_number = json.load(f).get("seed_number")
        except Exception:
            seed_number = None
    status = {
        "result": result,
        "stage": stage,
        "used_number": used_number,
        "seed_number": seed_number,
        "time": datetime.now(timezone.utc).isoformat(),
    }
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)
        f.write("\n")


# ============================================================
# 2. 163 邮箱 IMAP 收验证码
# ============================================================
def imap_connect():
    imaplib.Commands["ID"] = ("NONAUTH", "AUTH", "SELECTED")
    server = imaplib.IMAP4_SSL(host="imap.163.com", port=993)
    args = ("name", "imaplib", "version", "1.0.0")
    typ, dat = server._simple_command("ID", '("' + '" "'.join(args) + '")')
    server._untagged_response(typ, dat, "ID")
    server.login(EMAIL_ADDRESS, os.environ.get("ydyp", ""))
    server.select("INBOX")
    return server


def list_mailboxes(server):
    """列出 163 邮箱的全部文件夹（含广告/垃圾邮件箱）。"""
    typ, data = server.list()
    boxes = []
    for item in data or []:
        s = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
        m = re.search(r'"([^"]+)"\s*$', s)
        if m:
            boxes.append(m.group(1))
    if "INBOX" not in boxes:
        boxes.insert(0, "INBOX")
    return boxes


def get_mail_ids(server, box="INBOX"):
    """用 UID 追踪邮件，给文件夹名加双引号以兼容 163 中文文件夹编码。"""
    typ, _ = server.select(f'"{box}"', readonly=True)
    if typ != "OK":
        return []
    typ, data = server.uid("search", None, "ALL")
    return data[0].split() if data and data[0] else []


def snapshot_mailboxes(server):
    result = {}
    for box in list_mailboxes(server):
        try:
            result[box] = set(get_mail_ids(server, box))
        except Exception:
            continue
    logger.info("邮箱文件夹快照: " + ", ".join(f"{k}:{len(v)}" for k, v in result.items()))
    return result


def extract_code_from_mail(server, num, box="INBOX", expect_addr=None):
    typ, _ = server.select(f'"{box}"', readonly=True)
    if typ != "OK":
        return None
    typ, fetch_data = server.uid("fetch", num, "(RFC822)")
    if not fetch_data or not fetch_data[0]:
        return None
    msg = email.message_from_bytes(fetch_data[0][1])

    # 校验邮件头中是否包含当前目标注册邮箱，避免误抓其他邮件的数字
    if expect_addr:
        header_blob = " ".join(
            str(msg.get(h, "")) for h in ("To", "Delivered-To", "X-Forwarded-To", "Cc", "Received")
        )
        if expect_addr.lower() not in header_blob.lower():
            logger.info(f"[{box}] UID={num} 收件地址不匹配，跳过")
            return None

    subject_parts = decode_header(msg.get("subject") or "")
    subject = "".join(
        part.decode(charset or "utf-8") if isinstance(part, bytes) else part
        for part, charset in subject_parts
    )

    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() in ("text/plain", "text/html") and "attachment" not in str(
                part.get("Content-Disposition")
            ):
                charset = part.get_content_charset() or "utf-8"
                body = part.get_payload(decode=True).decode(charset, errors="replace")
                if body.strip():
                    break
    else:
        charset = msg.get_content_charset() or "utf-8"
        body = msg.get_payload(decode=True).decode(charset, errors="replace")

    if "<html" in body.lower():
        body = BeautifulSoup(body, "html.parser").get_text(separator=" ", strip=True)
    text = re.sub(r"\s+", " ", subject + " " + body)

    for pattern in [
        r"邮箱验证代码为[:：]?\s*([a-zA-Z0-9]{4,12})",
        r"验证码(?:为|是)?[:：]?\s*([a-zA-Z0-9]{4,12})",
        r"(?:code|Code|CODE)[:=：]?\s*([a-zA-Z0-9]{4,12})",
        r"\b(\d{6})\b",
    ]:
        m = re.search(pattern, text)
        if m:
            return m.group(1)
    logger.info(f"邮件主题「{subject}」未匹配到验证码")
    return None


def wait_verify_code(known_map, expect_addr, timeout=300):
    """轮询所有文件夹，只处理发给 expect_addr 的新邮件（按 UID），返回验证码。"""
    server = imap_connect()
    boxes = list_mailboxes(server)
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            try:
                for box in boxes:
                    ids = get_mail_ids(server, box)
                    new_ids = [i for i in ids if i not in known_map.get(box, set())]
                    if new_ids:
                        logger.info(f"[{box}] 检测到 {len(new_ids)} 封新邮件")
                    for num in reversed(new_ids):
                        code = extract_code_from_mail(server, num, box, expect_addr=expect_addr)
                        known_map.setdefault(box, set()).add(num)
                        if code:
                            logger.info("提取验证码成功（不记录验证码）")
                            return code
            except Exception as e:
                logger.warning(f"读取邮箱异常，重连: {e}")
                try:
                    server.logout()
                except Exception:
                    pass
                server = imap_connect()
                boxes = list_mailboxes(server)
            time.sleep(5)
    finally:
        try:
            server.logout()
        except Exception:
            pass
    raise TimeoutError("等待验证码超时")


# ============================================================
# 3. 订阅链接提取
# ============================================================
def extract_subscribe(payload):
    """从接口响应 / HTML 中找出订阅地址，带简单打分。"""
    text = str(payload).replace("\\/", "/")
    urls = re.findall(r"https?://[^\s\"'<>\\]+", text)
    best = None
    best_score = 0
    for url in urls:
        url = url.rstrip(".,);]}")
        low = url.lower()
        score = 0
        if "token=" in low:
            score += 5
        if "subscribe" in low or "/sub/" in low:
            score += 3
        if any(k in low for k in ("clash", "yaml", "v2ray")):
            score += 1
        if low.startswith(SITE.lower()) and "getsubscribe" in low and "token=" not in low:
            score -= 6  # API 端点本身，不是订阅地址
        if score > best_score:
            best, best_score = url, score
    return best


def fetch_subscribe_via_api(auth_data):
    """用注册返回的 auth_data 直接请求订阅接口（浏览器抓取失败时的兜底）。"""
    tokens = []
    if isinstance(auth_data, str):
        tokens.append(auth_data)
        parts = auth_data.split()
        if len(parts) > 1:
            tokens.append(parts[-1])
    elif isinstance(auth_data, dict):
        for key in ("token", "auth_data", "authorization", "Authorization"):
            if auth_data.get(key):
                tokens.append(str(auth_data[key]))

    for token in tokens:
        try:
            r = SESSION.get(
                SITE + "/api/v1/user/getSubscribe",
                headers={"Authorization": token, "Content-Type": "application/x-www-form-urlencoded"},
                timeout=20,
            )
            logger.info(f"getSubscribe 响应长度: {len(r.text)}（不记录内容）")
            link = extract_subscribe(r.text)
            if link:
                return link
        except Exception as e:
            logger.warning(f"API 抓取订阅失败: {e}")
    return None


# ============================================================
# 3.5 强制邀请码（2026-12-25 上游开启 is_invite_force）
# ============================================================
def invite_required(config):
    """guest/comm/config 是否要求必填邀请码。"""
    return bool(isinstance(config, dict) and config.get("is_invite_force"))


def pick_invite_code(codes):
    """从 invite/fetch 的 codes 里挑一个未使用的邀请码（不记录码值）。

    codes 元素可能是 dict（code/status 等字段）或纯字符串；status 为
    1/True/used 时视为已用跳过，其余优先取第一个。
    """
    if not codes:
        return None
    fallback = None
    for item in codes:
        if isinstance(item, str):
            code, used = item.strip(), False
        elif isinstance(item, dict):
            code = str(item.get("code") or "").strip()
            used = item.get("status") in (1, True, "1", "used") or bool(item.get("used_at"))
        else:
            continue
        if not code:
            continue
        if not used:
            return code
        if fallback is None:
            fallback = code
    return fallback


def _api_json(method, path, auth=None, **kw):
    headers = {"User-Agent": "Mozilla/5.0"}
    if auth:
        headers["Authorization"] = auth
    r = SESSION.request(method, SITE + path, headers=headers, timeout=20, **kw)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def invite_code_via_login(email, password, label):
    """登录已有账号取/生成邀请码；只记成败，不记录账号、密码、码值。"""
    try:
        status, body = _api_json(
            "POST", "/api/v1/passport/auth/login",
            json={"email": email, "password": password},
        )
        auth = (body.get("data") or {}).get("auth_data") if isinstance(body.get("data"), dict) else None
        if not auth:
            logger.warning(f"邀请码来源[{label}]登录失败: HTTP {status} {body.get('message', '')}")
            return None
        for attempt in range(2):
            _, body = _api_json("GET", "/api/v1/user/invite/fetch", auth=auth)
            codes = (body.get("data") or {}).get("codes") if isinstance(body.get("data"), dict) else None
            code = pick_invite_code(codes)
            if code:
                logger.info(f"已从[{label}]取得邀请码（不记录码值）")
                return code
            if attempt == 0:
                _api_json("GET", "/api/v1/user/invite/save", auth=auth)
        logger.warning(f"邀请码来源[{label}]无可用邀请码")
    except Exception as e:
        logger.warning(f"邀请码来源[{label}]异常: {type(e).__name__}")
    return None


def obtain_invite_code(emails, number):
    """按顺序取得邀请码；上游不强制时返回空串，强制但拿不到返回 None。

    来源: 1) 环境变量 OURSIP_INVITE_CODE（GitHub secret，人工放一个码）
          2) 环境变量种子账号 OURSIP_SEED_EMAIL / OURSIP_SEED_PASSWORD
          3) 上次成功注册的账号（status.json seed_number + 脚本密码）
    """
    try:
        _, body = _api_json("GET", "/api/v1/guest/comm/config")
        config = body.get("data") if isinstance(body, dict) else None
    except Exception as e:
        logger.warning(f"读取站点配置失败，按需要邀请码处理: {type(e).__name__}")
        config = {"is_invite_force": 1}
    if not invite_required(config):
        logger.info("站点当前不强制邀请码")
        return ""
    logger.info("站点强制邀请码，开始取得邀请码")
    code = (os.environ.get("OURSIP_INVITE_CODE") or "").strip()
    if code:
        logger.info("已从环境变量取得邀请码（不记录码值）")
        return code
    seed_email = (os.environ.get("OURSIP_SEED_EMAIL") or "").strip()
    seed_password = os.environ.get("OURSIP_SEED_PASSWORD") or ""
    if seed_email and seed_password:
        code = invite_code_via_login(seed_email, seed_password, "种子账号")
        if code:
            return code
    seed_number = None
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            seed_number = json.load(f).get("seed_number")
    except Exception:
        pass
    if isinstance(seed_number, int) and emails:
        seed_email = emails[seed_number % len(emails)] + "@outlook.com"
        code = invite_code_via_login(seed_email, PASSWORD, "上次成功账号")
        if code:
            return code
    return None


# ============================================================
# 4. 主流程
# ============================================================
def main():
    with open(os.path.join(HERE, "../email.txt"), "r", encoding="utf-8") as f:
        emails = ast.literal_eval(f.read())

    if not os.path.exists(NUM_FILE):
        with open(NUM_FILE, "w", encoding="utf-8") as f:
            f.write("0")
    with open(NUM_FILE, "r", encoding="utf-8") as f:
        try:
            number = int(f.read().strip())
        except ValueError:
            number = 0

    # 邀请码预检必须在消耗序号/发验证码之前：上游强制邀请码时拿不到码，
    # 注册请求根本发不出去，提前停下不浪费邮箱序号。
    invite_code = obtain_invite_code(emails, number)
    if invite_code is None:
        write_status("failed", "invite", number)
        raise RuntimeError(
            "站点强制邀请码但无可用邀请码：请在 GitHub secret 设置 "
            "OURSIP_INVITE_CODE，或设置种子账号 OURSIP_SEED_EMAIL/"
            "OURSIP_SEED_PASSWORD（已有账号登录后生成邀请码）"
        )

    # 序号只在发码接口成功后才消耗（invite7）：发码前失败（人机验证等）
    # 账号根本没注册，不该烧序号。发码成功后才写 number+1，避免注册成功
    # 但抓链接失败时重试撞"已注册"。
    used_number = number
    stage = "other"

    sign_prefix = emails[number % len(emails)]
    sign_email = sign_prefix + "@outlook.com"
    logger.info(f"准备注册邮箱: {sign_email}")

    try:
        # 先记录已有邮件，之后只认新邮件
        server = imap_connect()
        known_map = snapshot_mailboxes(server)
        server.logout()
        logger.info("已记录各文件夹邮件快照")

        co = ChromiumOptions().auto_port()
        # Turnstile 对 headless 判定更严（#25/#26 点中复选框仍不过）；
        # workflow 里用 xvfb 有头模式跑，OURSIP_HEADLESS=0 时不加 headless
        if os.environ.get("OURSIP_HEADLESS", "1") != "0":
            co.headless(True)
            co.set_argument("--headless=new")
        co.set_argument("--no-sandbox")
        co.set_argument("--disable-gpu")
        co.set_argument("--window-size=1280,900")
        if os.environ.get("OURSIP_CLOAK") == "1":
            # CloakBrowser: 源码级指纹补丁的 Chromium，试过 Turnstile（invite8）
            from cloakbrowser import ensure_binary
            from cloakbrowser.config import get_default_stealth_args
            cloak_path = ensure_binary()
            logger.info(f"使用 CloakBrowser 二进制: {cloak_path}")
            for arg in get_default_stealth_args():
                co.set_argument(arg)
            co.set_paths(browser_path=cloak_path)
            # 品赞国内优质池 IP 作出口（invite9）：GitHub 机房 IP 过不了
            # Turnstile，换国内设备 IP。提取链接只在 secret 里，不进日志。
            ipzan_url = os.environ.get("IPZAN_EXTRACT_URL", "").strip()
            if ipzan_url:
                import requests as _rq
                _d = _rq.get(ipzan_url, timeout=20).json()
                _lst = (_d.get("data") or {}).get("list") or []
                if _d.get("code") != 0 or not _lst:
                    raise RuntimeError(f"品赞提取失败 code={_d.get('code')}")
                _x = _lst[0]
                # DrissionPage 稳定版 set_proxy 不支持账密，起自带本地桥接
                # 注入 Proxy-Authorization（pproxy 在 runner 上起不来，弃用）
                import socket as _sock
                import threading as _th
                import base64 as _b64
                import select as _sel
                _auth = _b64.b64encode(
                    f"{_x['account']}:{_x['password']}".encode()).decode()
                _up = (_x['ip'], int(_x['port']))
                def _handle(_c):
                    try:
                        _data = b''
                        while b'\r\n\r\n' not in _data:
                            _chunk = _c.recv(65536)
                            if not _chunk:
                                return
                            _data += _chunk
                        _head, _, _rest = _data.partition(b'\r\n\r\n')
                        _lines = _head.split(b'\r\n')
                        _method, _target = _lines[0].split(b' ')[:2]
                        _u = _sock.create_connection(_up, timeout=15)
                        if _method == b'CONNECT':
                            _u.sendall(b'CONNECT ' + _target + b' HTTP/1.1\r\nHost: '
                                       + _target + b'\r\nProxy-Authorization: Basic '
                                       + _auth.encode() + b'\r\n\r\n')
                            _resp = b''
                            while b'\r\n\r\n' not in _resp:
                                _chunk = _u.recv(65536)
                                if not _chunk:
                                    break
                                _resp += _chunk
                            if b' 200' not in _resp.split(b'\r\n')[0]:
                                _c.sendall(b'HTTP/1.1 502 Bad Gateway\r\n\r\n')
                                return
                            _c.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                            if _rest:
                                _u.sendall(_rest)
                        else:
                            _lines.insert(1, b'Proxy-Authorization: Basic '
                                          + _auth.encode())
                            _u.sendall(b'\r\n'.join(_lines) + b'\r\n\r\n' + _rest)
                        while True:
                            _r, _, _ = _sel.select([_c, _u], [], [], 60)
                            if not _r:
                                break
                            for _s in _r:
                                _chunk = _s.recv(65536)
                                if not _chunk:
                                    raise ConnectionError
                                (_u if _s is _c else _c).sendall(_chunk)
                    except Exception:
                        pass
                    finally:
                        try:
                            _c.close()
                        except Exception:
                            pass
                _srv = _sock.socket()
                _srv.setsockopt(_sock.SOL_SOCKET, _sock.SO_REUSEADDR, 1)
                _srv.bind(('127.0.0.1', 18080))
                _srv.listen(50)
                def _accept():
                    while True:
                        _conn, _ = _srv.accept()
                        _th.Thread(target=_handle, args=(_conn,),
                                   daemon=True).start()
                _th.Thread(target=_accept, daemon=True).start()
                # 预检：经桥接测出口，通不了就明确报错，不进注册流程
                try:
                    _chk = _rq.get('https://api.ipify.org', timeout=20,
                                   proxies={'http': 'http://127.0.0.1:18080',
                                            'https': 'http://127.0.0.1:18080'})
                    logger.info(f"品赞代理预检出口: {_chk.text.strip()[:45]}")
                except Exception as _e:
                    raise RuntimeError(f"品赞代理隧道不通（预检失败）: {type(_e).__name__}")
                co.set_proxy("http://127.0.0.1:18080")
                logger.info(f"已挂品赞代理出口（{_x.get('net', '')}，到期 {_x.get('expired', '')}）")
        else:
            co.set_argument("--disable-blink-features=AutomationControlled")
            if os.path.exists("/opt/google/chrome/google-chrome"):
                co.set_paths(browser_path="/opt/google/chrome/google-chrome")

        browser = ChromiumPage(co)
        tab = browser.latest_tab
    except Exception:
        write_status("failed", stage, used_number)
        raise


    try:
        stage = "register"
        tab.get(REGISTER_URL, timeout=30)
        tab.wait.doc_loaded()
        time.sleep(1.5)
        tab.get_screenshot(path=os.path.join(HERE, "01_open.png"), full_page=True)

        # CloakBrowser 指纹 locale 为英文，注册页 placeholder 变英文（#31 实测），中英都认
        PLACEHOLDER_ALT = {
            "邮箱": ["邮箱", "Email"],
            "密码": ["密码", "Password"],
            "再次输入密码": ["再次输入密码", "Enter password again"],
            "邮箱验证码": ["邮箱验证码", "Email verification code"],
        }

        def find_input(placeholder, timeout=10):
            for ph in PLACEHOLDER_ALT.get(placeholder, [placeholder]):
                ele = tab.ele(f'css=input[placeholder="{ph}"]', timeout=timeout)
                if ele:
                    return ele
            return None

        def inp(placeholder, value):
            ele = find_input(placeholder)
            if not ele:
                raise ValueError(f"找不到输入框: {placeholder}")
            ele.input(value)

        # 选择邮箱后缀 @outlook.com，并回读确认真的选上了。
        # 2026-12-17 两次失败就是点选没生效、后缀停在默认 @qq.com，
        # 前端校验不过、根本不发 sendEmailVerify 请求；只看"点过选项"
        # 不够，必须以界面上实际显示的后缀为准，没选上就重试。
        def current_suffix():
            ele = tab.ele("css=.n-base-selection-input", timeout=5)
            if not ele:
                return ""
            return (ele.text or ele.attr("value") or "").strip()

        def select_suffix(attempts=3):
            for attempt in range(1, attempts + 1):
                if "@outlook.com" in current_suffix():
                    return True
                tab.ele("css=.n-base-selection-input", timeout=10).click()
                time.sleep(0.8)
                for option in tab.eles("css=.n-base-select-option"):
                    if option.text.strip() == "@outlook.com":
                        option.click()
                        break
                time.sleep(0.8)
                shown = current_suffix()
                if "@outlook.com" in shown:
                    logger.info(f"已选择邮箱后缀 @outlook.com（第 {attempt} 次尝试）")
                    return True
                logger.warning(
                    f"邮箱后缀未选上（第 {attempt} 次，界面显示: {shown or '空'}），重试"
                )
            return False

        if not select_suffix():
            tab.get_screenshot(path=os.path.join(HERE, "debug_send_fail.png"), full_page=True)
            raise ValueError("邮箱后缀多次选择仍未切到 @outlook.com")

        # 填写邮箱并精准定位“发送”按钮，同步监听发码接口响应
        inp("邮箱", sign_prefix)
        # 填邮箱后后缀可能被前端重置，点发送前再确认一次
        if "@outlook.com" not in current_suffix():
            logger.warning("填邮箱后后缀被重置，重新选择 @outlook.com")
            if not select_suffix():
                tab.get_screenshot(path=os.path.join(HERE, "debug_send_fail.png"), full_page=True)
                raise ValueError("邮箱后缀被重置后仍未切到 @outlook.com")
            email_ele = find_input("邮箱")
            if email_ele and not (email_ele.attr("value") or "").strip():
                inp("邮箱", sign_prefix)
        # 填写密码
        inp("密码", PASSWORD)
        inp("再次输入密码", PASSWORD)
        logger.info("密码输入完成")

        # 填写邀请码（强制时必填）并回读确认真的填上了
        if invite_code:
            invite_ele = (tab.ele('css=input[placeholder^="邀请码"]', timeout=5)
                          or tab.ele('css=input[placeholder^="Invitation Code"]', timeout=5))
            if not invite_ele:
                tab.get_screenshot(path=os.path.join(HERE, "debug_send_fail.png"), full_page=True)
                raise ValueError("站点强制邀请码但注册页找不到邀请码输入框")
            invite_ele.input(invite_code)
            time.sleep(0.5)
            shown = (invite_ele.attr("value") or "").strip()
            if shown != invite_code:
                invite_ele.clear()
                invite_ele.input(invite_code)
                time.sleep(0.5)
                shown = (invite_ele.attr("value") or "").strip()
            if shown != invite_code:
                raise ValueError("邀请码填写后回读不一致")
            logger.info("邀请码已填写并回读确认（不记录码值）")

        send_btn = tab.ele('xpath://button[contains(., "发送") or contains(., "Send")]', timeout=10)
        if not send_btn:
            raise ValueError("未找到发送验证码按钮")

        tab.listen.start(targets="sendEmailVerify")
        send_btn.click()
        logger.info("已点击发送验证码按钮，等待接口响应...")

        # Turnstile 人机验证：run #22/#23 实测弹窗停在「请验证您是真人」，
        # 不点复选框不会自动通过。轮询等待发码接口，期间定位 Turnstile
        # iframe 并点击其左侧复选框（坐标点击，iframe 内元素不可直接定位）。
        send_pkt = None
        _clicked_at = []
        for _elapsed in range(0, 90, 5):
            send_pkt = tab.listen.wait(timeout=5)
            if send_pkt:
                break
            if _elapsed in (5, 35):
                try:
                    _frames = tab.eles('css:iframe', timeout=3) or []
                    _target = None
                    for _f in _frames:
                        _src = (_f.attr("src") or "") + (_f.attr("title") or "")
                        if "challenges.cloudflare" in _src or "turnstile" in _src.lower():
                            _target = _f
                            break
                    if _target is None and _frames:
                        _target = _frames[-1]
                    if _target is not None:
                        _loc = _target.rect.location
                        _size = _target.rect.size
                        logger.info(f"Turnstile iframe: page_loc={_loc} size={_size}，点击复选框")
                        # 元素点击抛 ValueError（#24）；viewport 坐标会被重复减滚动（#25），
                        # actions 坐标点击要传页面坐标
                        tab.actions.move_to((_loc[0] + 20, _loc[1] + 32), duration=0.8).click()
                        _clicked_at.append(_elapsed)
                    else:
                        logger.warning("未找到 Turnstile iframe")
                except Exception as _e:
                    logger.warning(f"点击 Turnstile 复选框失败: {type(_e).__name__}: {str(_e)[:120]}")
        tab.listen.stop()
        if not send_pkt:
            tab.get_screenshot(path=os.path.join(HERE, "debug_send_fail.png"), full_page=True)
            raise RuntimeError("未捕获到 sendEmailVerify 请求（可能触发了人机验证或前端未发包）")

        send_body = send_pkt.response.body
        logger.info(f"发码接口响应: {str(send_body)[:300]}")
        if isinstance(send_body, dict) and send_body.get("data") is not True and send_body.get("status") == "fail":
            raise RuntimeError(f"发码接口返回失败: {send_body}")

        with open(NUM_FILE, "w", encoding="utf-8") as f:
            f.write(str(used_number + 1))
        logger.info(f"发码成功，序号已消耗: {used_number}，下次使用: {used_number + 1}")

        # 等待验证码（校验目标邮箱地址）
        code = wait_verify_code(known_map, expect_addr=sign_email, timeout=300)
        inp("邮箱验证码", code)
        tab.get_screenshot(path=os.path.join(HERE, "02_filled.png"), full_page=True)

        # 监听注册与订阅响应
        tab.listen.start(targets=["passport/auth/register", "user/getSubscribe"])
        reg_btn = tab.ele("css=button.h-9.w-full.rounded-md", timeout=10)
        if not reg_btn:
            reg_btn = tab.ele('xpath://button[@type="submit" or contains(., "注册") or contains(., "Register")]', timeout=10)
        reg_btn.click()
        stage = "capture"
        logger.info("已点击注册按钮")

        auth_data = None
        link = None
        for pkt in tab.listen.steps(timeout=15):
            url_str = pkt.url
            body = pkt.response.body
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except Exception:
                    pass
            if "passport/auth/register" in url_str:
                if isinstance(body, dict):
                    auth_data = (body.get("data") or {}).get("auth_data")
                    logger.info(
                        f"注册响应已收到: status={body.get('status')} "
                        f"message={str(body.get('message'))[:80]} auth={'有' if auth_data else '无'}（不记录 token）"
                    )
                else:
                    logger.warning("注册响应已收到但不是 JSON 对象")
            elif "user/getSubscribe" in url_str:
                link = extract_subscribe(body)
                logger.info(f"getSubscribe 响应已收到，提取链接: {'成功' if link else '失败'}")
                if link:
                    break

        # 若注册后未自动触发 getSubscribe，手动跳转仪表盘捕获
        if not link:
            logger.info(f"监听阶段未拿到链接: auth={'有' if auth_data else '无'}，跳转仪表盘再捕获")
            try:
                tab.get(DASHBOARD_URL, timeout=30)
                pkt = tab.listen.wait(timeout=12)
                if pkt:
                    link = extract_subscribe(pkt.response.body)
                    logger.info(f"仪表盘捕获 getSubscribe，提取链接: {'成功' if link else '失败'}")
                else:
                    logger.warning("仪表盘跳转后未捕获到 getSubscribe 请求（可能未登录/被退回登录页）")
            except Exception as e:
                logger.warning(f"跳转仪表盘捕获订阅失败: {e}")
        tab.listen.stop()

        if not link and auth_data:
            link = fetch_subscribe_via_api(auth_data)

        if not link:
            with open(HTML_FILE, "w", encoding="utf-8") as f:
                f.write(tab.html)
            link = extract_subscribe(tab.html)
            logger.warning(
                f"HTML 兜底提取: {'成功' if link else '失败'}，"
                f"页面含邀请码输入框: {'邀请码' in tab.html}，"
                f"页面含订阅字样: {'订阅' in tab.html}"
            )

        if not link:
            raise ValueError("未能通过任何途径找到订阅链接")

        logger.info("成功找到订阅链接（不记录链接）")
        with open(URL_FILE, "w", encoding="utf-8") as f:
            f.write(link + "\n")

        write_status("success", "capture", used_number)

        send_notification(
            title="🎉 我享云账号注册成功",
            content=f"邮箱: {sign_email}\n订阅链接:\n{link}",
        )
        print("SUBSCRIBE_LINK_CAPTURED")

    except Exception as error:
        write_status("failed", stage, used_number)
        exc_type, exc_value, exc_tb = sys.exc_info()
        stack = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logger.error(f"脚本执行报错:\n{stack}")
        send_notification(
            title="❌ 我享云注册脚本报错",
            content=f"邮箱: {sign_email}\n错误: {error}\n\n{stack}",
        )
        raise
    finally:
        browser.quit()
        logger.info("浏览器已关闭，主流程结束")


if __name__ == "__main__":
    main()
