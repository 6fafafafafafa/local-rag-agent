# -*- coding: utf-8 -*-
"""天气 MCP 服务（stdio 传输，纯标准库）：把 uapis.cn 天气 API 包装成可调用工具。

工具：get_weather（参数全部可选，遵循 uapis.cn /api/v1/misc/weather 的查询参数）
  city      城市名（中文或英文，如 北京 / Tokyo），不传时按 IP 自动定位
  adcode    行政区划代码（如 110000），优先级高于 city
  forecast  是否返回未来几天预报
  hourly    是否返回逐小时预报（24 小时）
  extended  是否返回体感温度、能见度、气压、紫外线、空气质量等扩展字段
  indices   是否返回生活指数
  minutely  是否返回分钟级降水预报
  lang      返回语言：zh（默认）/ en
"""
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://uapis.cn/api/v1/misc/weather"
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TIMEOUT = 20

TOOLS = [{
    "name": "get_weather",
    "description": "查询指定城市（或不传城市按本机 IP 自动定位）的实时天气，可选返回未来几天预报、逐小时预报、空气质量、生活指数。用户问到天气、气温、下不下雨、穿什么、空气质量时使用。",
    "inputSchema": {
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "城市名，支持中文（如 北京、清远）和英文（如 Tokyo）；不传则按 IP 自动定位"},
            "adcode": {"type": "string", "description": "城市行政区划代码（如 110000），优先级高于 city"},
            "forecast": {"type": "boolean", "description": "是否返回未来几天预报（每天最高/最低温、白天夜间天气、风向风力、降水概率、日出日落）"},
            "hourly": {"type": "boolean", "description": "是否返回未来 24 小时逐小时预报"},
            "extended": {"type": "boolean", "description": "是否返回体感温度、能见度、气压、紫外线、空气质量等扩展字段"},
            "indices": {"type": "boolean", "description": "是否返回穿衣、紫外线、洗车等生活指数"},
            "minutely": {"type": "boolean", "description": "是否返回分钟级降水预报"},
            "lang": {"type": "string", "description": "返回语言：zh（默认）或 en"},
        },
    },
}]


def _extract_error(raw):
    try:
        d = json.loads(raw)
        if isinstance(d, dict):
            for k in ("message", "msg", "detail", "error"):
                if d.get(k):
                    return str(d[k])[:120]
    except Exception:
        pass
    return ""


