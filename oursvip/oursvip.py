# -*- coding: utf-8 -*-
"""
我享云 (service.oursvip.com) 自动注册脚本
流程：
  浏览器自动化填表 -> 监听发码接口 -> IMAP 收验证码 -> 提交注册 -> 抓取订阅链接 -> 微信推送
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
    """记录本次运行结果（不含订阅链接/密码等敏感信息）。"""
    status = {
        "result": result,
        "stage": stage,
        "used_number": used_number,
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

    # 尝试即消耗序号：不管成败这个邮箱只用一次，避免注册成功但抓链接
    # 失败时重试撞"已注册"永久卡死（简单版修复）
    used_number = number
    with open(NUM_FILE, "w", encoding="utf-8") as f:
        f.write(str(number + 1))
    logger.info(f"序号已消耗: {used_number}，下次使用: {number + 1}")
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
        co.headless(True)
        co.set_argument("--no-sandbox")
        co.set_argument("--headless=new")
        co.set_argument("--disable-gpu")
        co.set_argument("--blink-settings=imagesEnabled=false")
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

        def inp(placeholder, value):
            ele = tab.ele(f'css=input[placeholder="{placeholder}"]', timeout=10)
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
            email_ele = tab.ele('css=input[placeholder="邮箱"]', timeout=10)
            if email_ele and not (email_ele.attr("value") or "").strip():
                inp("邮箱", sign_prefix)
        send_btn = tab.ele('xpath://button[contains(., "发送")]', timeout=10)
        if not send_btn:
            raise ValueError("未找到发送验证码按钮")

        tab.listen.start(targets="sendEmailVerify")
        send_btn.click()
        logger.info("已点击发送验证码按钮，等待接口响应...")

        send_pkt = tab.listen.wait(timeout=12)
        tab.listen.stop()
        if not send_pkt:
            tab.get_screenshot(path=os.path.join(HERE, "debug_send_fail.png"), full_page=True)
            raise RuntimeError("未捕获到 sendEmailVerify 请求（可能触发了人机验证或前端未发包）")

        send_body = send_pkt.response.body
        logger.info(f"发码接口响应: {str(send_body)[:300]}")
        if isinstance(send_body, dict) and send_body.get("data") is not True and send_body.get("status") == "fail":
            raise RuntimeError(f"发码接口返回失败: {send_body}")

        # 填写密码
        inp("密码", PASSWORD)
        inp("再次输入密码", PASSWORD)
        logger.info("密码输入完成")

        # 等待验证码（校验目标邮箱地址）
        code = wait_verify_code(known_map, expect_addr=sign_email, timeout=300)
        inp("邮箱验证码", code)
        tab.get_screenshot(path=os.path.join(HERE, "02_filled.png"), full_page=True)

        # 监听注册与订阅响应
        tab.listen.start(targets=["passport/auth/register", "user/getSubscribe"])
        reg_btn = tab.ele("css=button.h-9.w-full.rounded-md", timeout=10)
        if not reg_btn:
            reg_btn = tab.ele('xpath://button[@type="submit" or contains(., "注册")]', timeout=10)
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
                logger.info("注册响应已收到（不记录 token）")
                if isinstance(body, dict):
                    auth_data = (body.get("data") or {}).get("auth_data")
            elif "user/getSubscribe" in url_str:
                link = extract_subscribe(body)
                if link:
                    break

        # 若注册后未自动触发 getSubscribe，手动跳转仪表盘捕获
        if not link:
            try:
                tab.get(DASHBOARD_URL, timeout=30)
                pkt = tab.listen.wait(timeout=12)
                if pkt:
                    link = extract_subscribe(pkt.response.body)
            except Exception as e:
                logger.warning(f"跳转仪表盘捕获订阅失败: {e}")
        tab.listen.stop()

        if not link and auth_data:
            link = fetch_subscribe_via_api(auth_data)

        if not link:
            with open(HTML_FILE, "w", encoding="utf-8") as f:
                f.write(tab.html)
            link = extract_subscribe(tab.html)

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
