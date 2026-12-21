# -*- coding: utf-8 -*-
"""Trae CN / TRAE SOLO CN 每日自动签到

通过 HTTP API 调用官方签到接口（读取本地登录态，无需打开客户端）。
- 只读登录态与设备 ID 文件，不修改任何文件
- 不打印 token
- 结果写入同目录 checkin.log
"""
import base64
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

# Windows 控制台默认 GBK，中文/emoji 日志会花屏；跨平台无害兜底
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# ---- 配置 ----
AUTH_KEY = "iCubeAuthInfo://icube.cloudide"
API_BASE = "https://api.trae.cn/trae/api/v2/ug/checkin_credits"
REQ_SOURCE = 1  # 1=Trae CN IDE；2=SOLO/企业版（同一账号积分互通，用 1 即可）

# iCube 登录态解密常量（与 Trae 客户端加密格式对应）
HDR_LEN = 6
KEY_LEN = 32
HMAC_LEN = 64
URE = bytes([82,9,106,213,48,54,165,56,191,64,163,158,129,243,215,251,124,227,57,130,155,47,255,135,52,142,67,68,196,222,233,203,84,123,148,50,166,194,35,61,238,76,149,11,66,250,195,78,8,46,161,102,40,217,36,178,118,91,162,73,109,139,209,37])
DRE = bytes([31,221,168,51,136,7,199,49,177,18,16,89,39,128,236,95,96,81,127,169,25,181,74,13,45,229,122,159,147,201,156,239,160,224,59,77,174,42,245,176,200,235,187,60,131,83,153,97,23,43,4,126,186,119,214,38,225,105,20,99,85,33,12,125])

# 本机客户端应用数据目录名（%APPDATA% 下的文件夹名），两个客户端都扫、按 token 去重
APP_DIRS = ["Trae CN", "TRAE SOLO CN"]
EXTRA_PATHS = [
    # r"%APPDATA%\TRAE SOLO CN",   # APP_DIRS 已覆盖，一般不需要
]

DEVICE_ID_FALLBACK = ""  # 兜底设备ID，一般可自动读取

BASE_DIR = Path(__file__).parent
LOG_FILE = BASE_DIR / "checkin.log"


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def decrypt_auth(b64_text: str) -> dict:
    """解密 iCubeAuthInfo 加密串，返回含 token / userRegion 的 dict

    兼容两种存储格式：
    - 新版客户端：明文 JSON（直接以 { 开头），无需解密
    - 旧版客户端：base64 加密信封，按原算法解密
    """
    text = b64_text.strip()
    if text.startswith("{"):
        return json.loads(text)
    t = base64.b64decode(text)
    key = t[HDR_LEN:HDR_LEN + KEY_LEN]
    sha = hashlib.sha512(key).digest()
    xor = bytes(a ^ b for a, b in zip(URE, DRE))
    h = hashlib.sha512(sha + xor).digest()
    aes_key, iv = h[:16], h[16:32]
    ct = t[HDR_LEN + KEY_LEN:]
    plain = unpad(AES.new(aes_key, AES.MODE_CBC, iv).decrypt(ct), AES.block_size)
    return json.loads(plain[HMAC_LEN:].decode("utf-8"))


def scan_targets() -> list:
    """扫描目标 [(名称, storage.json 路径, 应用数据目录)]，按路径去重"""
    appdata = os.environ.get("APPDATA", "")
    targets = [(n, Path(appdata) / n / "User" / "globalStorage" / "storage.json",
                Path(appdata) / n) for n in APP_DIRS]
    for raw in EXTRA_PATHS:
        # 展开 %APPDATA%/%USERPROFILE% 等全部环境变量，避免拼出非法路径
        p = Path(os.path.expandvars(raw)).expanduser()
        if p.suffix.lower() == ".json":
            app_dir = p.parents[2] if len(p.parents) > 2 else p.parent
            targets.append((p.parent.name, p, app_dir))
        else:
            targets.append((p.name, p / "User" / "globalStorage" / "storage.json", p))
    seen, uniq = set(), []
    for name, sf, d in targets:
        if str(sf).lower() not in seen:
            seen.add(str(sf).lower())
            uniq.append((name, sf, d))
    return uniq


def _expires_at(auth: dict) -> datetime:
    """登录态的 expiredAt（UTC），解析不了时视为最早，便于让新鲜的那份胜出"""
    raw = auth.get("expiredAt")
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime.min


def _identity(auth: dict) -> str:
    """账号标识：同一账号在不同客户端 userId 相同、token 不同"""
    return str(auth.get("userId") or auth.get("token") or "")


def load_accounts() -> list:
    """从各客户端 storage.json 读取账号，按账号去重，保留登录态最新的那份

    同一账号可能同时登录 Trae CN 和 TRAE SOLO CN，积分互通，签一次即可；
    两份登录态过期时间常不同，取较新的，避免被过期的那份拖成失败。
    """
    accounts, seen = [], {}
    for name, path, _ in scan_targets():
        try:
            if not path.exists():
                log(f"跳过 [{name}]：未找到 {path}")
                continue
            storage = json.loads(path.read_text(encoding="utf-8"))
            enc = storage.get(AUTH_KEY)
            if not enc:
                log(f"跳过 [{name}]：storage.json 中无登录态")
                continue
            auth = decrypt_auth(enc)
            if not auth.get("token"):
                log(f"ERROR: [{name}] 登录态中无 token，请重新登录")
                continue
        except Exception as e:
            log(f"ERROR: 解析 [{name}] 失败：{e}")
            continue

        key = _identity(auth)
        kept = seen.get(key)
        if kept is None:
            seen[key] = (name, auth)
            accounts.append(key)
            continue
        if _expires_at(auth) > _expires_at(kept[1]):
            log(f"跳过 [{name}]：与 [{kept[0]}] 同一账号，使用后者较新的登录态")
            seen[key] = (name, auth)
        else:
            log(f"跳过 [{name}]：与 [{kept[0]}] 同一账号，已有较新的登录态")
    return [seen[key] for key in accounts]




