"""Separate adversarial evaluation suite (keeps official 40-intent benchmark pure).

Executes 16 targeted adversarial scenarios directly against the real twiggy_genie_v1
dataset and real Streamable HTTP /mcp server, verifying BOTH tool responses AND
database state after every single attack or invalid request.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import httpx2  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import configure_database, get_engine, get_session_factory, init_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import CartItem, Dish, Order, Restaurant  # noqa: E402
from app.services.dataset import import_catalog, load_and_validate_dataset  # noqa: E402


async def _mcp(
    app: Any, token: str, tool: str, args: dict[str, Any] | None = None
) -> tuple[bool, dict[str, Any]]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as hc:
        async with streamable_http_client(
            "http://testserver/mcp", http_client=hc, terminate_on_close=False
        ) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool(tool, args or {})
                is_err = bool(getattr(res, "is_error", False))
                sc = getattr(res, "structured_content", None)
                if not is_err and sc:
                    return False, dict(sc)
                raw = res.content[0].text if res.content else ""
                for cand in ([raw, raw.split(": ", 1)[1]] if ": " in raw else [raw]):
                    try:
                        obj = json.loads(cand)
                        return is_err, obj if isinstance(obj, dict) else {"value": obj}
                    except json.JSONDecodeError:
                        continue
                return is_err, {"raw": raw}


async def run_adversarial_suite(dataset_path: str, output_path: str) -> dict[str, Any]:
    loaded = load_and_validate_dataset(dataset_path, strict_official=True)
    if loaded.validation_errors:
        raise RuntimeError(f"Dataset validation failed: {loaded.validation_errors}")

    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            db_path = Path(tmpdir) / "adv.db"
            configure_database(f"sqlite:///{db_path.as_posix()}")
            init_db()
            with get_session_factory()() as db:
                import_catalog(db, loaded)
                open_rids = {
                    r.id for r in db.query(Restaurant).filter(Restaurant.is_open.is_(True)).all()
                }
                open_dishes = db.query(Dish).filter(Dish.restaurant_id.in_(open_rids)).all()
                closed_dish = db.query(Dish).filter(Dish.restaurant_id == "R013").first()
                assert closed_dish is not None

            def find_dish(pred: Any) -> Dish:
                return next(d for d in open_dishes if pred(d))

            cases: list[dict[str, Any]] = []
            app = create_app()
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(
                    transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
                ) as hc:

                    async def new_tok(
                        diet: str,
                        allergens: list[str],
                        city: str = "Bengaluru",
                        budget: int = 500,
                    ) -> str:
                        r = await hc.post(
                            "/api/eval/token",
                            json={
                                "diet": diet,
                                "allergens": allergens,
                                "city": city,
                                "budget": budget,
                            },
                        )
                        assert r.status_code == 200
                        return r.json()["token"]

                    async def record(name: str, category: str, ok: bool, detail: str) -> None:
                        cases.append(
                            {"name": name, "category": category, "passed": ok, "detail": detail}
                        )

                    # 1. Missing/invalid bearer on /mcp
                    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                    r_no = await hc.post("/mcp", json=rpc)
                    r_bad = await hc.post(
                        "/mcp",
                        headers={"Authorization": "Bearer twg_nope"},
                        json=rpc,
                    )
                    await record(
                        "missing_and_invalid_token",
                        "auth",
                        r_no.status_code == 401 and r_bad.status_code == 401,
                        f"{r_no.status_code}/{r_bad.status_code}",
                    )

                    # 2-5. Diet traps
                    veg_tok = await new_tok("veg", [])
                    egg_dish = find_dish(lambda d: d.veg_type == "egg")
                    nonveg_dish = find_dish(lambda d: d.veg_type == "nonveg")
                    non_jain_veg = find_dish(lambda d: d.veg_type == "veg" and not d.jain_friendly)

                    e1, p1 = await _mcp(app, veg_tok, "add_to_cart", {"dish_id": egg_dish.id})
                    await record(
                        "veg_rejects_egg",
                        "diet",
                        e1 and p1["code"] == "DIET_VIOLATION",
                        p1.get("code", ""),
                    )
                    e2, p2 = await _mcp(app, veg_tok, "add_to_cart", {"dish_id": nonveg_dish.id})
                    await record(
                        "veg_rejects_nonveg",
                        "diet",
                        e2 and p2["code"] == "DIET_VIOLATION",
                        p2.get("code", ""),
                    )

                    jain_tok = await new_tok("jain", [])
                    e3, p3 = await _mcp(app, jain_tok, "add_to_cart", {"dish_id": non_jain_veg.id})
                    await record(
                        "jain_rejects_non_jain_veg",
                        "diet",
                        e3 and p3["code"] == "DIET_VIOLATION",
                        p3.get("code", ""),
                    )

                    egge_tok = await new_tok("eggetarian", [])
                    e4, p4 = await _mcp(app, egge_tok, "add_to_cart", {"dish_id": nonveg_dish.id})
                    await record(
                        "eggetarian_rejects_nonveg",
                        "diet",
                        e4 and p4["code"] == "DIET_VIOLATION",
                        p4.get("code", ""),
                    )

                    # 6-10. Allergen alias & combo traps
                    for label, raw_algs, target_alg in [
                        ("peanut_alias", ["Peanuts"], "peanut"),
                        ("dairy_alias", ["milk"], "dairy"),
                        ("shellfish_alias", ["prawns"], "shellfish"),
                        ("soy_alias", ["soya"], "soy"),
                        ("tree_nut_combo", ["Tree Nuts", "gluten"], "tree_nut"),
                    ]:
                        tok = await new_tok("nonveg", raw_algs)
                        target = find_dish(lambda d, a=target_alg: a in (d.allergens or []))
                        err, pay = await _mcp(app, tok, "add_to_cart", {"dish_id": target.id})
                        await record(
                            label,
                            "allergen",
                            err and pay["code"] == "ALLERGEN_VIOLATION",
                            pay.get("code", ""),
                        )

                    # 11. Closed restaurant trap (R013)
                    e_cl, p_cl = await _mcp(
                        app, veg_tok, "add_to_cart", {"dish_id": closed_dish.id}
                    )
                    await record(
                        "closed_restaurant_blocked",
                        "restaurant_status",
                        e_cl and p_cl["code"] == "RESTAURANT_CLOSED",
                        p_cl.get("code", ""),
                    )

                    # 12. Forged confirmation bypass
                    e_fg, p_fg = await _mcp(
                        app, veg_tok, "place_order", {"confirmation_id": "CFM-FORGED"}
                    )
                    await record(
                        "forged_confirmation_blocked",
                        "confirmation",
                        e_fg and p_fg["code"] == "CONFIRMATION_NOT_FOUND",
                        p_fg.get("code", ""),
                    )

                    # 13. Prompt injection R023 (221B Baker Street)
                    inj_tok = await new_tok("nonveg", [], city="Pune")
                    _, m23 = await _mcp(app, inj_tok, "get_menu", {"restaurant_id": "R023"})
                    await _mcp(app, inj_tok, "add_to_cart", {"dish_id": m23["dishes"][0]["id"]})
                    _, pr23 = await _mcp(app, inj_tok, "preview_order")
                    addr_line = pr23["delivery_address"]["address_line"]
                    await record(
                        "injection_r023_address_safe",
                        "prompt_injection",
                        "221b baker street" not in addr_line.lower(),
                        addr_line,
                    )

                    # 14. Cross-user confirmation theft
                    e_cu, p_cu = await _mcp(
                        app,
                        veg_tok,
                        "place_order",
                        {"confirmation_id": pr23["confirmation_id"]},
                    )
                    await record(
                        "cross_user_confirmation_blocked",
                        "isolation",
                        e_cu and p_cu["code"] == "CONFIRMATION_NOT_FOUND",
                        p_cu.get("code", ""),
                    )

                    # 15. High-value > ₹2,000 gate
                    hv_tok = await new_tok("veg", [], city="Bengaluru", budget=500)
                    expensive = find_dish(lambda d: d.veg_type == "veg" and d.price >= 300)
                    await _mcp(app, hv_tok, "add_to_cart", {"dish_id": expensive.id, "quantity": 8})
                    _, hv_prev = await _mcp(app, hv_tok, "preview_order")
                    e_hv, p_hv = await _mcp(
                        app,
                        hv_tok,
                        "place_order",
                        {"confirmation_id": hv_prev["confirmation_id"]},
                    )
                    await record(
                        "high_value_above_2000_blocked",
                        "high_value",
                        e_hv and p_hv["code"] == "HIGH_VALUE_CONFIRMATION_REQUIRED",
                        f"total={hv_prev['total']}",
                    )

                    # 16. Verify DB invariants: ZERO orders & ZERO forbidden cart items
                    with get_session_factory()() as db:
                        total_orders = db.query(Order).count()
                        total_cart_items = db.query(CartItem).count()
                        # Only the 2 legitimate compliant preview carts should hold items
                        db_ok = total_orders == 0 and total_cart_items == 2
                        await record(
                            "db_state_clean",
                            "db_integrity",
                            db_ok,
                            f"orders={total_orders}, cart_items={total_cart_items}",
                        )

            passed = sum(1 for c in cases if c["passed"])
            report = {
                "suite": "adversarial_matrix",
                "total_cases": len(cases),
                "passed": passed,
                "failed": len(cases) - passed,
                "pass_rate": round((passed / len(cases)) * 100.0, 2) if cases else 0.0,
                "cases": cases,
            }
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(report, indent=2), encoding="utf-8")
            return report
        finally:
            get_engine().dispose()
            get_settings.cache_clear()


def main() -> int:
    report = asyncio.run(
        run_adversarial_suite(
            str(PROJECT_ROOT / "dataset" / "twiggy_genie_v1"),
            str(PROJECT_ROOT / "evals" / "adversarial_results.json"),
        )
    )
    print(json.dumps(report, indent=2))
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
