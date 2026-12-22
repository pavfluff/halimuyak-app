from flask import Flask, render_template, request, jsonify, session
from functools import wraps
from hmac import compare_digest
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
from google.oauth2.credentials import Credentials as UserCredentials
from google.auth.transport.requests import AuthorizedSession, Request as GoogleAuthRequest
from werkzeug.utils import secure_filename
import os
import json

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32).hex()
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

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


ALLOWED_RECEIPT_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".pdf", ".gif"}
PAID_COMMENT = "Done - Uploaded receipt via app"


def cell(row, index, default=""):
    return row[index] if len(row) > index and str(row[index]).strip() != "" else default


def normalize_status(status):
    return " ".join(str(status or "").strip().lower().split())


def seller_logged_in():
    return session.get("seller") is True


def seller_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not seller_logged_in():
            return jsonify({"error": "Please log in as a seller first"}), 401
        return fn(*args, **kwargs)
    return wrapper


def seller_password():
    return os.environ.get("SELLER_PASSWORD", "fatcat").strip() or "fatcat"


DEFAULT_DRIVE_FOLDER_ID = "197pXZ2lX6PLYNjRMobeTU_QIMNdMDzj2"


def drive_folder_id():
    raw = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", DEFAULT_DRIVE_FOLDER_ID).strip() or DEFAULT_DRIVE_FOLDER_ID
    match = re.search(r"/folders/([a-zA-Z0-9_-]+)", raw)
    return match.group(1) if match else raw


def google_session():
    if not credentials.valid:
        credentials.refresh(GoogleAuthRequest())
    return AuthorizedSession(credentials)


def drive_upload_session():
    """Upload receipts as the Gmail owner, not the service account."""
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("GOOGLE_OAUTH_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "Google Drive upload is not configured. Set GOOGLE_OAUTH_CLIENT_ID, "
            "GOOGLE_OAUTH_CLIENT_SECRET, and GOOGLE_OAUTH_REFRESH_TOKEN."
        )

    user_creds = UserCredentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/drive"],
    )
    user_creds.refresh(GoogleAuthRequest())
    return AuthorizedSession(user_creds)


def upload_receipt_to_drive(file_storage, order_id, customer_name):
    folder_id = drive_folder_id()
    if not folder_id:
        raise RuntimeError("Google Drive folder ID is missing.")

    original = secure_filename(file_storage.filename or "receipt")
    ext = os.path.splitext(original)[1].lower()
    if ext not in ALLOWED_RECEIPT_EXTS:
        raise ValueError("Upload a receipt image or PDF (JPG, PNG, WEBP, GIF, or PDF).")

    safe_name = secure_filename(customer_name) or "customer"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    filename = f"{order_id}_{safe_name}_{stamp}{ext}"
    mime = file_storage.mimetype or "application/octet-stream"
    file_bytes = file_storage.read()
    if not file_bytes:
        raise ValueError("The receipt file is empty.")

    metadata = {"name": filename, "parents": [folder_id]}
    boundary = "halimuyak_receipt_boundary"
    body = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata)}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    response = drive_upload_session().post(
        "https://www.googleapis.com/upload/drive/v3/files"
        "?uploadType=multipart&supportsAllDrives=true&fields=id,name,webViewLink",
        data=body,
        headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        timeout=60,
    )
    if response.status_code >= 400:
        detail = ""
        try:
            detail = response.json().get("error", {}).get("message", "")
        except ValueError:
            detail = response.text[:300]
        raise RuntimeError(
            "Could not upload the receipt to Google Drive. "
            + (detail or "Check the Google OAuth settings and Drive folder access.")
        )
    return response.json()


