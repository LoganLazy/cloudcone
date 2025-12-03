import time
import random
from datetime import datetime
import requests
import re

# =====================================================
# 配置区
# =====================================================

API_URL = "https://app.cloudcone.com/events/blackfriday-offers"

# 抢购条件：只抢 <= MAX_PRICE 美元
MAX_PRICE = 9.0

# 只抢 VPS
ONLY_VPS = True

# 轮询频率（基础 + 抖动）
CHECK_INTERVAL_BASE = 1.0
CHECK_INTERVAL_JITTER = 0.3

# 是否真正下单
AUTO_BUY_ENABLED = True
# 是否自动确认（走 /ajax/vps 下单），否则只打开页面
AUTO_CONFIRM_ENABLED = True

LOG_FILE = "cloudcone_bf.log"

# 你 url 里的 Cookie
RAW_COOKIE = """

""".strip()

HEADERS = {
    "accept": "application/json, text/javascript, */*; q=0.01",
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6",
    "referer": "https://app.cloudcone.com/events/blackfriday",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/142.0.0.0 Safari/537.36 Edg/142.0.0.0"
    ),
    "x-requested-with": "XMLHttpRequest",
}


# =====================================================
# 工具函数
# =====================================================

def parse_cookie_string(raw):
    cookies = {}
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            key, val = part.split("=", 1)
            cookies[key.strip()] = val.strip()
    return cookies


COOKIES = parse_cookie_string(RAW_COOKIE)


def log(*args):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] " + " ".join(str(a) for a in args)
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def fetch_offers(session: requests.Session):
    url = API_URL + f"?_t={int(time.time() * 1000)}"
    r = session.get(url, headers=HEADERS, cookies=COOKIES, timeout=10)
    return r.json()


def extract_cheap_offers(data):
    """
    从 /events/blackfriday-offers 返回的 JSON 里，抽取符合条件的套餐
    """
    result = []
    if not data or data.get("status") != 1:
        return result

    core = data.get("__data", {})
    vps = core.get("vps_data", {})
    sc2 = core.get("sc2_data", {})

    def check(i, tp):
        try:
            price = float(i.get("usd_price", 9999))
        except Exception:
            price = 9999
        if price <= MAX_PRICE:
            ii = dict(i)
            ii["usd_price"] = price
            ii["type"] = tp
            result.append(ii)

    for x in vps.values():
        check(x, "VPS")

    if not ONLY_VPS:
        for x in sc2.values():
            check(x, "SC2")

    return result


# =====================================================
# HTML 解析相关（自动确认用）
# =====================================================

def parse_locations_from_html(html: str):
    """
    从 VPS 创建页 HTML 里解析出所有可用 location value 列表（字符串）
    """
    m = re.search(r'<select[^>]+name="location"[^>]*>(.*?)</select>',
                  html, re.S | re.IGNORECASE)
    if not m:
        return []

    block = m.group(1)
    values = re.findall(r'<option[^>]*value="(\d+)"', block)
    seen = set()
    result = []
    for v in values:
        if v not in seen:
            seen.add(v)
            result.append(v)
    return result


def choose_location_any(locations):
    """
    你说“什么机房都可以”，那就选第一个（也可以改成 random.choice）
    """
    if not locations:
        return None
    return int(locations[0])


def parse_plan_from_html(html: str, default_plan: int):
    """
    从 HTML 里解析隐藏的 plan 值；解析不到就用默认的
    """
    m = re.search(r'name="plan"\s+value="(\d+)"', html)
    if m:
        return int(m.group(1))
    return int(default_plan)


def parse_token_from_html(html: str, default_token: str = ""):
    """
    从 HTML 里解析 js 里的 var _token = "xxxx"
    """
    m = re.search(r'var\s+_token\s*=\s*"([^"]+)"', html)
    if m:
        return m.group(1)
    return default_token


def parse_default_os_id(html: str, fallback: int = 1017):
    """
    找默认勾选的 OS（input radio name="os" checked），解析 value
    """
    m = re.search(
        r'<input[^>]+type="radio"[^>]+name="os"[^>]*checked[^>]*value="(\d+)"',
        html, re.I
    )
    if m:
        return int(m.group(1))
    # 再退一步：随便找一个 os 的 value
    m2 = re.search(
        r'<input[^>]+type="radio"[^>]+name="os"[^>]*value="(\d+)"',
        html, re.I
    )
    if m2:
        return int(m2.group(1))
    return fallback


def parse_default_contract(html: str, fallback: str = "Y"):
    """
    从 <select name="contract"> 里找选中的周期（一般就是 Y）
    """
    m = re.search(
        r'<select[^>]+name="contract"[^>]*>(.*?)</select>',
        html, re.S | re.I
    )
    if not m:
        return fallback
    block = m.group(1)

    m2 = re.search(
        r'<option[^>]+value="([A-Z])"[^>]*selected',
        block, re.S | re.I
    )
    if m2:
        return m2.group(1)

    m3 = re.search(
        r'<option[^>]+value="([A-Z])"',
        block, re.S | re.I
    )
    if m3:
        return m3.group(1)

    return fallback


# =====================================================
# 自动下单（含自动确认）
# =====================================================

def open_deploy_page(session: requests.Session, order_url: str):
    """
    打开 order_url 对应的 Deploy 页面，返回 (final_url, html)
    """
    full = "https://app.cloudcone.com" + order_url
    log("   -> 打开 Deploy 页面：", full)
    r = session.get(full, headers=HEADERS, cookies=COOKIES, timeout=10)
    log("   -> Deploy 页面 HTTP", r.status_code)
    return full, r.text