def fetch_weather(args):
    args = args or {}
    params = {}
    for k in ("city", "adcode", "lang"):
        v = args.get(k)
        if v not in (None, ""):
            params[k] = str(v).strip()
    for k in ("forecast", "hourly", "extended", "indices", "minutely"):
        v = args.get(k)
        if isinstance(v, str):
            v = v.strip().lower() in ("1", "true", "yes", "y")
        if v:
            params[k] = "true"
    url = API + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"User-Agent": "local-rag-agent/1.0", "Accept": "application/json"})
    try:
        with _opener.open(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        raise RuntimeError("天气接口返回 HTTP %s：%s（城市名或区划代码可能有误）" % (e.code, _extract_error(raw) or "未提供说明"))
    except Exception as e:
        raise RuntimeError("请求天气接口失败：%s" % e)
    try:
        data = json.loads(raw)
    except Exception:
        raise RuntimeError("天气接口返回了非 JSON 内容，城市名或区划代码可能无效")
    if not isinstance(data, dict) or ("temperature" not in data and "weather" not in data):
        raise RuntimeError("天气查询失败：%s" % (_extract_error(raw) or "返回数据缺少天气字段"))
    return data


def _fmt_num(v):
    try:
        return "%g" % float(v)
    except Exception:
        return str(v)


def format_weather(d):
    lines = []
    city = d.get("city") or ""
    prov = d.get("province") or ""
    if prov and city and city[:2] != prov[:2]:
        head = prov + city
    else:
        head = city or prov
    cur = "当前天气（%s）：%s，气温 %s℃，%s%s，湿度 %s%%" % (
        head, d.get("weather", "未知"), _fmt_num(d.get("temperature", "?")),
        d.get("wind_direction", ""), d.get("wind_power", ""), _fmt_num(d.get("humidity", "?")))
    if d.get("report_time"):
        cur += "，发布时间 %s" % d["report_time"]
    lines.append(cur + "。")
    if "temp_max" in d and "temp_min" in d:
        lines.append("今日气温 %s~%s℃。" % (_fmt_num(d["temp_min"]), _fmt_num(d["temp_max"])))
    if "feels_like" in d:
        lines.append("体感温度 %s℃，能见度 %s 公里，气压 %s 百帕，紫外线指数 %s。" % (
            _fmt_num(d.get("feels_like")), _fmt_num(d.get("visibility")),
            _fmt_num(d.get("pressure")), _fmt_num(d.get("uv"))))
    if "aqi" in d:
        lines.append("空气质量：AQI %s，%s%s。" % (
            _fmt_num(d.get("aqi")), d.get("aqi_category", ""),
            ("（首要污染物 %s）" % d["aqi_primary"]) if d.get("aqi_primary") else ""))
    fc = d.get("forecast")
    if isinstance(fc, list) and fc:
        lines.append("未来 %d 天预报：" % len(fc))
        for it in fc[:7]:
            wd, wn = it.get("weather_day", ""), it.get("weather_night", "")
            wtxt = wd if wd == wn else "%s转%s" % (wd, wn)
            pop = ("，降水概率 %s%%" % it["pop"]) if it.get("pop") is not None else ""
            lines.append("%s（%s）：%s，%s~%s℃，%s%s%s" % (
                it.get("date", ""), it.get("week", ""), wtxt,
                _fmt_num(it.get("temp_min")), _fmt_num(it.get("temp_max")),
                it.get("wind_dir_day", ""), it.get("wind_scale_day", ""), pop))
    hf = d.get("hourly_forecast")
    if isinstance(hf, list) and hf:
        lines.append("逐小时预报（前 6 小时）：")
        for it in hf[:6]:
            t = str(it.get("time", ""))[5:16]
            pop = ("，降水概率 %s%%" % it["pop"]) if it.get("pop") is not None else ""
            lines.append("%s：%s，%s℃%s" % (t, it.get("weather", ""), _fmt_num(it.get("temperature")), pop))
    li = d.get("life_indices")
    if isinstance(li, dict) and li:
        names = {"clothing": "穿衣", "uv": "紫外线", "car_wash": "洗车", "drying": "晾晒", "comfort": "舒适度",
                 "sport": "运动", "travel": "出行", "fishing": "钓鱼", "allergy": "过敏", "sunglasses": "防晒",
                 "mood": "心情", "beer": "啤酒", "umbrella": "雨伞", "traffic": "交通",
                 "air_cleaner": "空气净化器", "pollen": "花粉", "air_conditioner": "空调", "cold_risk": "感冒",
                 "exercise": "运动", "sunscreen": "防晒"}
        parts = []
        for k, v in li.items():
            if isinstance(v, dict):
                parts.append("%s：%s（%s）" % (names.get(k, k), v.get("level", ""), v.get("advice", v.get("brief", ""))))
        if parts:
            lines.append("生活指数：" + "；".join(parts[:8]))
    for k in ("minutely_forecast", "minutely", "precipitation_minutely"):
        if isinstance(d.get(k), (list, dict)) and d.get(k):
            s = json.dumps(d[k], ensure_ascii=False)
            lines.append("分钟级降水：%s" % (s[:300] + ("…" if len(s) > 300 else "")))
            break
    return "\n".join(lines)


def call_tool(name, args):
    if name == "get_weather":
        return [{"type": "text", "text": format_weather(fetch_weather(args))}]
    raise KeyError(name)


def reply(rid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        if method == "initialize":
            reply(rid, {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "weather-mcp", "version": "1.0"},
            })
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            reply(rid, {})
        elif method == "tools/list":
            reply(rid, {"tools": TOOLS})
        elif method == "tools/call":
            try:
                content = call_tool(params.get("name"), params.get("arguments"))
                reply(rid, {"content": content, "isError": False})
            except Exception as e:
                reply(rid, {"content": [{"type": "text", "text": "天气查询失败：%s" % e}], "isError": True})
        elif rid is not None:
            reply(rid, error={"code": -32601, "message": "method not found: %s" % method})


if __name__ == "__main__":
    main()