def picked_up_orders(rows):
    grouped = {}
    for row in rows:
        if not row or not str(row[0]).strip():
            continue
        order_id = str(row[0]).strip().upper()
        grouped.setdefault(order_id, []).append(row)

    orders = []
    for order_id, order_rows in grouped.items():
        statuses = [normalize_status(cell(r, 11, "Pending")) for r in order_rows]
        if statuses and all(status == "picked up" for status in statuses):
            first = order_rows[0]
            oils = []
            price = 0.0
            for row in order_rows:
                oil = cell(row, 5)
                if oil and oil not in oils:
                    oils.append(oil)
                price += num(cell(row, 10, 0))
            seller = cell(first, 3, "Aging").strip() or "Aging"
            orders.append({
                "order_id": order_id,
                "customer_name": cell(first, 2, "—"),
                "order_date": cell(first, 1),
                "fragrance_oil": ", ".join(oils) if oils else "—",
                "price": round(price, 2),
                "seller": seller,
            })
    orders.sort(key=lambda o: (o["customer_name"].lower(), o["order_id"]))
    return orders


def mark_order_paid(ws, order_id):
    values = ws.get_all_values()
    updates = []
    matched = []
    for index, row in enumerate(values):
        if index == 0 or not row:
            continue
        if str(row[0]).strip().upper() != order_id:
            continue
        matched.append(row)
        row_num = index + 1
        updates.append({"range": f"L{row_num}", "values": [["Paid"]]})
        updates.append({"range": f"M{row_num}", "values": [[PAID_COMMENT]]})

    if not matched:
        raise ValueError("Order ID not found")
    if not all(normalize_status(cell(r, 11, "Pending")) == "picked up" for r in matched):
        raise ValueError("This order is no longer marked as Picked Up")

    ws.batch_update(updates, value_input_option="USER_ENTERED")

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


def seller_json(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/seller/me")
def seller_me():
    return seller_json({"logged_in": seller_logged_in()})


@app.route("/seller/login", methods=["POST"])
def seller_login():
    expected_pass = seller_password()
    data = request.get_json(silent=True) or {}
    password = str(data.get("password", ""))
    if not compare_digest(password.encode("utf-8"), expected_pass.encode("utf-8")):
        return seller_json({"error": "Invalid seller password"}, 401)

    session.clear()
    session["seller"] = True
    session.permanent = True
    return seller_json({"success": True})


@app.route("/seller/logout", methods=["POST"])
def seller_logout():
    session.clear()
    session.modified = True
    return seller_json({"success": True})


@app.route("/seller/picked_up_orders")
@seller_required
def seller_picked_up_orders():
    try:
        ws = get_orders_sheet()
        orders = picked_up_orders(ws.get_all_values()[1:])
        return jsonify({"success": True, "orders": orders})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/seller/upload_receipt", methods=["POST"])
@seller_required
def seller_upload_receipt():
    try:
        order_id = str(request.form.get("order_id", "")).strip().upper()
        receipt = request.files.get("receipt")
        if not order_id:
            return jsonify({"error": "Please select an order"}), 400
        if not receipt or not receipt.filename:
            return jsonify({"error": "Please choose a GCash receipt file"}), 400

        ws = get_orders_sheet()
        rows = [r for r in ws.get_all_values()[1:]
                if r and str(r[0]).strip().upper() == order_id]
        if not rows:
            return jsonify({"error": "Order ID not found"}), 404
        if not all(normalize_status(cell(r, 11, "Pending")) == "picked up" for r in rows):
            return jsonify({"error": "Only Picked Up orders can receive a GCash receipt"}), 400

        customer_name = cell(rows[0], 2, "customer")
        uploaded = upload_receipt_to_drive(receipt, order_id, customer_name)
        mark_order_paid(ws, order_id)

        return jsonify({
            "success": True,
            "order_id": order_id,
            "customer_name": customer_name,
            "status": "Paid",
            "comment": PAID_COMMENT,
            "drive_file": uploaded.get("name"),
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.errorhandler(413)
def receipt_too_large(_error):
    return jsonify({"error": "Receipt file is too large. Maximum size is 8 MB."}), 413


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=True, host="0.0.0.0", port=port)
