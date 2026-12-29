"""Read the Lenta storefront, vet proposed items and reconcile visible basket rows."""
import argparse
import json
import os
from pathlib import Path
import sys
import tomllib
import urllib.error
import urllib.request

URL = "https://mcp.lenta.com/mcp"
CATALOG = {"stores_list", "resolve_store", "products_search", "product_details"}
TOOLS = CATALOG | {"cart_link_create"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Lenta:
    """Small Streamable HTTP client for the JSON responses served by Lenta."""
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect)
        self.headers = {"Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream"}
        self.serial = 0
        init = self.rpc("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "grocery-bot", "version": "1.0"}})
        self.headers["MCP-Protocol-Version"] = init["protocolVersion"]
        self.rpc("notifications/initialized", {}, notify=True)

    def rpc(self, method, params, notify=False):
        msg = dict(jsonrpc="2.0", method=method, params=params)
        if not notify:
            self.serial += 1
            msg["id"] = self.serial
        req = urllib.request.Request(URL, json.dumps(msg).encode(), self.headers)
        with self.opener.open(req, timeout=18) as res:
            if method == "initialize" and res.headers.get("Mcp-Session-Id"):
                self.headers["Mcp-Session-Id"] = res.headers["Mcp-Session-Id"]
            if notify:
                return
            if res.headers.get_content_type() == "text/event-stream":
                for line in res:
                    if line.startswith(b"data:"):
                        reply = json.loads(line[5:])
                        if reply.get("id") == self.serial:
                            break
                else:
                    raise ValueError("Нет ответа MCP в потоке")
            else:
                reply = json.load(res)
        if reply.get("id") != self.serial or "error" in reply:
            raise ValueError(f"Ошибка MCP при {method}. Проверьте подключение и параметры.")
        return reply["result"]

    def call(self, tool, **args):
        if tool not in TOOLS:
            raise ValueError("Инструмент не разрешён")
        result = self.rpc("tools/call", {"name": "storefront_" + tool, "arguments": args})
        if result.get("isError"):
            raise ValueError(f"Лента отклонила {tool}")
        data = json.loads(result["content"][0]["text"])
        if not data.get("ok"):
            raise ValueError(f"Нет результата для {tool}")
        body = data["data"]
        if "storeId" in args and (body.get("storeId") != args["storeId"]
                                  or body.get("channel") != "lo"):
            raise ValueError("Витрина ответа не совпадает с запросом")
        return body


def doctor(client):
    config = Path(__file__).parent / ".codex" / "config.toml"
    server = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["lenta"]
    if server.get("url") != URL or not server.get("enabled", True):
        raise ValueError("Проверьте URL в .codex/config.toml и удалите обратные кавычки")
    names = {t["name"] for t in client.rpc("tools/list", {})["tools"]}
    missing = {"storefront_" + t for t in TOOLS} - names
    if missing:
        raise ValueError(f"Отсутствуют инструменты {sorted(missing)}")
    return {"endpoint": URL, "tools": sorted(names), "status": "MCP доступен",
            "browser": "проверяется отдельно в Codex"}


def norm(s):
    return s.casefold().replace("ё", "е").strip()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def validate_profile(profile):
    require(isinstance(profile, dict) and profile.get("version") == 1
            and set(profile) <= {"version", "rules", "notes"}, "Неизвестный формат профиля")
    require(isinstance(profile["rules"], list), "rules должен быть списком")
    allowed = {"requests", "except_requests", "exclude", "require_any",
               "prefer", "usual_pack", "verify", "ask", "note"}
    for rule in profile["rules"]:
        require(isinstance(rule, dict) and rule and not set(rule) - allowed,
                "Неизвестные поля правила")
        for key, value in rule.items():
            if key == "ask":
                require(type(value) is bool, "ask должен быть логическим")
            elif key in ("note", "usual_pack"):
                require(isinstance(value, str) and value.strip(), "Нужна непустая строка")
            else:
                require(isinstance(value, list) and value and all(
                    isinstance(s, str) and s.strip() for s in value), "Нужен список строк")
        require(set(rule) & {"exclude", "require_any", "prefer", "usual_pack", "verify", "ask"},
                "Правило без условий подбора")
    return profile


def load_profile():
    path = os.environ.get("GROCERY_PROFILE")
    local = Path(__file__).parent / "private" / "preferences.json"
    if path or local.exists():
        return validate_profile(read(path or local))
    return {"version": 1, "rules": []}


def contains(text, terms):
    return any(norm(term) in text for term in terms)


def check_match(row, item, profile):
    want = norm(row["request"])
    name = norm(item["name"])
    label = name + " " + norm(item.get("brand") or "")
    confirmed = row.get("confirmed") is True
    require(want and row.get("matched") is True, "Требуется сверка запроса и карточки")
    require("?" not in want or confirmed, "Необязательная позиция")
    require(row.get("exact", False) is True or confirmed, "Согласуйте замену или фасовку")
    rank = []
    for i, rule in enumerate(profile["rules"], 1):
        if "requests" in rule and not contains(want, rule["requests"]):
            continue
        if contains(want, rule.get("except_requests", [])):
            continue
        prefix = f"Правило {i}. "
        require(not contains(label, rule.get("exclude", [])), prefix + "Запрещённый вариант")
        if "require_any" in rule:
            require(contains(name, rule["require_any"]), prefix + "Проверьте вид товара")
        if rule.get("ask"):
            require(confirmed, prefix + "Уточните выбор")
        if "usual_pack" in rule:
            usual = norm(rule["usual_pack"]).replace(" ", "")
            pack = norm(item.get("package") or "").replace(" ", "")
            require(confirmed or pack == usual, prefix + "Уточните размер упаковки")
        for trait in rule.get("verify", []):
            evidence = row.get("evidence", {}).get(trait)
            require(evidence in ("photo", "description"), prefix + "Нет подтверждения: " + trait)
        if "prefer" in rule:
            rank.append(next((j for j, p in enumerate(rule["prefer"]) if norm(p) in label),
                             len(rule["prefer"])))
    return rank


def positive(n):
    return type(n) is int and n > 0


def quantity(row, item):
    if item.get("isWeight"):
        grams, unit = row.get("grams"), item.get("weightGrams")
        require(positive(grams) and positive(unit) and "packs" not in row,
                "Для развеса нужны целые grams и известный weightGrams")
        count, remainder = divmod(grams, unit)
        require(not remainder, "Вес не кратен фасовке, согласуйте доступный вес")
    else:
        count = row.get("packs")
        require(positive(count) and "grams" not in row, "Для фасованных нужны packs")
    limits = item.get("saleLimit") or {}
    step = limits.get("step", 1)
    require(positive(step) and count % step == 0
            and limits.get("min", 1) <= count <= limits.get("max", count),
            "Нарушен шаг или лимит продажи")
    require(item.get("stock", 0) >= count, "Недостаточно товара на витрине")
    return count


def plan(client, doc, profile):
    store = doc["storeId"]
    require(positive(store), "Нужен storeId хаба")
    rows = doc["rows"]
    require(1 <= len(rows) <= 100, "Нужно 1–100 строк")
    seen, lines, errors = set(), [], []
    for i, row in enumerate(rows, 1):
        try:
            sku = row["id"]
            require(positive(sku) and sku not in seen, "Проверьте ID или дубль")
            seen.add(sku)
            item = client.call("product_details", storeId=store, channel="lo", id=sku)["item"]
            require(item["id"] == sku, "ID карточки изменился")
            rank = check_match(row, item, profile)
            n = quantity(row, item)
            lines.append(dict(id=sku, name=item["name"], preference_rank=rank, quantity=n,
                              grams=row.get("grams"), packs=row.get("packs"),
                              estimate=round(item["price"] * n, 2),
                              priceType=item.get("priceType")))
        except ValueError as exc:
            errors.append({"line": i, "reason": str(exc)})
    return {"storeId": store, "lines": lines, "errors": errors,
            "estimate": round(sum(x["estimate"] for x in lines), 2)}


def share(client, report):
    require(not report["errors"] and report["lines"], "Исправьте все ошибки плана")
    return client.call("cart_link_create", items=[
        {"id": x["id"], "quantity": x["quantity"]} for x in report["lines"]])


def audit(doc, snapshot):
    """Compare final targets against active rows, never recommendations."""
    require(doc["rows"] and snapshot.get("reloaded") is True
            and snapshot.get("delivery_verified") is True, "Проверьте доставку после обновления")
    require(isinstance(snapshot["active"], list) and isinstance(snapshot["unavailable"], list),
            "Нужны списки active и unavailable")
    issues, wanted = [], set()
    for row in doc["rows"]:
        sku = row["id"]
        require(positive(sku) and sku not in wanted, "Некорректный ID или дубль в плане")
        wanted.add(sku)
        key = "grams" if "grams" in row else "packs"
        require(positive(row[key]) and not ("packs" in row and "grams" in row),
                "Ожидается одно количество")
        found = [x for x in snapshot["active"] if x["id"] == sku]
        if sku in snapshot["unavailable"]:
            issues.append([sku, "нет в наличии"])
        elif len(found) != 1:
            issues.append([sku, "дубль" if found else "отсутствует"])
        elif found[0].get(key) != row[key]:
            issues.append([sku, "проверь количество", found[0].get(key), row[key]])
    return {"errors": issues, "other_active": [x["id"] for x in snapshot["active"]
                                                if x["id"] not in wanted]}


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def run(args):
    cmd = args.cmd
    if cmd == "audit":
        return audit(read(args.file), read(args.snapshot))
    if cmd == "profile":
        profile = load_profile()
        return {"rules": len(profile["rules"]), "version": profile["version"]}
    client = Lenta()
    if cmd == "doctor":
        return doctor(client)
    if cmd == "stores":
        return client.call("stores_list", city=args.city, query=args.query, page=args.page)
    if cmd == "resolve":
        return client.call("resolve_store", storeCode=args.code)
    if cmd == "search":
        return client.call("products_search", storeId=args.store, channel="lo",
                           query=args.query, page=args.page)
    if cmd == "details":
        return client.call("product_details", storeId=args.store, channel="lo", id=args.id)
    report = plan(client, read(args.file), load_profile())
    if cmd == "link" and not report["errors"]:
        report["public_link_result"] = share(client, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    sub.add_parser("profile")
    sub.add_parser("resolve").add_argument("code")
    for cmd in ("stores", "search", "details"):
        p = sub.add_parser(cmd)
        if cmd == "stores":
            p.add_argument("city")
        else:
            p.add_argument("store", type=int)
        if cmd == "details":
            p.add_argument("id", type=int)
        else:
            p.add_argument("query")
            p.add_argument("--page", type=int, default=1)
    for cmd in ("plan", "link", "audit"):
        p = sub.add_parser(cmd)
        p.add_argument("file")
        if cmd == "audit":
            p.add_argument("snapshot")
        if cmd == "link":
            p.add_argument("--public", action="store_true", required=True)
    try:
        result = run(parser.parse_args())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if result.get("errors") else 0
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        print(f"Ошибка ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