def load_device_id() -> str:
    """设备 ID：环境变量 → ahanet 配置 → 客户端日志 → 兜底常量"""
    # CI 还原的临时 APPDATA 没有 ahanet/日志，claim 接口的设备风控
    # 要求有效 device_id，缺失时返回「order parameters incorrect」
    env_id = os.environ.get("TRAE_DEVICE_ID", "").strip()
    if env_id:
        return env_id
    dirs = [d for _, _, d in scan_targets()]
    for d in dirs:
        p = d / "ahanet" / "tt_net_config.config"
        try:
            m = re.search(r"device_id[^\w]*(\d+)", p.read_text(encoding="utf-8", errors="ignore"))
            if m:
                return m.group(1)
        except OSError:
            continue
    for d in dirs:
        logs_dir = d / "logs"
        if not logs_dir.is_dir():
            continue
        try:
            main_logs = sorted(logs_dir.glob("*/main.log"),
                               key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            continue
        for p in main_logs[:5]:
            try:
                m = re.search(r"\[ICDRS\].*?did: (\d+)",
                              p.read_text(encoding="utf-8", errors="ignore"))
                if m:
                    return m.group(1)
            except OSError:
                continue
    return DEVICE_ID_FALLBACK


def api(url: str, token: str, region: str, device_id: str) -> dict:
    headers = {
        "Authorization": f"Cloud-IDE-JWT {token}",
        "Content-Type": "application/json",
        "x-device-id": device_id,
    }
    if region:
        headers["X-User-Region"] = region
    try:
        r = requests.post(url, headers=headers, json={"req_source": REQ_SOURCE}, timeout=30)
    except requests.exceptions.ProxyError:
        # 本机代理瞬时不可用时直连重试一次（国内域名一般无需代理）
        r = requests.post(
            url, headers=headers, json={"req_source": REQ_SOURCE}, timeout=30,
            proxies={"http": None, "https": None},
        )
    r.raise_for_status()
    return r.json()


def unwrap(resp: dict) -> dict:
    """兼容 {checked_in:...} 与 {code:0, data:{checked_in:...}} 两种返回格式"""
    if ("checked_in" not in resp and isinstance(resp.get("data"), dict)
            and "checked_in" in resp["data"]):
        return resp["data"]
    return resp


def reward_text(status: dict) -> str:
    """签到奖励文案：credits 是每日可领额度，不是账户余额

    客户端文案为「每日领 {credits} 积分」「升级每日多领 {extra_credits}」，
    接口不返回余额，措辞必须写「今日奖励」以免被读成累计积分。
    """
    credits = status.get("credits")
    if credits is None:
        return "今日奖励：?"
    text = f"今日奖励：{credits}"
    extra = status.get("extra_credits")
    if isinstance(extra, int) and extra > 0:
        text += f"（会员另加 {extra}）"
    return text


def checkin_api(name: str, auth: dict, device_id: str) -> bool:
    """HTTP API 签到，成功返回 True"""
    token = auth["token"]
    region = (auth.get("userRegion") or {}).get("region")
    try:
        status = unwrap(api(f"{API_BASE}/status", token, region, device_id))
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        log(f"[{name}] 查询签到状态失败(HTTP {code})，登录态可能过期")
        return False
    except Exception as e:
        log(f"[{name}] 网络错误：{e}")
        return False

    if status.get("checked_in"):
        log(f"[{name}] (API) 今日已签到，{reward_text(status)}")
        return True
    # code 1001 是登录态失效，不是活动不可用；归到后者会误导成「活动下线」
    if status.get("code") == 1001:
        log(f"[{name}] 登录态已失效（HTTP 鉴权失败），请重新登录客户端并重新导出登录态")
        return False
    if not status.get("enable"):
        log(f"[{name}] 签到不可用：{json.dumps(status, ensure_ascii=False)[:200]}")
        return False

    try:
        claim = api(f"{API_BASE}/claim", token, region, device_id)
    except Exception as e:
        log(f"[{name}] 领取积分失败：{e}")
        return False

    if claim.get("code") == 0:
        try:
            after = unwrap(api(f"{API_BASE}/status", token, region, device_id))
            log(f"[{name}] (API) 签到成功，{reward_text(after)}")
        except Exception:
            log(f"[{name}] (API) 签到成功")
        return True
    log(f"[{name}] (API) 签到失败：{claim.get('message') or json.dumps(claim, ensure_ascii=False)[:200]}")
    return False


def main() -> int:
    accounts = load_accounts()
    if not accounts:
        log("ERROR: 没有可用登录态，请先打开 TRAE SOLO CN / Trae CN 并登录")
        return 1
    device_id = load_device_id()
    results = [checkin_api(name, auth, device_id) for name, auth in accounts]
    return 0 if all(results) else 1


if __name__ == "__main__":
    code = main()
    try:
        if sys.stdin and sys.stdin.isatty():
            input("\n按回车键退出...")
    except Exception:
        pass
    sys.exit(code)