def auto_confirm_vps(session: requests.Session, order_url: str):
    """
    对 VPS 的 order_url 尝试自动确认（/ajax/vps）
    """
    # 先打开 Deploy 页面
    full_url, html = open_deploy_page(session, order_url)

    # 从 URL 里解析初始 plan_id & token（/vps/<id>/create?token=XXX）
    m_url = re.search(r"/vps/(\d+)/create\?token=([^&]+)", full_url)
    if not m_url:
        log("   -> order_url 不是标准 VPS 部署地址，放弃自动确认")
        return

    plan_id_raw = int(m_url.group(1))
    token_raw = m_url.group(2)

    # 页面里可能覆盖 plan
    real_plan_id = parse_plan_from_html(html, plan_id_raw)
    log(f"   -> 页面中发现 plan={real_plan_id}，覆盖原 id")

    # 解析可用机房
    locations = parse_locations_from_html(html)
    if not locations:
        log("   -> HTML 中未找到 location，无法自动确认，只能打开页面手动点 Deploy")
        return

    location = choose_location_any(locations)
    log(f"   -> 从页面解析到可用机房列表 {locations}，本次选择 location={location}")

    # 解析 OS / contract / _token
    os_id = parse_default_os_id(html, fallback=1017)
    contract = parse_default_contract(html, fallback="Y")
    csrf_token = parse_token_from_html(html, default_token="")

    hostname = f"bf-{real_plan_id}-{int(time.time())}.example.com"
    log(f"   -> hostname = {hostname}")
    log(f"   -> os={os_id}, contract={contract}, _token='{csrf_token}'")

    payload = {
        "plan": real_plan_id,
        "location": location,
        "os": os_id,
        "hostname": hostname,
        "contract": contract,
        "method": "provision",
    }

    if csrf_token:
        payload["_token"] = csrf_token

    log(f"   -> 提交 /ajax/vps 下单：plan={real_plan_id}, location={location}, os={os_id}")
    r2 = session.post(
        "https://app.cloudcone.com/ajax/vps",
        data=payload,
        headers=HEADERS,
        cookies=COOKIES,
        timeout=10,
    )
    log("   -> /ajax/vps HTTP", r2.status_code)

    try:
        js = r2.json()
    except Exception:
        log("   -> 返回内容不是 JSON：", r2.text[:200])
        return

    log("   -> 下单返回 JSON:", js)


def auto_buy_item(session: requests.Session, item: dict, bought_ids: set):
    """
    处理单个符合条件的套餐：
    - 如果 AUTO_CONFIRM_ENABLED=True，则尝试自动确认下单
    - 否则仅打开 Deploy 页面
    """
    item_id = item.get("id")
    name = item.get("name")
    price = item.get("usd_price")
    order_url = item.get("order_url", "")

    log(f"🚀 触发自动购买：{name} (${price}/YR) 原始plan_id={item_id}")
    log(f"   -> order_url = {order_url}")

    # 标记为已处理
    bought_ids.add(item_id)

    if not AUTO_BUY_ENABLED:
        log("   -> 当前是检测模式（AUTO_BUY_ENABLED=False），只打印不访问任何下单接口")
        return

    if not order_url:
        log("   -> 没有提供 order_url，无法自动打开部署页面")
        return

    if not AUTO_CONFIRM_ENABLED:
        # 只打开一次 Deploy 页面，方便你手动操作
        open_deploy_page(session, order_url)
        return

    # 真正自动确认：目前只对 VPS 的 /vps/<id>/create?token=XXX 做处理
    if "/vps/" in order_url:
        auto_confirm_vps(session, order_url)
    else:
        log("   -> 当前套餐不是 VPS（或 URL 格式特殊），暂不支持自动确认，只打开页面")
        open_deploy_page(session, order_url)


# =====================================================
# 主循环
# =====================================================

def main():
    log("====== CloudCone 自动抢购脚本启动 ======")
    log("MAX_PRICE =", MAX_PRICE)
    log("AUTO_BUY_ENABLED =", AUTO_BUY_ENABLED)
    log("AUTO_CONFIRM_ENABLED =", AUTO_CONFIRM_ENABLED)

    session = requests.Session()
    bought_ids = set()

    while True:
        try:
            data = fetch_offers(session)
            items = extract_cheap_offers(data)

            if items:
                # 只处理还没操作过的 ID
                new_items = [i for i in items if i["id"] not in bought_ids]

                if new_items:
                    log(f"🎯 本轮发现符合条件套餐 {len(new_items)} 个：")
                    for it in new_items:
                        log(f"  - [{it['type']}] {it['id']} | {it['name']} | ${it['usd_price']}/YR")

                    for it in new_items:
                        auto_buy_item(session, it, bought_ids)
                else:
                    log("有符合条件套餐，但这些 ID 已处理过，跳过。")
            else:
                log(f"无价格 <= ${MAX_PRICE} 的套餐。")

        except Exception as e:
            log("⚠ 错误：", e)

        # 睡一会儿，带点抖动
        dt = CHECK_INTERVAL_BASE + random.uniform(-CHECK_INTERVAL_JITTER, CHECK_INTERVAL_JITTER)
        dt = max(0.2, dt)
        time.sleep(dt)


if __name__ == "__main__":
    main()
