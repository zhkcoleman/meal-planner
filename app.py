#!/usr/bin/env python3
"""Meal planner. Run: python3 app.py [--seed] [port]   (stdlib only; data in meals.db)"""

import getpass, hashlib, hmac, json, math, os, re, secrets, sqlite3, sys, time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECURE = (
    os.environ.get("MEAL_SECURE") == "1"
)  # set when served over HTTPS (always, except localhost)
HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("MEAL_DB", os.path.join(HERE, "meals.db"))
UNITS = {
    "": ("count", 1),
    "g": ("g", 1),
    "kg": ("g", 1000),
    "ml": ("ml", 1),
    "l": ("ml", 1000),
    "tsp": ("ml", 5),
    "tbsp": ("ml", 15),
    "cup": ("ml", 250),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS recipes(id INTEGER PRIMARY KEY, name TEXT, description TEXT,
  cook_mins INT, servings INT, notes TEXT, steps TEXT);
CREATE TABLE IF NOT EXISTS recipe_ingredients(recipe_id INT, pos INT, name TEXT, qty REAL, unit TEXT);
CREATE TABLE IF NOT EXISTS pantry(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS plans(id INTEGER PRIMARY KEY, label TEXT, created_at TEXT,
  min_servings INT, status TEXT, pantry TEXT);
CREATE TABLE IF NOT EXISTS plan_items(plan_id INT, recipe_id INT, multiplier REAL, servings REAL, snapshot TEXT);
CREATE TABLE IF NOT EXISTS list_items(id INTEGER PRIMARY KEY, plan_id INT, name TEXT, qty REAL,
  unit TEXT, checked INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT UNIQUE, pw TEXT);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, user_id INT, expires INT);
"""


def connect():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


# --- auth: scrypt password hashes, random server-side sessions (only a hash of the token is stored) ---
def _kdf(pw, salt):
    return hashlib.scrypt(
        pw.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 * 2**20
    ).hex()


def hash_pw(pw):
    s = secrets.token_bytes(16)
    return s.hex() + "$" + _kdf(pw, s)


def check_pw(pw, stored):
    s, h = stored.split("$")
    return hmac.compare_digest(_kdf(pw, bytes.fromhex(s)), h)


DUMMY = hash_pw("dummy")  # unknown names cost the same time as known ones
FAILS = {}  # name -> recent failure timestamps (5 per 15 min allowed)
SESSION_DAYS = 30


def token_hash(cookie):
    m = re.search(r"(?:^|;\s*)sid=([\w-]+)", cookie or "")
    return hashlib.sha256(m[1].encode()).hexdigest() if m else None


def new_session(c, uid):
    tok = secrets.token_urlsafe(32)
    now = int(time.time())
    c.execute("DELETE FROM sessions WHERE expires<?", (now,))
    c.execute(
        "INSERT INTO sessions VALUES(?,?,?)",
        (hashlib.sha256(tok.encode()).hexdigest(), uid, now + SESSION_DAYS * 86400),
    )
    c.commit()
    return tok


def session_user(c, cookie):
    r = c.execute(
        "SELECT u.name FROM sessions s JOIN users u ON u.id=s.user_id WHERE token_hash=? AND expires>?",
        (token_hash(cookie), int(time.time())),
    ).fetchone()
    return r[0] if r else None


def parse_ing(line):
    """'300 g chicken' / '2 onions' / '1/2 cup rice' -> (name, qty in g|ml|count, unit)"""
    m = re.match(r"^\s*([\d./]+)\s*(kg|g|ml|l|tsp|tbsp|cup)?\s+(.+?)\s*$", line)
    if not m:
        raise ValueError(
            f"Can't read ingredient line: {line!r} (use e.g. '300 g chicken')"
        )
    a, b = m[1].split("/") if "/" in m[1] else (m[1], 1)
    unit, f = UNITS[m[2] or ""]
    return m[3].lower(), float(a) / float(b) * f, unit


def add_recipe(c, d):
    ings = [parse_ing(l) for l in d["ingredients"].splitlines() if l.strip()]
    if not d.get("name") or not ings or int(d["servings"]) < 1:
        raise ValueError("Name, servings and ingredients are required")
    cur = c.execute(
        "INSERT INTO recipes(name,description,cook_mins,servings,notes,steps) VALUES(?,?,?,?,?,?)",
        (
            d["name"],
            d.get("description", ""),
            int(d.get("cook_mins") or 0),
            int(d["servings"]),
            d.get("notes", ""),
            d.get("steps", ""),
        ),
    )
    c.executemany(
        "INSERT INTO recipe_ingredients VALUES(?,?,?,?,?)",
        [(cur.lastrowid, i + 1, n, q, u) for i, (n, q, u) in enumerate(ings)],
    )
    c.commit()
    return cur.lastrowid


def get_recipe(c, rid):
    r = dict(c.execute("SELECT * FROM recipes WHERE id=?", (rid,)).fetchone())
    r["ings"] = [
        dict(x)
        for x in c.execute(
            "SELECT name,qty,unit FROM recipe_ingredients WHERE recipe_id=? ORDER BY pos",
            (rid,),
        )
    ]
    return r


def multipliers(bases, target, step=0.5):
    """Same multiplier for all recipes (in 0.5x steps), then trim while total stays >= target."""
    m = [max(step, math.ceil(target / sum(bases) / step) * step)] * len(bases)
    total = lambda: sum(b * x for b, x in zip(bases, m))
    while True:
        ok = [
            i
            for i in range(len(m))
            if m[i] > step and total() - bases[i] * step >= target
        ]
        if not ok:
            return m
        i = max(ok, key=lambda i: bases[i])
        m[i] -= step


def nice(q, unit):
    if unit == "count":
        return max(0.5, round(q * 2) / 2)
    return round(q / 5) * 5 if q >= 20 else round(q, 1)


def show(q, unit):
    return f"{q:g}" + ("" if unit == "count" else f" {unit}")


def buy_qty(q, unit):
    return math.ceil(q) if unit == "count" or q < 25 else math.ceil(q / 5) * 5


def make_plan(c, ids, target, label):
    recipes = [get_recipe(c, i) for i in ids]
    mult = multipliers([r["servings"] for r in recipes], target)
    pantry = {r[0] for r in c.execute("SELECT name FROM pantry")}
    c.execute("UPDATE plans SET status='archived' WHERE status='active'")
    pid = c.execute(
        "INSERT INTO plans(label,created_at,min_servings,status,pantry) VALUES(?,?,?,?,?)",
        (
            label or datetime.now().strftime("Week of %d %b %Y"),
            datetime.now().isoformat(timespec="seconds"),
            target,
            "active",
            json.dumps(sorted(pantry)),
        ),
    ).lastrowid
    need = {}
    for r, m in zip(recipes, mult):
        ings = [
            {"name": i["name"], "unit": i["unit"], "qty": nice(i["qty"] * m, i["unit"])}
            for i in r["ings"]
        ]

        def tok(x):
            try:
                i = ings[int(x[1]) - 1]
                return show(i["qty"], i["unit"])
            except (IndexError, ValueError):
                return x[0]

        steps = [
            re.sub(r"\{(\d+)\}", tok, s) for s in r["steps"].splitlines() if s.strip()
        ]
        snap = {
            "name": r["name"],
            "description": r["description"],
            "cook_mins": r["cook_mins"],
            "notes": r["notes"],
            "base_servings": r["servings"],
            "multiplier": m,
            "servings": r["servings"] * m,
            "ingredients": ings,
            "steps": steps,
        }
        c.execute(
            "INSERT INTO plan_items VALUES(?,?,?,?,?)",
            (pid, r["id"], m, snap["servings"], json.dumps(snap)),
        )
        for i in r["ings"]:
            if i["name"] not in pantry:
                need[(i["name"], i["unit"])] = (
                    need.get((i["name"], i["unit"]), 0) + i["qty"] * m
                )
    c.executemany(
        "INSERT INTO list_items(plan_id,name,qty,unit) VALUES(?,?,?,?)",
        [(pid, n, buy_qty(q, u), u) for (n, u), q in sorted(need.items())],
    )
    c.commit()
    return pid


def get_plan(c, pid):
    row = c.execute("SELECT * FROM plans WHERE id=?", (pid,)).fetchone()
    if not row:
        return None
    p = dict(row)
    p.pop("pantry")
    p["items"] = [
        json.loads(r[0])
        for r in c.execute(
            "SELECT snapshot FROM plan_items WHERE plan_id=? ORDER BY rowid", (pid,)
        )
    ]
    p["total_servings"] = sum(i["servings"] for i in p["items"])
    p["list"] = [
        dict(r)
        for r in c.execute(
            "SELECT id,name,qty,unit,checked FROM list_items WHERE plan_id=? ORDER BY name",
            (pid,),
        )
    ]
    return p


STATIC = {
    "/": ("index.html", "text/html"),
    "/sw.js": ("sw.js", "text/javascript"),
    "/manifest.json": ("manifest.json", "application/manifest+json"),
}


class H(BaseHTTPRequestHandler):
    def reply(self, body, ctype="application/json", code=200, cookie=None):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        }.items():
            self.send_header(k, v)
        if ctype == "application/json":
            self.send_header("Cache-Control", "no-store")
        if SECURE:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        if cookie is not None:
            self.send_header(
                "Set-Cookie",
                f"sid={cookie}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_DAYS * 86400 if cookie else 0}"
                + ("; Secure" if SECURE else ""),
            )
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def handle_any(self, method):
        path = self.path.split("?")[0]
        if method == "GET" and path in STATIC:
            f, t = STATIC[path]
            return self.reply(open(os.path.join(HERE, f), "rb").read(), t)
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            return self.reply({"error": "Request too large"}, code=413)
        if method != "GET" and not self.headers.get("Content-Type", "").startswith(
            "application/json"
        ):
            return self.reply(
                {"error": "JSON only"}, code=415
            )  # with SameSite=Strict, blocks cross-site form posts (CSRF)
        data = json.loads(self.rfile.read(n)) if n else {}
        c = connect()
        try:
            if path == "/api/recipes":
                if method == "POST":
                    return self.reply({"id": add_recipe(c, data)})
                return self.reply(
                    [
                        get_recipe(c, r[0])
                        for r in c.execute("SELECT id FROM recipes ORDER BY name")
                    ]
                )
            if path == "/api/pantry":
                if method == "PUT":
                    c.execute("DELETE FROM pantry")
                    c.executemany(
                        "INSERT OR IGNORE INTO pantry VALUES(?)",
                        [(x.strip().lower(),) for x in data["items"] if x.strip()],
                    )
                    c.commit()
                return self.reply(
                    [r[0] for r in c.execute("SELECT name FROM pantry ORDER BY name")]
                )
            if path == "/api/plans" and method == "POST":
                ids = [int(i) for i in data["recipe_ids"]]
                if not ids:
                    raise ValueError("Pick at least one recipe")
                return self.reply(
                    get_plan(
                        c,
                        make_plan(c, ids, int(data["min_servings"]), data.get("label")),
                    )
                )
            if path == "/api/plans":
                return self.reply(
                    [
                        {
                            **dict(r),
                            "recipe_ids": [
                                x[0]
                                for x in c.execute(
                                    "SELECT recipe_id FROM plan_items WHERE plan_id=?",
                                    (r["id"],),
                                )
                            ],
                        }
                        for r in c.execute(
                            "SELECT id,label,created_at,min_servings,status FROM plans ORDER BY id DESC"
                        )
                    ]
                )
            if path == "/api/plans/active":
                r = c.execute(
                    "SELECT id FROM plans WHERE status='active' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                return self.reply(get_plan(c, r[0]) if r else None)
            if m := re.fullmatch(r"/api/plans/(\d+)", path):
                return self.reply(get_plan(c, int(m[1])))
            if m := re.fullmatch(r"/api/items/(\d+)", path):
                c.execute(
                    "UPDATE list_items SET checked=? WHERE id=?",
                    (1 if data["checked"] else 0, int(m[1])),
                )
                c.commit()
                return self.reply({"ok": True})
            self.reply({"error": "not found"}, code=404)
        except (ValueError, KeyError, TypeError) as e:
            self.reply({"error": str(e)}, code=400)
        finally:
            c.close()

    do_GET = lambda s: s.handle_any("GET")
    do_POST = lambda s: s.handle_any("POST")
    do_PUT = lambda s: s.handle_any("PUT")


def seed():
    c = connect()
    if c.execute("SELECT 1 FROM recipes").fetchone():
        return
    add_recipe(
        c,
        {
            "name": "Chicken fried rice",
            "description": "Quick weeknight fried rice",
            "cook_mins": 25,
            "servings": 4,
            "notes": "Day-old rice works best.",
            "ingredients": "400 g cooked rice\n300 g chicken breast\n2 eggs\n2 tbsp soy sauce\n1 onion",
            "steps": "Dice {2} chicken and fry until cooked.\nAdd {5} onion, then scramble {3} eggs on one side.\nStir in {1} rice and {4} soy sauce; toss for 3 minutes.",
        },
    )
    add_recipe(
        c,
        {
            "name": "Tomato pasta",
            "description": "Simple pantry pasta",
            "cook_mins": 20,
            "servings": 2,
            "notes": "",
            "ingredients": "200 g pasta\n400 g canned tomatoes\n2 garlic cloves\n1 tbsp olive oil",
            "steps": "Boil {1} pasta in salted water.\nFry {3} garlic cloves in {4} olive oil, add {2} tomatoes and simmer 10 minutes.\nToss together.",
        },
    )


if __name__ == "__main__":
    if "--seed" in sys.argv:
        seed()
    port = next((int(a) for a in sys.argv[1:] if a.isdigit()), 8000)
    host = os.environ.get(
        "MEAL_HOST", "127.0.0.1"
    )  # keep local; expose only via a proxy/tunnel
    print(f"Meal planner on http://{host}:{port}")
    ThreadingHTTPServer((host, port), H).serve_forever()