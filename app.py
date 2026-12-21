from flask import Flask, render_template, request, jsonify
import pandas as pd
import requests
import io
import random
import re
import string
import time
from collections import Counter
from datetime import datetime
import gspread
from google.oauth2.service_account import Credentials
import os
import json

app = Flask(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

credentials_info = json.loads(
    os.environ["GOOGLE_CREDENTIALS"]
)

credentials = Credentials.from_service_account_info(
    credentials_info,
    scopes=SCOPES
)

# ── Google Sheet config ───────────────────────────────────────────────────────
CREDENTIALS_FILE = "halimuyak.json"          # ← path to your service account JSON
SHEET_ID         = "1l_PT8imyyLRGU3yD0-Td6kHn7h52MxDmHItYb9UNzq0" # ← the long ID from your sheet URL
ORDERS_TAB       = "Orders - Auto"           # ← exact tab name

def get_orders_sheet():
    """Return the gspread worksheet for orders."""
    creds = credentials
    gc    = gspread.authorize(creds)
    sh    = gc.open_by_key(SHEET_ID)
    return sh.worksheet(ORDERS_TAB)

# ── Fragrance oil pricing CSV URL ─────────────────────────────────────────────
PRICING_URL = "https://docs.google.com/spreadsheets/d/e/2PACX-1vRcjPxbOlxLk02eJyc_KBecdIeG0gOFULpb0dDgfA4zy2vIKyMSZlg5NxTGH1_vaKu3iBxneRSB_xuX/pub?gid=590550743&single=true&output=csv"

def load_base_cost_options(url):
    response = requests.get(url)
    df = pd.read_csv(io.StringIO(response.text))
    df.columns = df.columns.str.strip()
    if "image_url" in df.columns:
        df["image_url"] = df["image_url"].fillna("")
    else:
        df["image_url"] = ""
    return df[["value", "label", "image_url"]].to_dict(orient="records")

FRAG_COST_OPTIONS = load_base_cost_options(PRICING_URL)

PERFUME_TYPES = {
    "edp":         {"name": "Eau de Parfum (EDP)",  "min": 15, "max": 25, "default": 20},
    "edt":         {"name": "Eau de Toilette (EDT)", "min": 6,  "max": 15, "default": 15},
    "edc":         {"name": "Eau de Cologne (EDC)",  "min": 3,  "max": 8,  "default": 5},
    "body_splash": {"name": "Body Splash",           "min": 2,  "max": 4,  "default": 3},
    "after_shave": {"name": "After Shave",           "min": 1,  "max": 3,  "default": 2},
}

# ── Pricing rules ─────────────────────────────────────────────────────────────
BASE_COST_PER_ML = 1       # perfume base, pesos per ml
VOUCHER_MIN_QTY  = 10      # voucher applies when total bottles is MORE than this
VOUCHER_RATE     = 0.05    # 5% off the liquid (oil + base) only

# label -> oil price per ml, taken from the pricing sheet (so clients can't change it)
OIL_PRICE = {o["label"]: float(o["value"]) for o in FRAG_COST_OPTIONS}

# bottle label -> price (keep in sync with BOTTLE_OPTIONS in index.html).
# Used by the status page to split bottle cost out of a saved row's Total Cost.
BOTTLE_PRICE = {
    "No packaging / Refill only": 0,
    "30 ml Clear Chanel Glass":   30,
    "30 ml Black Cap":            49,
    "50 ml Clear Glass":          35,
    "100 ml Clear Glass":         40,
    "100 ml Gold Cap":            60,
}

# ── Best sellers cache (avoids hitting the Sheets API on every tab open) ──────
BEST_SELLERS_TTL = 300  # seconds
_best_sellers_cache = {"ts": 0, "data": None}
GENDER_RE = re.compile(r"\(([MW])\)\s*$", re.IGNORECASE)


def num(s):
    """Parse a number out of a sheet cell (handles ₱, commas, blanks)."""
    try:
        return float(re.sub(r"[^\d.\-]", "", str(s)) or 0)
    except ValueError:
        return 0.0


def price_cart(vol, pct, base_ml, bottle, croc, items):
    """Price every perfume line on the server. Voucher applies to liquid only."""
    oil_vol  = vol * pct / 100
    base_vol = vol - oil_vol

    lines = [(i["label"], int(i.get("qty", 0))) for i in items
             if i.get("label") in OIL_PRICE and int(i.get("qty", 0)) > 0]
    qty_total = sum(q for _, q in lines)
    rate = VOUCHER_RATE if qty_total > VOUCHER_MIN_QTY else 0

    out = []
    for label, q in lines:
        liquid  = (oil_vol * OIL_PRICE[label] + base_vol * base_ml) * q
        voucher = round(liquid * rate, 2)
        out.append({
            "label":   label,
            "qty":     q,
            "liquid":  round(liquid, 2),                 # oil + base, before voucher
            "bottle":  round(bottle * q, 2),             # add-on: bottle/packaging
            "crochet": round(croc * q, 2),               # add-on: crochet bag
            "voucher": voucher,
            "total":   round(liquid + (bottle + croc) * q - voucher, 2),  # after voucher
        })

    return {
        "items":         out,
        "qty_total":     qty_total,
        "voucher_rate":  rate,
        "voucher_total": round(sum(x["voucher"] for x in out), 2),
        "bottle_total":  round(sum(x["bottle"] for x in out), 2),
        "crochet_total": round(sum(x["crochet"] for x in out), 2),
        "grand_total":   round(sum(x["total"] for x in out), 2),
        "oil_volume":    round(oil_vol, 2),
        "base_volume":   round(base_vol, 2),
    }


def generate_order_id(existing_ids):
    """Generate a unique HLM-XXXX order ID."""
    while True:
        suffix   = ''.join(random.choices(string.ascii_uppercase + string.digits, k=4))
        order_id = f"HLM-{suffix}"
        if order_id not in existing_ids:
            return order_id


@app.route("/")
def index():
    return render_template("index.html", perfume_types=PERFUME_TYPES, base_cost_options=FRAG_COST_OPTIONS)


@app.route("/calculate", methods=["POST"])
def calculate():
    try:
        d      = request.get_json()
        vol    = float(d.get("total_volume", 0))
        pct    = float(d.get("oil_percentage", 0))
        bottle = float(d.get("bottle_cost", 0) or 0)
        croc   = float(d.get("crochet_cost", 0) or 0)
        key    = d.get("perfume_type", "custom")

        if vol <= 0:
            return jsonify({"error": "Total volume must be greater than 0"}), 400
        if pct <= 0 or pct > 100:
            return jsonify({"error": "Oil percentage must be between 0 and 100"}), 400
        if bottle < 0 or croc < 0:
            return jsonify({"error": "Costs cannot be negative"}), 400

        cart = price_cart(vol, pct, BASE_COST_PER_ML, bottle, croc, d.get("items", []))
        if not cart["items"]:
            return jsonify({"error": "Add at least 1 perfume to your order"}), 400

        warning, label = None, "Custom Formulation"
        if key in PERFUME_TYPES:
            ti    = PERFUME_TYPES[key]
            label = ti["name"]
            if pct < ti["min"] or pct > ti["max"]:
                warning = (f"Note: {pct}% is outside the typical "
                           f"{ti['min']}–{ti['max']}% range for {ti['name']}.")

        return jsonify({
            **cart,
            "total_volume":    vol,
            "oil_percentage":  pct,
            "base_percentage": round(100 - pct, 2),
            "perfume_label":   label,
            "warning":         warning,
        })

    except (ValueError, TypeError):
        return jsonify({"error": "Please enter valid numbers"}), 400


@app.route("/place_order", methods=["POST"])
def place_order():
    try:
        d = request.get_json()

        cart = price_cart(
            float(d["total_volume"]), float(d["oil_percentage"]), BASE_COST_PER_ML,
            float(d.get("bottle_cost", 0) or 0), float(d.get("crochet_cost", 0) or 0),
            d.get("items", []),
        )
        if not cart["items"]:
            return jsonify({"error": "Your order is empty"}), 400

        ws = get_orders_sheet()

        # ── Get existing Order IDs to avoid collisions ────────────────────
        existing = {r[0] for r in ws.get_all_values()[1:] if r}   # skip header
        order_id = generate_order_id(existing)

        order_date    = datetime.now().strftime("%m/%d/%Y")
        customer_name = d.get("customer_name", "").strip() or "—"

        # One row per perfume, all sharing the same Order ID.
        # Columns A–N only. N = Order Count (bottles of this perfume).
        # Voucher and bottle cost are not stored; the status page works them out.
        rows = [[
            order_id,
            order_date,
            customer_name,
            d.get("ordered_through", "Aging"),
            d.get("total_volume", ""),
            it["label"],
            it["crochet"] if it["crochet"] > 0 else "",
            cart["oil_volume"],                 # oil ml per bottle
            d.get("oil_percentage", ""),
            d.get("bottle_label", ""),
            it["total"],                        # line total after voucher
            "Pending",
            "",                                 # Comment
            it["qty"],                          # Order Count
        ] for it in cart["items"]]

        ws.append_rows(rows, value_input_option="USER_ENTERED")

        _best_sellers_cache["data"] = None   # new order → refresh best sellers

        return jsonify({"success": True, "order_id": order_id, "customer_name": customer_name})

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/check_order_status", methods=["POST"])
def check_order_status():
    try:
        order_id = request.get_json().get("order_id", "").strip().upper()
        if not order_id:
            return jsonify({"error": "Please enter an Order ID"}), 400

        ws   = get_orders_sheet()
        rows = [r for r in ws.get_all_values()[1:]
                if r and r[0].strip().upper() == order_id]
        if not rows:
            return jsonify({"error": "Order ID not found"}), 404

        g = lambda r, i, dflt="": r[i] if len(r) > i and r[i] != "" else dflt
        f = rows[0]

        # Rebuild the breakdown from columns A–N (no extra sheet columns needed)
        qtys     = [int(num(g(r, 13, 1)) or 1) for r in rows]   # old orders have no count → 1
        rate     = VOUCHER_RATE if sum(qtys) > VOUCHER_MIN_QTY else 0
        bottle_1 = BOTTLE_PRICE.get(g(f, 9), 0)                  # bottle price per piece
        items = []
        for r, q in zip(rows, qtys):
            croc   = num(g(r, 6, 0))
            total  = num(g(r, 10, 0))
            bottle = round(bottle_1 * q, 2)
            after  = total - bottle - croc                       # liquid after voucher
            liquid = after / (1 - rate) if rate else after
            items.append({"name": g(r, 5), "qty": q, "crochet": croc, "bottle": bottle,
                          "voucher": round(liquid - after, 2), "total": total})

        return jsonify({
            "success":         True,
            "order_id":        f[0],
            "order_date":      g(f, 1),
            "customer_name":   g(f, 2),
            "ordered_through": g(f, 3),
            "total_volume":    g(f, 4),
            "oil_volume":      g(f, 7),
            "oil_percentage":  g(f, 8),
            "bottle_label":    g(f, 9),
            "status":          g(f, 11, "Pending"),
            "comment":         g(f, 12),
            "items":           items,
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/best_sellers")
def best_sellers():
    """Top 5 fragrance oils for men (M) and women (W), ranked by bottles ordered."""
    try:
        now = time.time()
        if _best_sellers_cache["data"] and now - _best_sellers_cache["ts"] < BEST_SELLERS_TTL:
            return jsonify(_best_sellers_cache["data"])

        ws   = get_orders_sheet()
        rows = ws.get_all_values()[1:]  # skip header

        orders = {"M": Counter(), "W": Counter()}
        volume = {"M": Counter(), "W": Counter()}   # used only to break ties

        for row in rows:
            if len(row) <= 5:
                continue

            status = row[11].strip().lower() if len(row) > 11 else ""
            if status == "cancelled":
                continue

            name = " ".join(row[5].split())          # tidy stray whitespace
            m = GENDER_RE.search(name)
            if not m:
                continue                              # no (M)/(W) tag → skip
            g = m.group(1).upper()

            qty = int(num(row[13])) if len(row) > 13 and row[13].strip() else 1
            orders[g][name] += qty
            try:
                volume[g][name] += float(row[4]) * qty
            except (ValueError, TypeError):
                pass

        def top5(g):
            ranked = sorted(orders[g], key=lambda n: (-orders[g][n], -volume[g][n], n))[:5]
            return [{"name": n, "orders": orders[g][n]} for n in ranked]

        data = {"men": top5("M"), "women": top5("W")}
        _best_sellers_cache.update(ts=now, data=data)
        return jsonify(data)

    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=True, host="0.0.0.0", port=port)
